(() => {
    const root = document.getElementById("rollout-operations");
    if (!root) return;
    const panel = document.getElementById("stable-coverage-panel");
    const select = panel.querySelector("[data-stable-release]");
    const status = panel.querySelector("[data-stable-status]");
    const content = panel.querySelector("[data-stable-content]");
    const labels = {
        updated: "Atualizado pela campanha", already_current: "Já estava atualizado",
        running: "Em execução", awaiting_dispatch: "Aguardando despacho",
        offline_before: "Offline antes do despacho", offline_after: "Offline após despacho",
        retry: "Aguardando retry", condition: "Aguardando condição", reconciliation: "Aguardando reconciliação",
        failed: "Falha definitiva / tentativas esgotadas", rollback: "Rollback",
        cancelled: "Cancelado", excluded: "Excluído (fora da cobertura)"
    };
    const covered = new Set(["updated", "already_current"]);
    const filters = {q: "", state: "", reason: "", version: "", heartbeat: "", page: 1, page_size: 25};
    let active = false, loading = false, releases = [], current = null;
    const esc = value => String(value ?? "");
    const el = (tag, value, className) => { const node = document.createElement(tag); node.textContent = value; if (className) node.className = className; return node; };
    const date = value => value ? new Date(value).toLocaleString() : "-";
    function api(path) { return fetch(path, {headers: {"Accept": "application/json"}, credentials: "same-origin"}); }
    function setError(error) { status.textContent = error?.message || "Falha ao carregar cobertura."; status.dataset.state = "error"; }
    function params(values) {
        const query = new URLSearchParams();
        Object.entries(values).forEach(([key, value]) => { if (value !== "" && value != null) query.set(key, value); });
        return query.toString();
    }
    function renderReleases(items, selected) {
        releases = items || [];
        select.replaceChildren();
        if (!releases.length) { select.append(new Option("Nenhuma release Stable observada", "")); select.disabled = true; return; }
        select.disabled = false;
        releases.forEach(item => select.add(new Option(`${item.version} · ${item.status}${item.current ? " · vigente" : ""}${item.paused ? " · pausada" : ""}`, item.id)));
        select.value = selected || releases.find(item => item.current)?.id || releases[0].id;
    }
    function renderSummary(data) {
        const summary = panel.querySelector("[data-stable-summary]"); summary.replaceChildren();
        const values = [
            ["Cobertura", data.summary.eligible ? `${data.summary.percentage}%` : "Sem elegíveis"],
            ["Endpoints atendidos", `${data.summary.covered} / ${data.summary.eligible}`],
            ["Escopo observado", data.summary.observed],
            ["Última avaliação", date(data.last_evaluated_at)],
            ["Estado da campanha", data.campaign ? `${data.campaign.state} · ${data.campaign.id}` : "Sem campanha"],
            ["Estado da release", `${data.release.status}${data.release.paused ? " · pausada" : ""}${data.release.revoked ? " · revogada" : ""}`]
        ];
        values.forEach(([name, value]) => { const item = document.createElement("div"); item.className = "stable-summary-item"; item.append(el("span", name), el("strong", value)); summary.append(item); });
        const segments = panel.querySelector("[data-stable-segments]"); segments.replaceChildren();
        const denominator = data.summary.eligible;
        if (denominator) {
            Object.entries(data.summary.counts).filter(([key, count]) => key !== "excluded" && count > 0).forEach(([key, count]) => {
                const segment = document.createElement("button"); segment.type = "button"; segment.className = `stable-segment segment-${key}`;
                segment.style.flexBasis = `${count * 100 / denominator}%`; segment.style.flexGrow = "0"; segment.style.flexShrink = "0";
                segment.title = `${labels[key] || key}: ${count}`; segment.setAttribute("aria-label", segment.title);
                segment.addEventListener("click", () => applyState(key)); segments.append(segment);
            });
            segments.setAttribute("aria-valuetext", `${data.summary.percentage}% de cobertura em ${denominator} elegíveis`);
        } else {
            segments.append(el("span", "Sem elegíveis observados")); segments.setAttribute("aria-valuetext", "Sem elegíveis");
        }
        const facets = panel.querySelector("[data-stable-facets]"); facets.replaceChildren();
        Object.entries(data.summary.counts).forEach(([key, count]) => {
            if (!count) return;
            const button = document.createElement("button"); button.type = "button"; button.className = "stable-facet";
            button.setAttribute("aria-pressed", String(filters.state === key));
            button.append(el("span", labels[key] || key), el("strong", count));
            button.addEventListener("click", () => applyState(filters.state === key ? "" : key)); facets.append(button);
        });
        const note = panel.querySelector(".stable-scope-note");
        note.replaceChildren(el("span", `Escopo observado nas campanhas e rodadas persistidas; não representa inventário completo em tempo real. ${data.active_campaign ? `Campanha operacional: ${data.active_campaign.state}.` : "Sem campanha ativa."}`));
        if (data.active_campaign) {
            const open = el("button", `Abrir campanha ${data.active_campaign.id}`); open.type = "button";
            open.className = "stable-inline-action"; open.addEventListener("click", () => openCampaign(data.active_campaign.id)); note.append(" ", open);
        }
    }
    function renderFilters(data) {
        const state = panel.querySelector("[data-filter-state]"), reason = panel.querySelector("[data-filter-reason]");
        const selected = data.filters.selected || {};
        state.replaceChildren(new Option("Todos", ""));
        data.filters.states.forEach(key => state.add(new Option(labels[key] || key, key)));
        reason.replaceChildren(new Option("Todos", ""));
        data.filters.reasons.forEach(item => reason.add(new Option(`${item.code} (${item.count})`, item.code)));
        state.value = selected.state || ""; reason.value = selected.reason || "";
        panel.querySelector("[data-filter-query]").value = selected.q || "";
        panel.querySelector("[data-filter-version]").value = selected.version || "";
        panel.querySelector("[data-filter-heartbeat]").value = selected.heartbeat || "";
    }
    function renderPagination(container, pagination, onPage) {
        container.replaceChildren();
        if (!pagination.pages) { container.append(el("span", "Nenhum endpoint nesta página de filtros.")); return; }
        const prev = el("button", "Anterior"); prev.type = "button"; prev.disabled = pagination.page <= 1; prev.addEventListener("click", () => onPage(pagination.page - 1));
        const next = el("button", "Próxima"); next.type = "button"; next.disabled = pagination.page >= pagination.pages; next.addEventListener("click", () => onPage(pagination.page + 1));
        container.append(prev, el("span", `Página ${pagination.page} de ${pagination.pages} · ${pagination.total} registros`), next);
    }
    function renderRows(data) {
        const tbody = panel.querySelector("[data-stable-items]"); tbody.replaceChildren();
        data.items.forEach(item => {
            const row = document.createElement("tr");
            const endpoint = document.createElement("td");
            endpoint.append(el("strong", item.hostname, "stable-hostname"), el("small", item.id, "stable-endpoint-id"));
            row.append(endpoint, el("td", labels[item.state] || item.state),
                el("td", `${item.observed_version || "-"} / ${item.current_version || "-"}`),
                el("td", item.heartbeat), el("td", date(item.last_seen_at)),
                el("td", `${item.reason || "-"}${item.retry_after ? ` · Próxima tentativa: ${date(item.retry_after)}` : ""}`));
            const actions = document.createElement("td");
            if (item.target_id) {
                const history = el("button", "Tentativas"); history.type = "button"; history.className = "btn-secondary";
                history.addEventListener("click", () => openAttempts(item)); actions.append(history);
            }
            if (item.campaign_id) {
                const manage = el("button", "Campanha"); manage.type = "button"; manage.className = "btn-secondary";
                manage.dataset.openCampaign = item.campaign_id; manage.addEventListener("click", () => openCampaign(item.campaign_id)); actions.append(manage);
            }
            row.append(actions); tbody.append(row);
        });
        renderPagination(panel.querySelector("[data-stable-pagination]"), data.pagination, page => { filters.page = page; loadData(); });
    }
    async function loadRounds(page = 1) {
        if (!select.value) return;
        const query = params({page, page_size: 10});
        const response = await api(`/api/agent/stable-coverage/${select.value}/rounds/?${query}`);
        if (!response.ok) throw new Error(`Rodadas indisponíveis (${response.status}).`);
        const data = await response.json(), tbody = panel.querySelector("[data-stable-rounds]"); tbody.replaceChildren();
        data.items.forEach(round => {
            const row = document.createElement("tr");
            row.append(el("td", `${round.sequence} · ${round.purpose}`), el("td", date(round.evaluated_at)),
                el("td", `${round.eligible} elegíveis · ${round.excluded} excluídos · ${round.already_current} já atualizados`),
                el("td", round.execution_campaign ? `${round.execution_campaign.state} · ${round.execution_campaign.id}` : "Sem campanha executora"),
                el("td", round.cohort_hash.slice(0, 12)));
            const action = document.createElement("td");
            if (round.execution_campaign) {
                const button = el("button", "Gerenciar campanha"); button.type = "button"; button.className = "btn-secondary";
                button.addEventListener("click", () => openCampaign(round.execution_campaign.id)); action.append(button);
            }
            row.append(action); tbody.append(row);
        });
        renderPagination(panel.querySelector("[data-round-pagination]"), data.pagination, loadRounds);
    }
    async function loadData() {
        if (!active || loading || !select.value) return;
        loading = true; status.textContent = "Carregando projeção persistida..."; status.dataset.state = "loading";
        try {
            const query = params({release: select.value, ...filters});
            const response = await api(`/api/agent/stable-coverage/?${query}`);
            if (!response.ok) throw new Error(`Cobertura indisponível (${response.status}).`);
            const data = await response.json();
            if (data.release?.id !== select.value) return;
            current = data; renderReleases(data.releases, data.release.id); renderSummary(data); renderFilters(data); renderRows(data);
            content.hidden = false; status.textContent = `Cobertura ${data.release.version} carregada. Escopo atualizado em ${date(data.last_evaluated_at)}.`; status.dataset.state = "ready";
            await loadRounds(1);
            if (window.lucide) window.lucide.createIcons();
        } catch (error) { setError(error); }
        finally { loading = false; }
    }
    async function openAttempts(item) {
        const dialog = panel.querySelector("[data-attempt-dialog]");
        const outsideDialog = root.querySelector("[data-attempt-dialog]") || dialog;
        const tbody = outsideDialog.querySelector("[data-attempt-items]"); tbody.replaceChildren();
        outsideDialog.querySelector("[data-attempt-status]").textContent = `Até quatro tentativas · ${item.hostname} · ${item.id}`;
        if (typeof outsideDialog.showModal === "function") outsideDialog.showModal();
        try {
            const response = await api(`/api/agent/stable-coverage/${select.value}/targets/${item.target_id}/attempts/`);
            if (!response.ok) throw new Error(`Histórico indisponível (${response.status}).`);
            const data = await response.json();
            data.items.forEach(attempt => {
                const evidence = Object.entries(attempt.evidence || {}).map(([key, value]) => `${key}: ${value}`).join(" · ") || "-";
                const row = document.createElement("tr");
                [attempt.ordinal, attempt.job_id || "-", date(attempt.job__started_at || attempt.job__dispatched_at || attempt.dispatched_at),
                    attempt.outcome, attempt.reason_code || attempt.failure_class || "-", date(attempt.retry_after),
                    `${date(attempt.reconciled_at)} · ${evidence}`].forEach(value => row.append(el("td", value)));
                tbody.append(row);
            });
            outsideDialog.querySelector("[data-attempt-status]").textContent = `${data.items.length} de no máximo quatro tentativas. Resultado de job não equivale, por si só, a instalação saudável.`;
        } catch (error) { outsideDialog.querySelector("[data-attempt-status]").textContent = error.message; }
    }
    function openCampaign(id) {
        const option = document.getElementById("rollout-campaign");
        const exists = Array.from(option.options).some(item => item.value === id);
        if (!exists) option.add(new Option(`Campanha vinculada · ${id}`, id));
        option.value = id;
        document.getElementById("tab-campaigns").click();
        option.dispatchEvent(new Event("change", {bubbles: true})); option.focus();
    }
    function applyState(value) { filters.state = value; filters.page = 1; loadData(); }
    function activateTab(tab) {
        const campaignTab = document.getElementById("tab-campaigns"), stableTab = document.getElementById("tab-stable-coverage");
        const stable = tab === stableTab;
        campaignTab.setAttribute("aria-selected", String(!stable)); stableTab.setAttribute("aria-selected", String(stable));
        campaignTab.tabIndex = stable ? -1 : 0; stableTab.tabIndex = stable ? 0 : -1;
        document.getElementById("campaigns-panel").hidden = stable; panel.hidden = !stable;
        active = stable;
        if (active && !current) loadData();
    }
    [document.getElementById("tab-campaigns"), document.getElementById("tab-stable-coverage")].forEach((tab, index, tabs) => {
        tab.addEventListener("click", () => activateTab(tab));
        tab.addEventListener("keydown", event => {
            const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
            if (next >= 0) { event.preventDefault(); tabs[next].focus(); tabs[next].click(); }
        });
    });
    select.addEventListener("change", () => { current = null; filters.page = 1; loadData(); });
    panel.querySelector("[data-stable-refresh]").addEventListener("click", () => { current = null; loadData(); });
    panel.querySelector("[data-filter-apply]").addEventListener("click", () => {
        filters.q = panel.querySelector("[data-filter-query]").value.trim();
        filters.state = panel.querySelector("[data-filter-state]").value;
        filters.reason = panel.querySelector("[data-filter-reason]").value;
        filters.version = panel.querySelector("[data-filter-version]").value.trim();
        filters.heartbeat = panel.querySelector("[data-filter-heartbeat]").value; filters.page = 1; loadData();
    });
    root.querySelector("[data-attempt-close]").addEventListener("click", () => root.querySelector("[data-attempt-dialog]").close());
    root.querySelector("[data-attempt-dialog]").addEventListener("click", event => { if (event.target === event.currentTarget) event.currentTarget.close(); });
    api("/api/agent/stable-coverage/").then(response => response.ok ? response.json() : Promise.reject(new Error(`Releases indisponíveis (${response.status}).`)))
        .then(data => { renderReleases(data.releases, data.release?.id); if (active) loadData(); })
        .catch(setError);
})();
