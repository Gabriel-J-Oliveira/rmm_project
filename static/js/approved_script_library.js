(() => {
    'use strict';
    const root = document.querySelector('[data-approved-library]');
    const forms = window.NightOwlApprovedScriptForms;
    if (!root || !forms) return;
    const status = root.querySelector('[data-script-library-status]');
    const list = root.querySelector('[data-script-list]');
    const category = root.querySelector('[data-script-category]');
    const filter = root.querySelector('[data-script-filter]');
    const form = root.querySelector('[data-script-run-form]');
    const field = selector => root.querySelector(selector);
    const scripts = new Map();
    const selectedEndpoints = new Map();
    let offset = 0, historyHasMore = false, endpointTimer;
    const node = (tag, text, cls) => { const item = document.createElement(tag); if (text != null) item.textContent = text; if (cls) item.className = cls; return item; };
    const say = value => { status.textContent = value || ''; };
    const key = script => `${script.script_id}:${script.version}:${script.sha256}`;
    const csrf = () => decodeURIComponent(document.cookie.split('; ').find(value => value.trim().startsWith('csrftoken='))?.trim().slice('csrftoken='.length) || '');
    async function request(url, body, headers = {}) {
        const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(15000),
            ...(body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf(), ...headers}, body: JSON.stringify(body)})});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Falha na solicitação.');
        return data;
    }
    function supported(script) {
        return script.parameter_schema?.type === 'object' && script.parameter_schema.additionalProperties === false &&
            Object.values(script.parameter_schema.properties || {}).every(item => ['string', 'integer', 'boolean', 'enum'].includes(item.type));
    }
    function fillCategory() {
        const values = Array.from(new Set(Array.from(scripts.values(), script => script.category))).sort();
        values.forEach(value => { const option = node('option', value); option.value = value; category.append(option); });
    }
    function renderScripts() {
        list.replaceChildren();
        const query = filter.value.trim().toLocaleLowerCase('pt-BR');
        for (const script of scripts.values()) {
            if (category.value && script.category !== category.value) continue;
            if (query && !`${script.name} ${script.description} ${script.script_id} ${script.category}`.toLocaleLowerCase('pt-BR').includes(query)) continue;
            const entry = node('article', null, 'approved-script-entry');
            const detail = node('div');
            const title = node('strong', script.name);
            const description = node('p', script.description);
            const meta = node('small', `${script.category} · v${script.version} · SHA-256 ${script.sha256} · ${script.effect === 'read_only' ? 'somente leitura' : 'mutável'} · ${script.runtime}`);
            const state = node('small', `Estado: ${script.status}${script.automation_approved ? ' · aprovado para políticas' : ''}`);
            detail.append(title, description, meta, node('br'), state);
            const actions = node('div', null, 'approved-script-entry-actions');
            if (script.status === 'pending' && root.dataset.canApprove === 'true') {
                const reason = node('input'); reason.maxLength = 500; reason.minLength = 8; reason.placeholder = 'Motivo da aprovação'; reason.setAttribute('aria-label', `Motivo para aprovar ${script.name}`);
                const approve = node('button', 'Aprovar'); approve.type = 'button';
                approve.addEventListener('click', () => mutate(script, 'approve', reason, approve));
                actions.append(reason, approve);
            }
            if (script.status === 'approved' && root.dataset.canRevoke === 'true') {
                const reason = node('input'); reason.maxLength = 500; reason.minLength = 8; reason.placeholder = 'Motivo da revogação'; reason.setAttribute('aria-label', `Motivo para revogar ${script.name}`);
                const revoke = node('button', 'Revogar'); revoke.type = 'button';
                revoke.addEventListener('click', () => mutate(script, 'revoke', reason, revoke));
                actions.append(reason, revoke);
            }
            entry.append(detail, actions); list.append(entry);
        }
        if (!list.children.length) list.append(node('p', 'Nenhum script corresponde ao filtro.'));
        if (form) populateChoice();
    }
    async function mutate(script, action, reasonInput, button) {
        const reason = reasonInput.value.trim();
        if (reason.length < 8) { say('Informe o motivo, com pelo menos 8 caracteres.'); reasonInput.focus(); return; }
        button.disabled = true;
        try {
            await request(root.dataset.catalogUrl, {action, script_id: script.script_id, version: script.version, reason});
            say(action === 'approve' ? 'Versão aprovada e auditada.' : 'Versão revogada e auditada.');
            await loadCatalog();
        } catch (error) { say(error.message); button.disabled = false; }
    }
    function populateChoice(selectedKey = '') {
        const select = field('[data-script-choice]');
        const current = selectedKey || select.value;
        select.replaceChildren();
        const prompt = node('option', 'Selecione uma versão aprovada'); prompt.value = ''; select.append(prompt);
        for (const script of scripts.values()) {
            if (script.status !== 'approved' || script.revoked || !supported(script)) continue;
            const option = node('option', `${script.name} · v${script.version}`); option.value = key(script); select.append(option);
        }
        select.value = current;
        renderParameters();
    }
    function selectedScript() { return scripts.get(field('[data-script-choice]').value); }
    function renderParameters() {
        const script = selectedScript();
        const container = field('[data-script-parameter-fields]');
        if (!script) { container.replaceChildren(); return; }
        try { forms.render(container, script.parameter_schema); } catch (_) { container.replaceChildren(node('p', 'Schema não suportado nesta interface.')); }
    }
    function updateEndpointCount() {
        field('[data-script-selection-count]').textContent = `${selectedEndpoints.size} endpoints selecionados`;
    }
    function renderEndpoints(items) {
        const container = field('[data-script-endpoints]');
        container.replaceChildren();
        items.forEach(item => {
            const label = node('label'); const checkbox = node('input'); checkbox.type = 'checkbox'; checkbox.value = item.id;
            checkbox.checked = selectedEndpoints.has(item.id); checkbox.disabled = !checkbox.checked && selectedEndpoints.size >= 50;
            checkbox.addEventListener('change', () => {
                if (checkbox.checked) selectedEndpoints.set(item.id, item); else selectedEndpoints.delete(item.id);
                updateEndpointCount();
                renderEndpoints(items);
            });
            label.append(checkbox, node('span', `${item.hostname}${item.domain ? ' · ' + item.domain : ''} · ${item.status}`));
            container.append(label);
        });
    }
    async function searchEndpoints() {
        const query = field('[data-script-endpoint-search]').value.trim();
        if (query.length < 2) { field('[data-script-endpoints]').replaceChildren(); return; }
        try {
            const data = await request(root.dataset.endpointsUrl + '?q=' + encodeURIComponent(query));
            data.endpoints.forEach(item => { if (selectedEndpoints.has(item.id)) selectedEndpoints.set(item.id, item); });
            renderEndpoints(data.endpoints);
        } catch (error) { say(error.message); }
    }
    async function loadCatalog() {
        try {
            const data = await request(root.dataset.catalogUrl);
            scripts.clear(); data.scripts.forEach(script => scripts.set(key(script), script));
            category.replaceChildren(node('option', 'Todas')); category.options[0].value = '';
            fillCategory(); renderScripts();
        } catch (error) { say(error.message); }
    }
    function appendHistory(row) {
        const body = field('[data-script-history]');
        const tr = document.createElement('tr');
        const date = row.created_at ? new Date(row.created_at).toLocaleString('pt-BR') : '--';
        [date, row.endpoint, `${row.script_id} v${row.script_version}`, row.status,
            row.duration_seconds == null ? '--' : `${row.duration_seconds}s`].forEach(value => tr.append(node('td', String(value || '--'))));
        const result = node('td');
        if (row.diagnostic) { const pre = node('pre', JSON.stringify(row.diagnostic, null, 2)); result.append(pre); }
        else result.textContent = '--';
        tr.append(result); body.append(tr);
    }
    async function loadHistory(reset = false) {
        if (reset) { offset = 0; field('[data-script-history]').replaceChildren(); }
        const data = await request(`${root.dataset.historyUrl}?limit=30&offset=${offset}`);
        data.results.forEach(appendHistory); offset += data.results.length; historyHasMore = data.has_more;
        field('[data-script-history-more]').hidden = !historyHasMore;
    }
    form?.addEventListener('submit', async event => {
        event.preventDefault();
        const script = selectedScript();
        if (!script || !selectedEndpoints.size) { say('Selecione uma versão aprovada e ao menos um endpoint.'); return; }
        const parametersNode = field('[data-script-parameter-fields]');
        if (!parametersNode.querySelectorAll('input:invalid,select:invalid').length) {
            const button = form.querySelector('button[type="submit"]'); button.disabled = true; say('Criando jobs autorizados...');
            try {
                const result = await request(root.dataset.executeUrl, {
                    endpoint_ids: Array.from(selectedEndpoints.keys()),
                    script: {script_id: script.script_id, script_version: script.version, sha256: script.sha256,
                        parameters: forms.read(parametersNode, script.parameter_schema)}
                }, {'Idempotency-Key': crypto.randomUUID().replaceAll('-', '')});
                say(`${result.jobs.length} job(s) criados. Acompanhe cada resultado em Tarefas e no histórico.`);
                await loadHistory(true);
            } catch (error) { say(error.message); }
            finally { button.disabled = false; }
        } else say('Revise os parâmetros do script.');
    });
    field('[data-script-choice]')?.addEventListener('change', renderParameters);
    filter.addEventListener('input', renderScripts); category.addEventListener('change', renderScripts);
    field('[data-script-endpoint-search]')?.addEventListener('input', () => { clearTimeout(endpointTimer); endpointTimer = setTimeout(searchEndpoints, 250); });
    field('[data-script-history-refresh]').addEventListener('click', () => loadHistory(true).catch(error => say(error.message)));
    field('[data-script-history-more]').addEventListener('click', () => loadHistory().catch(error => say(error.message)));
    root.querySelector('[data-script-library-refresh]').addEventListener('click', () => { loadCatalog(); loadHistory(true).catch(error => say(error.message)); });
    loadCatalog(); loadHistory(true).catch(error => say(error.message));
})();
