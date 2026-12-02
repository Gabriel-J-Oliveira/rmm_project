(function () {
    "use strict";

    const root = document.querySelector("[data-endpoint-detail]");
    const dialog = document.querySelector("[data-windows-update-dialog]");
    if (!root || !dialog) return;

    const endpointId = root.dataset.endpointId || "";
    const statusNode = dialog.querySelector("[data-windows-update-status]");
    const content = dialog.querySelector("[data-windows-update-content]");
    let preview = null;
    let busy = false;

    function escapeHtml(value) {
        return String(value == null ? "" : value).replace(/[&<>"']/g, function (char) {
            return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char];
        });
    }

    function csrf() {
        const item = document.cookie.split(";").map(function (part) { return part.trim(); })
            .find(function (part) { return part.indexOf("csrftoken=") === 0; });
        return item ? decodeURIComponent(item.slice("csrftoken=".length)) : "";
    }

    function setStatus(message, state) {
        statusNode.textContent = message;
        statusNode.dataset.state = state || "info";
    }

    async function request(url, options) {
        const response = await fetch(url, Object.assign({ credentials: "same-origin", cache: "no-store" }, options || {}));
        let body = {};
        try { body = await response.json(); } catch (_) { /* Response details are optional. */ }
        if (!response.ok) throw new Error(body.error || "http_" + response.status);
        return body;
    }

    function apiUrl(suffix) {
        return "/api/agent/windows-update/" + encodeURIComponent(endpointId) + "/" + (suffix || "");
    }

    function post(body) {
        return request(apiUrl(""), {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRFToken": csrf(), "Accept": "application/json" },
            body: JSON.stringify(body)
        });
    }

    function statusUrl(jobId) {
        return apiUrl("jobs/" + encodeURIComponent(jobId) + "/");
    }

    async function poll(jobId, timeoutMs) {
        const stopAt = Date.now() + timeoutMs;
        while (Date.now() < stopAt) {
            const state = await request(statusUrl(jobId));
            if (["completed", "failed", "timed_out", "expired", "cancelled", "unsupported", "invalid_parameters"].includes(state.status)) return state;
            setStatus(state.status === "running" ? "O agente está executando a operação autorizada…" : "Aguardando o agente…", "pending");
            await new Promise(function (resolve) { window.setTimeout(resolve, 1200); });
        }
        throw new Error("operation_status_pending");
    }

    function showPreview(data) {
        preview = data;
        const rows = Array.isArray(data.updates) ? data.updates : [];
        if (!rows.length) {
            content.innerHTML = '<p class="wu-empty">Nenhuma atualização elegível foi encontrada na origem configurada do Windows.</p>';
            setStatus("Prévia concluída; nenhuma atualização elegível.", "success");
            return;
        }
        content.innerHTML = '<p class="wu-summary">' + rows.length + ' atualização(ões) disponíveis. A seleção será revalidada pelo agente antes do download e da instalação.</p>' +
            '<div class="wu-list">' + rows.map(function (item, index) {
                return '<label class="wu-row"><input type="checkbox" data-wu-index="' + index + '"><span><strong>' + escapeHtml(item.title || "Atualização sem título") + '</strong><small>' + escapeHtml(item.category) +
                    (item.kb_ids && item.kb_ids.length ? ' · ' + escapeHtml(item.kb_ids.join(", ")) : "") + '</small><code>' + escapeHtml(item.update_id) + ' · rev. ' + escapeHtml(item.revision) + '</code></span></label>';
            }).join("") + '</div><label class="wu-confirm"><input type="checkbox" data-wu-confirm> Confirmo a instalação das atualizações selecionadas neste endpoint.</label>' +
            '<button type="button" data-wu-install disabled>Baixar e instalar selecionadas</button><p class="wu-note">A solicitação não altera GPO/WSUS e não reinicia o Windows. Uma interrupção poderá deixar o resultado pendente de reconciliação.</p>';
        content.querySelectorAll("input").forEach(function (input) { input.addEventListener("change", updateInstallButton); });
        content.querySelector("[data-wu-install]").addEventListener("click", submitInstall);
        setStatus("Prévia confirmada. Selecione as atualizações e confirme a instalação.", "success");
    }

    function updateInstallButton() {
        const selected = content.querySelectorAll("[data-wu-index]:checked").length > 0;
        const confirmed = Boolean(content.querySelector("[data-wu-confirm]:checked"));
        const button = content.querySelector("[data-wu-install]");
        if (button) button.disabled = !selected || !confirmed || busy;
    }

    async function submitInstall() {
        if (!preview || busy) return;
        const selected = Array.from(content.querySelectorAll("[data-wu-index]:checked")).map(function (input) {
            const row = preview.updates[Number(input.dataset.wuIndex)];
            return { update_id: row.update_id, revision: row.revision, category: row.category };
        });
        if (!selected.length || !content.querySelector("[data-wu-confirm]:checked")) return;
        busy = true;
        updateInstallButton();
        try {
            const created = await post({ action: "install", request_id: crypto.randomUUID(),
                preview_job_id: preview.job_id, preview_sha256: preview.preview_sha256,
                selected_updates: selected, confirm_install: true });
            setStatus("Instalação solicitada. O status por atualização será reconciliado pelo resultado do agente.", "pending");
            const final = await poll(created.job_id, 4 * 60 * 60 * 1000);
            if (final.status !== "completed" || !final.result) {
                throw new Error(final.error_code || "install_result_unconfirmed");
            }
            const rows = Array.isArray(final.result.updates) ? final.result.updates : [];
            const labels = { available: "Disponível", download_completed: "Download concluído", installed_verified: "Instalada e verificada", reboot_pending: "Instalada; reinicialização pendente", recoverable_failure: "Falha recuperável", permanent_failure: "Falha permanente", result_unknown: "Resultado inconclusivo", already_current: "Já instalada" };
            content.innerHTML = '<h3>Resultado por atualização</h3><ul class="wu-results">' + rows.map(function (row) {
                return '<li><span>' + escapeHtml(row.update_id) + ' · rev. ' + escapeHtml(row.revision) + '</span><strong>' + escapeHtml(labels[row.status] || row.status) + '</strong>' +
                    (row.hresult ? '<code>' + escapeHtml(row.hresult) + '</code>' : '') + '</li>';
            }).join("") + '</ul><p class="wu-summary">' + (final.result.reboot_pending ? "O Windows Update reportou reinicialização pendente. Nenhum reboot foi iniciado." : "Nenhuma reinicialização foi solicitada.") + '</p>';
            setStatus("Resultado recebido e validado pelo NightOwl.", "success");
        } catch (error) {
            setStatus(error.message === "operation_status_pending" ? "A operação ainda está sem resultado terminal. Feche a janela sem reenviar; consulte o job posteriormente." : "Operação não confirmada: " + error.message, "error");
        } finally { busy = false; }
    }

    async function startPreview() {
        if (busy) return;
        busy = true;
        preview = null;
        content.innerHTML = "";
        setStatus("Verificando permissão, identidade, capability e gates…", "pending");
        try {
            const gate = await request(apiUrl(""));
            if (!gate.install_enabled || !gate.install_capability) {
                throw new Error("windows_update_install_unavailable");
            }
            const created = await post({ action: "preview", request_id: crypto.randomUUID() });
            setStatus("Consultando atualizações pelo Windows Update Agent…", "pending");
            const final = await poll(created.job_id, 15 * 60 * 1000);
            if (final.status !== "completed" || !Array.isArray(final.updates) || !final.preview_sha256) {
                throw new Error(final.error_code || "preview_result_unconfirmed");
            }
            showPreview(final);
        } catch (error) {
            setStatus("Não foi possível gerar uma prévia confiável: " + error.message, "error");
        } finally { busy = false; }
    }

    root.addEventListener("click", function (event) {
        if (!event.target.closest("[data-windows-update-open]")) return;
        if (!endpointId) return;
        dialog.showModal();
        startPreview();
    });
    dialog.querySelectorAll("[data-windows-update-close]").forEach(function (button) {
        button.addEventListener("click", function () { dialog.close(); });
    });
    dialog.addEventListener("cancel", function (event) {
        if (busy) { event.preventDefault(); setStatus("A operação está em andamento. Acompanhe até o resultado ou feche somente após registrar o job.", "pending"); }
    });
}());
