(() => {
    'use strict';
    const panel = document.querySelector('[data-admin-auth]');
    if (!panel) return;
    document.body.append(panel);

    const form = panel.querySelector('form');
    const account = form.querySelector('[data-windows-account]');
    const domain = form.querySelector('[data-windows-domain]');
    const password = form.querySelector('[data-windows-password]');
    const authorizationDuration = form.querySelector('[data-admin-authorization-duration]');
    const inlineAuthorization = panel.dataset.inlineAuthorization === 'true';
    const submit = form.querySelector('[type=submit]');
    const authModal = panel.querySelector('[data-auth-modal]');
    const terminalModal = panel.querySelector('[data-terminal-modal]');
    const minimize = panel.querySelector('[data-terminal-minimize]');
    const terminalDialog = panel.querySelector('[data-terminal-dialog]');
    const status = panel.querySelector('[data-terminal-status]');
    const indicator = panel.querySelector('[data-connection-indicator]');
    const identity = panel.querySelector('[data-identity]');
    const identityTechnical = panel.querySelector('[data-identity-technical]');
    const authPrincipal = panel.querySelector('[data-auth-principal]');
    const authStatus = panel.querySelector('[data-auth-status]');
    const screen = panel.querySelector('[data-screen]');
    const notice = panel.querySelector('[data-terminal-notice]');
    const stage = panel.querySelector('[data-terminal-stage]');
    const menu = panel.querySelector('[data-terminal-context-menu]');
    const copyButton = panel.querySelector('[data-terminal-copy]');
    const pasteButton = panel.querySelector('[data-terminal-paste]');
    const executeButton = panel.querySelector('[data-terminal-paste-execute]');
    const menuItems = [copyButton, pasteButton, executeButton];
    const csrfInput = form.querySelector('input[name="csrfmiddlewaretoken"]');
    if (!csrfInput) return;
    const csrf = csrfInput.value;
    let socket = null, sessionId = null, generation = 0, terminal = null, fit = null, observer = null;
    let resizeTimer = null, credentialDraft = null, sent = 0n, received = 0n, pending = 0, totalInput = 0;
    let ready = false, terminalOutcomeHandled = false, menuIndex = 0, stageStartedAt = 0, authStartedAt = 0, sessionStartedAt = 0;
    const MAX_DATA = 16 * 1024, MAX_BUFFER = 256 * 1024, MAX_COPY_BYTES = 256 * 1024, MAX_PASTE_BYTES = 64 * 1024;

    // Remove only the legacy account-history namespace owned by this terminal UI.
    try {
        const legacyKeys = [];
        for (let i = 0; i < localStorage.length; i++) {
            const key = localStorage.key(i);
            if (key && key.startsWith('nightowl.terminal.accounts.')) legacyKeys.push(key);
        }
        legacyKeys.forEach(key => localStorage.removeItem(key));
    } catch (_) { /* Storage may be unavailable in private browsing. */ }

    function metric(name, startedAt) {
        const elapsed = performance.now() - startedAt;
        if (Number.isFinite(elapsed) && elapsed >= 0) {
            panel.dispatchEvent(new CustomEvent('nightowl:terminal-metric', {
                bubbles: true, detail: {stage: name, duration_ms: elapsed, session_id: sessionId}
            }));
        }
    }
    function setState(label, state) {
        status.textContent = label;
        indicator.dataset.state = state;
    }
    function terminalEndMessage(value, wasReady) {
        const code = typeof value.code === 'string' ? value.code : '';
        const messages = {
            administrator_required: 'Credenciais válidas, mas a conta não recebeu token administrativo elevado. Verifique grupos e políticas do Windows; o NightOwl não eleva a conta.',
            admin_terminal_start_failed: 'As credenciais foram aceitas, mas o Windows não conseguiu iniciar o processo do terminal.',
            conpty_start_failed: 'O Windows não conseguiu iniciar o terminal interativo.',
            unsupported_control: 'O agente e o relay não concluíram o handshake do terminal. Verifique a compatibilidade do agente.',
            session_expired_or_revoked: 'A autorização da sessão expirou ou foi revogada.',
            join_timeout: 'A sessão expirou antes que o agente concluísse a conexão.',
            keepalive_timeout: 'A conexão com o agente foi perdida por falta de resposta.',
            control_timeout: 'O servidor não respondeu a tempo para concluir a sessão.',
            peer_closed: 'A outra ponta encerrou a sessão.',
            disconnected: wasReady ? 'Sessão encerrada.' : 'A conexão foi encerrada antes de o terminal ficar pronto.',
            operator_closed: 'Sessão encerrada.'
        };
        if (code === 'credentials_rejected') return 'Credenciais Windows rejeitadas. Confira usuário, domínio e senha.';
        if (messages[code]) return messages[code];
        return value.type === 'closed' && wasReady ? 'Sessão encerrada.' : 'Não foi possível estabelecer o terminal. Consulte a auditoria do NightOwl.';
    }
    function openCredentials() {
        clearFields();
        domain.value = 'CONTROL';
        authStatus.textContent = 'Informe as credenciais Windows desta sessão.';
        updateAuthPrincipal();
        authModal.hidden = false;
        account.focus();
    }
    function parseWindowsAccount(value, selectedDomain) {
        const input = String(value || '').trim();
        if (!input || input.length > 256 || input.includes('\0')) throw new Error('account');
        if (input.includes('\\')) {
            const parts = input.split('\\');
            if (parts.length !== 2 || !parts[0] || !parts[1]) throw new Error('account');
            return {account: parts[1], domain: parts[0], display: input};
        }
        if (input.includes('@')) {
            const parts = input.split('@');
            if (parts.length !== 2 || !parts[0] || !parts[1] || /[\\/\s]/.test(input)) throw new Error('account');
            return {account: input, domain: '', display: input};
        }
        if (/[\\/@\s]/.test(input)) throw new Error('account');
        const normalizedDomain = String(selectedDomain || '').trim();
        if (!normalizedDomain || normalizedDomain.length > 255 || /[\\/@\s\u0000-\u001f]/.test(normalizedDomain)) throw new Error('domain');
        return {account: input, domain: normalizedDomain, display: `${normalizedDomain}\\${input}`};
    }
    function updateAuthPrincipal() {
        if (!authPrincipal) return;
        try { authPrincipal.textContent = `Será autenticado como: ${parseWindowsAccount(account.value, domain.value).display}`; }
        catch (_) { authPrincipal.textContent = account.value.trim() ? 'Formato de identidade Windows inválido.' : 'Identidade Windows: não informada'; }
    }
    account.addEventListener('input', updateAuthPrincipal);
    domain.addEventListener('input', updateAuthPrincipal);
    document.addEventListener('nightowl:terminal-mode-selected', event => {
        if (event.detail?.mode === 'admin_auth' && terminalModal.hidden && authModal.hidden) openCredentials();
    });
    panel.querySelector('[data-cancel]').addEventListener('click', () => finish('Cancelado'));
    panel.querySelector('[data-terminal-close]').addEventListener('click', () => finish('Desconectado'));
    minimize.addEventListener('click', () => {
        if (!ready) return;
        const minimized = terminalModal.classList.toggle('is-terminal-minimized');
        terminalDialog.setAttribute('aria-modal', String(!minimized));
        minimize.setAttribute('aria-label', minimized ? 'Restaurar terminal' : 'Minimizar terminal');
        minimize.title = minimized ? 'Restaurar terminal' : 'Minimizar terminal';
        requestAnimationFrame(() => { fit?.fit(); terminal?.focus(); });
    });
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;
        if (!menu.hidden) { event.preventDefault(); closeMenu(true); return; }
        if (!terminalModal.hidden && !terminalModal.classList.contains('is-terminal-minimized')) finish('Desconectado');
        else if (!authModal.hidden) finish('Cancelado');
    });

    function cancelSession(id) {
        if (!id) return;
        fetch(`/api/agent/terminal/cancel/${id}/`, {method: 'POST', credentials: 'same-origin', keepalive: true,
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf}, body: JSON.stringify({type: 'cancel'})}).catch(() => {});
    }
    function clearCredentials() {
        clearFields();
        if (credentialDraft) {
            credentialDraft.account = '';
            credentialDraft.domain = '';
            credentialDraft.password = '';
            credentialDraft = null;
        }
    }
    function clearFields() {
        account.value = '';
        password.value = '';
        domain.value = 'CONTROL';
    }
    function finish(label, keepDialog = false, notify = true) {
        const wasReady = ready;
        generation++;
        ready = false;
        clearCredentials();
        authModal.hidden = true;
        clearTimeout(resizeTimer);
        observer?.disconnect(); observer = null;
        const oldSocket = socket;
        socket = null;
        if (oldSocket) {
            oldSocket.onopen = oldSocket.onclose = oldSocket.onerror = oldSocket.onmessage = null;
            try { oldSocket.close(1000, 'operator_closed'); } catch (_) {}
        }
        if (notify) cancelSession(sessionId);
        sessionId = null;
        terminal?.dispose(); terminal = fit = null;
        screen.replaceChildren(); screen.hidden = true;
        notice.textContent = '';
        closeMenu();
        copyButton.disabled = pasteButton.disabled = executeButton.disabled = true;
        pending = totalInput = 0;
        identity.textContent = 'Usuário logado no terminal: identidade Windows não confirmada';
        identityTechnical.textContent = '';
        identityTechnical.hidden = true;
        if (keepDialog && wasReady) {
            setState(label, 'error');
            terminalModal.hidden = false;
        } else {
            terminalModal.hidden = true;
            setState(label, 'idle');
            if (keepDialog) {
                updateAuthPrincipal();
                authStatus.textContent = label;
                authModal.hidden = false;
                account.focus();
            }
        }
        minimize.hidden = true;
        terminalModal.classList.remove('is-terminal-minimized');
        terminalDialog.setAttribute('aria-modal', 'true');
        minimize.setAttribute('aria-label', 'Minimizar terminal');
        minimize.title = 'Minimizar terminal';
        terminalOutcomeHandled = true;
        submit.disabled = account.disabled = domain.disabled = password.disabled = authorizationDuration.disabled = false;
        if (!keepDialog) document.querySelector('[data-terminal-open]')?.focus();
    }

    function closeMenu(restoreFocus = false) {
        menu.hidden = true;
        menu.setAttribute('aria-hidden', 'true');
        if (restoreFocus && ready) terminal?.focus();
    }
    function feedback(message) { notice.textContent = message; }
    async function copySelection() {
        const activeTerminal = terminal, activeGeneration = generation;
        const value = activeTerminal?.getSelection() || '';
        if (!value) { feedback('Selecione o texto que deseja copiar.'); return; }
        if (new TextEncoder().encode(value).length > MAX_COPY_BYTES) { feedback('Seleção excede 256 KiB.'); return; }
        try {
            if (!navigator.clipboard?.writeText) throw new Error();
            await navigator.clipboard.writeText(value);
            if (ready && generation === activeGeneration) feedback('Texto copiado.');
        } catch (_) { if (ready && generation === activeGeneration) feedback('Clipboard indisponível ou permissão de cópia negada.'); }
    }
    function normalizePaste(value, execute) {
        if (typeof value !== 'string' || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value)) throw new Error('invalid');
        const normalized = value.replace(/\r\n?/g, '\n');
        if (new TextEncoder().encode(normalized).length > MAX_PASTE_BYTES) throw new Error('large');
        const multiline = normalized.includes('\n');
        const body = normalized.replace(/\n/g, '\r');
        if (!execute) return {text: body, multiline};
        const trimmed = body.replace(/\r+$/g, '');
        return {text: trimmed ? trimmed + '\r' : '', multiline};
    }
    async function pasteFromClipboard(execute = false) {
        if (!ready || !terminal) return;
        const activeTerminal = terminal, activeGeneration = generation;
        try {
            if (!navigator.clipboard?.readText) throw new Error('unavailable');
            const raw = await navigator.clipboard.readText();
            if (!ready || activeGeneration !== generation || activeTerminal !== terminal) return;
            const result = normalizePaste(raw, execute);
            if (result.multiline && !window.confirm('O conteúdo contém várias linhas. Quebras de linha podem executar comandos no shell. Confirmar a colagem?')) {
                feedback('Colagem multilinha cancelada.'); activeTerminal.focus(); return;
            }
            if (!ready || activeGeneration !== generation || activeTerminal !== terminal) return;
            if (!result.text) { feedback('Clipboard vazio.'); return; }
            activeTerminal.paste(result.text);
            feedback(execute ? 'Conteúdo enviado para execução.' : result.multiline ?
                'Quebras de linha preservadas; Enter final não foi adicionado.' : 'Colado sem executar.');
            activeTerminal.focus();
        } catch (error) {
            if (!ready || activeGeneration !== generation) return;
            feedback(error.message === 'large' ? 'Colagem excede 64 KiB.' : error.message === 'invalid' ?
                'Clipboard contém caracteres de controle não permitidos.' : 'Clipboard indisponível ou permissão de leitura negada.');
            activeTerminal.focus();
        }
    }
    function pasteText(raw, execute) {
        if (!ready || !terminal) return;
        const activeTerminal = terminal, activeGeneration = generation;
        try {
            const result = normalizePaste(raw, execute);
            if (result.multiline && !window.confirm('O conteúdo contém várias linhas. Quebras de linha podem executar comandos no shell. Confirmar a colagem?')) {
                feedback('Colagem multilinha cancelada.'); activeTerminal.focus(); return;
            }
            if (!ready || activeGeneration !== generation || activeTerminal !== terminal) return;
            if (!result.text) { feedback('Clipboard vazio.'); activeTerminal.focus(); return; }
            activeTerminal.paste(result.text);
            feedback(execute ? 'Conteúdo enviado para execução.' : result.multiline ?
                'Quebras de linha preservadas; Enter final não foi adicionado.' : 'Colado sem executar.');
            activeTerminal.focus();
        } catch (error) {
            feedback(error.message === 'large' ? 'Colagem excede 64 KiB.' :
                'Clipboard contém caracteres de controle não permitidos.');
            activeTerminal.focus();
        }
    }
    function openMenu(event) {
        if (ready && !terminal?.getSelection()) {
            event.preventDefault();
            pasteFromClipboard(false);
            return;
        }
        event.preventDefault();
        if (!ready) return;
        const bounds = stage.getBoundingClientRect(), width = menu.offsetWidth || 190, height = menu.offsetHeight || 120;
        menu.style.left = `${Math.max(0, Math.min(event.clientX - bounds.left, bounds.width - width))}px`;
        menu.style.top = `${Math.max(0, Math.min(event.clientY - bounds.top, bounds.height - height))}px`;
        menu.hidden = false; menu.setAttribute('aria-hidden', 'false'); menuIndex = 0; copyButton.focus();
    }
    screen.addEventListener('keydown', event => {
        if (!ready || !event.ctrlKey) return;
        const key = String(event.key || '').toLowerCase();
        if (key === 'v') {
            event.preventDefault(); event.stopPropagation(); pasteFromClipboard(false); return;
        }
        if (key === 'c' && (event.shiftKey || terminal?.getSelection())) {
            event.preventDefault(); event.stopPropagation(); copySelection();
        }
    }, true);
    screen.addEventListener('paste', event => {
        if (!ready) return;
        event.preventDefault();
        const value = event.clipboardData?.getData('text/plain');
        if (typeof value === 'string') pasteText(value, false);
        else pasteFromClipboard(false);
    });
    screen.addEventListener('contextmenu', openMenu);
    menu.addEventListener('keydown', event => {
        const enabled = menuItems.filter(item => !item.disabled);
        const currentIndex = enabled.indexOf(document.activeElement);
        const current = currentIndex >= 0 ? currentIndex : Math.min(menuIndex, enabled.length - 1);
        let next = null;
        if (event.key === 'ArrowDown') next = (current + 1) % enabled.length;
        else if (event.key === 'ArrowUp') next = (current - 1 + enabled.length) % enabled.length;
        else if (event.key === 'Home') next = 0;
        else if (event.key === 'End') next = enabled.length - 1;
        if (next !== null && enabled.length) { event.preventDefault(); menuIndex = next; enabled[next].focus(); }
    });
    copyButton.addEventListener('click', () => { copySelection(); closeMenu(true); });
    pasteButton.addEventListener('click', () => { pasteFromClipboard(false); closeMenu(true); });
    executeButton.addEventListener('click', () => { pasteFromClipboard(true); closeMenu(true); });
    document.addEventListener('pointerdown', event => { if (!menu.hidden && !menu.contains(event.target)) closeMenu(); });

    function identityIsValid(user) {
        return user && typeof user.sid === 'string' && user.elevated === true && Number.isInteger(user.integrity) &&
            user.integrity >= 12288 && Number.isInteger(user.windows_session_id) && user.windows_session_id >= 0 &&
            !/^S-1-5-(18|19|20)$/.test(user.sid);
    }
    function sendInput(value) {
        if (!ready || !socket || socket.readyState !== WebSocket.OPEN) return;
        const bytes = new TextEncoder().encode(value);
        if (bytes.length > MAX_BUFFER || totalInput + bytes.length > 1048576 || socket.bufferedAmount + bytes.length > MAX_BUFFER) {
            finish('Desconectado: limite de entrada ou conexão lenta', true); return;
        }
        totalInput += bytes.length;
        for (let offset = 0; offset < bytes.length; offset += MAX_DATA) {
            const chunk = bytes.subarray(offset, offset + MAX_DATA), frame = new Uint8Array(chunk.length + 9);
            frame[0] = 0; new DataView(frame.buffer).setBigUint64(1, ++sent, false); frame.set(chunk, 9); socket.send(frame);
        }
    }
    function resize(gen) {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
            if (gen !== generation || !ready || !terminal || !socket || socket.readyState !== WebSocket.OPEN) return;
            fit.fit();
            const cols = Math.max(2, Math.min(240, terminal.cols)), rows = Math.max(2, Math.min(80, terminal.rows));
            terminal.resize(cols, rows);
            if (socket.bufferedAmount <= MAX_BUFFER) socket.send(JSON.stringify({type: 'resize', cols, rows}));
        }, 120);
    }
    function createTerminal(user, gen) {
        if (ready || credentialDraft || !identityIsValid(user)) throw new Error('identity');
        const name = typeof user.display_name === 'string' && user.display_name.trim() ? user.display_name.trim() :
            typeof user.account_name === 'string' && user.account_name.trim() ? user.account_name.trim() : 'nome não identificado';
        identity.textContent = `Usuário logado no terminal: ${name}`;
        identityTechnical.textContent = `SID: ${user.sid} · Sessão Windows: ${user.windows_session_id} · Administrador elevado confirmado`;
        identityTechnical.hidden = false;
        setState('Iniciando terminal', 'starting');
        stageStartedAt = performance.now();
        terminal = new Terminal({cols: 80, rows: 24, scrollback: 2000, fontSize: 14, fontFamily: 'Consolas, monospace',
            allowProposedApi: true, allowTransparency: false, disableStdin: false,
            linkHandler: {activate: () => {}}, theme: {background: '#070a12', foreground: '#ffffff'}});
        terminal.parser.registerOscHandler(52, () => true);
        fit = new FitAddon.FitAddon(); terminal.loadAddon(fit);
        authModal.hidden = true;
        terminalModal.hidden = false;
        screen.hidden = false; terminal.open(screen); terminal.onData(sendInput);
        ready = true;
        minimize.hidden = false;
        copyButton.disabled = pasteButton.disabled = executeButton.disabled = false;
        observer = new ResizeObserver(() => resize(gen)); observer.observe(screen); resize(gen);
        terminal.focus();
        metric('agent_ready_to_terminal_ready', stageStartedAt);
        metric('request_to_terminal_ready', sessionStartedAt);
        setState('Conectado', 'connected');
    }

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (submit.disabled || authModal.hidden || !form.reportValidity()) return;
        if (location.protocol !== 'https:' && location.hostname !== '127.0.0.1') { finish('Conexão segura necessária', true, false); return; }
        let parsedAccount;
        try { parsedAccount = parseWindowsAccount(account.value, domain.value); }
        catch (_) { authStatus.textContent = 'Formato de usuário Windows inválido.'; password.value = ''; return; }
        credentialDraft = {account: parsedAccount.account, domain: parsedAccount.domain, password: password.value};
        parsedAccount = null;
        clearFields();
        const gen = ++generation;
        sessionStartedAt = performance.now();
        submit.disabled = account.disabled = domain.disabled = password.disabled = true;
        if (authorizationDuration) authorizationDuration.disabled = true;
        authStatus.textContent = 'Solicitando conexão';
        identity.textContent = 'Identidade Windows ainda não confirmada';
        identityTechnical.textContent = '';
        identityTechnical.hidden = true;
        setState('Solicitando conexão', 'pending');
        try {
            const payload = {type: 'request', protocol: 1, mode: 'admin_auth'};
            if (inlineAuthorization) payload.authorization_minutes = Number(authorizationDuration.value);
            const response = await fetch(panel.dataset.url, {method: 'POST', credentials: 'same-origin', cache: 'no-store',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf}, body: JSON.stringify(payload)});
            if (!response.ok) throw new Error('request');
            const info = await response.json();
            if (gen !== generation) { cancelSession(info.session_id); return; }
            sessionId = info.session_id;
            terminalOutcomeHandled = false;
            const expectedPath = `/ws/terminal/${sessionId}/operator/`;
            if (typeof sessionId !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(sessionId) ||
                info.mode !== 'admin_auth' || info.execution !== true || info.websocket_path !== expectedPath ||
                typeof info.credential !== 'string' || info.credential.length < 32 || info.credential.length > 128) throw new Error('contract');
            const url = new URL(info.websocket_path, location.origin);
            url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
            if (url.origin.replace(/^ws/, 'http') !== location.origin) throw new Error('origin');
            socket = new WebSocket(url, 'nightowl-terminal.v1');
            socket.binaryType = 'arraybuffer'; sent = received = 0n;
            socket.onopen = () => {
                if (gen !== generation) return;
                const ticket = info.credential; delete info.credential;
                socket.send(JSON.stringify({type: 'authenticate', credential: ticket}));
                metric('request_to_transport_open', sessionStartedAt);
            };
            socket.onmessage = message => {
                if (gen !== generation) return;
                try {
                    if (typeof message.data !== 'string') {
                        const frame = new Uint8Array(message.data);
                        if (!ready || frame.length <= 9 || frame.length > MAX_DATA + 9 || ![1, 2].includes(frame[0])) throw new Error('frame');
                        const sequence = new DataView(frame.buffer, frame.byteOffset, frame.byteLength).getBigUint64(1, false);
                        if (sequence !== ++received) throw new Error('sequence');
                        pending += frame.length - 9;
                        if (pending > MAX_BUFFER) throw new Error('render_pressure');
                        terminal.write(frame.subarray(9), () => { if (gen === generation) pending -= frame.length - 9; });
                        return;
                    }
                    if (message.data.length > 1024) throw new Error('control');
                    const value = JSON.parse(message.data);
                    if (value.type === 'ping') socket.send(JSON.stringify({type: 'pong', nonce: value.nonce}));
                    else if (value.type === 'transport_ready' && value.mode === 'admin_auth' && value.execution === true) {
                        const transportReadyAt = performance.now();
                        setState('Autenticando no Windows', 'authenticating');
                        authStatus.textContent = 'Autenticando no Windows';
                        if (!credentialDraft) throw new Error('credential_unavailable');
                        try { socket.send(JSON.stringify({type: 'windows_auth', ...credentialDraft})); }
                        finally { clearCredentials(); }
                        authStartedAt = performance.now();
                        metric('transport_ready_to_credentials_sent', transportReadyAt);
                    } else if (value.type === 'windows_auth_result') {
                        if (value.result === 'accepted' && value.reason === undefined) {
                            authStatus.textContent = 'Credenciais Windows aceitas; confirmando a identidade do processo.';
                            return;
                        }
                        if (value.result !== 'rejected' || value.reason !== undefined && !['credentials_rejected', 'administrator_required'].includes(value.reason)) throw new Error('auth_result');
                        const message = value.reason === 'administrator_required' ? terminalEndMessage({code: value.reason}, false) :
                            terminalEndMessage({code: 'credentials_rejected'}, false);
                        finish(message, true);
                    } else if (value.type === 'ready' && value.mode === 'admin_auth' && value.execution === true) {
                        metric('credentials_sent_to_agent_ready', authStartedAt);
                        createTerminal(value.identity, gen);
                    } else if (value.type === 'error' || value.type === 'closed') {
                        terminalOutcomeHandled = true;
                        finish(terminalEndMessage(value, ready), true, false);
                    }
                } catch (_) { finish('Falha na sessão', true); }
            };
            socket.onerror = () => {
                if (gen === generation && !terminalOutcomeHandled) {
                    terminalOutcomeHandled = true;
                    finish('Falha de conexão com o serviço de terminal.', true);
                }
            };
            socket.onclose = () => {
                if (gen === generation && !terminalOutcomeHandled) {
                    terminalOutcomeHandled = true;
                    finish(terminalEndMessage({type: 'closed'}, ready), true, false);
                }
            };
        } catch (_) {
            if (gen === generation) finish('Falha ao solicitar conexão', true);
        }
    });
    submit.disabled = false;
    window.addEventListener('pagehide', () => finish('Desconectado', false));
})();
