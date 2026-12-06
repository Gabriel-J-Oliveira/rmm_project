(() => {
    'use strict';
    const root = document.querySelector('[data-endpoint-detail]');
    const hint = document.getElementById('approved-script-availability');
    const forms = window.NightOwlApprovedScriptForms;
    if (!root || !hint || !forms) return;
    let availability = {}, reasons = {}, catalog = null, loading = false, failure = false;
    try { availability = JSON.parse(hint.textContent); } catch (_) { return; }
    try { reasons = JSON.parse(document.getElementById('approved-script-reasons')?.textContent || '{}') || {}; } catch (_) {}
    const node = (tag, text, cls) => { const item = document.createElement(tag); if (text != null) item.textContent = text; if (cls) item.className = cls; return item; };
    const key = script => `${script.script_id}:${script.version}:${script.sha256}`;
    const supported = script => script.parameter_schema && script.parameter_schema.type === 'object' &&
        script.parameter_schema.additionalProperties === false && Object.values(script.parameter_schema.properties || {})
            .every(field => ['string', 'integer', 'boolean', 'enum'].includes(field.type));
    const csrf = () => document.cookie.split('; ').find(value => value.startsWith('csrftoken='))?.split('=').slice(1).join('=') || '';
    function modal(script) {
        if (!availability[key(script)] || !supported(script) || script.status !== 'approved' || script.revoked) return;
        const overlay = node('div', null, 'install-credential-overlay');
        const dialog = node('section', null, 'install-credential-modal');
        dialog.setAttribute('role', 'dialog'); dialog.setAttribute('aria-modal', 'true');
        dialog.setAttribute('aria-label', 'Executar script aprovado');
        dialog.append(node('h2', 'Executar diagnóstico'), node('p', `${script.name} · versão ${script.version}`),
            node('p', script.description), node('small', `Runtime ${script.runtime}; somente conteúdo embarcado e assinado.`));
        const fields = node('div', null, 'approved-script-parameters');
        forms.render(fields, script.parameter_schema);
        const feedback = node('p', '', 'install-feedback'); feedback.setAttribute('role', 'status');
        const footer = node('footer');
        const cancel = node('button', 'Cancelar', 'install-button');
        const submit = node('button', 'Executar', 'install-button install-primary');
        cancel.type = submit.type = 'button'; footer.append(cancel, submit); dialog.append(fields, feedback, footer); overlay.append(dialog);
        document.body.append(overlay); const previous = document.activeElement;
        const close = () => { overlay.remove(); document.removeEventListener('keydown', onKey); previous?.focus(); };
        const onKey = event => { if (event.key === 'Escape' && !submit.disabled) close(); };
        document.addEventListener('keydown', onKey); cancel.addEventListener('click', close); cancel.focus();
        submit.addEventListener('click', async () => {
            if (!fields.querySelector('input:invalid')) {
                submit.disabled = cancel.disabled = true; feedback.textContent = 'Enfileirando...';
                const parameters = forms.read(fields, script.parameter_schema);
                try {
                    const response = await fetch(`/api/agent/operational-actions/${encodeURIComponent(root.dataset.endpointId)}/`, {
                        method: 'POST', credentials: 'same-origin', cache: 'no-store',
                        headers: {'Content-Type': 'application/json', 'X-CSRFToken': decodeURIComponent(csrf()), 'Accept': 'application/json'},
                        body: JSON.stringify({action_id: 'run_approved_script', action_version: 1,
                            parameters: {script_id: script.script_id, script_version: script.version,
                                sha256: script.sha256, parameters}})
                    });
                    const body = await response.json();
                    if (!response.ok || !body.job_id) throw new Error();
                    close(); root.dispatchEvent(new CustomEvent('nightowl:approved-script-queued', {bubbles: true}));
                } catch (_) { feedback.textContent = 'Não foi possível confirmar o despacho. Consulte Tarefas antes de tentar novamente.'; cancel.disabled = false; submit.disabled = false; }
            } else feedback.textContent = 'Revise os parâmetros informados.';
        });
    }
    function insertCard() {
        const placement = root.querySelector('[data-approved-scripts-placement]');
        if (!placement) return;
        placement.replaceChildren();
        if (failure) { placement.append(node('p', 'Catálogo indisponível ou acesso não autorizado.')); return; }
        if (!catalog) { placement.append(node('p', 'Abra esta categoria para consultar o catálogo aprovado.')); return; }
        const approved = catalog.filter(script => script.status === 'approved' && !script.revoked);
        if (!approved.length) { placement.append(node('p', 'Nenhum script aprovado disponível.')); return; }
        approved.forEach(script => {
            const row = node('article', null, 'endpoint-approved-script-row');
            const body = node('div');
            body.append(node('strong', script.name), node('p', script.description),
                node('small', `${script.category} · v${script.version} · ${script.effect === 'read_only' ? 'somente leitura' : 'mutável'}`));
            const enabled = availability[key(script)] === true && supported(script);
            const button = node('button', enabled ? 'Executar' : 'Indisponível', 'endpoint-job-action-button');
            button.type = 'button'; button.disabled = !enabled;
            if (!enabled) button.title = reasons[key(script)] || 'Sem autorização, capability ou schema suportado.';
            button.addEventListener('click', () => modal(script));
            row.append(body, button); placement.append(row);
        });
    }
    async function load() {
        if (catalog || loading || failure) return;
        loading = true;
        try {
            const response = await fetch('/api/agent/approved-scripts/', {credentials: 'same-origin', cache: 'no-store', headers: {'Accept': 'application/json'}});
            if (!response.ok) throw new Error();
            const body = await response.json();
            if (!Array.isArray(body.scripts)) throw new Error();
            catalog = body.scripts;
        } catch (_) { failure = true; }
        finally { loading = false; insertCard(); }
    }
    root.addEventListener('click', event => { if (event.target.closest('[data-endpoint-tab="tasks"]')) load(); });
    insertCard();
})();
