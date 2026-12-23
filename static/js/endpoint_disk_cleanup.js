(function () {
    "use strict";

    const root = document.querySelector("[data-endpoint-detail]");
    const dialog = document.querySelector("[data-disk-cleanup-dialog]");
    const openButton = document.querySelector("[data-disk-cleanup-open]");
    if (!root || !dialog || !openButton) return;

    const endpointId = root.dataset.endpointId || "";
    const status = dialog.querySelector("[data-disk-cleanup-status]");
    const content = dialog.querySelector("[data-disk-cleanup-content]");
    let gate = null;
    let preview = null;
    let busy = false;

    function csrf() {
        const item = document.cookie.split(";").map(part => part.trim())
            .find(part => part.indexOf("csrftoken=") === 0);
        return item ? decodeURIComponent(item.slice("csrftoken=".length)) : "";
    }

    function setStatus(message, state) {
        status.textContent = message;
        status.dataset.state = state || "info";
    }

    function apiUrl(jobId) {
        return "/api/agent/disk-cleanup/" + encodeURIComponent(endpointId) + "/" +
            (jobId ? "jobs/" + encodeURIComponent(jobId) + "/" : "");
    }

    async function request(url, options) {
        const response = await fetch(url, Object.assign({ credentials: "same-origin", cache: "no-store" }, options || {}));
        let data = {};
        try { data = await response.json(); } catch (_) { /* Error codes are optional. */ }
        if (!response.ok) throw new Error(data.error || "http_" + response.status);
        return data;
    }

    function post(body) {
        return request(apiUrl(), { method: "POST", headers: { "Content-Type": "application/json",
            "X-CSRFToken": csrf(), "Accept": "application/json" }, body: JSON.stringify(body) });
    }

    function bytes(value) {
        let amount = Number(value) || 0;
        const units = ["B", "KB", "MB", "GB", "TB"];
        let index = 0;
        while (amount >= 1024 && index < units.length - 1) { amount /= 1024; index += 1; }
        return amount.toLocaleString("pt-BR", { maximumFractionDigits: 1 }) + " " + units[index];
    }

    function escapeHtml(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, char =>
            ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
    }

    async function poll(jobId, timeoutMs) {
        const stopAt = Date.now() + timeoutMs;
        while (Date.now() < stopAt) {
            const current = await request(apiUrl(jobId));
            if (["completed", "failed", "timed_out", "interrupted", "expired", "cancelled", "unsupported", "invalid_parameters"].includes(current.status)) return current;
            setStatus(current.status === "running" ? "O agente está processando a solicitação autorizada…" : "Aguardando o agente…", "pending");
            await new Promise(resolve => window.setTimeout(resolve, 1200));
        }
        throw new Error("operation_status_pending");
    }

    function renderGate() {
        openButton.disabled = !(gate && gate.can_preview);
        const reasons = {
            action_capability_unconfirmed: "O agente ainda não confirmou a capacidade de limpeza de disco.",
            disk_cleanup_forbidden: "Seu usuário não tem autorização para consultar a limpeza de disco.",
            endpoint_not_found: "O endpoint não foi encontrado.",
            disk_cleanup_disabled: "A limpeza de disco está desabilitada no backend."
        };
        const reason = gate && gate.reason;
        openButton.title = openButton.disabled
            ? (reasons[reason] || (reason ? "Disponibilidade da limpeza não confirmada (" + reason + ")." : "Não foi possível confirmar a disponibilidade da limpeza de disco."))
            : "Pré-visualizar limpeza permitida neste endpoint";
    }

    async function loadGate() {
        try { gate = await request(apiUrl()); renderGate(); }
        catch (error) {
            gate = { can_preview: false, reason: error && error.message ? error.message : "availability_check_failed" };
            renderGate();
        }
    }

    function selectionForm() {
        const categories = [
            ["windows_temp", "Temporários do Windows"],
            ["user_temp", "Temporários de perfis de usuário"],
            ["wer_reports", "Relatórios antigos de erros do Windows"],
            ["crash_dumps", "Dumps antigos de falhas"]
        ];
        content.innerHTML = '<p class="dc-note">Somente arquivos com pelo menos 15 dias, dentro das categorias fixas abaixo. Nenhum caminho é aceito do operador.</p>' +
            '<fieldset class="dc-categories"><legend>Categorias</legend>' + categories.map((item, index) =>
                '<label><input type="checkbox" data-dc-category value="' + item[0] + '"' + (index === 0 ? ' checked' : '') + '><span>' + item[1] + '</span></label>').join("") + '</fieldset>' +
            '<div class="dc-fields"><label>Idade mínima (dias)<input data-dc-age type="number" min="1" max="3650" value="15" required></label>' +
            '<label>Limite por execução (MB; máximo 10 GB)<input data-dc-max type="number" min="1" max="10240" value="1024" required></label>' +
            '<label>Volume<input data-dc-volume type="text" value="C:" maxlength="2" pattern="[A-Za-z]:" required></label></div>' +
            '<button type="button" data-dc-preview>Gerar prévia</button><div data-dc-result></div>';
        content.querySelector("[data-dc-preview]").addEventListener("click", startPreview);
        const history = Array.isArray(gate && gate.history) ? gate.history : [];
        const historyRows = history.map(item => {
            const summary = item.summary || {};
            const when = item.created_at ? new Date(item.created_at).toLocaleString("pt-BR") : "data indisponível";
            const labels = { windows_temp: "Temp Windows", user_temp: "Temp usuários",
                wer_reports: "Relatórios WER", crash_dumps: "Dumps" };
            const bytesText = item.mode === "preview" ? "Prévia: " + bytes(Object.values(summary.estimated_bytes_by_category || {}).reduce((sum, value) => sum + Number(value || 0), 0)) :
                summary.bytes_removed != null ? "Removidos: " + bytes(summary.bytes_removed) + " (" +
                    Object.entries(summary.removed_bytes_by_category || {}).map(([category, amount]) =>
                        (labels[category] || category) + ": " + bytes(amount)).join("; ") + ")" : "";
            return '<li><span><strong>' + escapeHtml(item.mode || "limpeza") + '</strong><small>' + escapeHtml(when) + '</small></span><span>' +
                escapeHtml(item.status) + (bytesText ? ' · ' + escapeHtml(bytesText) : '') + '</span><code>' + escapeHtml(String(item.job_id).slice(0, 8)) + '</code></li>';
        }).join("");
        content.insertAdjacentHTML("beforeend", '<section class="dc-history"><h3>Resultados recentes</h3>' +
            (historyRows ? '<ul>' + historyRows + '</ul>' : '<p class="dc-note">Nenhuma operação anterior deste operador neste endpoint.</p>') + '</section>');
    }

    function showPreview(data, jobId) {
        preview = { ...data, job_id: jobId };
        const categories = data.eligible_count_by_category || {};
        const estimates = data.estimated_bytes_by_category || {};
        const omitted = data.skipped_by_category_reason || {};
        const categoryLabels = { windows_temp: "Temporários do Windows", user_temp: "Temporários de usuários",
            wer_reports: "Relatórios de erros", crash_dumps: "Dumps de falhas" };
        const categoryStates = { eligible: "Itens encontrados", empty: "Sem arquivos elegíveis",
            unavailable: "Categoria indisponível", root_inaccessible: "Raiz inacessível",
            incomplete: "Descoberta incompleta", not_evaluated: "Não avaliada" };
        const states = data.category_status || {};
        const rows = Object.keys(categoryLabels).filter(key => Object.prototype.hasOwnProperty.call(categories, key)).map(key =>
            '<tr><th>' + categoryLabels[key] + '</th><td>' + escapeHtml(categoryStates[states[key]] || "Estado não informado") + '</td><td>' + Number(categories[key] || 0).toLocaleString("pt-BR") + '</td><td>' + bytes(estimates[key] || 0) + '</td></tr>').join("");
        const skipped = Object.keys(omitted).map(key => '<li>' + escapeHtml(key.replace(":", " · ")) + ': ' + Number(omitted[key]).toLocaleString("pt-BR") + '</li>').join("");
        const incomplete = data.discovery_status === "incomplete" ? '<p class="dc-warning">A descoberta não pôde ser concluída em todas as raízes autorizadas. As quantidades são parciais; consulte os motivos e não interprete uma raiz indisponível como ausência de arquivos.</p>' : "";
        const manifestCount = Array.isArray(data.items) ? data.items.length : 0;
        const confirm = manifestCount === 0 ? '<p class="dc-note">Nenhum item elegível foi encontrado; não há operação para confirmar.</p>' :
            gate && gate.can_execute ? '<label class="dc-confirm"><input type="checkbox" data-dc-confirm> Confirmo a exclusão somente dos ' + manifestCount + ' itens listados nesta prévia.</label><button type="button" data-dc-execute disabled>Excluir itens pré-visualizados</button>' :
                '<p class="dc-warning">Você pode consultar a prévia, mas não possui a permissão necessária para confirmar exclusões.</p>';
        content.querySelector("[data-dc-result]").innerHTML = '<div class="dc-summary"><strong>Estimativa; ainda não é espaço recuperado</strong><span>Espaço livre antes: ' + bytes(data.free_space_before_bytes) + '</span></div>' +
            '<div class="dc-table-wrap"><table><thead><tr><th>Categoria</th><th>Estado da descoberta</th><th>Arquivos elegíveis</th><th>Estimativa</th></tr></thead><tbody>' + rows + '</tbody></table></div>' + incomplete +
            (skipped ? '<details><summary>Itens ignorados na descoberta</summary><ul>' + skipped + '</ul></details>' : '') +
            '<p class="dc-note">A confirmação fica vinculada a este endpoint, machine_id, operador, parâmetros, manifesto e expira em 30 minutos. Arquivos alterados ou bloqueados serão ignorados.</p>' + confirm;
        const checkbox = content.querySelector("[data-dc-confirm]");
        const executeButton = content.querySelector("[data-dc-execute]");
        if (checkbox && executeButton) checkbox.addEventListener("change", () => { executeButton.disabled = !checkbox.checked || busy; });
        if (executeButton) executeButton.addEventListener("click", executePreview);
    }

    async function startPreview() {
        if (busy) return;
        const categories = Array.from(content.querySelectorAll("[data-dc-category]:checked")).map(item => item.value);
        const age = Number(content.querySelector("[data-dc-age]").value);
        const maxMegabytes = Number(content.querySelector("[data-dc-max]").value);
        const volume = content.querySelector("[data-dc-volume]").value;
        if (!categories.length || !Number.isInteger(age) || !Number.isInteger(maxMegabytes)
            || maxMegabytes < 1 || maxMegabytes > 10240 || !/^[A-Za-z]:$/.test(volume)) {
            setStatus("Revise as categorias, idade, limite e volume informados.", "error"); return;
        }
        const maxBytes = maxMegabytes * 1024 * 1024;
        busy = true; preview = null;
        content.querySelector("[data-dc-preview]").disabled = true;
        setStatus("Solicitando uma prévia limitada às categorias selecionadas…", "pending");
        try {
            const created = await post({ action: "preview", request_id: crypto.randomUUID(),
                parameters: { categories, min_age_days: age, max_bytes: maxBytes, volume: volume.toUpperCase() } });
            const final = await poll(created.job_id, 15 * 60 * 1000);
            if (final.status !== "completed" || !final.result || final.result.mode !== "preview") throw new Error(final.error_code || "preview_unconfirmed");
            showPreview(final.result, created.job_id);
            setStatus("Prévia concluída. Nenhum arquivo foi removido.", "success");
        } catch (error) { setStatus(error.message === "operation_status_pending" ? "A prévia ainda está pendente; não envie outra operação até consultar o job." : "Não foi possível validar a prévia: " + error.message, "error"); }
        finally { busy = false; const button = content.querySelector("[data-dc-preview]"); if (button) button.disabled = false; }
    }

    async function executePreview() {
        if (!preview || busy || !gate || !gate.can_execute || !content.querySelector("[data-dc-confirm]:checked")) return;
        busy = true;
        const button = content.querySelector("[data-dc-execute]"); if (button) button.disabled = true;
        setStatus("Exclusão confirmada para os itens imutavelmente listados na prévia…", "pending");
        try {
            const created = await post({ action: "execute", request_id: crypto.randomUUID(),
                preview_job_id: preview.job_id, preview_sha256: preview.preview_sha256, confirm_cleanup: true });
            const final = await poll(created.job_id, 15 * 60 * 1000);
            const result = final.result;
            if (final.status !== "completed" || !result || !["completed", "partial", "failed", "result_unknown"].includes(result.status)) {
                throw new Error(final.error_code || "cleanup_result_unconfirmed");
            }
            const labels = { completed: "Concluída", partial: "Parcial", failed: "Falhou", result_unknown: "Resultado inconclusivo" };
            const executionNote = result.execution_state === "cancelled_after_partial"
                ? '<p class="dc-warning">A operação foi cancelada depois de iniciar exclusões. O resultado preserva os itens removidos e os itens não processados.</p>' : "";
            const removed = Number(result.bytes_removed || 0);
            const freeDelta = Number(result.free_space_delta_bytes || 0);
            const skipRows = Object.keys(result.skipped_by_reason || {}).map(key => '<li>' + escapeHtml(key) + ': ' + Number(result.skipped_by_reason[key]).toLocaleString("pt-BR") + '</li>');
            Object.keys(result.discovery_skipped_by_category_reason || {}).forEach(key =>
                skipRows.push('<li>Descoberta · ' + escapeHtml(key.replace(":", " · ")) + ': ' + Number(result.discovery_skipped_by_category_reason[key]).toLocaleString("pt-BR") + '</li>'));
            const categoryLabels = { windows_temp: "Temporários do Windows", user_temp: "Temporários de usuários",
                wer_reports: "Relatórios de erros", crash_dumps: "Dumps de falhas" };
            const removedByCategory = result.removed_bytes_by_category || {};
            const categoryRows = Object.keys(categoryLabels).filter(key => Object.prototype.hasOwnProperty.call(removedByCategory, key)).map(key =>
                '<tr><th>' + categoryLabels[key] + '</th><td>' + Number((result.counts_by_category || {})[key] || 0).toLocaleString("pt-BR") + '</td><td>' + bytes(removedByCategory[key] || 0) + '</td></tr>').join("");
            content.innerHTML = '<div class="dc-summary"><strong>Resultado: ' + labels[result.status] + '</strong><span>Bytes dos arquivos removidos: ' + bytes(removed) + '</span><span>Variação observada do espaço livre: ' + (freeDelta >= 0 ? '+' : '') + bytes(freeDelta) + '</span><span>Espaço livre: ' + bytes(result.free_space_before_bytes) + ' → ' + bytes(result.free_space_after_bytes) + '</span></div>' + executionNote +
                '<p class="dc-note">Bytes dos arquivos removidos não equivalem necessariamente ao aumento do espaço livre; outros processos podem gravar ou remover dados durante a medição.</p>' +
                '<div class="dc-table-wrap"><table><thead><tr><th>Categoria</th><th>Itens processados</th><th>Bytes removidos</th></tr></thead><tbody>' + categoryRows + '</tbody></table></div>' +
                (skipRows.length ? '<details open><summary>Itens ignorados</summary><ul>' + skipRows.join("") + '</ul></details>' : '') +
                (result.scan_limited ? '<p class="dc-warning">A descoberta foi limitada; parte da árvore pode não ter sido examinada.</p>' : '');
            setStatus(result.status === "result_unknown" ? "Resultado inconclusivo. A operação está bloqueada para nova execução até reconciliação." : "Resultado recebido e validado pelo NightOwl.", result.status === "completed" ? "success" : "error");
        } catch (error) { setStatus("A operação não foi confirmada; não repita até reconciliar o job. " + error.message, "error"); }
        finally { busy = false; }
    }

    openButton.addEventListener("click", async () => {
        if (!gate || !gate.can_preview) return;
        dialog.showModal();
        preview = null;
        selectionForm();
        setStatus("Escolha as categorias e gere uma prévia. Nenhuma alteração ocorrerá nesta etapa.", "info");
    });
    dialog.querySelectorAll("[data-disk-cleanup-close]").forEach(button => button.addEventListener("click", () => dialog.close()));
    dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
    loadGate();
}());
