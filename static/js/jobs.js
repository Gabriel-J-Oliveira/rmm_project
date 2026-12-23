(function () {
    "use strict";

    var root = document.querySelector("[data-jobs-root]");
    if (!root) return;

    var toast = root.querySelector("[data-jobs-toast]");
    var jobTbody = root.querySelector("[data-jobs-table-body]");
    var jobLoading = root.querySelector("[data-jobs-loading]");
    var jobDrawer = root.querySelector("[data-job-drawer]");
    var jobBackdrop = root.querySelector("[data-job-drawer-backdrop]");
    var currentJob = null;
    var reloadActive = false;
    var requestedTab = new URLSearchParams(window.location.search).get("tab");
    var requestedJob = new URLSearchParams(window.location.search).get("job");
    var activeTab = ["jobs", "installations", "automations"].includes(requestedTab) ? requestedTab : "jobs";
    var allJobs = [];
    var filteredJobs = [];
    var endpoints = [];

    var typeLabels = {
        force_inventory: "Forçar inventário",
        defender_check: "Verificar Defender",
        disk_check: "Verificar disco",
        collect_logs: "Coletar logs",
        ping: "Ping",
        cleanup_temp: "Limpeza temporária",
        run_script: "Executar script",
        install_software: "Instalar software",
        windows_update_scan: "Windows Update Scan"
    };
    var typeIcons = {
        force_inventory: "package-search",
        defender_check: "shield-check",
        disk_check: "hard-drive",
        collect_logs: "file-search",
        ping: "activity",
        cleanup_temp: "sparkles",
        run_script: "code-2",
        install_software: "package-plus",
        windows_update_scan: "badge-check"
    };

    function escapeHtml(value) {
        return String(value == null ? "" : value)
            .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
            .replace(/\"/g, "&quot;").replace(/'/g, "&#039;");
    }

    function icon(name) {
        return '<i data-lucide="' + escapeHtml(name) + '"></i>';
    }

    function showToast(message) {
        if (!toast) return;
        toast.textContent = message;
        toast.hidden = false;
        toast.classList.add("is-visible");
        window.clearTimeout(toast.__jobsToastTimer);
        toast.__jobsToastTimer = window.setTimeout(function () {
            toast.classList.remove("is-visible");
            toast.hidden = true;
        }, 2800);
    }

    function formatDate(value) {
        if (!value) return "--";
        var date = new Date(value);
        if (Number.isNaN(date.getTime())) return "--";
        return date.toLocaleDateString("pt-BR") + " " + date.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
    }

    function formatDuration(ms) {
        if (!ms) return "--";
        var seconds = Math.max(1, Math.round(ms / 1000));
        return seconds < 60 ? seconds + "s" : Math.floor(seconds / 60) + "min " + String(seconds % 60).padStart(2, "0") + "s";
    }

    function jobStatus(job) {
        return '<span class="job-status-badge job-status-' + escapeHtml(job.status || "queued") + '">' +
            escapeHtml(window.NightOwlJobDisplay.status(job)) + "</span>";
    }

    function jobResult(job) {
        let nativeResult = job.resultJson || job.result || {};
        if (typeof nativeResult === "string") {
            try { nativeResult = JSON.parse(nativeResult); } catch (_) { nativeResult = {}; }
        }
        if (job.status === "failed" && nativeResult.error_code === "admin_native_outcome_unconfirmed" && nativeResult.native_diagnostic) {
            const diagnostic = nativeResult.native_diagnostic;
            const nativeCode = Number.isInteger(diagnostic.native_error_code) ? " (Win32 " + diagnostic.native_error_code + ")" : "";
            return "Falha nativa na etapa " + String(diagnostic.stage || "desconhecida") + nativeCode;
        }
        if (job.type === "operational_action" && job.payload && job.payload.action_id === "gpupdate" && job.status === "completed") {
            let result = job.resultJson || job.result || {};
            if (typeof result === "string") {
                try { result = JSON.parse(result); } catch (_) { result = {}; }
            }
            const output = result.output || result;
            return Number.isInteger(output.process_exit_code) && output.process_exit_code !== 0
                ? "gpupdate terminou com código " + output.process_exit_code + "; aplicação da política não confirmada"
                : "Solicitação aceita; aplicação da política não confirmada";
        }
        return job.result || "--";
    }

    function jobType(job) {
        var type = job.type || "run_script";
        return '<span class="job-type-chip job-type-' + escapeHtml(type) + '">' + icon(typeIcons[type] || "terminal") +
            escapeHtml(typeLabels[type] || type) + "</span>";
    }

    function endpointUrl(job) {
        return job.endpointId ? "/endpoints/" + encodeURIComponent(job.endpointId) + "/" : "/endpoints/?q=" + encodeURIComponent(job.endpoint || "");
    }

    function eventsUrl(job) {
        return "/events/?category=jobs&q=" + encodeURIComponent(job.endpoint || job.id || "");
    }

    function jobOutput(job) {
        return ["Job: " + (job.id || ""), "Endpoint: " + (job.endpoint || ""), "Command: " + (job.command || ""), "", "STDOUT:", job.stdout || "", "", "STDERR:", job.stderr || ""].join("\n");
    }

    function renderIcons() {
        if (window.lucide && typeof window.lucide.createIcons === "function") window.lucide.createIcons();
    }

    function activateTab(name) {
        activeTab = name || activeTab;
        root.querySelectorAll("[data-task-tab]").forEach(function (button) {
            button.classList.toggle("is-active", button.dataset.taskTab === activeTab);
        });
        root.querySelectorAll("[data-task-tab-panel]").forEach(function (panel) {
            var active = panel.dataset.taskTabPanel === activeTab;
            panel.hidden = !active;
            panel.classList.toggle("is-active", active);
        });
        renderIcons();
    }

    function jobFilters() {
        function value(name) {
            return root.querySelector('[data-job-filter="' + name + '"]')?.value || "";
        }
        return { q: value("q").trim().toLowerCase(), status: value("status"), type: value("type"), endpoint: value("endpoint"), period: value("period") };
    }

    function renderJobsTable() {
        if (!jobTbody) return;
        if (!filteredJobs.length) {
            jobTbody.innerHTML = '<tr><td colspan="10" class="empty-state endpoint-empty">' + icon("list-x") +
                '<strong>Nenhuma tarefa encontrada</strong><span>Nenhum job persistido corresponde aos filtros.</span></td></tr>';
            return;
        }
        jobTbody.innerHTML = filteredJobs.map(function (job) {
            return '<tr data-job-id="' + escapeHtml(job.id) + '">' +
                '<td>' + jobStatus(job) + (window.NightOwlJobDisplay.unconfirmed(job) ? "<small>Resultado não confirmado</small>" : "") + "</td>" +
                '<td>' + jobType(job) + '<small class="mono job-command">' + escapeHtml(job.command || "") + "</small></td>" +
                '<td><a class="table-link mono" href="' + escapeHtml(endpointUrl(job)) + '">' + escapeHtml(job.endpoint || "-") + "</a></td>" +
                "<td>" + escapeHtml(job.createdBy || "Sistema") + "</td>" +
                '<td class="mono">' + escapeHtml(formatDate(job.createdAt)) + "</td>" +
                '<td class="mono">' + escapeHtml(formatDate(job.startedAt)) + "</td>" +
                '<td class="mono">' + escapeHtml(formatDate(job.finishedAt)) + "</td>" +
                '<td class="mono">' + escapeHtml(formatDuration(job.durationMs)) + "</td>" +
                '<td><strong class="job-result">' + escapeHtml(jobResult(job)) + "</strong></td>" +
                '<td><div class="endpoint-row-actions jobs-row-actions">' +
                '<button type="button" data-job-action="details" title="Ver detalhes">' + icon("panel-right-open") + "</button>" +
                '<button type="button" data-job-action="copy" title="Copiar saída">' + icon("copy") + "</button>" +
                '<a href="' + escapeHtml(endpointUrl(job)) + '" title="Abrir endpoint">' + icon("monitor") + "</a>" +
                '<a href="' + escapeHtml(eventsUrl(job)) + '" title="Ver eventos relacionados">' + icon("history") + "</a>" +
                "</div></td></tr>";
        }).join("");
    }

    function applyJobFilters() {
        var filters = jobFilters();
        var now = Date.now();
        filteredJobs = allJobs.filter(function (job) {
            if (filters.q && [job.endpoint, job.type, job.command, job.createdBy, job.name, job.result].join(" ").toLowerCase().indexOf(filters.q) < 0) return false;
            if (filters.status && job.status !== filters.status) return false;
            if (filters.type && job.type !== filters.type) return false;
            if (filters.endpoint && job.endpoint !== filters.endpoint) return false;
            var created = new Date(job.createdAt || 0).getTime();
            if (filters.period === "24h" && created < now - 86400000) return false;
            if (filters.period === "7d" && created < now - 7 * 86400000) return false;
            return true;
        }).sort(function (a, b) { return new Date(b.createdAt || 0) - new Date(a.createdAt || 0); });

        var counts = { queued: 0, running: 0, completed: 0, failed: 0, expired: 0 };
        allJobs.forEach(function (job) {
            if (["sent", "dispatched"].includes(job.status)) counts.queued++;
            else if (job.status === "timed_out") counts.expired++;
            else if (counts[job.status] != null) counts[job.status]++;
        });
        Object.keys(counts).forEach(function (key) {
            root.querySelectorAll('[data-job-metric="' + key + '"]').forEach(function (node) { node.textContent = String(counts[key]); });
        });
        root.querySelectorAll("[data-filtered-count]").forEach(function (node) { node.textContent = String(filteredJobs.length); });
        renderJobsTable();
        renderIcons();
    }

    function renderEndpointOptions() {
        var select = root.querySelector('[data-job-filter="endpoint"]');
        if (!select) return;
        var current = select.value;
        var names = Array.from(new Set(endpoints.map(function (item) { return item.hostname; }).concat(allJobs.map(function (item) { return item.endpoint; })))).filter(Boolean).sort();
        select.innerHTML = '<option value="">Todos</option>' + names.map(function (hostname) {
            return '<option value="' + escapeHtml(hostname) + '">' + escapeHtml(hostname) + "</option>";
        }).join("");
        select.value = current;
    }

    function setDrawerField(name, value) {
        root.querySelectorAll('[data-job-field="' + name + '"]').forEach(function (node) { node.textContent = value || "--"; });
    }

    function openJobDrawer(job) {
        if (!jobDrawer || !job) return;
        currentJob = job;
        setDrawerField("name", job.name || typeLabels[job.type] || "Job técnico");
        setDrawerField("id", job.id);
        setDrawerField("status", window.NightOwlJobDisplay.status(job) + (window.NightOwlJobDisplay.unconfirmed(job) ? " · Resultado não confirmado" : ""));
        ["type", "endpoint", "createdBy"].forEach(function (key) { setDrawerField(key, job[key]); });
        ["createdAt", "startedAt", "finishedAt", "dispatchedAt"].forEach(function (key) { setDrawerField(key, formatDate(job[key])); });
        setDrawerField("duration", formatDuration(job.durationMs));
        setDrawerField("exitCode", job.exitCode == null ? "--" : String(job.exitCode));
        setDrawerField("attempt", String(job.attempt || 1));
        setDrawerField("communication", (job.communication || "unknown") + " / " + formatDate(job.lastHeartbeatAt));
        setDrawerField("errorCode", [job.errorCode, job.errorMessage].filter(Boolean).join(" / "));
        var payload = root.querySelector('[data-job-field="payload"]');
        var stdout = root.querySelector('[data-job-field="stdout"]');
        var stderr = root.querySelector('[data-job-field="stderr"]');
        if (payload) payload.textContent = JSON.stringify({ id: job.id, command: job.command, payload: job.payload || {}, correlation_id: job.correlationId, result_id: job.resultId }, null, 2);
        if (stdout) stdout.textContent = job.stdout || "stdout indisponível.";
        if (stderr) stderr.textContent = job.stderr || "stderr vazio.";
        var timeline = root.querySelector("[data-job-timeline]");
        if (timeline) timeline.innerHTML = (job.history || []).map(function (event) {
            return "<li>" + escapeHtml(formatDate(event.at)) + " · " + escapeHtml(event.event) + " · " + escapeHtml(event.actor) + "</li>";
        }).join("");
        var endpointLink = root.querySelector("[data-job-link-endpoint]");
        var eventsLink = root.querySelector("[data-job-link-events]");
        if (endpointLink) endpointLink.href = endpointUrl(job);
        if (eventsLink) eventsLink.href = eventsUrl(job);
        jobDrawer.classList.add("is-open");
        jobDrawer.setAttribute("aria-hidden", "false");
        if (jobBackdrop) jobBackdrop.hidden = false;
        renderIcons();
    }

    function closeJobDrawer() {
        if (!jobDrawer) return;
        jobDrawer.classList.remove("is-open");
        jobDrawer.setAttribute("aria-hidden", "true");
        if (jobBackdrop) jobBackdrop.hidden = true;
    }

    function jobById(id) {
        return allJobs.find(function (job) { return job.id === id; });
    }

    function copyOutput(job) {
        if (!navigator.clipboard || !navigator.clipboard.writeText) {
            showToast("Não foi possível copiar a saída neste navegador.");
            return;
        }
        navigator.clipboard.writeText(jobOutput(job)).then(function () { showToast("Saída copiada."); }).catch(function () {
            showToast("Falha ao copiar a saída.");
        });
    }

    function reloadAll(message) {
        if (reloadActive) return Promise.resolve();
        reloadActive = true;
        if (jobLoading) jobLoading.hidden = false;
        var url = root.dataset.jobsUrl + (requestedJob ? "?job=" + encodeURIComponent(requestedJob) : "");
        return fetch(url, { credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(10000) })
            .then(function (response) {
                if (!response.ok) throw new Error("jobs_unavailable");
                return response.json();
            })
            .then(function (data) {
                if (data.source !== "persisted" || !Array.isArray(data.jobs)) throw new Error("invalid_jobs_source");
                allJobs = data.jobs;
                endpoints = data.endpoints || [];
                renderEndpointOptions();
                applyJobFilters();
                if (requestedJob && !currentJob) {
                    var requested = jobById(requestedJob);
                    if (requested) openJobDrawer(requested);
                } else if (currentJob && jobDrawer?.classList.contains("is-open")) {
                    var refreshed = jobById(currentJob.id);
                    if (refreshed) openJobDrawer(refreshed);
                }
                if (message) showToast(message);
            })
            .catch(function () {
                if (jobTbody) jobTbody.innerHTML = '<tr><td colspan="10" class="empty-state endpoint-empty">Não foi possível carregar os jobs persistidos.</td></tr>';
            })
            .finally(function () {
                reloadActive = false;
                if (jobLoading) jobLoading.hidden = true;
            });
    }

    root.querySelector("[data-jobs-filter-form]")?.addEventListener("submit", function (event) {
        event.preventDefault();
        applyJobFilters();
    });
    root.querySelector("[data-job-filter=\"endpoint\"]")?.addEventListener("change", applyJobFilters);
    root.querySelectorAll("[data-jobs-density]").forEach(function (button) {
        button.addEventListener("click", function () {
            root.querySelectorAll("[data-jobs-density]").forEach(function (item) { item.classList.toggle("is-active", item === button); });
            root.classList.toggle("jobs-compact", button.dataset.jobsDensity === "compact");
        });
    });
    root.addEventListener("click", function (event) {
        var tab = event.target.closest("[data-task-tab]");
        if (tab) return activateTab(tab.dataset.taskTab);
        if (event.target.closest("[data-jobs-clear]")) {
            root.querySelectorAll("[data-job-filter]").forEach(function (field) { field.value = ""; });
            return applyJobFilters();
        }
        var statusCard = event.target.closest("[data-job-status-card]");
        if (statusCard) {
            activateTab("jobs");
            root.querySelector('[data-job-filter="status"]').value = statusCard.dataset.jobStatusCard;
            return applyJobFilters();
        }
        var row = event.target.closest("[data-job-id]");
        if (!row) return;
        var job = jobById(row.dataset.jobId);
        if (!job) return;
        var action = event.target.closest("[data-job-action]");
        if (!action && !event.target.closest("a")) return openJobDrawer(job);
        if (action) {
            event.preventDefault();
            event.stopPropagation();
            if (action.dataset.jobAction === "details") openJobDrawer(job);
            if (action.dataset.jobAction === "copy") copyOutput(job);
        }
    });

    root.querySelectorAll("[data-job-drawer-close]").forEach(function (button) { button.addEventListener("click", closeJobDrawer); });
    if (jobBackdrop) jobBackdrop.addEventListener("click", closeJobDrawer);
    root.querySelector("[data-job-copy-output]")?.addEventListener("click", function () { if (currentJob) copyOutput(currentJob); });
    root.querySelectorAll("[data-jobs-refresh]").forEach(function (button) { button.addEventListener("click", function () { reloadAll("Jobs atualizados."); }); });
    document.addEventListener("keydown", function (event) { if (event.key === "Escape") closeJobDrawer(); });
    ["nightowl:job-created", "nightowl:job-updated"].forEach(function (eventName) { window.addEventListener(eventName, function () { reloadAll(); }); });

    activateTab(activeTab);
    reloadAll();
    var liveRefresh = window.setInterval(function () { if (!document.hidden && activeTab === "jobs") reloadAll(); }, 5000);
    window.addEventListener("pagehide", function () { window.clearInterval(liveRefresh); });
}());
