/* D.3: bounded ephemeral VT; no content storage, logging, clipboard or external code. */
(() => {
    'use strict';
    const panel = document.querySelector('[data-terminal-panel]');
    if (!panel) return;
    const shell = panel.closest('[data-terminal-shell]');
    const dock = document.querySelector('[data-terminal-dock]');
    const minimize = panel.querySelector('[data-terminal-minimize]');
    const closeButton = panel.querySelector('[data-terminal-close]');
    const start = panel.querySelector('[data-terminal-start]'), stop = panel.querySelector('[data-terminal-stop]');
    const state = panel.querySelector('[data-terminal-state]'), identity = panel.querySelector('[data-terminal-identity]');
    const screen = panel.querySelector('[data-terminal-screen]'), notice = panel.querySelector('[data-terminal-notice]');
    const stage = panel.querySelector('[data-terminal-stage]'), menu = panel.querySelector('[data-terminal-context-menu]');
    const copyButton = panel.querySelector('[data-terminal-copy]'), pasteButton = panel.querySelector('[data-terminal-paste]');
    const executeButton = panel.querySelector('[data-terminal-paste-execute]');
    const menuItems = [copyButton, pasteButton, executeButton];
    const csrfInput = panel.querySelector('input[name="csrfmiddlewaretoken"]');
    if (!csrfInput) return;
    const csrf = csrfInput.value;
    const authorizationModal = panel.querySelector('[data-terminal-authorization-modal]');
    const authorizationForm = panel.querySelector('[data-terminal-authorization-form]');
    const authorizationOptions = panel.querySelector('[data-terminal-authorization-options]');
    const authorizationWait = panel.querySelector('[data-terminal-authorization-wait]');
    const authorizationState = panel.querySelector('[data-terminal-authorization-state]');
    const authorizationDuration = panel.querySelector('[data-terminal-authorization-duration]');
    const authorizationCancel = panel.querySelector('[data-terminal-authorization-cancel]');
    const authorizationClose = panel.querySelector('[data-terminal-authorization-close]');
    const authorizationDismiss = panel.querySelector('[data-terminal-authorization-dismiss]');
    if (authorizationModal.parentElement !== document.body) document.body.appendChild(authorizationModal);
    let session = null, socket = null, terminal = null, fit = null, timer = null, observer = null;
    let shellHomeMarker = null, shellPersisted = false;
    let generation = 0, sent = 0n, received = 0n, pendingBytes = 0, totalInput = 0, ready = false, noticeTimer = null, focusedMenuIndex = 0;
    let inputAt = null, enterAt = null, resizeTimer = null, lastResize = '';
    const MAX_DATA = 16384, MAX_BUFFER = 262144, MAX_PASTE_BYTES = 65536, MAX_COPY_BYTES = 262144;
    const defaultNotice = notice.textContent;
    function persistShell() {
        if (!shell || shellPersisted) return;
        if (shell.parentNode !== document.body) {
            shellHomeMarker = document.createComment('terminal-shell-home');
            shell.parentNode?.insertBefore(shellHomeMarker, shell);
        }
        document.body.append(shell);
        if (dock) document.body.append(dock);
        shell.hidden = false;
        shell.classList.add('is-terminal-persistent');
        shellPersisted = true;
    }
    function restoreShell() {
        if (!shellPersisted || !shell) return;
        shell.classList.remove('is-terminal-persistent');
        shell.hidden = false;
        if (dock) dock.hidden = true;
        if (shellHomeMarker?.parentNode) {
            shellHomeMarker.parentNode.replaceChild(shell, shellHomeMarker);
        } else {
            shell.hidden = true;
        }
        shellHomeMarker = null;
        shellPersisted = false;
    }
    function restoreMinimizedShell() {
        if (!shell) return;
        shell.hidden = false;
        shell.open = true;
        if (dock) dock.hidden = true;
        requestAnimationFrame(() => { fit?.fit(); if (session) resize(generation); terminal?.focus(); });
    }
    function restoreFocus() {
        const tasks = document.querySelector('[data-endpoint-tab-panel="tasks"]');
        if (!tasks?.hidden) start.focus();
        else document.querySelector('.endpoint-tabs [data-endpoint-tab].is-active')?.focus();
    }
    const metric = (stage, elapsed) => {
        if (!Number.isFinite(elapsed) || elapsed < 0) return;
        panel.dispatchEvent(new CustomEvent('nightowl:terminal-metric', {bubbles:true,detail:{stage,duration_ms:elapsed,session_id:session?.session_id || null}}));
    };
    const show = (text) => { state.textContent = text; };
    function feedback(text) {
        clearTimeout(noticeTimer);
        notice.textContent = text;
        noticeTimer = setTimeout(() => { if (ready) notice.textContent = defaultNotice; }, 5000);
    }
    function closeMenu(restoreFocus=false) {
        menu.hidden = true;
        menu.setAttribute('aria-hidden', 'true');
        if (restoreFocus && ready) terminal?.focus();
    }
    async function copySelection() {
        const activeTerminal = terminal, activeGeneration = generation;
        const value = activeTerminal?.getSelection() || '';
        if (!value) { feedback('Selecione o texto que deseja copiar.'); return; }
        if (new TextEncoder().encode(value).length > MAX_COPY_BYTES) { feedback('Seleção excede o limite de cópia de 256 KiB.'); return; }
        try {
            if (!navigator.clipboard?.writeText) throw new Error('clipboard_unavailable');
            await navigator.clipboard.writeText(value);
            if (ready && activeGeneration === generation) feedback('Seleção copiada.');
        } catch (_) { if (ready && activeGeneration === generation) feedback('Clipboard indisponível ou permissão de cópia negada.'); }
    }
    function normalizeClipboardText(value, execute) {
        if (typeof value !== 'string' || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value)) {
            throw new Error('clipboard_content_invalid');
        }
        const normalized = value.replace(/\r\n?/g, '\n');
        if (new TextEncoder().encode(normalized).length > MAX_PASTE_BYTES) throw new Error('clipboard_content_too_large');
        const multiline = normalized.includes('\n');
        const body = normalized.replace(/\n/g, '\r');
        if (!execute) return {text: body, multiline};
        const trimmed = body.replace(/\r+$/g, '');
        return {text: trimmed ? trimmed + '\r' : '', multiline};
    }
    async function pasteFromClipboard(execute=false) {
        if (!ready || !terminal) return;
        const activeTerminal = terminal, activeGeneration = generation;
        try {
            if (!navigator.clipboard?.readText) throw new Error('clipboard_unavailable');
            const raw = await navigator.clipboard.readText();
            if (!ready || activeGeneration !== generation || activeTerminal !== terminal) return;
            const result = normalizeClipboardText(raw, execute);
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
            feedback(error?.message === 'clipboard_content_too_large' ? 'Colagem excede o limite de 64 KiB.' :
                error?.message === 'clipboard_content_invalid' ? 'Clipboard contém caracteres de controle não permitidos.' :
                'Clipboard indisponível ou permissão de leitura negada.');
            activeTerminal.focus();
        }
    }
    function pasteText(raw, execute) {
        if (!ready || !terminal) return;
        const activeTerminal = terminal, activeGeneration = generation;
        try {
            const result = normalizeClipboardText(raw, execute);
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
            feedback(error?.message === 'clipboard_content_too_large' ? 'Colagem excede o limite de 64 KiB.' :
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
        const bounds = stage.getBoundingClientRect();
        const width = menu.offsetWidth || 190, height = menu.offsetHeight || 120;
        menu.style.left = `${Math.max(0, Math.min(event.clientX - bounds.left, bounds.width - width))}px`;
        menu.style.top = `${Math.max(0, Math.min(event.clientY - bounds.top, bounds.height - height))}px`;
        menu.hidden = false;
        menu.setAttribute('aria-hidden', 'false');
        focusedMenuIndex = 0;
        copyButton.focus();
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
        const activeIndex = enabled.indexOf(document.activeElement);
        const current = activeIndex >= 0 ? activeIndex : Math.min(focusedMenuIndex, enabled.length - 1);
        let next = null;
        if (event.key === 'ArrowDown') next = (current + 1) % enabled.length;
        else if (event.key === 'ArrowUp') next = (current - 1 + enabled.length) % enabled.length;
        else if (event.key === 'Home') next = 0;
        else if (event.key === 'End') next = enabled.length - 1;
        if (next !== null && enabled.length) { event.preventDefault(); focusedMenuIndex = next; enabled[next].focus(); }
    });
    copyButton.addEventListener('click', () => { copySelection(); closeMenu(true); });
    pasteButton.addEventListener('click', () => { pasteFromClipboard(false); closeMenu(true); });
    executeButton.addEventListener('click', () => { pasteFromClipboard(true); closeMenu(true); });
    document.addEventListener('pointerdown', event => { if (!menu.hidden && !menu.contains(event.target)) closeMenu(); });
    document.addEventListener('keydown', event => { if (!menu.hidden && event.key === 'Escape') { event.preventDefault(); closeMenu(true); } });
    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || authorizationModal.hidden) return;
        event.preventDefault();
        if (!authorizationWait.hidden) end('Cancelado');
        else closeAuthorizationDialog();
    });
    function identify(value) {
        if (!value || value.elevated !== false || value.integrity > 8192 || /^(S-1-5-(18|19|20))$/.test(value.sid)) throw new Error('identity');
        const name = typeof value.display_name === 'string' && value.display_name.trim() ? value.display_name.trim() :
            typeof value.account_name === 'string' && value.account_name.trim() ? value.account_name.trim() : 'nome não identificado';
        identity.textContent = `${name} · ${value.sid} · sessão Windows ${value.windows_session_id} · não elevado`;
    }
    async function request(url, value) {
        const result = await fetch(url, {method:value ? 'POST':'GET', credentials:'same-origin', cache:'no-store',
            headers:value ? {'Content-Type':'application/json','X-CSRFToken':csrf}:{}, body:value ? JSON.stringify(value):undefined});
        if (!result.ok) throw new Error('authorization');
        return result.json();
    }
    function cancel(id, beacon=false) {
        if (!id) return;
        const url = `/api/agent/terminal/cancel/${id}/`;
        if (beacon) navigator.sendBeacon(url, new URLSearchParams({type:'cancel',csrfmiddlewaretoken:csrf}));
        else request(url,{type:'cancel'}).catch(() => {});
    }
    function endTerminal(label, notify=true, beacon=false) {
        generation++; ready = false; clearTimeout(timer); clearTimeout(resizeTimer);
        clearTimeout(noticeTimer); closeMenu();
        authorizationModal.hidden = true;
        authorizationOptions.hidden = false;
        authorizationWait.hidden = true;
        observer?.disconnect(); observer = null;
        const id = session?.session_id;
        if (socket) { socket.onopen = socket.onclose = socket.onerror = socket.onmessage = null; socket.close(1000,'operator_closed'); socket = null; }
        if (notify) cancel(id, beacon);
        terminal?.dispose(); terminal = fit = null; screen.replaceChildren(); screen.hidden = true;
        copyButton.disabled = pasteButton.disabled = executeButton.disabled = true;
        session = null; pendingBytes = totalInput = 0; inputAt = enterAt = null;
        start.disabled = false; stop.disabled = true; show(label);
        identity.textContent = 'Identidade não ativa';
        restoreFocus();
    }
    function control(value) {
        if (!socket || socket.readyState !== WebSocket.OPEN || socket.bufferedAmount > MAX_BUFFER) throw new Error('pressure');
        socket.send(JSON.stringify(value));
    }
    function send(value) {
        if (!ready) return;
        const bytes = new TextEncoder().encode(value);
        if (!bytes.length) return;
        if (bytes.length > MAX_BUFFER || totalInput + bytes.length > 1048576 || socket.bufferedAmount + bytes.length > MAX_BUFFER) { end('Erro: conexão lenta ou limite de entrada'); return; }
        totalInput += bytes.length;
        if (inputAt === null) inputAt = performance.now();
        if (value.includes('\r')) enterAt = performance.now();
        for (let offset=0;offset<bytes.length;offset+=MAX_DATA) {
            const payload = bytes.subarray(offset,offset+MAX_DATA), frame = new Uint8Array(payload.length+9);
            frame[0]=0; new DataView(frame.buffer).setBigUint64(1,++sent,false); frame.set(payload,9);
            socket.send(frame);
        }
    }
    function resize() {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => {
            if (!ready || !terminal) return;
            fit.fit();
            const cols = Math.min(240,Math.max(2,terminal.cols)), rows = Math.min(80,Math.max(2,terminal.rows));
            terminal.resize(cols,rows);
            const size = `${cols}:${rows}`;
            if (size !== lastResize) { control({type:'resize',cols,rows}); lastResize = size; }
        },150);
    }
    function connect(info, gen) {
        if (gen !== generation) return;
        if (info.mode !== 'conpty' || info.execution !== true || !/^\/ws\/terminal\/[0-9a-f-]{36}\/operator\/$/.test(info.websocket_path)) throw new Error('contract');
        let credential = info.credential; delete info.credential;
        session = info; sent = received = 0n; lastResize = '';
        const url = new URL(info.websocket_path,location.origin); url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
        if (url.origin.replace(/^ws/,'http') !== location.origin) throw new Error('origin');
        show('Conectando');
        socket = new WebSocket(url,'nightowl-terminal.v1'); socket.binaryType = 'arraybuffer';
        socket.onopen = () => {
            if (gen !== generation) { credential=null; return; }
            control({type:'authenticate',credential}); credential = null;
        };
        socket.onerror = () => end('Falha de conexão com o relay');
        socket.onclose = () => end('A conexão foi encerrada antes de o terminal ficar pronto.');
        socket.onmessage = event => {
            if (gen !== generation) return;
            try {
                if (typeof event.data === 'string') {
                    if (event.data.length > 1024) throw new Error('control');
                    const message = JSON.parse(event.data);
                    if (message.type === 'ping') control({type:'pong',nonce:message.nonce});
                    else if (message.type === 'ready') {
                        if (message.mode !== 'conpty' || message.execution !== true) throw new Error('mode');
                        identify(message.identity || info.identity);
                        terminal = new Terminal({cols:80,rows:24,scrollback:2000,fontSize:14,fontFamily:'Consolas, monospace',
                            allowProposedApi:true,allowTransparency:false,disableStdin:false,
                            linkHandler:{activate:() => {}},theme:{background:'#0b1020',foreground:'#e2e8f0'}});
                        fit = new FitAddon.FitAddon(); terminal.loadAddon(fit);
                        terminal.parser.registerOscHandler(52,() => true); // Never read/write clipboard through terminal escapes.
                        closeAuthorizationWait();
                        screen.hidden=false; terminal.open(screen); terminal.onData(send); ready=true;
                        copyButton.disabled = pasteButton.disabled = executeButton.disabled = false;
                        observer = new ResizeObserver(resize); observer.observe(screen); resize(); terminal.focus();
                        show('Conectado'); minimize.hidden = false; notice.textContent='Acesso com consentimento local. Encerrar descarta a tela e finaliza o processo.';
                    } else if (message.type === 'closed' || message.type === 'error') {
                        const messages = {
                            consent_denied: 'Solicitação recusada no Tray.',
                            consent_expired: 'O pedido de consentimento expirou.',
                            consent_required: 'A sessão foi encerrada porque o consentimento não foi confirmado.',
                            session_expired_or_revoked: 'A autorização da sessão expirou ou foi revogada.',
                            join_timeout: 'A sessão expirou antes de o agente concluir a conexão.',
                            keepalive_timeout: 'A conexão com o agente foi perdida.',
                            control_timeout: 'O servidor não respondeu a tempo.',
                            conpty_start_failed: 'O Windows não conseguiu iniciar o terminal interativo.',
                            terminal_process_exited: 'O processo principal do terminal foi encerrado.',
                            operator_closed: 'Sessão encerrada.'
                        };
                        end(messages[message.code] || (message.type === 'error' ? 'Falha ao estabelecer o terminal. Consulte a auditoria.' : 'Sessão encerrada.'));
                    }
                    return;
                }
                const frame = new Uint8Array(event.data);
                if (!ready || frame.length<=9 || frame.length>MAX_DATA+9 || ![1,2].includes(frame[0])) throw new Error('binary');
                const seq = new DataView(frame.buffer,frame.byteOffset,frame.byteLength).getBigUint64(1,false);
                if (seq !== received+1n) throw new Error('sequence'); received=seq;
                const bytes=frame.subarray(9), arrived=performance.now(); pendingBytes+=bytes.length;
                if (pendingBytes>MAX_BUFFER) throw new Error('render_pressure');
                terminal.write(bytes,() => {
                    if (gen !== generation) return;
                    pendingBytes-=bytes.length;
                    requestAnimationFrame(() => requestAnimationFrame(() => {
                        if (gen !== generation) return;
                        metric('receive_to_render',performance.now()-arrived);
                        if (inputAt !== null) { metric('input_to_next_render',performance.now()-inputAt); inputAt=null; }
                        if (enterAt !== null) { metric('enter_to_next_render',performance.now()-enterAt); enterAt=null; }
                    }));
                });
            } catch (_) { end('Erro de protocolo ou conexão lenta'); }
        };
    }
    async function poll(gen) {
        if (gen !== generation || !session) return;
        try {
            const status = await request(`/api/agent/terminal/status/${session.session_id}/`);
            if (gen !== generation) return;
            if (['authorized','connecting'].includes(status.status)) {
                authorizationState.textContent = status.status === 'authorized' ?
                    'Consentimento recebido. Conectando ao agente...' : 'Conectando ao terminal...';
                identify(status.identity);
                const info = await request(`/api/agent/terminal/connect/${session.session_id}/`,{type:'connect',protocol:1});
                if (gen !== generation) return;
                connect(info,gen); return;
            }
            if (status.status !== 'awaiting_consent') {
                const label = status.reason === 'consent_denied' ? 'Solicitação recusada no Tray.' :
                    status.status === 'expired' || status.reason === 'consent_expired' ? 'O pedido de consentimento expirou.' :
                    status.status === 'cancelled' ? 'Sessão cancelada.' : 'A sessão assistida foi encerrada.';
                end(label, false, false); return;
            }
            authorizationState.textContent = 'Aguardando o consentimento no Tray...';
            timer = setTimeout(() => poll(gen),1000); // Consent/control only; interactive bytes use WS exclusively.
        } catch (_) { if (gen===generation) end('Falha ao consultar o estado do consentimento.'); }
    }
    function openAuthorizationDialog() {
        if (panel.dataset.inlineAuthorization !== 'true') {
            submitAuthorization(null);
            return;
        }
        authorizationOptions.hidden = false;
        authorizationWait.hidden = true;
        authorizationModal.hidden = false;
        authorizationDuration.focus();
    }
    function closeAuthorizationDialog() {
        authorizationModal.hidden = true;
        restoreFocus();
    }
    function showAuthorizationWait(text) {
        authorizationOptions.hidden = true;
        authorizationWait.hidden = false;
        authorizationState.textContent = text;
        authorizationModal.hidden = false;
        authorizationCancel.focus();
    }
    function closeAuthorizationWait() {
        authorizationModal.hidden = true;
        authorizationWait.hidden = true;
        authorizationOptions.hidden = false;
    }
    authorizationClose.addEventListener('click', closeAuthorizationDialog);
    authorizationCancel.addEventListener('click', () => end('Cancelado'));
    authorizationDismiss.addEventListener('click', () => {
        if (!authorizationWait.hidden) end('Cancelado');
        else closeAuthorizationDialog();
    });
    async function submitAuthorization(minutes) {
        if (minutes !== null && ![15,30,60].includes(minutes)) return;
        persistShell();
        shell?.classList.add('is-terminal-active');
        showAuthorizationWait('Solicitando autorização...');
        const taskPanel = document.querySelector('[data-endpoint-tab-panel="tasks"]');
        if (taskPanel?.hidden) document.querySelector('[data-endpoint-tab="tasks"]')?.click();
        const disclosure = document.querySelector('[data-terminal-conpty-panel]');
        if (disclosure) disclosure.open = true;
        start.disabled=true; stop.disabled=false; show('Aguardando consentimento');
        const gen=++generation, at=performance.now();
        try {
            const payload = {type:'request',protocol:1,mode:'conpty'};
            if (minutes !== null) payload.authorization_minutes = minutes;
            const value = await request(panel.dataset.requestUrl,payload);
            if (gen !== generation) { cancel(value.session_id); return; }
            session=value; metric('request_to_authorized',performance.now()-at);
            authorizationState.textContent = 'Pedido enviado. Aprove o consentimento no Tray da sessão Windows correta.';
            poll(gen);
        } catch (_) { if(gen===generation) end('Não foi possível solicitar a autorização.'); }
    }
    authorizationForm.addEventListener('submit', event => {
        event.preventDefault();
        if (!authorizationForm.reportValidity()) return;
        submitAuthorization(Number(authorizationDuration.value));
    });
    start.addEventListener('click', openAuthorizationDialog);
    stop.addEventListener('click',() => end('Encerrado'));
    closeButton?.addEventListener('click', () => end('Encerrado'));
    minimize?.addEventListener('click', () => {
        if (!session || !shell) return;
        shell.hidden = true;
        if (dock) dock.hidden = false;
    });
    dock?.addEventListener('click', restoreMinimizedShell);
    function end(label, notify=true, beacon=false) {
        endTerminal(label, notify, beacon);
        if (shellPersisted) restoreShell();
        minimize.hidden = true;
    }
    window.addEventListener('pagehide',() => end('Encerrado',true,true));
    start.disabled=false;
    document.addEventListener('nightowl:terminal-mode-selected', event => {
        if (event.detail?.mode !== 'conpty') return;
        persistShell();
        shell.hidden = false;
        const disclosure = document.querySelector('[data-terminal-conpty-panel]');
        if (disclosure) disclosure.open = true;
        if (!start.disabled) start.click();
    });
})();
