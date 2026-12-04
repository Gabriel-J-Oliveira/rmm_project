(function () {
    'use strict';

    const root = document.querySelector('[data-execution-policy-root]');
    if (!root) return;

    const form = root.querySelector('[data-policy-form]');
    const field = name => form.elements.namedItem(name);
    const message = root.querySelector('[data-policy-message]');
    const actionSelect = root.querySelector('[data-policy-action]');
    const actionFields = root.querySelector('[data-policy-action-fields]');
    const nativeForm = window.NightOwlNativeActionForm;
    const actions = new Map();
    const signals = new Map();
    const targets = new Map();
    let scopeCatalog = null;
    const scopeSelectors = ['include-domains', 'include-ous', 'include-groups',
        'exclude-domains', 'exclude-ous', 'exclude-groups'];
    let printerProfiles = [];
    let approvedScripts = [];
    let selected = new Set();
    let policyPage = 1;
    let historyPage = 1;
    let historyPolicyId = '';
    let latestPage = 1;
    let latestHistoryPage = 1;
    let busy = false;
    let refreshing = false;
    let targetSearchTimer;

    const stateLabels = {
        active: 'Ativa', paused: 'Pausada', finished: 'Encerrada', cancelled: 'Cancelada',
        enqueued: 'Job em fila', queued: 'Em fila', sent: 'Entregue', running: 'Em execução',
        completed: 'Concluída', failed: 'Falhou', skipped: 'Ignorada', expired: 'Expirada',
        blocked: 'Bloqueada', waiting_condition: 'Aguardando condição', waiting_online: 'Aguardando endpoint',
        eligible: 'Elegível', ignored: 'Ignorada', excluded: 'Excluída', campaign_enqueued: 'Campanha de impressão enfileirada',
        met: 'Atendida', not_met: 'Não atendida', indeterminate: 'Indeterminada'
    };
    const reasonLabels = {
        condition_not_met: 'Condição não atendida', condition_indeterminate: 'Sinal ausente ou desatualizado',
        condition_window_expired: 'Janela encerrada', endpoint_offline: 'Endpoint offline',
        endpoint_not_found: 'Endpoint não encontrado', overlap_blocked: 'Outro job está ativo',
        jobs_v2_capability_unconfirmed: 'Protocolo v2 não confirmado', endpoint_identity_unavailable: 'Identidade indisponível',
        endpoint_identity_changed: 'Identidade alterada', action_permission_required: 'Permissão da ação ausente',
        action_capability_unconfirmed: 'Capability da ação não confirmada', concurrency_limit: 'Limite de concorrência',
        definition_cancelled: 'Política cancelada', policy_not_active: 'Política não está ativa', window_elapsed: 'Janela encerrada'
    };
    const comparators = {eq: 'igual a', ne: 'diferente de', gt: 'maior que', gte: 'maior ou igual',
        lt: 'menor que', lte: 'menor ou igual'};

    function el(tag, text) {
        const item = document.createElement(tag);
        if (text != null) item.textContent = String(text);
        return item;
    }
    function say(value) { message.textContent = reasonLabels[value] || value || ''; }
    function prettyDate(value, zone) {
        if (!value) return '--';
        const date = new Date(value);
        return Number.isNaN(date.getTime()) ? '--' : date.toLocaleString('pt-BR', {timeZone: zone || 'UTC'});
    }
    function csrf() { return field('csrfmiddlewaretoken').value; }
    async function request(url, body) {
        const response = await fetch(url, {
            credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(15000),
            ...(body === undefined ? {} : {method: 'POST', headers: {
                'Content-Type': 'application/json', 'X-CSRFToken': csrf()
            }, body: JSON.stringify(body)})
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Falha na solicitação.');
        return data;
    }
    function appendOption(select, value, label) {
        const option = el('option', label);
        option.value = value;
        select.append(option);
    }
    function localInputValue(value) {
        if (!value) return '';
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return '';
        const parts = new Intl.DateTimeFormat('sv-SE', {timeZone: field('timezone').value || 'America/Sao_Paulo',
            year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}).format(date);
        return parts.replace(' ', 'T');
    }
    function syncScopeOptions() {
        const select = field('endpoint_ids');
        const query = root.querySelector('[data-policy-search]').value.trim().toLocaleLowerCase();
        select.replaceChildren();
        targets.forEach((target, id) => {
            if (!selected.has(id) && query && !(target.hostname + ' ' + target.domain).toLocaleLowerCase().includes(query)) return;
            const option = el('option', target.hostname + (target.domain ? ' / ' + target.domain : ''));
            option.value = id;
            option.selected = selected.has(id);
            select.append(option);
        });
        root.querySelector('[data-policy-selected]').textContent = selected.size + ' / ' +
            (actionSelect.value === 'printer_operation_campaign' ? '1000' : '5000');
    }
    function selectedValues(select) { return Array.from(select.selectedOptions, option => option.value); }
    function readScopeSelector(side) {
        const groups = selectedValues(root.querySelector('[data-scope-groups="' + side + '"]')).map(value => {
            const [object_guid, object_sid] = value.split('|'); return {object_guid, object_sid};
        });
        return {domains: selectedValues(root.querySelector('[data-scope-domains="' + side + '"]')),
            ous: selectedValues(root.querySelector('[data-scope-ous="' + side + '"]')), groups,
            include_sub_ous: root.querySelector('[data-scope-sub-ous="' + side + '"]').checked,
            include_nested_groups: root.querySelector('[data-scope-nested-groups="' + side + '"]').checked,
            endpoint_ids: side === 'include' ? Array.from(selected) :
                selectedValues(root.querySelector('[data-scope-endpoint-exclusions]'))};
    }
    function writeScopeSelector(side, value) {
        const source = value || {domains: [], ous: [], groups: [], endpoint_ids: []};
        const groups = (source.groups || []).map(item => item.object_guid + '|' + item.object_sid);
        [[root.querySelector('[data-scope-domains="' + side + '"]'), source.domains || []],
         [root.querySelector('[data-scope-ous="' + side + '"]'), source.ous || []],
         [root.querySelector('[data-scope-groups="' + side + '"]'), groups]]
            .forEach(([select, values]) => {
                values.forEach(item => {
                    if (!Array.from(select.options).some(option => option.value === item)) appendOption(select, item, item);
                });
                Array.from(select.options).forEach(option => { option.selected = values.includes(option.value); });
            });
        root.querySelector('[data-scope-sub-ous="' + side + '"]').checked = source.include_sub_ous === true;
        root.querySelector('[data-scope-nested-groups="' + side + '"]').checked = source.include_nested_groups === true;
        if (side === 'exclude') {
            const excluded = new Set(source.endpoint_ids || []);
            const select = root.querySelector('[data-scope-endpoint-exclusions]');
            excluded.forEach(id => {
                if (!Array.from(select.options).some(option => option.value === id)) appendOption(select, id, id);
            });
            Array.from(select.options).forEach(option => { option.selected = excluded.has(option.value); });
        }
    }
    function populateScopeCatalog(data) {
        scopeCatalog = data;
        const fill = (selector, items, valueOf, labelOf) => {
            const select = root.querySelector(selector); select.replaceChildren();
            items.forEach(item => appendOption(select, valueOf(item), labelOf(item)));
            select.disabled = false;
        };
        scopeSelectors.forEach(key => {
            const [side, kind] = key.split('-');
            const selector = kind === 'domains' ? '[data-scope-domains="' + side + '"]' :
                kind === 'ous' ? '[data-scope-ous="' + side + '"]' : '[data-scope-groups="' + side + '"]';
            const items = kind === 'domains' ? data.domains : kind === 'ous' ? data.ous : data.groups;
            fill(selector, items || [], item => kind === 'groups' ? item.object_guid + '|' + item.object_sid : item,
                item => kind === 'groups' ? item.object_guid + ' · ' + item.object_sid : item);
        });
        const exclusions = root.querySelector('[data-scope-endpoint-exclusions]'); exclusions.replaceChildren();
        targets.forEach(item => appendOption(exclusions, item.id, item.hostname + (item.domain ? ' / ' + item.domain : '')));
        exclusions.disabled = false;
        const computers = root.querySelector('[data-scope-binding-computer]'); computers.replaceChildren();
        data.computers.forEach(item => appendOption(computers, item.object_guid + '|' + item.object_sid,
            (item.fqdn || item.hostname || item.object_guid) + ' · ' + item.object_sid + (item.endpoint_id ? ' · vinculado' : ' · sem vínculo')));
        const endpointSelect = root.querySelector('[data-scope-binding-endpoint]'); endpointSelect.replaceChildren();
        targets.forEach(item => appendOption(endpointSelect, item.id, item.hostname + ' / ' + item.machine_id));
        root.querySelector('[data-scope-bind]').disabled = !data.can_manage_bindings;
        root.querySelector('[data-scope-unbind]').disabled = !data.can_manage_bindings;
        root.querySelector('.ad-scope-binding').hidden = !data.can_manage_bindings;
        root.querySelector('[data-ad-scope-status]').textContent = 'Snapshot completo ' + prettyDate(data.synchronized_at) +
            ' · válido até ' + prettyDate(data.expires_at) + ' · ' + data.computers.length + ' computadores.';
    }
    async function refreshScopeCatalog() {
        try { populateScopeCatalog(await request(root.dataset.scopeCatalogUrl)); }
        catch (error) {
            root.querySelector('[data-ad-scope-status]').textContent = 'Escopo AD indisponível: ' + error.message +
                '. Inclusões e exclusões AD ficam bloqueadas até existir snapshot completo e válido; sincronização pelo comando oficial.';
            root.querySelector('.ad-scope-binding').hidden = true;
            scopeSelectors.forEach(key => {
                const [side, kind] = key.split('-');
                root.querySelector(kind === 'domains' ? '[data-scope-domains="' + side + '"]' :
                    kind === 'ous' ? '[data-scope-ous="' + side + '"]' : '[data-scope-groups="' + side + '"]').disabled = true;
            });
        }
    }
    async function searchTargets() {
        const query = root.querySelector('[data-policy-search]').value.trim();
        if (!query) { syncScopeOptions(); return; }
        try {
            const response = await request(root.dataset.targetsUrl + '?q=' + encodeURIComponent(query));
            const selectedTargets = Array.from(selected, id => [id, targets.get(id)]).filter(([, target]) => target);
            targets.clear();
            selectedTargets.forEach(([id, target]) => targets.set(id, target));
            response.endpoints.forEach(target => targets.set(target.id, target));
            syncScopeOptions();
        } catch (error) { say(error.message); }
    }
    function renderAction(actionId, values) {
        const action = actions.get(actionId);
        values = values || {};
        actionFields.replaceChildren();
        if (actionId === 'printer_operation_campaign') {
            const profileLabel = el('label', 'Perfil de impressão aprovado');
            const profile = el('select'); profile.name = 'printer_profile_id'; profile.required = true;
            appendOption(profile, '', 'Selecione uma revisão aprovada');
            printerProfiles.filter(item => item.status === 'approved' && item.current
                    && item.current.status === 'approved' && item.current.is_current)
                .forEach(item => {
                    const option = el('option', item.friendly_name + ' / r' + item.current.revision);
                    option.value = item.id; option.dataset.revision = String(item.current.revision); profile.append(option);
                });
            profile.value = values.profile_id || '';
            profileLabel.append(profile);
            const operationLabel = el('label', 'Operação');
            const operation = el('select'); operation.name = 'printer_operation';
            [['install', 'Instalação'], ['update', 'Atualização'], ['repair', 'Reparo'], ['remove', 'Remoção']]
                .forEach(([value, label]) => appendOption(operation, value, label));
            operation.value = values.operation || 'install'; operationLabel.append(operation);
            const revision = el('input'); revision.type = 'hidden'; revision.name = 'printer_profile_revision';
            revision.value = values.profile_revision || '';
            const syncRevision = () => { revision.value = profile.selectedOptions[0]?.dataset.revision || ''; };
            profile.addEventListener('change', syncRevision);
            if (profile.value && !revision.value) syncRevision();
            actionFields.append(profileLabel, operationLabel, revision,
                el('p', 'A aprovação da política autoriza ocorrências futuras. O despacho ainda revalida perfil, identidade, condições, permissões e capabilities; ele usa as campanhas existentes de impressão.'));
            if (!printerProfiles.some(item => item.status === 'approved' && item.current
                    && item.current.status === 'approved' && item.current.is_current)) {
                actionFields.append(el('p', 'Não há revisões de perfil aprovadas disponíveis.'));
            }
        } else if (actionId === 'run_approved_script') {
            renderApprovedScriptAction(values);
        } else if (action && nativeForm) nativeForm.render(actionFields, action.parameter_schema, values);
        root.querySelector('[data-policy-action-description]').textContent = action ? action.description : '';
    }
    function renderApprovedScriptAction(values) {
        const choice = el('label', 'Script de leitura aprovado para políticas');
        const select = el('select'); select.name = 'approved_script_key'; select.required = true;
        appendOption(select, '', 'Selecione uma versão aprovada');
        const usable = approvedScripts.filter(script => script.status === 'approved' && script.automation_approved &&
            script.effect === 'read_only' && script.revoked !== true);
        usable.forEach(script => appendOption(select, `${script.script_id}:${script.version}:${script.sha256}`,
            `${script.name} · v${script.version}`));
        const current = values || {};
        const reference = current.script_id ? `${current.script_id}:${current.script_version}:${current.sha256}` : '';
        select.value = reference;
        choice.append(select);
        const parameterFields = el('div'); parameterFields.dataset.approvedScriptPolicyParameters = 'true';
        const renderParameters = () => {
            const script = usable.find(item => `${item.script_id}:${item.version}:${item.sha256}` === select.value);
            if (!script || !window.NightOwlApprovedScriptForms) { parameterFields.replaceChildren(); return; }
            try { window.NightOwlApprovedScriptForms.render(parameterFields, script.parameter_schema, current.parameters || {}); }
            catch (_) { parameterFields.replaceChildren(el('p', 'Schema de script não suportado no editor.')); }
        };
        select.addEventListener('change', renderParameters);
        renderParameters();
        actionFields.append(choice, parameterFields);
        if (!usable.length) actionFields.append(el('p', 'Nenhuma versão somente leitura aprovada para execução recorrente.'));
    }
    function conditionInput(signal, currentValue) {
        let input;
        if (signal.type === 'boolean') {
            input = el('select');
            appendOption(input, 'true', 'Sim');
            appendOption(input, 'false', 'Não');
            input.value = String(currentValue === undefined ? true : currentValue);
        } else {
            input = el('input');
            input.type = 'number';
            input.min = signal.minimum;
            input.max = signal.maximum;
            input.step = 'any';
            input.value = currentValue === undefined ? '' : currentValue;
            input.required = true;
        }
        input.dataset.conditionValue = 'true';
        return input;
    }
    function addCondition(rule) {
        const row = el('div');
        row.className = 'policy-condition-row';
        const signalSelect = el('select');
        signalSelect.setAttribute('aria-label', 'Sinal');
        signals.forEach(signal => appendOption(signalSelect, signal.id, signal.label + (signal.unit ? ' (' + signal.unit + ')' : '')));
        signalSelect.value = rule && rule.signal || (signals.keys().next().value || '');
        const comparatorSelect = el('select');
        comparatorSelect.setAttribute('aria-label', 'Comparador');
        const valueSlot = el('div');
        valueSlot.className = 'policy-condition-value';
        let initialRule = rule;
        let currentSignal = signalSelect.value;
        const remove = el('button');
        remove.type = 'button';
        remove.className = 'automation-icon-button';
        remove.title = 'Remover condição';
        remove.setAttribute('aria-label', 'Remover condição');
        const icon = el('i'); icon.dataset.lucide = 'trash-2'; remove.append(icon);
        remove.addEventListener('click', () => row.remove());
        function update() {
            const signal = signals.get(signalSelect.value);
            comparatorSelect.replaceChildren();
            (signal ? signal.comparators : []).forEach(value => appendOption(comparatorSelect, value, comparators[value] || value));
            const old = row.querySelector('[data-condition-value]');
            const sameSignal = old && currentSignal === signalSelect.value;
            const value = initialRule && initialRule.signal === signalSelect.value
                ? initialRule.value : (sameSignal ? old.value : undefined);
            const input = conditionInput(signal || {type: 'number', minimum: 0, maximum: 100}, value);
            valueSlot.replaceChildren(input);
            if (initialRule && initialRule.signal === signalSelect.value) comparatorSelect.value = initialRule.comparator;
            else if (sameSignal) comparatorSelect.value = row.children[1].value;
            initialRule = null;
            currentSignal = signalSelect.value;
        }
        signalSelect.addEventListener('change', update);
        row.append(signalSelect, comparatorSelect, valueSlot, remove);
        root.querySelector('[data-policy-conditions]').append(row);
        update();
    }
    function readConditions() {
        const rules = [];
        root.querySelectorAll('.policy-condition-row').forEach(row => {
            const signal = row.children[0].value;
            const comparator = row.children[1].value;
            const input = row.querySelector('[data-condition-value]');
            const actual = signals.get(signal);
            if (!actual || !input || input.value === '') throw new Error('Complete as condições adicionadas.');
            let value = actual.type === 'boolean' ? input.value === 'true' : Number(input.value);
            if (actual.type === 'number' && (!Number.isFinite(value) || value < actual.minimum || value > actual.maximum)) {
                throw new Error('O valor está fora dos limites do sinal.');
            }
            rules.push({signal, comparator, value});
        });
        if (rules.length > 12) throw new Error('O limite é de 12 condições.');
        return {operator: field('condition_operator').value, rules};
    }
    function makePayload() {
        const action = actions.get(actionSelect.value);
        if (!action) throw new Error('Selecione uma ação disponível.');
        const include = readScopeSelector('include');
        const exclude = readScopeSelector('exclude');
        const hasAdSelectors = ['domains', 'ous', 'groups'].some(key => include[key].length || exclude[key].length);
        const useScopeSpec = hasAdSelectors || exclude.endpoint_ids.length > 0;
        const targetLimit = action.id === 'printer_operation_campaign' ? 1000 : (useScopeSpec ? 5000 : 50);
        if ((!selected.size && !include.domains.length && !include.ous.length && !include.groups.length)
                || selected.size > targetLimit) {
            throw new Error('Selecione endpoints manuais ou ao menos um seletor de inclusão AD.');
        }
        let parameters;
        if (action.id === 'printer_operation_campaign') {
            const profile = field('printer_profile_id');
            const profileRevision = Number(field('printer_profile_revision').value);
            if (!profile.value || !Number.isInteger(profileRevision) || profileRevision < 1) {
                throw new Error('Selecione um perfil e uma revisão aprovados.');
            }
            parameters = {profile_id: profile.value, profile_revision: profileRevision,
                operation: field('printer_operation').value};
        } else if (action.id === 'run_approved_script') {
            const select = actionFields.querySelector('[name="approved_script_key"]');
            const script = approvedScripts.find(item => `${item.script_id}:${item.version}:${item.sha256}` === select?.value);
            if (!script || script.status !== 'approved' || !script.automation_approved || script.effect !== 'read_only')
                throw new Error('Selecione uma versão de leitura aprovada para políticas.');
            const paramsNode = actionFields.querySelector('[data-approved-script-policy-parameters]');
            parameters = {script_id: script.script_id, script_version: script.version, sha256: script.sha256,
                parameters: window.NightOwlApprovedScriptForms.read(paramsNode, script.parameter_schema)};
        } else parameters = nativeForm.read(actionFields, action.parameter_schema);
        const trigger = field('trigger').value;
        const data = {
            name: field('name').value.trim(), description: field('description').value,
            action_id: action.id, action_version: action.version, parameters,
            endpoint_ids: Array.from(selected), trigger,
            timezone: field('timezone').value.trim(), window_seconds: Number(field('window_seconds').value),
            concurrency_limit: Number(field('concurrency_limit').value), offline_policy: field('offline_policy').value,
            condition_handling: field('condition_handling').value, conditions: readConditions()
        };
        if (useScopeSpec) data.scope_spec = {include, exclude};
        if (trigger === 'recurring') {
            const kind = field('schedule_kind').value;
            data.schedule = {kind};
            if (kind === 'weekly') data.schedule.weekdays = Array.from(form.querySelectorAll('[name="schedule_weekday"]:checked'), item => Number(item.value));
            if (kind === 'monthly') data.schedule.monthday = Number(field('schedule_monthday').value);
            if (kind === 'interval') data.schedule.minutes = Number(field('schedule_minutes').value);
            data.starts_at = field('starts_at').value;
            data.ends_at = field('ends_at').value || null;
        }
        if (field('id').value) data.revision = Number(field('revision').value);
        return data;
    }
    function toggleSchedule() {
        const recurring = field('trigger').value === 'recurring';
        root.querySelector('[data-policy-schedule]').hidden = !recurring;
        root.querySelector('[data-policy-start]').closest('label').hidden = !recurring;
        field('starts_at').required = recurring;
        root.querySelector('[data-policy-weekdays]').hidden = !recurring || field('schedule_kind').value !== 'weekly';
        root.querySelector('[data-policy-monthday]').hidden = !recurring || field('schedule_kind').value !== 'monthly';
        root.querySelector('[data-policy-interval]').hidden = !recurring || field('schedule_kind').value !== 'interval';
    }
    function messageCell(row, text, span) {
        const cell = el('td', text); cell.colSpan = span; row.append(cell); return row;
    }
    function renderPolicyRows(data) {
        const body = root.querySelector('[data-policy-list]');
        body.replaceChildren();
        data.policies.forEach(policy => {
            const row = el('tr');
            const title = el('td'); title.append(el('strong', policy.name + ' / r' + policy.revision), el('small', (actions.get(policy.action_id)?.name || policy.action_id) + ' v' + policy.action_version));
            const state = el('td', stateLabels[policy.state] || policy.state);
            const scope = el('td', (policy.trigger === 'manual' ? 'Manual' : 'Recorrente') + ' / ' +
                (policy.scope_spec ? 'escopo dinâmico AD; ' : '') + policy.endpoint_ids.length + ' endpoint(s) no snapshot');
            const next = el('td', prettyDate(policy.next_due_at, policy.timezone));
            const hash = el('td'); hash.append(el('code', policy.snapshot_sha256.slice(0, 12)), el('small', 'Revisão ' + policy.revision));
            const controls = el('td'); controls.className = 'automation-row-actions';
            const iconButton = (label, iconName, callback) => {
                const button = el('button'); button.type = 'button'; button.className = 'automation-icon-button';
                button.title = label; button.setAttribute('aria-label', label);
                const glyph = el('i'); glyph.dataset.lucide = iconName; button.append(glyph); button.addEventListener('click', callback); return button;
            };
            controls.append(iconButton('Editar revisão', 'pencil', () => editPolicy(policy)));
            if (policy.state === 'active' || policy.state === 'paused') {
                controls.append(iconButton(policy.state === 'active' ? 'Pausar política' : 'Retomar política', policy.state === 'active' ? 'pause' : 'play', () => control(policy, policy.state === 'active' ? 'pause' : 'resume')));
                controls.append(iconButton('Cancelar política', 'ban', () => {
                    if (window.confirm('Cancelar a política “' + policy.name + '”? Jobs já entregues não serão revertidos.')) control(policy, 'cancel');
                }));
            }
            controls.append(iconButton('Ver execuções', 'history', () => { historyPolicyId = policy.id; historyPage = 1; refresh(); }));
            controls.append(iconButton('Ver revisões e snapshot', 'file-clock', () => showPolicyDetail(policy.id)));
            if (policy.trigger === 'manual' && policy.state === 'active') controls.append(iconButton('Executar política manual', 'play-circle', () => runPolicy(policy)));
            row.append(title, state, scope, next, hash, controls); body.append(row);
        });
        if (!body.children.length) messageCell(el('tr'), 'Nenhuma política inteligente cadastrada.', 6);
        root.querySelector('[data-policy-scheduler]').textContent = data.scheduler_enabled ? 'Scheduler compartilhado habilitado' : 'Scheduler compartilhado desabilitado';
        root.querySelector('[data-policy-page]').textContent = 'Página ' + data.pagination.page + ' de ' + Math.max(1, Math.ceil(data.pagination.total / data.pagination.page_size));
        root.querySelector('[data-policy-prev]').disabled = !data.pagination.has_previous;
        root.querySelector('[data-policy-next]').disabled = !data.pagination.has_next;
    }
    function renderHistory(data) {
        const body = root.querySelector('[data-policy-history]'); body.replaceChildren();
        data.history.forEach(item => {
            const row = el('tr');
            row.append(el('td', item.policy_name + ' / r' + item.revision), el('td', item.hostname));
            row.append(el('td', prettyDate(item.scheduled_for, item.timezone) + ' / até ' + prettyDate(item.expires_at, item.timezone)));
            const state = el('td'); state.append(el('span', stateLabels[item.status] || item.status));
            if (item.reason) state.append(el('small', reasonLabels[item.reason] || item.reason));
            const detail = el('td');
            if (item.job_id) {
                const link = el('a', 'Job ' + item.job_id.slice(0, 8)); link.href = '/jobs/?tab=jobs&job=' + encodeURIComponent(item.job_id); detail.append(link);
            } else detail.append(el('span', 'Sem job materializado'));
            if (item.printer_campaign) {
                const link = el('a', 'Campanha · ' + (stateLabels[item.printer_campaign.state] || item.printer_campaign.state));
                link.href = root.dataset.printerCampaignUrl + '&campaign=' + encodeURIComponent(item.printer_campaign.campaign_id);
                detail.append(link);
                detail.append(el('small', item.printer_campaign.attempts + ' tentativa(s); ' +
                    (reasonLabels[item.printer_campaign.reason] || item.printer_campaign.reason || 'sem motivo')));
            }
            const evaluation = item.evaluation || {};
            if (evaluation.state) detail.append(el('small', 'Condições: ' + (stateLabels[evaluation.state] || evaluation.state)));
            const history = item.evaluation_history || [];
            if (history.length) {
                const details = el('details'); const summary = el('summary', 'Avaliações (' + history.length + ')');
                const list = el('ul'); history.forEach(entry => list.append(el('li', prettyDate(entry.evaluated_at) + ' / ' + (stateLabels[entry.state] || entry.state) + ' / ' + (reasonLabels[entry.reason] || entry.reason || 'sem motivo'))));
                details.append(summary, list); detail.append(details);
            }
            row.append(state, detail); body.append(row);
        });
        if (!body.children.length) messageCell(el('tr'), 'Nenhuma ocorrência registrada.', 5);
        root.querySelector('[data-policy-history-page]').textContent = 'Página ' + data.history_pagination.page + ' de ' + Math.max(1, Math.ceil(data.history_pagination.total / data.history_pagination.page_size));
        root.querySelector('[data-policy-history-prev]').disabled = !data.history_pagination.has_previous;
        root.querySelector('[data-policy-history-next]').disabled = !data.history_pagination.has_next;
        root.querySelector('[data-policy-history-label]').textContent = historyPolicyId ? 'Histórico filtrado por política' : 'Todas as políticas';
    }
    async function refresh() {
        if (refreshing) return;
        refreshing = true;
        try {
            const query = new URLSearchParams({page: String(policyPage), page_size: '25', history_page: String(historyPage), history_page_size: '25'});
            const url = root.dataset.policiesUrl + (historyPolicyId ? historyPolicyId + '/' : '') + '?' + query;
            const data = await request(url);
            latestPage = data.pagination.page; latestHistoryPage = data.history_pagination.page;
            renderPolicyRows(data); renderHistory(data);
            if (window.lucide) window.lucide.createIcons();
        } catch (error) { say(error.message); }
        finally { refreshing = false; }
    }
    async function perform(callback) {
        if (busy) return;
        busy = true;
        try { await callback(); say('Operação registrada.'); await refresh(); }
        catch (error) { say(error.message); }
        finally { busy = false; }
    }
    async function control(policy, action) {
        await perform(() => request(root.dataset.policiesUrl + policy.id + '/', {action, revision: policy.revision}));
    }
    async function runPolicy(policy) {
        if (!window.confirm('Criar uma ocorrência manual para os endpoints selecionados em “' + policy.name + '”? A elegibilidade será revalidada pelo runner.')) return;
        await perform(() => request(root.dataset.policiesUrl + policy.id + '/run/', {revision: policy.revision, request_id: crypto.randomUUID()}));
    }
    async function editPolicy(policy) {
        await perform(async () => {
            const detail = await request(root.dataset.policiesUrl + policy.id + '/');
            const item = detail.policies[0];
            field('id').value = item.id; field('revision').value = item.revision;
            field('name').value = item.name; field('description').value = item.description || '';
            actionSelect.value = item.action_id; renderAction(item.action_id, item.parameters);
            field('trigger').value = item.trigger; field('timezone').value = item.timezone;
            field('schedule_kind').value = item.schedule.kind;
            field('schedule_minutes').value = item.schedule.minutes || 60;
            field('schedule_monthday').value = item.schedule.monthday || 1;
            form.querySelectorAll('[name="schedule_weekday"]').forEach(node => { node.checked = (item.schedule.weekdays || []).includes(Number(node.value)); });
            field('starts_at').value = localInputValue(item.starts_at); field('ends_at').value = localInputValue(item.ends_at);
            field('window_seconds').value = item.window_seconds; field('concurrency_limit').value = item.concurrency_limit;
            field('offline_policy').value = item.offline_policy; field('condition_handling').value = item.condition_handling;
            field('condition_operator').value = item.conditions.operator;
            root.querySelector('[data-policy-conditions]').replaceChildren(); item.conditions.rules.forEach(addCondition);
            selected = new Set(item.scope_spec ? item.scope_spec.include.endpoint_ids : item.endpoint_ids);
            syncScopeOptions();
            writeScopeSelector('include', item.scope_spec && item.scope_spec.include);
            writeScopeSelector('exclude', item.scope_spec && item.scope_spec.exclude);
            toggleSchedule();
            root.querySelector('[data-policy-save-label]').textContent = 'Salvar nova revisão';
            form.scrollIntoView({behavior: 'smooth', block: 'start'});
        });
    }
    async function showPolicyDetail(policyId) {
        try {
            const data = await request(root.dataset.policiesUrl + policyId + '/?page=1&page_size=1&history_page=1&history_page_size=25');
            const policy = data.policies[0];
            const dialog = root.querySelector('[data-policy-detail-dialog]');
            const body = root.querySelector('[data-policy-detail-body]');
            body.replaceChildren();
            root.querySelector('[data-policy-detail-title]').textContent = policy.name + ' / revisões';
            const intro = el('p', 'Cada ocorrência mantém o snapshot da revisão usado para sua autorização.');
            body.append(intro);
            data.revisions.forEach(revision => {
                const section = el('section');
                section.append(el('h4', 'Revisão ' + revision.revision + ' · ' + prettyDate(revision.created_at)));
                section.append(el('p', 'Ação: ' + revision.action_id + ' v' + revision.action_version +
                    ' · Criada por: ' + (revision.created_by || 'sistema')));
                section.append(el('code', 'SHA-256 ' + revision.snapshot_sha256));
                const pre = el('pre', JSON.stringify({parameters: revision.parameters, scope: revision.scope,
                    trigger: revision.trigger, schedule: revision.schedule, timezone: revision.timezone,
                    starts_at: revision.starts_at, ends_at: revision.ends_at, window_seconds: revision.window_seconds,
                    conditions: revision.conditions, concurrency_limit: revision.concurrency_limit,
                    offline_policy: revision.offline_policy, condition_handling: revision.condition_handling}, null, 2));
                section.append(pre); body.append(section);
            });
            if (!data.revisions.length) body.append(el('p', 'Nenhuma revisão encontrada.'));
            dialog.showModal();
            if (window.lucide) window.lucide.createIcons();
        } catch (error) { say(error.message); }
    }
    async function preview() {
        try {
            const policy = makePayload(); delete policy.id; delete policy.revision;
            const data = await request(root.dataset.previewUrl, {action: 'preview', policy});
            const panel = root.querySelector('[data-policy-preview-panel]');
            const body = root.querySelector('[data-policy-preview-rows]'); body.replaceChildren();
            root.querySelector('[data-policy-preview-summary]').textContent = Object.entries(data.summary).map(([key, value]) => (stateLabels[key] || key) + ': ' + value).join(' · ');
            data.endpoints.forEach(item => {
                const row = el('tr'); row.append(el('td', item.hostname || item.endpoint_id), el('td', stateLabels[item.state] || item.state), el('td', reasonLabels[item.reason] || item.reason || '—'));
                const evaluation = el('td');
                if (item.condition) {
                    evaluation.append(el('span', stateLabels[item.condition.state] || item.condition.state));
                    (item.condition.rules || []).forEach(rule => evaluation.append(el('small', rule.signal + ': ' + (stateLabels[rule.state] || rule.state) + (rule.reason ? ' / ' + rule.reason : ''))));
                } else evaluation.textContent = '—';
                row.append(evaluation); body.append(row);
            });
            panel.hidden = false;
        } catch (error) { say(error.message); }
    }
    function reset() {
        form.reset(); field('id').value = ''; field('revision').value = '';
        selected.clear(); root.querySelector('[data-policy-conditions]').replaceChildren();
        writeScopeSelector('include', null); writeScopeSelector('exclude', null);
        root.querySelector('[data-policy-preview-panel]').hidden = true;
        root.querySelector('[data-policy-save-label]').textContent = 'Criar política';
        if (actions.size) { actionSelect.value = actions.keys().next().value; renderAction(actionSelect.value); }
        toggleSchedule(); syncScopeOptions();
    }

    root.querySelector('[data-policy-add-condition]').addEventListener('click', () => addCondition());
    root.querySelector('[data-policy-preview]').addEventListener('click', preview);
    root.querySelector('[data-policy-refresh]').addEventListener('click', refresh);
    root.querySelector('[data-policy-reset]').addEventListener('click', reset);
    root.querySelector('[data-policy-detail-close]').addEventListener('click', () => root.querySelector('[data-policy-detail-dialog]').close());
    actionSelect.addEventListener('change', () => {
        renderAction(actionSelect.value);
        syncScopeOptions();
    });
    field('trigger').addEventListener('change', toggleSchedule);
    field('schedule_kind').addEventListener('change', toggleSchedule);
    root.querySelector('[data-policy-search]').addEventListener('input', () => {
        clearTimeout(targetSearchTimer);
        targetSearchTimer = setTimeout(searchTargets, 250);
    });
    field('endpoint_ids').addEventListener('change', () => { selected = new Set(Array.from(field('endpoint_ids').selectedOptions, option => option.value)); syncScopeOptions(); });
    root.querySelector('[data-scope-bind]').addEventListener('click', () => perform(async () => {
        const selectedComputer = root.querySelector('[data-scope-binding-computer]').value.split('|');
        const endpointId = root.querySelector('[data-scope-binding-endpoint]').value;
        const endpoint = targets.get(endpointId);
        if (selectedComputer.length !== 2 || !endpoint || !endpoint.machine_id) throw new Error('Selecione as duas identidades válidas.');
        const reason = root.querySelector('[data-scope-binding-reason]').value.trim();
        if (reason.length < 8) throw new Error('Informe um motivo de pelo menos 8 caracteres.');
        const computer = scopeCatalog && scopeCatalog.computers.find(item =>
            item.object_guid === selectedComputer[0] && item.object_sid === selectedComputer[1]);
        if (!computer) throw new Error('A identidade AD não pertence ao snapshot válido atual.');
        const replaceBindingIds = (scopeCatalog.active_bindings || []).filter(binding =>
            (binding.object_guid.toLowerCase() === selectedComputer[0].toLowerCase() ||
             binding.object_sid.toUpperCase() === selectedComputer[1].toUpperCase() ||
             binding.endpoint_id === endpointId ||
             binding.machine_id.toLowerCase() !== endpoint.machine_id.toLowerCase()) &&
            !(binding.object_guid.toLowerCase() === selectedComputer[0].toLowerCase() &&
              binding.object_sid.toUpperCase() === selectedComputer[1].toUpperCase() &&
              binding.endpoint_id === endpointId &&
              binding.machine_id.toLowerCase() === endpoint.machine_id.toLowerCase())).map(binding => binding.binding_id).sort();
        const conflicts = replaceBindingIds.length ? '\n\nVínculos conflitantes que serão desativados:\n' +
            (scopeCatalog.active_bindings || []).filter(binding => replaceBindingIds.includes(binding.binding_id))
                .map(binding => binding.object_guid + ' / ' + binding.object_sid + ' → ' +
                    binding.endpoint_id + ' / ' + binding.machine_id).join('\n') : '';
        const confirmation = 'Confirmar vínculo auditado?\n\nAD: ' + selectedComputer[0] + ' / ' + selectedComputer[1] +
            '\nEndpoint: ' + endpointId + ' / ' + endpoint.machine_id + conflicts +
            '\n\nA ação será registrada com seu usuário e motivo.';
        if (!window.confirm(confirmation)) return;
        await request(root.dataset.scopeBindingsUrl, {action: 'bind', endpoint_id: endpointId,
            machine_id: endpoint.machine_id, object_guid: selectedComputer[0], object_sid: selectedComputer[1], reason,
            confirmed: true, replace_binding_ids: replaceBindingIds});
        root.querySelector('[data-scope-binding-reason]').value = '';
        await refreshScopeCatalog();
    }));
    root.querySelector('[data-scope-unbind]').addEventListener('click', () => perform(async () => {
        const selectedComputer = root.querySelector('[data-scope-binding-computer]').value;
        const record = scopeCatalog && scopeCatalog.computers.find(item =>
            item.object_guid + '|' + item.object_sid === selectedComputer);
        const reason = root.querySelector('[data-scope-binding-reason]').value.trim();
        if (!record || !record.binding_id) throw new Error('O computador selecionado não possui vínculo ativo.');
        if (reason.length < 8) throw new Error('Informe o motivo da remoção com pelo menos 8 caracteres.');
        await request(root.dataset.scopeBindingsUrl, {action: 'unbind', binding_id: record.binding_id, reason});
        root.querySelector('[data-scope-binding-reason]').value = '';
        await refreshScopeCatalog();
    }));
    root.querySelector('[data-policy-prev]').addEventListener('click', () => { if (latestPage > 1) { policyPage = latestPage - 1; refresh(); } });
    root.querySelector('[data-policy-next]').addEventListener('click', () => { policyPage = latestPage + 1; refresh(); });
    root.querySelector('[data-policy-history-prev]').addEventListener('click', () => { if (latestHistoryPage > 1) { historyPage = latestHistoryPage - 1; refresh(); } });
    root.querySelector('[data-policy-history-next]').addEventListener('click', () => { historyPage = latestHistoryPage + 1; refresh(); });
    root.querySelector('[data-policy-history-label]').addEventListener('dblclick', () => { historyPolicyId = ''; historyPage = 1; refresh(); });
    form.addEventListener('submit', event => {
        event.preventDefault();
        let payload;
        try { payload = makePayload(); } catch (error) { say(error.message); return; }
        perform(async () => {
            await request(root.dataset.policiesUrl + (field('id').value ? field('id').value + '/' : ''), payload);
            reset(); policyPage = 1; historyPolicyId = '';
        });
    });

    async function initialize() {
        try {
            if (!nativeForm) throw new Error('O formulário dinâmico do catálogo não foi carregado.');
            const [catalog, signalData, targetData] = await Promise.all([
                request(root.dataset.catalogUrl), request(root.dataset.signalsUrl), request(root.dataset.targetsUrl)
            ]);
            if ((catalog.actions || []).some(action => action.id === 'run_approved_script')) {
                try {
                    const scriptCatalog = await request('/api/agent/approved-scripts/');
                    approvedScripts = scriptCatalog.scripts || [];
                } catch (_) { approvedScripts = []; }
            }
            if ((catalog.actions || []).some(action => action.id === 'printer_operation_campaign')) {
                const profileData = await request(root.dataset.printerProfilesUrl);
                printerProfiles = profileData.items || [];
            }
            catalog.actions.forEach(action => actions.set(action.id, action));
            signalData.signals.forEach(signal => signals.set(signal.id, signal));
            targetData.endpoints.forEach(target => targets.set(target.id, target));
            actionSelect.replaceChildren();
            actions.forEach(action => appendOption(actionSelect, action.id, action.name + ' v' + action.version));
            if (actions.size) { actionSelect.value = actions.keys().next().value; renderAction(actionSelect.value); }
            syncScopeOptions(); toggleSchedule();
            await refreshScopeCatalog();
            await refresh();
        } catch (error) { say(error.message); }
    }
    initialize();
}());
