(function () {
    "use strict";

    function showToast(message, options) {
        var settings = options || {};
        var target = settings.target || document.querySelector("[data-alert-action-toast], [data-event-toast], [data-noc-toast]");
        if (!target) return;
        target.textContent = message || "";
        target.hidden = false;
        target.classList.add("is-visible");
        window.clearTimeout(target.__nightowlToastTimer);
        target.__nightowlToastTimer = window.setTimeout(function () {
            target.classList.remove("is-visible");
            target.hidden = true;
        }, settings.timeout || 2800);
    }

    function copyText(value) {
        if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
            return Promise.reject(new Error("clipboard_unavailable"));
        }
        return navigator.clipboard.writeText(String(value || ""));
    }

    function initOperationalChrome(root, options) {
        var base = root || document;
        var settings = options || {};
        var loadedAt = new Date();
        var ageNodes = Array.from(base.querySelectorAll("[data-operational-age]"));
        var loadedNodes = Array.from(base.querySelectorAll("[data-operational-opened-at]"));
        var countNodes = Array.from(base.querySelectorAll("[data-filtered-count]"));
        var skeletons = Array.from(base.querySelectorAll("[data-skeleton]"));

        loadedNodes.forEach(function (node) {
            node.textContent = loadedAt.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
        });
        function updateAge() {
            var seconds = Math.floor((Date.now() - loadedAt.getTime()) / 1000);
            ageNodes.forEach(function (node) {
                node.textContent = seconds < 60 ? "agora" : Math.floor(seconds / 60) + " min";
                node.classList.toggle("is-stale", seconds >= (settings.staleAfterSeconds || 180));
            });
        }
        function updateCount() {
            if (!settings.countSelector) return;
            var count = base.querySelectorAll(settings.countSelector).length;
            countNodes.forEach(function (node) { node.textContent = String(count); });
        }
        updateAge();
        updateCount();
        window.setInterval(updateAge, 30000);
        window.setTimeout(function () { skeletons.forEach(function (node) { node.hidden = true; }); }, 450);
    }

    window.NightOwlOperational = {
        showToast: showToast,
        copyText: copyText,
        initOperationalChrome: initOperationalChrome
    };
}());
