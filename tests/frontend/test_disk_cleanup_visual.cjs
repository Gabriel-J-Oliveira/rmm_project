const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {chromium} = require('playwright');

(async () => {
    const root = path.resolve(__dirname, '../..');
    const chromePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath), 'Verified Chrome path required');
    const artifacts = process.env.NIGHTOWL_SCREENSHOT_DIR || path.join(os.tmpdir(), 'nightowl-disk-cleanup');
    fs.mkdirSync(artifacts, {recursive: true});
    const endpointId = 'd58f6922-90dc-4c03-b445-75b565123456';
    const previewId = 'a1093421-0123-4b98-8123-456789abcdef';
    const executeId = 'b2093421-0123-4b98-8123-456789abcdef';
    const calls = [];
    const browser = await chromium.launch({headless: true, executablePath: chromePath});
    try {
        const page = await browser.newPage({viewport: {width: 1440, height: 900}});
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        const css = fs.readFileSync(path.join(root, 'static/css/endpoint_disk_cleanup.css'), 'utf8');
        await page.setContent(`<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
            body{margin:0;background:#151722;color:#f3f4f6;font:14px Arial;--sidebar:#171922;--text-primary:#f3f4f6;--text-secondary:#b8bdc9;--border:#454a57;--border-active:#7d4bd1;--card:#20232e;--online:#35d388;--offline:#e06d78;--soft-purple:#af8be7;--purple-glow:#28203a}
            ${css}</style><body class="page-endpoint-detail"><section data-endpoint-detail data-endpoint-id="${endpointId}" style="padding:24px"><h1>Piloto sintético</h1><button type="button" data-disk-cleanup-open disabled>Limpeza de disco</button></section>
            <dialog class="endpoint-disk-cleanup-dialog" data-disk-cleanup-dialog><div class="endpoint-disk-cleanup-frame"><header><div><span>Manutenção nativa · escopo fechado</span><h2 id="disk-cleanup-title">Limpeza de disco</h2><p>Piloto sintético</p></div><button type="button" data-disk-cleanup-close aria-label="Fechar">×</button></header>
            <p id="disk-cleanup-status" data-disk-cleanup-status role="status" aria-live="polite"></p><div data-disk-cleanup-content></div><footer><span>Estimativa não equivale a espaço recuperado.</span><button type="button" data-disk-cleanup-close>Fechar</button></footer></div></dialog>`);
        await page.evaluate(({endpointId, previewId, executeId}) => {
            window.__diskCleanupCalls = [];
            Object.defineProperty(document, 'cookie', {configurable: true, value: 'csrftoken=synthetic-csrf'});
            crypto.randomUUID = () => 'c3093421-0123-4b98-8123-456789abcdef';
            const response = (body, status = 200) => Promise.resolve(new Response(JSON.stringify(body),
                {status, headers: {'Content-Type': 'application/json'}}));
            const items = [
                {item_id: 'a'.repeat(64), category: 'windows_temp', size_bytes: 2048, last_write_utc: '2026-01-01T00:00:00.0000000Z'},
                {item_id: 'b'.repeat(64), category: 'windows_temp', size_bytes: 1024, last_write_utc: '2026-01-02T00:00:00.0000000Z'}
            ];
            window.fetch = async (url, options = {}) => {
                const method = options.method || 'GET';
                const pathname = new URL(url, 'http://localhost/').pathname;
                const body = options.body ? JSON.parse(options.body) : {};
                window.__diskCleanupCalls.push({method, pathname, body});
                if (method === 'GET' && pathname.endsWith('/jobs/' + previewId + '/')) return response({job_id: previewId,
                    status: 'completed', result: {mode: 'preview', preview_sha256: 'd'.repeat(64),
                        items, eligible_count_by_category: {windows_temp: 2}, estimated_bytes_by_category: {windows_temp: 3072},
                        skipped_by_category_reason: {'windows_temp:in_use': 1}, scan_limited: false, free_space_before_bytes: 100000}});
                if (method === 'GET' && pathname.endsWith('/jobs/' + executeId + '/')) return response({job_id: executeId,
                    status: 'completed', result: {mode: 'execute', status: 'completed', bytes_removed: 3072,
                        free_space_delta_bytes: 3072, free_space_before_bytes: 100000, free_space_after_bytes: 103072,
                        skipped_by_reason: {}, scan_limited: false}});
                if (method === 'GET') return response({endpoint_id: endpointId, machine_id: 'synthetic-machine', enabled: true,
                    can_preview: true, can_execute: true, capability: true});
                if (body.action === 'preview') return response({job_id: previewId, status: 'queued'}, 202);
                if (body.action === 'execute') return response({job_id: executeId, status: 'queued'}, 202);
                return response({error: 'unexpected_request'}, 400);
            };
        }, {endpointId, previewId, executeId});
        await page.addScriptTag({path: path.join(root, 'static/js/endpoint_disk_cleanup.js')});
        await page.waitForFunction(() => !document.querySelector('[data-disk-cleanup-open]').disabled);
        await page.locator('[data-disk-cleanup-open]').click();
        const dialog = page.locator('[data-disk-cleanup-dialog]');
        await dialog.waitFor({state: 'visible'});
        assert.match(await page.locator('[data-dc-max]').getAttribute('max'), /^10240$/);
        assert.match(await page.locator('[data-disk-cleanup-content]').innerText(), /máximo 10 GB/i);
        await page.locator('[data-dc-preview]').click();
        await page.waitForFunction(() => window.__diskCleanupCalls.some(call =>
            call.method === 'POST' && call.body.action === 'preview'));
        const previewCall = await page.evaluate(() => window.__diskCleanupCalls.find(call =>
            call.method === 'POST' && call.body.action === 'preview'));
        assert.equal(previewCall.body.parameters.max_bytes, 1024 * 1024 * 1024,
            'the visible 1024 MB default is sent as 1 GiB');
        await page.getByText('3 KB', {exact: true}).waitFor();
        await page.locator('[data-disk-cleanup-content] details summary').click();
        await page.getByText('windows_temp · in_use: 1').waitFor();
        const desktop = await dialog.evaluate(node => ({rect: node.getBoundingClientRect().toJSON(), viewport: innerWidth,
            scrollWidth: node.scrollWidth, clientWidth: node.clientWidth}));
        assert(desktop.rect.left >= 0 && desktop.rect.right <= desktop.viewport, 'desktop modal fits viewport');
        assert(desktop.scrollWidth <= desktop.clientWidth + 1, 'desktop modal has no horizontal overflow');
        await page.screenshot({path: path.join(artifacts, 'disk-cleanup-desktop-preview.png'), fullPage: true});
        await page.setViewportSize({width: 390, height: 844});
        const mobile = await dialog.evaluate(node => ({rect: node.getBoundingClientRect().toJSON(), viewport: innerWidth,
            scrollWidth: node.scrollWidth, clientWidth: node.clientWidth, documentWidth: document.documentElement.scrollWidth}));
        assert(mobile.rect.left >= 0 && mobile.rect.right <= mobile.viewport, 'mobile modal fits viewport');
        assert(mobile.scrollWidth <= mobile.clientWidth + 1 && mobile.documentWidth <= mobile.viewport, 'mobile has no horizontal overflow');
        await page.screenshot({path: path.join(artifacts, 'disk-cleanup-mobile-preview.png'), fullPage: true});
        const execute = page.locator('[data-dc-execute]');
        assert.equal(await execute.isDisabled(), true, 'explicit confirmation required');
        await page.locator('[data-dc-confirm]').check();
        assert.equal(await execute.isDisabled(), false, 'confirmation enables exact preview execution');
        await execute.click();
        await page.getByText('Bytes dos arquivos removidos: 3 KB').waitFor();
        await page.getByText('Variação observada do espaço livre: +3 KB').waitFor();
        assert(errors.length === 0, 'browser errors: ' + JSON.stringify(errors));
        const executeCalls = await page.evaluate(() => window.__diskCleanupCalls.filter(call => call.method === 'POST' && call.body.action === 'execute'));
        assert.equal(executeCalls.length, 1, 'one confirmed execution request');
        assert.equal(executeCalls[0].body.preview_job_id, previewId, 'execution binds to the completed preview job returned by the API');
        assert.equal(executeCalls[0].body.preview_sha256, 'd'.repeat(64), 'execution bound to exact preview hash');
        assert(!Object.keys(executeCalls[0].body).some(key => /path|command/i.test(key)), 'no path or command parameter accepted');
        await page.screenshot({path: path.join(artifacts, 'disk-cleanup-mobile-result.png'), fullPage: true});

        const unavailablePage = await browser.newPage();
        await unavailablePage.setContent(`<base href="http://localhost/"><section data-endpoint-detail data-endpoint-id="${endpointId}">
            <button type="button" data-disk-cleanup-open disabled>Limpeza de disco</button></section>
            <dialog data-disk-cleanup-dialog><p data-disk-cleanup-status></p><div data-disk-cleanup-content></div>
            <button type="button" data-disk-cleanup-close>Fechar</button></dialog>`);
        await unavailablePage.route('**/api/agent/disk-cleanup/**', route => route.fulfill({status: 503,
            contentType: 'application/json', body: JSON.stringify({error: 'disk_cleanup_service_unavailable'})}));
        await unavailablePage.addScriptTag({path: path.join(root, 'static/js/endpoint_disk_cleanup.js')});
        const unavailableButton = unavailablePage.locator('[data-disk-cleanup-open]');
        await unavailablePage.waitForFunction(() => document.querySelector('[data-disk-cleanup-open]').disabled &&
            document.querySelector('[data-disk-cleanup-open]').title.includes('disk_cleanup_service_unavailable'));
        assert.equal(await unavailableButton.isDisabled(), true);
        assert.match(await unavailableButton.getAttribute('title'), /disk_cleanup_service_unavailable/,
            'Availability request errors must retain their concrete API code instead of becoming forbidden');
        assert.doesNotMatch(await unavailableButton.getAttribute('title'), /não tem autorização/);
        await unavailablePage.close();
        console.log(`PASS disk cleanup UI: preview, category estimates, explicit confirmation, results, desktop/mobile, and exact availability error; screenshots=${artifacts}`);
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
