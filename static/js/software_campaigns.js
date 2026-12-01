(function () {
    "use strict";
    var root = document.querySelector('[data-software-root]');
    if (!root || !root.dataset.softwareCampaignListUrl) return;
    var panel = root.querySelector('[data-software-panel="campaigns"]');
    if (!panel) return;
    var form = panel.querySelector('[data-campaign-form]');
    var csrf = root.querySelector('input[name="csrfmiddlewaretoken"]');
    var preview = null;
    var endpointPage = 1;
    var campaignPage = 1;
    var endpointQuery = '';
    var endpointItems = [];
    var packageItems = [];
    var selectedCampaign = null;
    var previewPage = 1;
    var state = panel.querySelector('[data-campaign-list-state]');
    var list = panel.querySelector('[data-campaign-list]');
    var detail = panel.querySelector('[data-campaign-detail]');
    var stateLabels = {
        scheduled: 'Agendada', running: 'Em andamento', paused: 'Pausada', cancel_requested: 'Cancelamento solicitado',
        completed: 'Concluída', cancelled: 'Cancelada', expired: 'Expirada', excluded: 'Excluído na pré-validação',
        ready: 'Aguardando admissão', waiting_online: 'Aguardando endpoint online', waiting_conflict: 'Aguardando conflito',
        queued: 'Na fila', sent: 'Enviada ao agente', running_target: 'Em execução', retry_wait: 'Aguardando nova tentativa',
        reboot_pending: 'Reinicialização pendente', succeeded: 'Sucesso comprovado', already_satisfied: 'Estado desejado já presente',
        failed: 'Falha definitiva', inconclusive: 'Resultado inconclusivo', blocked: 'Bloqueada', cancelled: 'Cancelada', expired: 'Expirada',
        retry_scheduled: 'Nova tentativa agendada', permanent_failure: 'Falha definitiva'
    };
    function esc(value) { return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
    function label(value) { return stateLabels[value] || value || 'Desconhecido'; }
    function when(value) { if (!value) return '—'; var d = new Date(value); return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString('pt-BR'); }
    function request(url, options) {
        options = options || {}; options.credentials = 'same-origin'; options.headers = Object.assign({}, options.headers || {});
        if (options.method && options.method !== 'GET' && csrf) options.headers['X-CSRFToken'] = csrf.value;
        return fetch(url, options).then(function (response) { return response.json().catch(function () { return {}; }).then(function (body) { if (!response.ok) throw new Error(body.error || 'Falha na solicitação.'); return body; }); });
    }
    function jsonOptions(method, body) { return {method: method, headers: {'Content-Type':'application/json'}, body: JSON.stringify(body)}; }
    function selectedIds() { return Array.prototype.map.call(panel.querySelectorAll('[data-campaign-endpoint]:checked'), function (node) { return node.value; }); }
    function values() {
        var data = new FormData(form), mode = data.get('schedule_mode');
        return {package_id: String(data.get('package_id') || ''), operation: String(data.get('operation') || ''), endpoint_ids: selectedIds(),
            scheduled_at: mode === 'scheduled' ? String(data.get('scheduled_at') || '') : 'immediate',
            timezone: String(data.get('timezone') || root.dataset.softwareCampaignTimezone || 'America/Sao_Paulo'),
            concurrency_limit: Number(data.get('concurrency_limit'))};
    }
    function setMessage(message, kind) { var n = panel.querySelector('[data-campaign-form-message]'); n.textContent = message || ''; n.dataset.state = kind || 'info'; }
    function invalidatePreview() { preview = null; panel.querySelector('[data-campaign-submit]').disabled = true; panel.querySelector('[data-campaign-preview-result]').textContent = ''; }
    function renderEndpoints(append) {
        var box = panel.querySelector('[data-campaign-endpoints]');
        if (!append) box.innerHTML = '';
        var visibleItems = append ? endpointItems.slice((endpointPage - 1) * 50) : endpointItems;
        var html = visibleItems.map(function (item) { return '<label class="software-campaign-endpoint"><input type="checkbox" data-campaign-endpoint value="' + esc(item.id) + '"><span><strong>' + esc(item.hostname) + '</strong><small>' + esc(item.machine_id) + ' · ' + esc(item.status) + '</small></span></label>'; }).join('');
        if (append) box.insertAdjacentHTML('beforeend', html); else box.innerHTML = html;
        var more = panel.querySelector('[data-campaign-endpoint-more]');
        if (more) more.remove();
        if (endpointItems.length >= 50 * endpointPage) box.insertAdjacentHTML('beforeend', '<button type="button" data-campaign-endpoint-more class="refresh-button">Carregar mais endpoints</button>');
    }
    function loadEndpoints(reset) {
        if (reset) { endpointPage = 1; endpointItems = []; }
        var url = root.dataset.softwareCampaignEndpointsUrl + '?page=' + endpointPage + '&q=' + encodeURIComponent(endpointQuery);
        request(url).then(function (data) { endpointItems = reset ? data.items : endpointItems.concat(data.items); renderEndpoints(!reset); })
            .catch(function (error) { panel.querySelector('[data-campaign-endpoints]').textContent = 'Falha ao carregar endpoints: ' + error.message; });
    }
    function loadPackages() {
        request(root.dataset.packagesUrl).then(function (data) {
            packageItems = (data.items || []).filter(function (p) { return p.approval_status === 'approved' && p.profile_binding_current && p.has_file; });
            var select = form.querySelector('[data-campaign-packages]');
            select.innerHTML = '<option value="">Selecione um pacote aprovado</option>' + packageItems.map(function (p) { return '<option value="' + esc(p.id) + '">' + esc(p.friendly_name) + ' · ' + esc(p.package_type.toUpperCase()) + ' · rev. ' + esc(p.artifact_revision) + '</option>'; }).join('');
            if (!packageItems.length) select.innerHTML = '<option value="">Nenhum pacote com artefato aprovado</option>';
        }).catch(function () { form.querySelector('[data-campaign-packages]').innerHTML = '<option value="">Falha ao carregar pacotes</option>'; });
    }
    function safetyMessage() {
        var box = panel.querySelector('[data-campaign-safety]');
        var enabled = root.dataset.softwareCampaignsEnabled === 'true';
        var dispatch = root.dataset.softwareCampaignDispatchEnabled === 'true';
        var dryRun = root.dataset.softwareCampaignDryRun === 'true';
        box.textContent = !enabled ? 'Campanhas desabilitadas por configuração. Nenhum job pode ser criado.' :
            (!dispatch || dryRun ? 'Modo de preparação: campanhas podem ser registradas, mas o scheduler está em dry-run ou o despacho está desabilitado.' :
                'Despacho habilitado pela configuração do servidor. Cada operação ainda revalida pacote, publisher, identidade e autorização.');
        box.dataset.state = enabled && dispatch && !dryRun ? 'warning' : 'info';
        if (!enabled) panel.querySelector('[data-campaign-preview]').disabled = true;
    }
    function previewCampaign() {
        var input = values();
        if (!input.package_id || !input.endpoint_ids.length) { setMessage('Selecione um pacote e ao menos um endpoint.', 'error'); return; }
        if (form.elements.schedule_mode.value === 'scheduled' && !input.scheduled_at) { setMessage('Informe a data e hora agendadas.', 'error'); return; }
        if (!Number.isInteger(input.concurrency_limit) || input.concurrency_limit < 1 || input.concurrency_limit > Number(root.dataset.softwareCampaignGlobalConcurrency)) { setMessage('Concorrência fora do limite configurado.', 'error'); return; }
        var button = panel.querySelector('[data-campaign-preview]'); button.disabled = true;
        request(root.dataset.softwareCampaignPreviewUrl, jsonOptions('POST', input)).then(function (data) {
            preview = {input: JSON.stringify(input), token: data.preflight_token,
                snapshotSha256: data.preflight_snapshot_sha256,
                targets: data.targets || [], summary: data.summary || {}, deadline: data.offline_deadline_at};
            previewPage = 1;
            renderPreview();
            panel.querySelector('[data-campaign-submit]').disabled = false;
            setMessage('Revise a elegibilidade e o resumo; marque a confirmação explícita.', 'info');
        }).catch(function (error) { invalidatePreview(); setMessage(error.message, 'error'); })
            .finally(function () { button.disabled = false; });
    }
    function renderPreview() {
        if (!preview) return;
        var counts = Object.keys(preview.summary || {}).map(function (key) { return label(key) + ': ' + preview.summary[key]; }).join(' · ');
        var start = (previewPage - 1) * 50;
        var visible = preview.targets.slice(start, start + 50).map(function (target) {
            return '<li><strong>' + esc(target.hostname || target.endpoint_uuid) + '</strong> · ' + esc(label(target.state)) +
                (target.reason_code ? ' · ' + esc(target.reason_code) : '') + '<small>' + esc(target.machine_id || target.endpoint_uuid) + '</small></li>';
        }).join('');
        var pages = Math.max(1, Math.ceil(preview.targets.length / 50));
        panel.querySelector('[data-campaign-preview-result]').innerHTML = '<strong>Pré-validação atual</strong><span>' + esc(counts || 'Sem alvos') + '</span><small>' + preview.targets.length + ' alvos congelados se confirmados. Offline: prazo até ' + esc(when(preview.deadline)) + '.</small><ol class="software-campaign-preview-targets">' + visible + '</ol><small>Página ' + previewPage + ' de ' + pages + ' · elegibilidade verificada para cada alvo.</small>' +
            (previewPage > 1 ? '<button type="button" data-campaign-preview-page="' + (previewPage - 1) + '">Página anterior</button>' : '') +
            (previewPage < pages ? '<button type="button" data-campaign-preview-page="' + (previewPage + 1) + '">Próxima página</button>' : '');
    }
    function loadCampaigns(page) {
        campaignPage = page || campaignPage;
        state.textContent = 'Carregando campanhas…';
        request(root.dataset.softwareCampaignListUrl + '?page=' + campaignPage).then(function (data) {
            state.textContent = data.items.length ? '' : 'Nenhuma campanha registrada.';
            list.innerHTML = data.items.map(function (c) {
                var counts = Object.keys(c.summary || {}).map(function (key) { return label(key) + ': ' + c.summary[key]; }).join(' · ');
                return '<article class="software-campaign-card"><div><h3>' + esc(c.package.friendly_name) + '</h3><span class="software-campaign-state">' + esc(label(c.state)) + '</span></div><p>' + esc(c.operation) + ' · ' + esc(c.target_count) + ' endpoints · concorrência ' + esc(c.concurrency_limit) + '</p><small>Agendada: ' + esc(when(c.scheduled_at)) + '</small><small>' + esc(counts) + '</small><button class="refresh-button" data-campaign-open="' + esc(c.id) + '">Ver alvos e tentativas</button></article>';
            }).join('');
            if (data.page > 1) list.insertAdjacentHTML('beforeend', '<button class="refresh-button" data-campaign-list-previous="' + (data.page - 1) + '">Página anterior</button>');
            if (data.total > data.page * data.page_size) list.insertAdjacentHTML('beforeend', '<button class="refresh-button" data-campaign-list-next="' + (data.page + 1) + '">Próxima página</button>');
            if (selectedCampaign) loadDetail(selectedCampaign);
        }).catch(function (error) { state.textContent = 'Não foi possível carregar campanhas: ' + error.message; });
    }
    function loadDetail(id, page) {
        selectedCampaign = id; page = page || 1;
        var url = root.dataset.softwareCampaignDetailBase.replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(id)) + '?page=' + page;
        request(url).then(function (data) {
            var c = data.campaign;
            var rows = data.targets.map(function (t) {
                var attempts = t.attempts.map(function (a) { return '<li>Tentativa ' + esc(a.ordinal) + ' · ' + esc(label(a.outcome)) + ' · ' + esc(when(a.created_at)) + (a.reason_code ? ' · ' + esc(a.reason_code) : '') + '</li>'; }).join('');
                return '<tr><td>' + esc(t.hostname) + '<small>' + esc(t.machine_id) + '</small></td><td>' + esc(label(t.state)) + '</td><td>' + esc(t.reason || '—') + '</td><td>' + esc(t.attempt_count) + ' (' + esc(t.retry_count) + ' retries)</td><td>' + esc(when(t.next_retry_at)) + '</td><td><details><summary>Histórico</summary><ol>' + (attempts || '<li>Sem tentativas materializadas.</li>') + '</ol></details></td></tr>';
            }).join('');
            var canPause = ['running','scheduled'].indexOf(c.state) >= 0;
            var canResume = c.state === 'paused';
            var canCancel = ['running','scheduled','paused'].indexOf(c.state) >= 0;
            detail.innerHTML = '<section class="software-campaign-detail-card"><header><div><h3>' + esc(c.package.friendly_name) + '</h3><span>' + esc(label(c.state)) + ' · ' + esc(c.operation) + '</span></div><div>' + (canPause ? '<button data-campaign-action="pause">Pausar</button>' : '') + (canResume ? '<button data-campaign-action="resume">Retomar</button>' : '') + (canCancel ? '<button data-campaign-action="cancel">Cancelar novos despachos</button>' : '') + '</div></header><p>Revisão do artefato ' + esc(c.package.artifact_revision) + ' · SHA-256 ' + esc(c.package.artifact_sha256) + '</p><div class="software-campaign-table-wrap"><table><thead><tr><th>Endpoint</th><th>Estado</th><th>Motivo</th><th>Tentativas</th><th>Próxima</th><th>Histórico</th></tr></thead><tbody>' + rows + '</tbody></table></div><small>Exibindo página ' + esc(data.page) + ' de alvos; nenhuma percentagem estimada é apresentada.</small>' + (data.page > 1 ? '<button data-campaign-target-page="' + (data.page - 1) + '">Página anterior</button>' : '') + (data.total > data.page * data.page_size ? '<button data-campaign-target-page="' + (data.page + 1) + '">Próxima página</button>' : '') + '</section>';
        }).catch(function (error) { detail.textContent = 'Falha ao carregar alvos: ' + error.message; });
    }
    function bindPreviewState() {
        form.addEventListener('input', invalidatePreview); form.addEventListener('change', function (event) {
            invalidatePreview();
            if (event.target.name === 'schedule_mode') panel.querySelector('[data-campaign-schedule-wrap]').hidden = event.target.value !== 'scheduled';
        });
        panel.querySelector('[data-campaign-endpoints]').addEventListener('change', invalidatePreview);
        panel.querySelector('[data-campaign-endpoints]').addEventListener('click', function (event) {
            if (event.target.matches('[data-campaign-endpoint-more]')) { endpointPage += 1; loadEndpoints(false); }
        });
    }
    panel.querySelector('[data-campaign-endpoint-search]').addEventListener('input', function (event) { endpointQuery = event.target.value.trim(); loadEndpoints(true); invalidatePreview(); });
    panel.querySelector('[data-campaign-preview]').addEventListener('click', previewCampaign);
    panel.querySelector('[data-campaign-refresh]').addEventListener('click', loadCampaigns);
    panel.querySelector('[data-campaign-list]').addEventListener('click', function (event) {
        var button = event.target.closest('[data-campaign-open],[data-campaign-list-next],[data-campaign-list-previous]');
        if (!button) return;
        if (button.hasAttribute('data-campaign-open')) loadDetail(button.dataset.campaignOpen);
        else if (button.hasAttribute('data-campaign-list-next')) loadCampaigns(Number(button.dataset.campaignListNext));
        else loadCampaigns(Number(button.dataset.campaignListPrevious));
    });
    panel.querySelector('[data-campaign-preview-result]').addEventListener('click', function (event) {
        var pageButton = event.target.closest('[data-campaign-preview-page]');
        if (pageButton) { previewPage = Number(pageButton.dataset.campaignPreviewPage); renderPreview(); }
    });
    detail.addEventListener('click', function (event) {
        var pageButton = event.target.closest('[data-campaign-target-page]'); if (pageButton) { loadDetail(selectedCampaign, Number(pageButton.dataset.campaignTargetPage)); return; }
        var actionButton = event.target.closest('[data-campaign-action]'); if (!actionButton || !selectedCampaign) return;
        var reason = window.prompt('Informe o motivo auditável:'); if (!reason || !reason.trim()) return;
        var base = root.dataset.softwareCampaignActionBase.replace('00000000-0000-0000-0000-000000000000', encodeURIComponent(selectedCampaign));
        request(base.replace('/pause/', '/' + actionButton.dataset.campaignAction + '/'), jsonOptions('POST', {reason: reason.trim()})).then(function () { loadCampaigns(); }).catch(function (error) { window.alert(error.message); });
    });
    form.addEventListener('submit', function (event) {
        event.preventDefault();
        var input = values();
        if (!preview || preview.input !== JSON.stringify(input)) { setMessage('Pré-valide novamente após qualquer alteração.', 'error'); return; }
        if (!form.elements.confirmation.checked) { setMessage('Marque a confirmação explícita da campanha.', 'error'); return; }
        if (root.dataset.softwareCampaignsEnabled !== 'true') { setMessage('Campanhas estão desabilitadas no servidor.', 'error'); return; }
        var payload = Object.assign({}, input, {request_id: (window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() : 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) { var r = Math.random() * 16 | 0; return (c === 'x' ? r : (r & 3 | 8)).toString(16); })),
            reason: String(new FormData(form).get('reason') || '').trim(), confirmation: true,
            preflight_snapshot_sha256: preview.snapshotSha256, preflight_token: preview.token});
        var button = panel.querySelector('[data-campaign-submit]'); button.disabled = true;
        request(root.dataset.softwareCampaignCreateUrl, jsonOptions('POST', payload)).then(function (data) {
            setMessage(data.created ? 'Campanha registrada; os despachos obedecem às flags do servidor.' : 'Esta solicitação já havia sido registrada.', 'success');
            form.reset(); form.elements.concurrency_limit.value = root.dataset.softwareCampaignDefaultConcurrency; form.elements.timezone.value = root.dataset.softwareCampaignTimezone;
            invalidatePreview(); loadCampaigns();
        }).catch(function (error) { setMessage(error.message, 'error'); }).finally(function () { button.disabled = true; });
    });
    bindPreviewState(); safetyMessage(); loadPackages(); loadEndpoints(true);
    root.querySelectorAll('[data-software-tab]').forEach(function (tab) { tab.addEventListener('click', function () { if (tab.dataset.softwareTab === 'campaigns') loadCampaigns(); }); });
})();
