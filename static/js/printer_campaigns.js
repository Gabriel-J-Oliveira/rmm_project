(function () {
    'use strict';
    var root = document.querySelector('[data-printer-campaign-root]');
    if (!root) return;
    var page = document.querySelector('[data-software-root]');
    var list = root.querySelector('[data-printer-campaign-list]');
    var state = root.querySelector('[data-printer-campaign-state]');
    var endpointResults = root.querySelector('[data-campaign-endpoint-results]');
    var profileSelect = root.querySelector('[data-campaign-profile]');
    var form = root.querySelector('[data-printer-campaign-form]');
    var selected = new Map();
    var profiles = [];
    var preflight = null;
    var endpointPage = 1;
    var endpointTotal = 0;
    var loaded = false;
    var requestedCampaignId = new URLSearchParams(window.location.search).get('campaign');
    var requestedCampaignOpened = false;
    var marker = '00000000-0000-0000-0000-000000000000';
    function esc(value) { return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]; }); }
    function csrf() {
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : (page.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
    }
    function request(url, options) {
        options = options || {};
        var headers = Object.assign({Accept: 'application/json'}, options.headers || {});
        if (options.method && options.method !== 'GET') headers['X-CSRFToken'] = csrf();
        return fetch(url, Object.assign({}, options, {headers: headers, credentials: 'same-origin'})).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (body) {
                if (!response.ok) throw new Error(body.error || 'request_failed');
                return body;
            });
        });
    }
    function setState(message, kind) { state.textContent = message || ''; state.dataset.state = kind || 'info'; state.hidden = !message; }
    function showMessage(message, kind) { var node = root.querySelector('[data-campaign-message]'); node.textContent = message || ''; node.dataset.state = kind || 'info'; }
    function renderProfiles() {
        var approved = profiles.filter(function (p) { return p.status === 'approved' && p.current && p.current.status === 'approved'; });
        profileSelect.innerHTML = '<option value="">Selecione um perfil aprovado</option>' + approved.map(function (p) {
            return '<option value="' + esc(p.id) + '" data-revision="' + esc(p.current_revision) + '">' + esc(p.friendly_name) + ' · revisão ' + esc(p.current_revision) + '</option>';
        }).join('');
        if (!approved.length) profileSelect.innerHTML = '<option value="">Nenhum perfil aprovado disponível</option>';
    }
    function loadProfiles() {
        if (!form) return Promise.resolve();
        profileSelect.innerHTML = '<option value="">Carregando perfis…</option>';
        return request(page.dataset.printerProfilesUrl).then(function (data) { profiles = data.items || []; renderProfiles(); })
            .catch(function () { profileSelect.innerHTML = '<option value="">Falha ao carregar perfis</option>'; });
    }
    function updateSelection() {
        root.querySelector('[data-campaign-selected-count]').textContent = selected.size + ' selecionado(s) (limite 1.000)';
        root.querySelector('[data-campaign-endpoint-prev]').disabled = endpointPage <= 1;
        root.querySelector('[data-campaign-endpoint-next]').disabled = endpointPage * 50 >= endpointTotal;
    }
    function loadEndpoints() {
        var query = root.querySelector('[data-campaign-endpoint-query]').value.trim();
        endpointResults.innerHTML = '<p>Carregando endpoints…</p>';
        return request(page.dataset.printerCampaignEndpointsUrl + '?page=' + endpointPage + '&q=' + encodeURIComponent(query)).then(function (data) {
            endpointTotal = data.total || 0;
            endpointResults.innerHTML = data.items.length ? data.items.map(function (item) {
                return '<label class="printer-campaign-endpoint"><input type="checkbox" data-campaign-endpoint="' + esc(item.id) + '" ' + (selected.has(item.id) ? 'checked' : '') + '><span><strong>' + esc(item.hostname || 'Sem hostname') + '</strong><small>' + esc(item.machine_id || 'Sem machine ID') + ' · ' + esc(item.status) + '</small></span></label>';
            }).join('') : '<p>Nenhum endpoint encontrado.</p>';
            root.querySelector('[data-campaign-endpoint-page]').textContent = 'Página ' + endpointPage + ' · ' + endpointTotal + ' resultados';
            updateSelection();
        }).catch(function () { endpointResults.innerHTML = '<p role="alert">Não foi possível carregar os endpoints.</p>'; });
    }
    function clearPreflight() {
        preflight = null;
        root.querySelector('[data-printer-campaign-preview-result]').hidden = true;
        root.querySelector('[data-campaign-confirm]').hidden = true;
        root.querySelector('[data-campaign-confirm-check]').checked = false;
        root.querySelector('[data-campaign-create]').disabled = true;
    }
    function campaignInput() {
        var option = profileSelect.options[profileSelect.selectedIndex];
        var when = form.elements.scheduled_at.value;
        return {profile_id: profileSelect.value, revision: option && option.dataset.revision ? Number(option.dataset.revision) : null,
            operation: form.elements.operation.value, endpoint_ids: Array.from(selected.keys()),
            scheduled_at: when || 'immediate', timezone: page.dataset.printerCampaignTimezone || 'America/Sao_Paulo',
            concurrency_limit: Number(form.elements.concurrency.value)};
    }
    function renderPreflight(data) {
        var node = root.querySelector('[data-printer-campaign-preview-result]');
        var entries = Object.keys(data.summary || {}).sort().map(function (key) {
            return '<span class="printer-campaign-count"><strong>' + esc(data.summary[key]) + '</strong> ' + esc(statusLabel(key)) + '</span>';
        }).join('');
        var rows = (data.targets || []).map(function (item) { return '<li><strong>' + esc(item.hostname || item.endpoint_uuid) + '</strong> · ' + esc(statusLabel(item.state)) + (item.reason_code ? ' · ' + esc(statusLabel(item.reason_code)) : '') + '</li>'; }).join('');
        node.innerHTML = '<div class="printer-campaign-summary">' + entries + '</div><p>Perfil: <strong>' + esc(data.profile.friendly_name) + '</strong> · revisão ' + esc(data.profile.revision) + ' · ' + esc(data.operation) + '</p>' +
            '<p>Concorrência ' + esc(data.concurrency_limit) + ' · expiração offline ' + esc(data.offline_deadline_at) + ' · fuso ' + esc(data.timezone) + '</p>' +
            '<p class="printer-campaign-safety-note">A prévia não materializa jobs. Alvos offline aguardam sem ocupar slots. Confirmação não garante sucesso: o agente valida ownership antes da mutação.</p><ul class="printer-campaign-preview-targets">' + rows + '</ul>';
        node.hidden = false;
        root.querySelector('[data-campaign-confirm]').hidden = false;
    }
    function runPreview() {
        clearPreflight();
        showMessage('Validando perfil, autorização, identidade, capability e conflitos…');
        var data = campaignInput();
        return request(page.dataset.printerCampaignPreviewUrl, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)}).then(function (result) {
            preflight = Object.assign({}, data, result);
            renderPreflight(result);
            showMessage('Prévia pronta. Confira os alvos e confirme explicitamente para criar.', 'success');
        }).catch(function (error) { showMessage('Pré-validação não concluída: ' + error.message, 'error'); });
    }
    function createCampaign() {
        if (!preflight || !root.querySelector('[data-campaign-confirm-check]').checked || !form.elements.reason.value.trim()) return;
        var body = Object.assign({}, campaignInput(), {request_id: crypto.randomUUID(), confirmation: true,
            reason: form.elements.reason.value.trim(), preflight_token: preflight.preflight_token,
            preflight_snapshot_sha256: preflight.preflight_snapshot_sha256});
        root.querySelector('[data-campaign-create]').disabled = true;
        showMessage('Registrando campanha…');
        request(page.dataset.printerCampaignCreateUrl, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}).then(function (result) {
            showMessage('Campanha registrada: ' + result.campaign.id, 'success');
            selected.clear(); updateSelection(); clearPreflight(); form.reset();
            form.elements.concurrency.value = page.dataset.printerCampaignDefaultConcurrency || '5';
            loadEndpoints(); loadCampaigns(true);
        }).catch(function (error) { showMessage('Não foi possível criar a campanha: ' + error.message, 'error'); root.querySelector('[data-campaign-create]').disabled = false; });
    }
    var labels = {
        scheduled: 'Agendada', running: 'Em execução', paused: 'Pausada', cancel_requested: 'Cancelamento pendente',
        completed: 'Concluída', cancelled: 'Cancelada', expired: 'Expirada', excluded: 'Excluído', ready: 'Pronto',
        waiting_online: 'Aguardando endpoint online', waiting_conflict: 'Aguardando resolução de conflito',
        queued: 'Na fila', sent: 'Enviado', retry_wait: 'Aguardando nova tentativa', pending_install: 'Instalação pendente de logon',
        pending_remove: 'Remoção pendente de logon', succeeded: 'Concluído', failed: 'Falhou', inconclusive: 'Inconclusivo',
        blocked: 'Bloqueado', install: 'Instalar', update: 'Atualizar', repair: 'Reparar', remove: 'Remover',
        verify: 'Verificar', materialized: 'Job preparado', retry_scheduled: 'Nova tentativa agendada'
    };
    function statusLabel(value) {
        var key = String(value || '');
        return labels[key] || key.replace(/_/g, ' ');
    }
    function loadCampaigns(showLoading) {
        if (showLoading) setState('Carregando campanhas…');
        return request(page.dataset.printerCampaignListUrl).then(function (data) {
            loaded = true;
            var config = root.querySelector('[data-printer-campaign-config]');
            config.textContent = !data.enabled ? 'Campanhas desabilitadas pela configuração do servidor.' :
                (data.dry_run ? 'Dry-run ativo: nenhuma campanha despacha jobs.' :
                (!data.dispatch_enabled ? 'Despacho bloqueado: flags de campanha, operações de impressão e ações operacionais devem estar habilitadas.' : 'Despacho configurado; cada endpoint continua sujeito à allowlist e revalidação.'));
            if (!data.items.length) { list.innerHTML = ''; setState('Nenhuma campanha de impressão cadastrada.');
                if (requestedCampaignId && !requestedCampaignOpened) { requestedCampaignOpened = true; openCampaign(requestedCampaignId); }
                return; }
            setState('');
            list.innerHTML = data.items.map(function (item) {
                var counts = Object.keys(item.summary || {}).map(function (key) { return '<span>' + esc(item.summary[key]) + ' ' + esc(statusLabel(key)) + '</span>'; }).join('');
                var origin = item.origin && item.origin.kind === 'execution_policy'
                    ? 'Política: ' + (item.origin.policy_name || 'sem nome') + ' · revisão ' + item.origin.policy_revision
                    : 'Campanha manual';
                return '<article class="printer-campaign-card"><button type="button" class="printer-campaign-open" data-printer-campaign-open="' + esc(item.id) + '"><strong>' + esc(item.profile.friendly_name) + '</strong><small>' + esc(origin) + '</small><small>' + esc(statusLabel(item.operation)) + ' · ' + esc(statusLabel(item.state)) + ' · ' + esc(item.target_count) + ' endpoints</small><span>' + counts + '</span><time>' + esc(new Date(item.scheduled_at).toLocaleString()) + '</time></button></article>';
            }).join('');
            if (requestedCampaignId && !requestedCampaignOpened) {
                requestedCampaignOpened = true;
                openCampaign(requestedCampaignId);
            }
        }).catch(function (error) { list.innerHTML = ''; setState('Falha ao consultar campanhas: ' + error.message, 'error'); });
    }
    function campaignUrl(base, id) { return base.replace(marker, encodeURIComponent(id)); }
    function drawer(body, title, subtitle) {
        var node = page.querySelector('[data-software-drawer]');
        page.querySelector('[data-software-drawer-kicker]').textContent = 'Campanha de impressão';
        page.querySelector('[data-software-drawer-title]').textContent = title;
        page.querySelector('[data-software-drawer-subtitle]').textContent = subtitle || '';
        page.querySelector('[data-software-drawer-body]').innerHTML = body;
        node.hidden = false; node.setAttribute('aria-hidden', 'false'); node.classList.add('is-open');
        page.querySelector('[data-software-drawer-backdrop]').hidden = false;
        document.body.classList.add('drawer-open');
    }
    function openCampaign(id, detailPage) {
        detailPage = Math.max(1, Number(detailPage) || 1);
        request(campaignUrl(page.dataset.printerCampaignDetailBase, id) + '?page=' + detailPage).then(function (data) {
            var c = data.campaign;
            var actions = '';
            if (page.dataset.canRunPrinterCampaigns === 'true') {
                if (['running', 'scheduled'].indexOf(c.state) >= 0) actions += '<button class="refresh-button" data-campaign-action="pause" data-campaign-id="' + esc(c.id) + '">Pausar</button>';
                if (c.state === 'paused') actions += '<button class="refresh-button" data-campaign-action="resume" data-campaign-id="' + esc(c.id) + '">Retomar</button>';
                if (['running', 'scheduled', 'paused'].indexOf(c.state) >= 0) actions += '<button class="refresh-button" data-campaign-action="cancel" data-campaign-id="' + esc(c.id) + '">Cancelar</button>';
            }
            var rows = data.items.map(function (target) {
                var attempts = target.history.map(function (a) { return '<li>' + esc(a.ordinal) + ': ' + esc(statusLabel(a.outcome)) + ' · ' + esc(a.reason_code ? statusLabel(a.reason_code) : 'sem motivo') + ' · ' + esc(a.created_at) + (a.result ? '<pre>' + esc(JSON.stringify(a.result, null, 2)) + '</pre>' : '') + '</li>'; }).join('');
                var verify = page.dataset.canVerifyPrinterCampaigns === 'true' && ['pending_install', 'pending_remove', 'inconclusive', 'expired'].indexOf(target.state) >= 0
                    ? '<button class="refresh-button" data-campaign-verify="' + esc(target.id) + '" data-campaign-id="' + esc(c.id) + '">Verificar (somente leitura)</button>' : '';
                return '<tr><td data-label="Endpoint">' + esc(target.hostname) + '<small>' + esc(target.machine_id) + '</small></td><td data-label="Estado e motivo">' + esc(statusLabel(target.state)) + '<small>' + esc(statusLabel(target.reason_code)) + '</small></td><td data-label="Execução">' + esc(target.materialized_count || target.attempts) + ' jobs · ' + esc(target.dispatched_attempts) + ' despachados · ' + esc(target.retry_count) + ' novas tentativas</td><td data-label="Histórico"><details><summary>Tentativas</summary><ol>' + (attempts || '<li>Sem tentativas.</li>') + '</ol>' + verify + '</details></td></tr>';
            }).join('');
            var pageCount = Math.max(1, Math.ceil(data.total / data.page_size));
            var originLabel = c.origin && c.origin.kind === 'execution_policy'
                ? 'Política ' + (c.origin.policy_name || 'sem nome') + ' · revisão ' + c.origin.policy_revision
                : 'Campanha manual';
            drawer('<div class="printer-campaign-drawer-actions">' + actions + '</div><p>Origem: <strong>' + esc(originLabel) + '</strong></p><p>Operação: <strong>' + esc(statusLabel(c.operation)) + '</strong> · concorrência ' + esc(c.concurrency_limit) + '</p><div class="printer-campaign-summary">' + Object.keys(c.summary).map(function (k) { return '<span>' + esc(c.summary[k]) + ' ' + esc(statusLabel(k)) + '</span>'; }).join('') + '</div><div class="printer-campaign-table-wrap"><table><thead><tr><th>Endpoint</th><th>Estado e motivo</th><th>Execução</th><th>Histórico</th></tr></thead><tbody>' + rows + '</tbody></table></div><div class="printer-campaign-picker-actions"><button class="refresh-button" type="button" data-campaign-detail-page="' + Math.max(1, detailPage - 1) + '" data-campaign-id="' + esc(c.id) + '" ' + (detailPage <= 1 ? 'disabled' : '') + '>Anterior</button><span>Página ' + detailPage + ' de ' + pageCount + ' · ' + data.total + ' alvos</span><button class="refresh-button" type="button" data-campaign-detail-page="' + Math.min(pageCount, detailPage + 1) + '" data-campaign-id="' + esc(c.id) + '" ' + (detailPage >= pageCount ? 'disabled' : '') + '>Próxima</button></div><p class="printer-campaign-safety-note">Pendente de logon não é sucesso. A verificação executa somente consulta no contexto do serviço e não comprova efetividade na sessão interativa.</p>', c.profile.friendly_name, 'Campanha · ' + statusLabel(c.operation));
        }).catch(function (error) { drawer('<p role="alert">Falha ao carregar campanha: ' + esc(error.message) + '</p>', 'Detalhes indisponíveis', id); });
    }
    root.addEventListener('change', function (event) {
        var input = event.target.closest('[data-campaign-endpoint]');
        if (input) {
            var id = input.dataset.campaignEndpoint;
            if (input.checked) { if (selected.size >= 1000) { input.checked = false; showMessage('O limite de seleção é 1.000 endpoints.', 'error'); return; } selected.set(id, true); }
            else selected.delete(id);
            clearPreflight(); updateSelection();
        }
        if (event.target.matches('[data-campaign-confirm-check]')) root.querySelector('[data-campaign-create]').disabled = !(event.target.checked && form.elements.reason.value.trim());
    });
    root.addEventListener('input', function (event) {
        if (event.target.matches('[data-campaign-reason]')) root.querySelector('[data-campaign-create]').disabled = !(event.target.value.trim() && root.querySelector('[data-campaign-confirm-check]').checked);
        if (event.target.closest('[data-campaign-endpoint-query]')) clearPreflight();
    });
    root.addEventListener('click', function (event) {
        if (event.target.closest('[data-campaign-endpoint-search]')) { endpointPage = 1; loadEndpoints(); }
        if (event.target.closest('[data-campaign-endpoint-prev]') && endpointPage > 1) { endpointPage--; loadEndpoints(); }
        if (event.target.closest('[data-campaign-endpoint-next]') && endpointPage * 50 < endpointTotal) { endpointPage++; loadEndpoints(); }
        if (event.target.closest('[data-printer-campaign-preview]')) runPreview();
        if (event.target.closest('[data-campaign-create]')) createCampaign();
        if (event.target.closest('[data-printer-campaign-refresh]')) loadCampaigns(true);
        var open = event.target.closest('[data-printer-campaign-open]'); if (open) openCampaign(open.dataset.printerCampaignOpen);
        var detailPageButton = event.target.closest('[data-campaign-detail-page]');
        if (detailPageButton && !detailPageButton.disabled) openCampaign(detailPageButton.dataset.campaignId, detailPageButton.dataset.campaignDetailPage);
        var action = event.target.closest('[data-campaign-action]');
        if (action) {
            var reason = window.prompt('Informe o motivo desta alteração:'); if (!reason || !reason.trim()) return;
            var url = campaignUrl(page.dataset.printerCampaignActionBase, action.dataset.campaignId).replace(/\/pause\/$/, '/' + action.dataset.campaignAction + '/');
            request(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({reason: reason.trim()})})
                .then(function () { loadCampaigns(true); openCampaign(action.dataset.campaignId); }).catch(function (error) { window.alert('Ação não concluída: ' + error.message); });
        }
        var verify = event.target.closest('[data-campaign-verify]');
        if (verify) {
            if (!window.confirm('Executar verificação somente leitura para este endpoint? Nenhum estado de impressora será alterado.')) return;
            var url = page.dataset.printerCampaignVerifyBase.replace(marker, encodeURIComponent(verify.dataset.campaignId)).replace('11111111-1111-1111-1111-111111111111', encodeURIComponent(verify.dataset.campaignVerify));
            request(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({request_id: crypto.randomUUID()})})
                .then(function () { openCampaign(verify.dataset.campaignId); }).catch(function (error) { window.alert('Verificação não enfileirada: ' + error.message); });
        }
    });
    if (form) {
        form.addEventListener('input', function (event) {
            if (event.target.matches('[data-campaign-confirm-check], [data-campaign-reason]')) return;
            clearPreflight();
        });
        form.addEventListener('change', function (event) {
            if (event.target.matches('[data-campaign-confirm-check], [data-campaign-reason]')) return;
            clearPreflight();
        });
        if (page.dataset.printerCampaignsEnabled !== 'true') {
            root.querySelector('[data-printer-campaign-preview]').disabled = true;
            root.querySelector('[data-printer-campaign-config]').textContent = 'Campanhas de impressão estão desabilitadas pelo servidor.';
        }
    }
    loadProfiles(); loadEndpoints(); loadCampaigns(true);
}());
