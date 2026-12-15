const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require('playwright');

const read = path => fs.readFileSync(path, 'utf8');
const admin = read('templates/dashboard/terminal_admin_auth.html')
    .replace(/data-url="[^"]*"/, 'data-url="/session"')
    .replace(/data-inline-authorization="[^"]*"/, 'data-inline-authorization="true"')
    .replace('{% csrf_token %}', '<input name="csrfmiddlewaretoken" value="test">');
const payload = {endpoint: {id: 'pilot', hostname: 'PILOT'}, jobs: [], terminal_sessions: [{
    sessionId: 'session-1', modeLabel: 'Administrativo', statusLabel: 'Falha de autenticação',
    badgeStatus: 'failed', operator: 'operator', createdAt: '2026-01-01T12:00:00Z',
    windowsAccount: 'LAB\\admin', sid: 'S-1-5-21-1', integrity: 12288,
    timeline: [{event: 'Autenticação Windows rejeitada', timestamp: '2026-01-01T12:00:00Z'}]
}]};

(async () => {
    const browser = await chromium.launch(process.env.NIGHTOWL_TEST_CHROME
        ? {executablePath: process.env.NIGHTOWL_TEST_CHROME} : {channel: 'chrome'});
    try {
        const page = await browser.newPage({viewport: {width: 1440, height: 900}});
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.route('https://nightowl.test/**', route => {
            const path = new URL(route.request().url()).pathname;
            if (path.startsWith('/api/endpoints/')) return route.fulfill({json: payload});
            if (path === '/session') return route.fulfill({json: {
                session_id: '00000000-0000-0000-0000-000000000001', mode: 'admin_auth', execution: true,
                websocket_path: '/ws/terminal/00000000-0000-0000-0000-000000000001/operator/',
                credential: 'synthetic-ticket-012345678901234567890123456789'
            }});
            return route.fulfill({contentType: 'text/html', body:
                '<div data-endpoint-detail><div data-overview-slot="jobs-body"></div></div>' +
                '<aside data-endpoint-drawer><span data-endpoint-drawer-title></span>' +
                '<span data-endpoint-drawer-subtitle></span><span data-endpoint-drawer-kicker></span>' +
                '<div data-endpoint-drawer-body></div></aside>' + admin});
        });
        await page.goto('https://nightowl.test/');
        await page.addStyleTag({content: read('static/css/endpoint_terminal.css')});
        await page.evaluate(() => {
            window.WebSocket = class {
                static OPEN = 1;
                constructor() { this.readyState = 1; this.bufferedAmount = 0; window.testSocket = this; }
                send() {}
                close() { this.closed = true; }
            };
            window.Terminal = class {
                constructor() { this.parser = {registerOscHandler() {}}; this.cols = 80; this.rows = 24; }
                loadAddon() {}
                open(node) { node.textContent = 'Terminal ativo'; }
                onData() {}
                focus() {}
                resize() {}
                write(value) { document.querySelector('[data-screen]').append(String.fromCharCode(...value)); }
                dispose() { this.disposed = true; }
            };
            window.FitAddon = {FitAddon: class {fit() {}}};
        });
        await page.addScriptTag({path: 'static/js/endpoint_detail.js'});
        // An embedded payload avoids relying on a real API in this isolated browser fixture.
        await page.evaluate(() => {
            const root = document.querySelector('[data-endpoint-detail]');
            root.dataset.endpointId = 'pilot';
            window.dispatchEvent(new Event('nightowl:job-updated'));
        });
        const detail = page.locator('[data-open-terminal-session="session-1"]');
        await detail.waitFor();
        await detail.click();
        assert.match(await page.locator('[data-endpoint-drawer-body]').innerText(), /Autenticação Windows rejeitada/);
        await page.addScriptTag({path: 'static/js/terminal_admin_auth.js'});
        await page.evaluate(() => document.dispatchEvent(new CustomEvent('nightowl:terminal-mode-selected',
            {detail: {mode: 'admin_auth'}})));
        await page.locator('[data-windows-account]').fill('admin');
        await page.locator('[data-windows-password]').fill('synthetic-password');
        await page.locator('[data-auth-modal] button[type="submit"]').click();
        await page.waitForFunction(() => !!window.testSocket);
        await page.evaluate(() => {
            const ws = window.testSocket;
            ws.onopen();
            ws.onmessage({data: JSON.stringify({type: 'transport_ready', mode: 'admin_auth', execution: true})});
            ws.onmessage({data: JSON.stringify({type: 'ready', mode: 'admin_auth', execution: true,
                identity: {sid: 'S-1-5-21-1', integrity: 12288, elevated: true, windows_session_id: 1,
                    account_name: 'LAB\\admin', display_name: 'Admin'}})});
        });
        await page.locator('[data-terminal-minimize]').click();
        assert(await page.locator('[data-terminal-modal]').evaluate(node => node.classList.contains('is-terminal-minimized')));
        await page.evaluate(() => {
            const frame = new Uint8Array(10); frame[0] = 1; frame[8] = 1; frame[9] = 65;
            window.testSocket.onmessage({data: frame.buffer});
        });
        assert.match(await page.locator('[data-screen]').innerText(), /Terminal ativoA/);
        await page.setViewportSize({width: 390, height: 844});
        const box = await page.locator('[data-terminal-dialog]').boundingBox();
        assert(box.x >= 0 && box.x + box.width <= 390);
        await page.locator('[data-terminal-minimize]').click();
        assert.equal(await page.locator('[data-terminal-modal]').evaluate(node =>
            node.classList.contains('is-terminal-minimized')), false);
        await page.locator('[data-terminal-close]').click();
        assert(await page.evaluate(() => window.testSocket.closed));
        assert.deepEqual(errors, []);
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
