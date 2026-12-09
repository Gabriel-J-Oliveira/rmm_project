(() => {
    const root = document.querySelector('[data-conpty-grant]');
    if (!root) return;
    const form = root.querySelector('form');
    const feedback = root.querySelector('[data-conpty-grant-feedback]');
    const state = root.querySelector('[data-conpty-grant-state]');
    const submitters = [...form.querySelectorAll('button[type="submit"]')];
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const action = event.submitter?.value;
        if (!['grant', 'revoke'].includes(action)) return;
        const values = Object.fromEntries(new FormData(form));
        const data = {action, machine_id: values.machine_id,
            reason: values.reason, approval_ref: values.approval_ref};
        if (action === 'grant') data.ttl_minutes = Number(values.ttl_minutes);
        if (action === 'revoke' && !window.confirm('Revogar ConPTY e encerrar as sessões assistidas deste operador?')) return;
        submitters.forEach(button => { button.disabled = true; });
        feedback.textContent = '';
        try {
            const response = await fetch(form.getAttribute('action'), {method: 'POST', credentials: 'same-origin',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': values.csrfmiddlewaretoken},
                body: JSON.stringify(data)});
            const result = await response.json();
            if (!response.ok) {
                feedback.textContent = result.error === 'grant_busy' ? 'Autorização ocupada; tente novamente.' :
                    result.error === 'https_required' ? 'A gestão de grants exige HTTPS.' :
                    'Operação não autorizada ou dados incompatíveis; nenhuma mudança foi aplicada.';
                return;
            }
            if (action === 'grant') {
                state.textContent = `Autorizado até ${new Date(result.expires_at).toLocaleString()}. O consentimento pelo Tray continua obrigatório.`;
                feedback.textContent = result.action === 'renewed' ? 'Autorização renovada.' : 'Autorização concedida.';
            } else {
                state.textContent = 'Autorização ConPTY revogada.';
                feedback.textContent = `${result.closed_sessions} sessão(ões) assistida(s) encerrada(s).`;
            }
            form.querySelector('[name="reason"]').value = '';
            form.querySelector('[name="approval_ref"]').value = '';
        } catch (_) {
            feedback.textContent = 'Não foi possível confirmar a operação. Consulte o estado do grant antes de tentar novamente.';
        } finally {
            submitters.forEach(button => { button.disabled = false; });
        }
    });
})();
