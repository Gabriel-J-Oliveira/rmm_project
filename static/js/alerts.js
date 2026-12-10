(function () {
    var root = document.querySelector("[data-alerts-root]");
    if (!root) return;

    var remaining = 60;
    var countdown = document.querySelector("[data-refresh-countdown]");
    var queue = root.querySelector("[data-alert-queue]");
    var drawer = root.querySelector("[data-alert-drawer]");
    var backdrop = root.querySelector("[data-alert-drawer-backdrop]");
    var refreshButton = document.querySelector("[data-refresh-now]");

    function cards() {
        return queue ? Array.from(queue.querySelectorAll("[data-alert-card]")) : [];
    }

    function setText(selector, value) {
        var node = root.querySelector(selector);
        if (node) node.textContent = value || "--";
    }

    function openDrawer(card) {
        if (!drawer || !card) return;
        cards().forEach(function (item) { item.classList.toggle("is-selected", item === card); });
        setText("[data-alert-drawer-title]", card.dataset.title);
        setText("[data-alert-drawer-subtitle]", (card.dataset.endpoint || "") + " · " + (card.dataset.openTime || ""));
        setText("[data-alert-drawer-status]", card.dataset.status);
        setText("[data-alert-drawer-severity]", card.dataset.severity);
        setText("[data-alert-drawer-type]", card.dataset.type);
        setText("[data-alert-drawer-owner]", card.dataset.owner);
        setText("[data-alert-drawer-sla]", card.dataset.sla);
        setText("[data-alert-drawer-description]", card.dataset.description);
        setText("[data-alert-drawer-endpoint]", card.dataset.endpoint);
        setText("[data-alert-drawer-ticket]", card.dataset.ticket);
        setText("[data-alert-drawer-recurrence]", card.dataset.recurrence);
        setText("[data-alert-drawer-events]", card.dataset.events);
        var endpointLink = root.querySelector("[data-alert-drawer-endpoint-url]");
        if (endpointLink) endpointLink.href = card.dataset.endpointUrl || "#";
        drawer.classList.add("is-open");
        drawer.setAttribute("aria-hidden", "false");
        if (backdrop) backdrop.hidden = false;
    }

    function closeDrawer() {
        if (!drawer) return;
        drawer.classList.remove("is-open");
        drawer.setAttribute("aria-hidden", "true");
        if (backdrop) backdrop.hidden = true;
        cards().forEach(function (card) { card.classList.remove("is-selected"); });
    }

    function clearGroupHeadings() {
        if (queue) queue.querySelectorAll(".alert-group-heading").forEach(function (heading) { heading.remove(); });
    }

    function applyView(view) {
        if (!queue) return;
        clearGroupHeadings();
        queue.classList.toggle("view-compact", view === "compact");
        queue.classList.toggle("view-grouped", view === "grouped");
        if (view === "grouped") {
            var endpoint = "";
            cards().sort(function (a, b) { return (a.dataset.endpoint || "").localeCompare(b.dataset.endpoint || ""); }).forEach(function (card) {
                queue.appendChild(card);
                if (card.dataset.endpoint !== endpoint) {
                    endpoint = card.dataset.endpoint;
                    var heading = document.createElement("div");
                    heading.className = "alert-group-heading";
                    heading.textContent = endpoint || "Endpoint não identificado";
                    queue.insertBefore(heading, card);
                }
            });
        }
        root.querySelectorAll("[data-alert-view]").forEach(function (button) {
            button.classList.toggle("is-active", button.dataset.alertView === view);
        });
        window.localStorage.setItem("nightowl-alert-view", view);
    }

    if (refreshButton) refreshButton.addEventListener("click", function () { window.location.reload(); });
    if (countdown) countdown.textContent = remaining + "s";
    window.setInterval(function () {
        remaining -= 1;
        if (remaining <= 0) return window.location.reload();
        if (countdown) countdown.textContent = remaining + "s";
    }, 1000);
    root.querySelectorAll("[data-confirm]").forEach(function (element) {
        element.addEventListener("click", function (event) {
            if (!window.confirm(element.getAttribute("data-confirm"))) event.preventDefault();
        });
    });
    root.querySelectorAll("[data-alert-view]").forEach(function (button) {
        button.addEventListener("click", function () { applyView(button.dataset.alertView); });
    });
    cards().forEach(function (card) {
        card.querySelectorAll("[data-alert-open]").forEach(function (button) {
            button.addEventListener("click", function (event) { event.preventDefault(); openDrawer(card); });
        });
        card.addEventListener("click", function (event) {
            if (!event.target.closest("a, button, input, textarea, select, details, summary, form")) openDrawer(card);
        });
    });
    root.querySelectorAll("[data-alert-drawer-close]").forEach(function (button) { button.addEventListener("click", closeDrawer); });
    if (backdrop) backdrop.addEventListener("click", closeDrawer);
    document.addEventListener("keydown", function (event) { if (event.key === "Escape") closeDrawer(); });
    document.querySelectorAll(".alert-toast").forEach(function (node, index) {
        window.setTimeout(function () { node.classList.add("is-hidden"); }, 6500 + index * 900);
        window.setTimeout(function () { if (node.parentNode) node.parentNode.removeChild(node); }, 7200 + index * 900);
    });
    applyView(window.localStorage.getItem("nightowl-alert-view") || "comfortable");
}());
