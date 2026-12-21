(function () {
    "use strict";

    // Script ini berjalan di dalam iframe mini Streamlit (st.iframe).
    // Dokumen aplikasi Streamlit adalah window.parent dari iframe itu —
    // di sanalah CSS overlay (.konverter-loading-overlay) dimuat.
    // Overlay harus dibuat di dokumen parent, bukan di dokumen iframe.
    var hostWindow = window;
    var hostDocument = document;

    if (window.parent && window.parent !== window) {
        try {
            hostWindow = window.parent;
            hostDocument = hostWindow.document;
        } catch (error) {
            hostWindow = window;
            hostDocument = document;
        }
    }

    var stateKey = "__konverterLoadingState";
    var boundKey = "__konverterLoadingClickBound";
    var loadingAttribute = "data-konverter-loading";
    var overlayId = "konverter-loading-overlay";
    var runTokenKey = "__konverterRunToken";
    var minimumVisibleMilliseconds = 320;
    var maximumVisibleMilliseconds = 45000;
    var pollMilliseconds = 80;

    var ignoredSelectors = [
        "[data-konverter-theme-toggle]",
        "[data-testid='stDownloadButton']",
        "[data-testid='stLinkButton']",
        "[data-testid='stFileUploader']",
        "[data-testid='stToolbar']",
        "[data-testid='stHeader']",
        "[data-testid='stStatusWidget']",
        "[data-testid='stExpandSidebarButton']",
        "[data-testid='stSidebarCollapseButton']",
        "[data-testid='stSidebarCollapsedControl']",
        ".st-key-konverter-progress",
        ".st-key-konverter-progress-mini"
    ].join(",");

    function readRunToken() {
        var token = hostWindow[runTokenKey];
        return typeof token === "string" && token ? token : null;
    }

    function normalizeLabel(value) {
        return String(value || "")
            .replace(/\s+/g, " ")
            .trim()
            .slice(0, 48);
    }

    function ensureOverlay() {
        var overlay = hostDocument.getElementById(overlayId);

        if (overlay) {
            return overlay;
        }

        overlay = hostDocument.createElement("div");
        overlay.id = overlayId;
        overlay.className = "konverter-loading-overlay";
        overlay.setAttribute("role", "status");
        overlay.setAttribute("aria-live", "polite");
        overlay.setAttribute("aria-atomic", "true");

        var card = hostDocument.createElement("div");
        card.className = "konverter-loading-card";

        var spinner = hostDocument.createElement("span");
        spinner.className = "konverter-loading-spinner";
        spinner.setAttribute("aria-hidden", "true");

        var title = hostDocument.createElement("p");
        title.className = "konverter-loading-title";
        title.textContent = "Memuat...";

        var detail = hostDocument.createElement("p");
        detail.className = "konverter-loading-detail";
        detail.hidden = true;

        card.appendChild(spinner);
        card.appendChild(title);
        card.appendChild(detail);
        overlay.appendChild(card);
        hostDocument.body.appendChild(overlay);

        return overlay;
    }

    function paintDetail(detailText) {
        var overlay = ensureOverlay();
        var detail = overlay.querySelector(".konverter-loading-detail");

        if (!detail) {
            return;
        }

        detail.textContent = detailText || "";
        detail.hidden = !detailText;
    }

    function showOverlay() {
        ensureOverlay();
        hostDocument.documentElement.setAttribute(loadingAttribute, "true");
    }

    function hideOverlay() {
        hostDocument.documentElement.removeAttribute(loadingAttribute);
    }

    function stopPolling(state) {
        if (state && state.pollTimer) {
            hostWindow.clearInterval(state.pollTimer);
            state.pollTimer = null;
        }
    }

    function finishLoading() {
        var state = hostWindow[stateKey];

        if (!state) {
            hideOverlay();
            return;
        }

        stopPolling(state);
        state.active = false;
        hostWindow[stateKey] = null;
        hideOverlay();
    }

    function runCompletionChanged(state) {
        var token = readRunToken();

        if (token === null) {
            return false;
        }

        if (state.token === null) {
            return true;
        }

        return token !== state.token;
    }

    function startPolling() {
        var state = hostWindow[stateKey];

        if (!state || !state.active) {
            return;
        }

        stopPolling(state);
        state.pollTimer = hostWindow.setInterval(function () {
            var current = hostWindow[stateKey];

            if (!current || !current.active) {
                return;
            }

            var elapsed = Date.now() - current.startedAt;
            var changed = current.changed || runCompletionChanged(current);

            if (changed) {
                current.changed = true;
            }

            var exceptionShown = !!hostDocument.querySelector("[data-testid='stException']");
            var completed = changed && elapsed >= minimumVisibleMilliseconds;
            var timedOut = elapsed >= maximumVisibleMilliseconds;

            if (completed || timedOut || (exceptionShown && elapsed >= 600)) {
                finishLoading();
            }
        }, pollMilliseconds);
    }

    function beginLoading(button) {
        var label = normalizeLabel(button ? button.innerText : "");
        var state = hostWindow[stateKey];

        if (!state || !state.active) {
            state = {
                active: true,
                token: readRunToken(),
                changed: false,
                startedAt: Date.now(),
                detail: label,
                pollTimer: null
            };
            hostWindow[stateKey] = state;
        } else if (label) {
            state.detail = label;
        }

        paintDetail(state.detail);
        showOverlay();
        startPolling();
    }

    function onClick(event) {
        if (event.button !== undefined && event.button !== 0) {
            return;
        }

        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
            return;
        }

        var target = event.target;

        if (!target || typeof target.closest !== "function") {
            return;
        }

        var button = target.closest("button");

        if (!button) {
            return;
        }

        if (button.disabled || button.getAttribute("aria-disabled") === "true") {
            return;
        }

        if (button.closest(ignoredSelectors) || button.closest("a")) {
            return;
        }

        if (button.hasAttribute("download")) {
            return;
        }

        beginLoading(button);
    }

    ensureOverlay();

    if (!hostDocument[boundKey]) {
        hostDocument[boundKey] = true;
        hostDocument.addEventListener("click", onClick, true);
    }

    var activeState = hostWindow[stateKey];

    if (activeState && activeState.active) {
        paintDetail(activeState.detail);
        showOverlay();
        startPolling();
    } else {
        hideOverlay();
    }
})();
