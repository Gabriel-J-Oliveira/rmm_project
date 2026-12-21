const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');

class Element {
    constructor() {
        this.hidden = false; this.value = ''; this.textContent = ''; this.children = []; this.listeners = {};
        this.dataset = {}; this.style = {}; this.disabled = false; this.offsetWidth = 190; this.offsetHeight = 120;
        const classes = new Set();
        this.classList = {toggle(name) { if (classes.has(name)) { classes.delete(name); return false; } classes.add(name); return true; },
            remove(name) { classes.delete(name); }, contains(name) { return classes.has(name); }};
    }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    click() { this.listeners.click?.({preventDefault(){}}); }
    focus() {}
    append(...nodes) { this.children.push(...nodes); nodes.forEach(node => { node.parentElement = this; }); }
    replaceChildren(...nodes) { this.children = nodes; }
    setAttribute(name, value) { this[name] = value; }
    getBoundingClientRect() { return {left: 0, top: 0, width: 800, height: 450}; }
    dispatchEvent(event) { events.push(event); }
    querySelector(selector) { return this.nodes?.[selector]; }
}

const events = [], panel = new Element(), nodes = {};
for (const key of ['[data-auth-modal]','[data-terminal-modal]','[data-terminal-dialog]','[data-terminal-status]',
    '[data-connection-indicator]','[data-identity]','[data-identity-technical]','[data-auth-principal]','[data-screen]','[data-terminal-stage]','[data-terminal-notice]',
    '[data-terminal-context-menu]','[data-terminal-copy]','[data-terminal-paste]','[data-terminal-paste-execute]',
    '[data-cancel]','[data-terminal-close]','[data-terminal-minimize]','[data-admin-terminal-restore]','[data-auth-status]']) nodes[key] = new Element();
nodes['[data-auth-modal]'].hidden = true;
nodes['[data-terminal-modal]'].hidden = true;
nodes['[data-screen]'].hidden = true;
nodes['[data-terminal-context-menu]'].hidden = true;
nodes['[data-terminal-minimize]'].hidden = true;
nodes['[data-admin-terminal-restore]'].hidden = true;
panel.nodes = nodes; panel.dataset = {url: '/session', endpoint: 'CS-LAB-01', inlineAuthorization: 'true'};
const form = new Element(), submit = new Element();
form.elements = {password: new Element(), account: new Element(), csrfmiddlewaretoken: {value: 'csrf'}};
const domain = new Element(), duration = new Element();
domain.value = 'CONTROL'; duration.value = '30';
form.nodes = {'[type=submit]': submit, '[data-windows-account]': form.elements.account,
    '[data-windows-domain]': domain, '[data-admin-authorization-duration]': duration,
    '[data-windows-password]': form.elements.password, 'input[name="csrfmiddlewaretoken"]': form.elements.csrfmiddlewaretoken};
form.reportValidity = () => true; nodes.form = form;
const open = new Element(), storage = new Map([
    ['nightowl.terminal.accounts.operator-1.endpoint-1', JSON.stringify(['legacy-user'])],
    ['nightowl.preferences.theme', 'dark']
]);
const localStorage = {
    get length() { return storage.size; },
    key(index) { return [...storage.keys()][index] ?? null; },
    getItem(key) { return storage.get(key) ?? null; },
    setItem(key, value) { storage.set(key, value); },
    removeItem(key) { storage.delete(key); }
};
const documentListeners = {};
const body = new Element();
const document = {
    body,
    activeElement: null,
    querySelector: selector => selector === '[data-admin-auth]' ? panel : null,
    addEventListener(type, listener) { (documentListeners[type] ||= []).push(listener); },
    dispatchEvent(event) { for (const listener of documentListeners[event.type] || []) listener(event); }
};
let ws;
class Socket {
    constructor() { ws = this; this.readyState = 1; this.bufferedAmount = 0; this.sent = []; }
    send(value) { this.sent.push(value); }
    close() { this.closed = true; }
}
Socket.OPEN = 1;
let terminalInstance;
class Term {
    constructor(options) { this.options = options; this.parser = {registerOscHandler(){}}; this.cols = 80; this.rows = 24; terminalInstance = this; }
    loadAddon() {}
    open() {}
    onData(callback) { this.onDataCallback = callback; }
    resize() {}
    focus() {}
    dispose() { this.disposed = true; }
    write(data, callback) { this.lastWrite = data; callback?.(); }
    getSelection() { return this.selection ?? 'diagnostic output'; }
    paste(value) { this.lastPaste = value; }
}
const calls = [], clipboard = {written: '', read: 'whoami\r\nhostname', denied: false};
const context = {
    document, localStorage, location: {protocol: 'https:', hostname: 'lab', origin: 'https://lab'},
    requestAnimationFrame: callback => callback(),
    fetch: async (url, opts) => {
        calls.push([url, opts]);
        return {ok: true, json: async () => ({session_id: '00000000-0000-0000-0000-000000000001', mode: 'admin_auth', execution: true,
            websocket_path: '/ws/terminal/00000000-0000-0000-0000-000000000001/operator/', credential: 'one-use-ticket-012345678901234567890123456789'})};
    },
    WebSocket: Socket, Terminal: Term, FitAddon: {FitAddon: class {fit(){}}},
    ResizeObserver: class {observe(){} disconnect(){}}, URL, TextEncoder, Uint8Array, DataView, JSON, BigInt,
    performance: {now: (() => { let n = 10; return () => ++n; })()},
    CustomEvent: class {constructor(type, init) { this.type = type; this.detail = init.detail; }},
    navigator: {clipboard: {
        writeText: async value => {if (clipboard.denied) throw new Error('denied'); clipboard.written = value;},
        readText: async () => {if (clipboard.denied) throw new Error('denied'); return clipboard.read;}
    }},
    setTimeout, clearTimeout, window: {addEventListener(){}, confirm: () => true}
};
vm.runInNewContext(fs.readFileSync('static/js/terminal_admin_auth.js', 'utf8'), context);
const source = fs.readFileSync('static/js/terminal_admin_auth.js', 'utf8');
assert.match(fs.readFileSync('templates/dashboard/terminal_admin_auth.html', 'utf8'), /A autorização administrativa é controlada pela permissão NightOwl/);
assert(!/localStorage\.setItem|sessionStorage|indexedDB/.test(source), 'terminal UI has no credential persistence path');
for (const filename of ['static/js/terminal_admin_auth.js','static/js/endpoint_terminal.js']) {
    const script = fs.readFileSync(filename, 'utf8');
    assert(!/form\.elements\s*\.|form\.action\b/.test(script), `${filename} avoids named-form DOM clobbering`);
}

(async () => {
    assert(body.children.includes(panel), 'administrative session root is detached from dynamic endpoint panels');
    const chooseAdminMode = () => document.dispatchEvent({type: 'nightowl:terminal-mode-selected', detail: {mode: 'admin_auth'}});
    assert.equal(storage.has('nightowl.terminal.accounts.operator-1.endpoint-1'), false, 'legacy terminal account key is removed');
    assert.equal(storage.get('nightowl.preferences.theme'), 'dark', 'unrelated localStorage key is preserved');
    chooseAdminMode();
    assert.equal(nodes['[data-auth-modal]'].hidden, false, 'credentials open directly');
    assert.equal(form.elements.account.value, '');
    assert.equal(form.elements.password.value, '');
    assert.equal(domain.value, 'CONTROL');
    assert.equal(nodes['[data-auth-principal]'].textContent, 'Identidade Windows: não informada');
    const identities = [
        ['gabriel.oliveira', 'gabriel.oliveira', 'CONTROL', 'CONTROL\\gabriel.oliveira'],
        ['CONTROL\\usuario', 'usuario', 'CONTROL', 'CONTROL\\usuario'],
        ['OUTRODOMINIO\\usuario', 'usuario', 'OUTRODOMINIO', 'OUTRODOMINIO\\usuario'],
        ['usuario@dominio.example', 'usuario@dominio.example', '', 'usuario@dominio.example'],
        ['.\\usuario', 'usuario', '.', '.\\usuario'],
        ['MAQUINA\\usuario', 'usuario', 'MAQUINA', 'MAQUINA\\usuario']
    ];
    for (const [input, expectedAccount, expectedDomain, expectedDisplay] of identities) {
        form.elements.account.value = input;
        form.elements.account.listeners.input();
        assert.equal(nodes['[data-auth-principal]'].textContent, `Será autenticado como: ${expectedDisplay}`);
        if (input === 'gabriel.oliveira') continue;
        form.elements.password.value = 'synthetic-secret';
        await form.listeners.submit({preventDefault(){}});
        const requestPayload = JSON.parse(calls.at(-1)[1].body);
        assert.equal(requestPayload.mode, 'admin_auth');
        assert.equal('authorization_minutes' in requestPayload, false);
        assert.equal('password' in requestPayload, false);
        ws.onopen();
        ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
        ws.onmessage({data: JSON.stringify({type: 'windows_auth_result', result: 'accepted'})});
        assert.match(nodes['[data-auth-status]'].textContent, /confirmando a identidade do processo/);
        const identityMessage = JSON.parse(ws.sent.find(item => typeof item === 'string' && item.includes('windows_auth')));
        assert.deepEqual({account: identityMessage.account, domain: identityMessage.domain}, {account: expectedAccount, domain: expectedDomain});
        nodes['[data-cancel]'].click();
        chooseAdminMode();
    }
    const beforeInvalidFormat = calls.length;
    form.elements.account.value = 'A\\B\\C'; form.elements.password.value = 'must-be-cleared';
    await form.listeners.submit({preventDefault(){}});
    assert.equal(nodes['[data-auth-status]'].textContent, 'Formato de usuário Windows inválido.');
    assert.equal(form.elements.password.value, '', 'password is cleared when identity format is invalid');
    assert.equal(calls.length, beforeInvalidFormat, 'invalid identity must not create a session request');
    form.elements.account.value = 'LAB\\Admin';
    form.elements.password.value = 'synthetic-secret';
    await form.listeners.submit({preventDefault(){}});
    assert.equal(nodes['[data-terminal-modal]'].hidden, true, 'popup requires authenticated process identity');
    assert.equal(nodes['[data-auth-status]'].textContent, 'Solicitando conexão');
    assert.equal(form.elements.account.value, '', 'account field cleared on submit');
    assert.equal(form.elements.password.value, '', 'password field cleared on submit');
    ws.onopen();
    ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
    assert.equal(nodes['[data-terminal-status]'].textContent, 'Autenticando no Windows');
    const authMessage = JSON.parse(ws.sent[1]);
    assert.deepEqual({account: authMessage.account, domain: authMessage.domain, password: authMessage.password},
        {account: 'Admin', domain: 'LAB', password: 'synthetic-secret'});
    assert.equal(storage.size, 1, 'credentials are not written to browser storage');
    ws.onmessage({data: JSON.stringify({type: 'ready', mode: 'admin_auth', execution: true,
        identity: {sid: 'S-1-5-21-1-2-3-1001', integrity: 12288, elevated: true, windows_session_id: 1,
            display_name: 'Gabriel Oliveira', account_name: 'CONTROL\\admin'}})});
    assert.equal(nodes['[data-terminal-status]'].textContent, 'Conectado');
    assert.equal(nodes['[data-identity]'].textContent, 'Usuário logado no terminal: Gabriel Oliveira');
    assert.equal(nodes['[data-identity-technical]'].textContent, 'SID: S-1-5-21-1-2-3-1001 · Sessão Windows: 1 · Administrador elevado confirmado');
    assert.equal(nodes['[data-identity-technical]'].hidden, false);
    assert.equal(terminalInstance.options.scrollback, 2000);
    assert.equal(nodes['[data-terminal-modal]'].hidden, false);
    const activeSocket = ws, activeTerminal = terminalInstance;
    nodes['[data-terminal-minimize]'].click();
    assert.equal(nodes['[data-terminal-modal]'].hidden, false, 'floating terminal remains mounted');
    assert(nodes['[data-terminal-modal]'].classList.contains('is-terminal-minimized'));
    assert.equal(nodes['[data-terminal-dialog]']['aria-modal'], 'false');
    assert.equal(ws, activeSocket, 'minimize leaves the authenticated WebSocket alive');
    assert.equal(terminalInstance, activeTerminal, 'minimize keeps the same xterm process view');
    const frame = new Uint8Array(10); frame[0] = 1; frame[8] = 1; frame[9] = 65;
    ws.onmessage({data: frame.buffer});
    assert.equal(activeTerminal.lastWrite[0], 65, 'output continues while minimized');
    nodes['[data-terminal-minimize]'].click();
    assert.equal(nodes['[data-terminal-modal]'].hidden, false, 'restore returns the same terminal window');
    assert.equal(nodes['[data-terminal-modal]'].classList.contains('is-terminal-minimized'), false);
    assert.equal(nodes['[data-terminal-dialog]']['aria-modal'], 'true');
    assert(!JSON.stringify(events.map(event => event.detail)).includes('synthetic-secret'));
    assert(!JSON.stringify(events.map(event => event.detail)).includes('LAB'));
    assert(!JSON.stringify(events.map(event => event.detail)).includes('Admin'));
    assert(!JSON.stringify(calls).includes('synthetic-secret'));

    let prevented = false;
    nodes['[data-screen]'].listeners.keydown({ctrlKey: true, shiftKey: true, key: 'c', preventDefault(){prevented = true;}, stopPropagation(){}});
    await new Promise(resolve => setImmediate(resolve));
    assert(prevented, 'Ctrl+Shift+C is handled by the UI');
    assert.equal(clipboard.written, 'diagnostic output');
    clipboard.denied = true;
    nodes['[data-screen]'].listeners.keydown({ctrlKey: true, shiftKey: true, key: 'c', preventDefault(){}, stopPropagation(){}});
    await new Promise(resolve => setImmediate(resolve));
    assert.match(nodes['[data-terminal-notice]'].textContent, /Clipboard indisponível/);
    clipboard.denied = false;
    let plainPastePrevented = false;
    nodes['[data-screen]'].listeners.keydown({ctrlKey: true, shiftKey: false, key: 'v', preventDefault(){plainPastePrevented = true;}, stopPropagation(){}});
    await new Promise(resolve => setImmediate(resolve));
    assert(plainPastePrevented, 'Ctrl+V is handled by the terminal UI');
    assert.equal(terminalInstance.lastPaste, 'whoami\rhostname', 'Ctrl+V preserves multiline structure');
    nodes['[data-screen]'].listeners.contextmenu({preventDefault(){}, clientX: 80, clientY: 80});
    nodes['[data-terminal-paste]'].click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(terminalInstance.lastPaste, 'whoami\rhostname', 'paste preserves multiline structure without appending Enter');
    context.window.confirm = () => false;
    nodes['[data-terminal-paste-execute]'].click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(terminalInstance.lastPaste, 'whoami\rhostname', 'multiline execution cancellation sends nothing');
    context.window.confirm = () => true;
    nodes['[data-terminal-paste-execute]'].click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(terminalInstance.lastPaste, 'whoami\rhostname\r', 'execute requires explicit action');
    let ctrlCPrevented = false;
    nodes['[data-screen]'].listeners.keydown({ctrlKey: true, shiftKey: false, key: 'c', preventDefault(){ctrlCPrevented = true;}, stopPropagation(){}});
    await new Promise(resolve => setImmediate(resolve));
    assert(ctrlCPrevented, 'Ctrl+C copies when terminal text is selected');
    terminalInstance.selection = '';
    ctrlCPrevented = false;
    nodes['[data-screen]'].listeners.keydown({ctrlKey: true, shiftKey: false, key: 'c', preventDefault(){ctrlCPrevented = true;}, stopPropagation(){}});
    assert.equal(ctrlCPrevented, false, 'Ctrl+C remains available to xterm as process interrupt');
    nodes['[data-screen]'].listeners.contextmenu({preventDefault(){}, clientX: 80, clientY: 80});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(terminalInstance.lastPaste, 'whoami\rhostname', 'right click without a selection pastes directly');

    nodes['[data-terminal-close]'].click();
    assert.equal(ws.closed, true);
    assert.equal(terminalInstance.disposed, true);
    assert.equal(nodes['[data-terminal-modal]'].hidden, true);
    assert(calls.some(([url]) => url.includes('/cancel/')));

    for (const [accountName, displayName, expected] of [
        ['CONTROL\\admin', '', 'Usuário logado no terminal: CONTROL\\admin'],
        ['', '', 'Usuário logado no terminal: nome não identificado']
    ]) {
        chooseAdminMode();
        form.elements.account.value = 'SomeFormAccount'; form.elements.password.value = 'synthetic-secret';
        await form.listeners.submit({preventDefault(){}}); ws.onopen();
        ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
        ws.onmessage({data: JSON.stringify({type: 'ready', mode: 'admin_auth', execution: true,
            identity: {sid: 'S-1-5-21-1-2-3-1002', integrity: 12288, elevated: true, windows_session_id: 2,
                account_name: accountName, display_name: displayName}})});
        assert.equal(nodes['[data-identity]'].textContent, expected);
        assert.equal(nodes['[data-identity-technical]'].textContent,
            'SID: S-1-5-21-1-2-3-1002 · Sessão Windows: 2 · Administrador elevado confirmado');
        nodes['[data-terminal-close]'].click();
    }

    chooseAdminMode();
    form.elements.account.value = 'Rejected'; form.elements.password.value = 'bad-secret';
    await form.listeners.submit({preventDefault(){}}); ws.onopen();
    ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
    ws.onmessage({data: JSON.stringify({type: 'windows_auth_result', result: 'rejected'})});
    assert.match(nodes['[data-auth-status]'].textContent, /Credenciais Windows rejeitadas/);
    assert.equal(nodes['[data-terminal-modal]'].hidden, true);
    assert.equal(nodes['[data-auth-modal]'].hidden, false);
    assert.equal(form.elements.password.value, '');
    assert.equal(form.elements.account.value, '');
    assert.equal(storage.size, 1);
    assert(!JSON.stringify(calls).includes('bad-secret'));
    assert(!JSON.stringify(events.map(event => event.detail)).includes('bad-secret'));
    nodes['[data-cancel]'].click();

    chooseAdminMode(); form.elements.account.value = 'valid-but-not-admin'; form.elements.password.value = 'not-admin-secret';
    await form.listeners.submit({preventDefault(){}}); ws.onopen();
    ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
    ws.onmessage({data: JSON.stringify({type: 'windows_auth_result', result: 'rejected', reason: 'administrator_required'})});
    assert.match(nodes['[data-auth-status]'].textContent, /não recebeu token administrativo elevado/);
    assert.equal(form.elements.password.value, '');
    assert(!JSON.stringify(calls).includes('not-admin-secret'));
    nodes['[data-cancel]'].click();

    chooseAdminMode(); form.elements.account.value = 'LAB\\Admin'; form.elements.password.value = 'system-token-secret';
    await form.listeners.submit({preventDefault(){}}); ws.onopen();
    ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
    ws.onmessage({data: JSON.stringify({type: 'windows_auth_result', result: 'accepted'})});
    ws.onmessage({data: JSON.stringify({type: 'ready', mode: 'admin_auth', execution: true,
        identity: {sid: 'S-1-5-18', integrity: 16384, elevated: true, windows_session_id: 0}})});
    assert.equal(nodes['[data-terminal-status]'].textContent, 'Falha na sessão', 'SYSTEM identity is rejected by the UI');
    assert.equal(nodes['[data-identity]'].textContent, 'Usuário logado no terminal: identidade Windows não confirmada');
    assert.equal(nodes['[data-identity-technical]'].hidden, true);
    assert.equal(form.elements.password.value, '');
    assert.equal(nodes['[data-terminal-modal]'].hidden, true);
    nodes['[data-cancel]'].click();

    const startFailedAttempt = async () => {
        chooseAdminMode(); form.elements.account.value = 'LAB\\Admin'; form.elements.password.value = 'temporary-secret';
        await form.listeners.submit({preventDefault(){}}); ws.onopen();
        ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
    };
    for (const [code, expected] of [
        ['unsupported_control', /handshake do terminal/],
        ['admin_terminal_start_failed', /não conseguiu iniciar o processo/],
        ['session_expired_or_revoked', /expirou ou foi revogada/],
        ['join_timeout', /expirou antes que o agente/]
    ]) {
        await startFailedAttempt();
        const queuedClose = ws.onclose;
        ws.onmessage({data: JSON.stringify({type: 'closed', code})});
        assert.match(nodes['[data-auth-status]'].textContent, expected, `${code} is explained to the operator`);
        queuedClose?.();
        assert.match(nodes['[data-auth-status]'].textContent, expected, `${code} survives a queued socket close`);
        nodes['[data-cancel]'].click();
    }

    await startFailedAttempt();
    ws.onmessage({data: JSON.stringify({type: 'error', code: 'conpty_start_failed'})});
    assert.match(nodes['[data-auth-status]'].textContent, /não conseguiu iniciar o terminal interativo/);
    nodes['[data-cancel]'].click();

    await startFailedAttempt();
    ws.onerror();
    assert.match(nodes['[data-auth-status]'].textContent, /Falha de conexão com o serviço de terminal/);
    nodes['[data-cancel]'].click();

    await startFailedAttempt();
    ws.onmessage({data: JSON.stringify({type: 'ready', mode: 'admin_auth', execution: true,
        identity: {sid: 'S-1-5-21-1-2-3-1002', integrity: 12288, elevated: true, windows_session_id: 2}})});
    ws.onmessage({data: JSON.stringify({type: 'closed', code: 'disconnected'})});
    assert.equal(nodes['[data-terminal-status]'].textContent, 'Sessão encerrada.');
    nodes['[data-cancel]'].click();

    chooseAdminMode(); form.elements.account.value = 'cancel-me'; form.elements.password.value = 'cancel-secret';
    nodes['[data-cancel]'].click();
    assert.equal(form.elements.account.value, ''); assert.equal(form.elements.password.value, '');
    assert.equal(nodes['[data-auth-modal]'].hidden, true);
    console.log('terminal admin UI: direct credential modal, scoped storage cleanup, staged connection, authenticated identity, clipboard and secret cleanup OK');
})().catch(error => { console.error(error); process.exitCode = 1; });
