(function () {
    "use strict";

    var isFrame = window.parent && window.parent !== window;
    var hostWindow = window;
    var hostDocument = document;

    if (isFrame) {
        try {
            hostWindow = window.parent;
            hostDocument = hostWindow.document;
        } catch (error) {
            return;
        }
    }

    var selector = "[data-konverter-elapsed]";
    var timerKey = "__konverterProgressTimer";
    var clickKey = "__konverterProgressClickBound";
    var guardKey = "__konverterProgressMinimizeGuard";
    var minimizedAttribute = "data-konverter-minimized";
    var overlaySelector = ".st-key-konverter-progress";
    var miniSelector = ".st-key-konverter-progress-mini";
    var minimizeButtonSelector = "[class*='st-key-konverter-progress-minimize'] button";
    var openButtonSelector = "[class*='st-key-konverter-progress-open'] button";
    var guardDelay = 30000;

    function formatInterval(totalSeconds) {
        // Floor (bukan round) agar label monoton naik 0,1,2,... tanpa meloncat.
        var seconds = Math.max(0, Math.floor(totalSeconds));

        if (seconds < 60) {
            return seconds + " detik";
        }

        var minutes = Math.floor(seconds / 60);
        var restSeconds = seconds % 60;

        if (minutes < 60) {
            return minutes + " menit " + pad(restSeconds) + " detik";
        }

        var hours = Math.floor(minutes / 60);
        var restMinutes = minutes % 60;

        return (
            hours + " jam " + pad(restMinutes) + " menit " + pad(restSeconds) + " detik"
        );
    }

    function pad(value) {
        return value < 10 ? "0" + value : String(value);
    }

    function minimized() {
        return hostDocument.documentElement.getAttribute(minimizedAttribute) === "true";
    }

    function setMinimized(value) {
        if (value) {
            hostDocument.documentElement.setAttribute(minimizedAttribute, "true");
            return;
        }

        hostDocument.documentElement.removeAttribute(minimizedAttribute);
    }

    function clearGuard() {
        if (hostWindow[guardKey]) {
            hostWindow.clearTimeout(hostWindow[guardKey]);
            hostWindow[guardKey] = null;
        }
    }

    function scheduleGuard() {
        clearGuard();

        hostWindow[guardKey] = hostWindow.setTimeout(function () {
            hostWindow[guardKey] = null;

            if (!minimized() || hostDocument.querySelector(miniSelector)) {
                return;
            }

            // Rerun tidak pernah menghadirkan kartu mini (mis. koneksi putus):
            // tampilkan kembali kartu penuh agar pengguna tidak kehilangan kendali.
            setMinimized(false);
        }, guardDelay);
    }

    function syncMinimized() {
        var overlay = hostDocument.querySelector(overlaySelector);
        var mini = hostDocument.querySelector(miniSelector);

        if (overlay || mini) {
            return;
        }

        // Tidak ada kartu progres sama sekali (job selesai atau dibatalkan):
        // buang status lama agar konversi berikutnya mulai dengan kartu penuh.
        clearGuard();

        if (minimized()) {
            setMinimized(false);
        }
    }

    function tick() {
        var nodes = hostDocument.querySelectorAll(selector);

        if (nodes.length) {
            var now = Date.now();

            Array.prototype.forEach.call(nodes, function (node) {
                var startedAt = Number(node.getAttribute("data-started-at"));

                if (!startedAt || !isFinite(startedAt)) {
                    return;
                }

                var elapsed = Math.max(0, (now - startedAt) / 1000);
                var label = "berjalan " + formatInterval(elapsed);

                if (node.textContent !== label) {
                    node.textContent = label;
                }
            });
        }

        syncMinimized();
    }

    function onHostClick(event) {
        var target = event.target;

        if (!target || typeof target.closest !== "function") {
            return;
        }

        if (target.closest(minimizeButtonSelector)) {
            // Sembunyikan seketika di klien; kartu mini menyusul dari server.
            setMinimized(true);
            scheduleGuard();
            return;
        }

        if (target.closest(openButtonSelector)) {
            setMinimized(false);
        }
    }

    if (hostWindow[timerKey]) {
        hostWindow.clearInterval(hostWindow[timerKey]);
        hostWindow.clearTimeout(hostWindow[timerKey]);
    }

    if (!hostWindow[clickKey]) {
        hostWindow[clickKey] = true;
        hostDocument.addEventListener("click", onHostClick, true);
    }

    // Tick sejajar batas detik sejak konversi dimulai agar label berganti
    // tepat satu detik sekali (tidak meloncat 0/2 detik seperti interval tetap).
    function scheduleTick() {
        var node = hostDocument.querySelector(selector);
        var startedAt = node ? Number(node.getAttribute("data-started-at")) : 0;
        var delay = 250;

        if (startedAt && isFinite(startedAt)) {
            var intoSecond = (Date.now() - startedAt) % 1000;
            delay = Math.max(20, 1005 - intoSecond);
        }

        hostWindow[timerKey] = hostWindow.setTimeout(function () {
            tick();
            scheduleTick();
        }, delay);
    }

    tick();
    scheduleTick();
})();
