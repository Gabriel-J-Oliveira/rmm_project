const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {chromium} = require('playwright');

(async () => {
    const root = path.resolve(__dirname, '../..');
    const chromePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath), 'Verified Chrome path required');
    const artifacts = process.env.NIGHTOWL_SCREENSHOT_DIR || path.join(os.tmpdir(), 'nightowl-windows-update');
    fs.mkdirSync(artifacts, {recursive: true});
    const endpointId = 'd58f6922-90dc-4c03-b445-75b565123456';
    const previewId = 'b9093421-0123-4b98-8123-456789abcdef';
    const installId = 'a8093421-0123-4b98-8123-456789abcdef';
    const updateId = '09093421-0123-4b98-8123-456789abcdef';
    const calls = [];
    const browser = await chromium.launch({headless: true, executablePath: chromePath});
    try {
        const page = await browser.newPage({viewport: {width: 1440, height: 900}});
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const css = fs.readFileSync(path.join(root, 'static/css/endpoint_windows_update.css'), 'utf8');
        await page.setContent(`<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
            body{margin:0;background:#151722;color:#f3f4f6;font:14px Arial;--sidebar:#171922;--text-primary:#f3f4f6;--text-secondary:#b8bdc9;--border:#454a57;--border-active:#7d4bd1;--card:#20232e;--online:#35d388;--offline:#e06d78;--soft-purple:#af8be7;--purple-glow:#28203a}
            ${css}</style><body class="page-endpoint-detail"><section data-endpoint-detail data-endpoint-id="${endpointId}" style="padding:24px"><h1>CS-CVEL-0281</h1><button type="button" data-windows-update-open>Instalar atualizações autorizadas</button></section>
            <dialog class="endpoint-windows-update-dialog" data-windows-update-dialog aria-labelledby="windows-update-title" aria-describedby="windows-update-status"><div class="endpoint-windows-update-frame">
            <header><div><span>Windows Update · origem definida pelas políticas do Windows</span><h2 id="windows-update-title">Atualizações autorizadas</h2><p>CS-CVEL-0281</p></div><button type="button" data-windows-update-close aria-label="Fechar">×</button></header>
            <p data-windows-update-status id="windows-update-status" role="status" aria-live="polite">A consulta ainda não foi iniciada.</p><div data-windows-update-content></div>
            <footer><span>Drivers, upgrades, previews e opcionais são excluídos. O NightOwl não reinicia o endpoint.</span><button type="button" data-windows-update-close>Fechar</button></footer></div></dialog>`);
        await page.evaluate(({endpointId, previewId, installId, updateId}) => {
            const calls = [];
            window.__windowsUpdateCalls = calls;
            Object.defineProperty(document, 'cookie', {configurable: true, value: 'csrftoken=synthetic-csrf'});
            if (!crypto.randomUUID) crypto.randomUUID = () => 'e9093421-0123-4b98-8123-456789abcdef';
            const response = (body, status = 200) => Promise.resolve(new Response(JSON.stringify(body),
                {status, headers: {'Content-Type': 'application/json'}}));
            window.fetch = async (url, options = {}) => {
                const method = options.method || 'GET';
                const path = new URL(url, 'http://localhost/').pathname;
                const body = options.body ? JSON.parse(options.body) : {};
                calls.push({method, path, body});
                if (path.endsWith('/jobs/' + previewId + '/')) return response({job_id: previewId,
                    status: 'completed', updates: [{update_id: updateId, revision: 2, category: 'security',
                        title: '<img src=x onerror=alert(1)> Synthetic security update', kb_ids: ['KB1234567']}],
                    preview_sha256: 'a'.repeat(64)});
                if (path.endsWith('/jobs/' + installId + '/')) return response({job_id: installId, status: 'completed',
                    result: {selection_state: 'updates_selected', updates: [{update_id: updateId, revision: 2,
                        category: 'security', status: 'installed_verified', hresult: ''}],
                        reboot_pending: true, reboot_pending_reasons: ['windows_update_agent']}});
                if (method === 'GET') return response({endpoint_id: endpointId, install_enabled: true, install_capability: true});
                if (body.action === 'preview') return response({job_id: previewId, status: 'queued'}, 202);
                if (body.action === 'install') return response({job_id: installId, status: 'queued'}, 202);
                return response({error: 'unexpected_request'}, 400);
            };
        }, {endpointId, previewId, installId, updateId});
        await page.addScriptTag({path: path.join(root, 'static/js/endpoint_windows_update.js')});
        await page.locator('[data-windows-update-open]').click();
        const dialog = page.locator('[data-windows-update-dialog]');
        await dialog.waitFor({state: 'visible'});
        await page.locator('.wu-row').waitFor({timeout: 10000}).catch(async error => {
            throw new Error(error.message + ' status=' + await page.locator('[data-windows-update-status]').innerText() +
                ' calls=' + JSON.stringify(await page.evaluate(() => window.__windowsUpdateCalls)));
        });
        assert.equal(await dialog.locator('img').count(), 0, 'update title is escaped as text');
        const desktop = await dialog.evaluate(node => ({rect: node.getBoundingClientRect().toJSON(),
            viewport: innerWidth, scrollWidth: node.scrollWidth, clientWidth: node.clientWidth}));
        assert(desktop.rect.left >= 0 && desktop.rect.right <= desktop.viewport, 'desktop dialog fits viewport');
        assert(desktop.scrollWidth <= desktop.clientWidth + 1, 'desktop dialog has no horizontal overflow');
        await page.screenshot({path: path.join(artifacts, 'windows-update-desktop-preview.png'), fullPage: true});

        await page.setViewportSize({width: 390, height: 844});
        const mobile = await dialog.evaluate(node => ({rect: node.getBoundingClientRect().toJSON(),
            viewport: innerWidth, scrollWidth: node.scrollWidth, clientWidth: node.clientWidth,
            documentWidth: document.documentElement.scrollWidth}));
        assert(mobile.rect.left >= 0 && mobile.rect.right <= mobile.viewport, 'mobile dialog fits viewport');
        assert(mobile.scrollWidth <= mobile.clientWidth + 1, 'mobile dialog has no horizontal overflow');
        assert(mobile.documentWidth <= mobile.viewport, 'mobile page has no horizontal overflow');
        await page.screenshot({path: path.join(artifacts, 'windows-update-mobile-preview.png'), fullPage: true});

        await page.locator('[data-wu-index]').check();
        const install = page.locator('[data-wu-install]');
        assert.equal(await install.isDisabled(), true, 'confirmation is required');
        await page.locator('[data-wu-confirm]').check();
        assert.equal(await install.isDisabled(), false, 'explicit selection and confirmation enable install');
        await install.click();
        await page.getByText('Instalada e verificada').waitFor();
        await page.getByText(/reinicialização pendente/).waitFor();
        assert(errors.length === 0, 'browser errors: ' + JSON.stringify(errors));
        assert(await page.evaluate(() => window.__windowsUpdateCalls.some(call =>
            call.method === 'POST' && call.body.action === 'install')), 'install flow reached its API contract');
        await page.screenshot({path: path.join(artifacts, 'windows-update-mobile-result.png'), fullPage: true});
        console.log(`PASS Windows Update UI: preview, explicit confirmation, result/reboot state, escaping, desktop/mobile; screenshots=${artifacts}`);
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
