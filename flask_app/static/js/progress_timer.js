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

    function formatInterval(totalSeconds) {
        var seconds = Math.max(1, Math.round(totalSeconds));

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

    function tick() {
        var nodes = hostDocument.querySelectorAll(selector);

        if (!nodes.length) {
            return;
        }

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

    if (hostWindow[timerKey]) {
        hostWindow.clearInterval(hostWindow[timerKey]);
    }

    tick();
    hostWindow[timerKey] = hostWindow.setInterval(tick, 500);
})();