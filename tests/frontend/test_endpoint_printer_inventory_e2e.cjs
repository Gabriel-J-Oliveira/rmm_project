const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {chromium} = require('playwright');

let phase = 'initialization';
(async () => {
    const server = process.env.NIGHTOWL_E2E_SERVER;
    assert(/^http:\/\/(localhost|127\.0\.0\.1):\d+$/.test(server));
    const chromePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath),
        'NIGHTOWL_TEST_CHROME must point to the verified browser executable');
    const endpointId = process.env.NIGHTOWL_E2E_ENDPOINT;
    assert(endpointId, 'Synthetic endpoint context is required');
    const inventoryPath = '/api/agent/printer-inventory/' + endpointId + '/';
    const browser = await chromium.launch({headless: true, executablePath: chromePath});
    try {
        const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
        await context.addCookies([{name: 'sessionid', value: process.env.NIGHTOWL_E2E_SESSION, url: server}]);
        const page = await context.newPage();
        const pageErrors = [];
        const api = {requests: 0, polls: 0, csrf: '', writesOutsideCollection: 0};
        const collectedAt = new Date().toISOString();
        page.on('pageerror', error => pageErrors.push(error.name));
        await page.route('**/api/agent/printer-inventory/**', async route => {
            const request = route.request();
            const url = new URL(request.url());
            assert(url.pathname.startsWith(inventoryPath));
            if (request.method() === 'GET' && url.pathname === inventoryPath) {
                return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
                    available: true, reason_code: '', can_request: true, machine_id: 'synthetic-machine-id',
                    inventory: null, received_at: null
                })});
            }
            if (request.method() === 'POST' && url.pathname === inventoryPath) {
                api.requests++;
                api.csrf = request.headers()['x-csrftoken'] || '';
                const body = request.postDataJSON();
                assert.deepEqual(Object.keys(body), ['request_id']);
                assert.match(body.request_id, /^[0-9a-f-]{36}$/i);
                return route.fulfill({status: 202, contentType: 'application/json', body: JSON.stringify({
                    job_id: 'printer-job-synthetic-1', status: 'queued', request_id: body.request_id
                })});
            }
            if (request.method() === 'GET' && url.pathname === inventoryPath + 'jobs/printer-job-synthetic-1/') {
                api.polls++;
                return route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
                    job_id: 'printer-job-synthetic-1', status: 'completed', finished_at: collectedAt,
                    inventory: {
                        schema_version: 1, machine_id: 'synthetic-machine-id', read_only: true,
                        collected_at: collectedAt, collection_status: 'available', error_code: null,
                        total_printers: 1, printers: [{name: 'FollowMe Synthetic Queue', queue_type: 'shared',
                            server: 'print-synthetic.example.invalid', share_name: 'FollowMe',
                            driver: {name: 'Synthetic Driver', version: '1.2.3', architecture: 'Windows x64', information_status: 'available'},
                            port: {name: 'TCP-SYNTHETIC', protocol: 'TCP', address: '192.0.2.10', information_status: 'available'},
                            queue_status: 'ready', context: 'machine', gpo_origin: 'unknown', default_status: 'unavailable'}],
                        context: {scope: 'machine', default_printer_status: 'unavailable', default_printer: null},
                        spooler: {status: 'running', information_status: 'available'}
                    }
                })});
            }
            if (request.method() !== 'GET') api.writesOutsideCollection++;
            return route.fulfill({status: 404, contentType: 'application/json', body: '{"error":"unexpected_request"}'});
        });

        const repoRoot = path.resolve(__dirname, '../..');
        await page.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (url.origin !== server) return route.abort();
            if (!url.pathname.startsWith('/static/')) return route.fallback();
            const staticRoot = path.join(repoRoot, 'static');
            const file = path.resolve(staticRoot, decodeURIComponent(url.pathname.slice('/static/'.length)));
            assert(file.startsWith(staticRoot + path.sep), 'Static path escaped the source tree');
            if (!fs.existsSync(file)) return route.fulfill({status: 404, body: ''});
            const contentType = file.endsWith('.js') ? 'application/javascript' :
                file.endsWith('.css') ? 'text/css' : 'application/octet-stream';
            return route.fulfill({body: fs.readFileSync(file), contentType});
        });

        phase = 'endpoint_page';
        await page.goto(server + process.env.NIGHTOWL_E2E_ENDPOINT_URL);
        assert.equal(await page.locator('[data-endpoint-detail]').getAttribute('data-endpoint-id'), endpointId);
        await page.locator('[data-endpoint-tab="inventory"]').click();
        const panel = page.locator('[data-endpoint-tab-panel="inventory"]');
        await panel.waitFor({state: 'visible'});
        assert((await panel.innerText()).includes('Impressoras'));
        assert((await panel.innerText()).includes('Filas, drivers, portas e estado.'));
        assert.equal(await panel.locator('[data-printer-rows] tr').count(), 1,
            'The endpoint template should render the persisted synthetic inventory before refresh.');

        phase = 'manual_read_only_collection';
        await panel.locator('[data-printer-refresh]').click();
        await panel.getByText('FollowMe Synthetic Queue', {exact: true}).waitFor();
        assert.equal(api.requests, 1, 'A single explicit refresh should create one read-only request.');
        assert.equal(api.polls, 1);
        assert(api.csrf.length > 0, 'The session request must carry CSRF protection.');
        assert.equal(api.writesOutsideCollection, 0, 'The UI must not invoke any printer write operation.');
        assert((await panel.innerText()).includes('Spooler: running'));
        assert((await panel.innerText()).includes('GPO: não comprovada'));
        assert.equal(await panel.locator('[data-printer-rows] tr').count(), 1);
        assert.equal(await panel.locator('img').count(), 0);

        const artifacts = process.env.NIGHTOWL_E2E_ARTIFACT_DIR || os.tmpdir();
        const artifactDir = path.join(artifacts, 'nightowl-printer-inventory');
        fs.mkdirSync(artifactDir, {recursive: true});
        phase = 'desktop_screenshot';
        await page.screenshot({path: path.join(artifactDir, 'printer-inventory-desktop.png'), fullPage: true});

        phase = 'mobile_layout';
        await page.setViewportSize({width: 390, height: 844});
        const dimensions = await panel.evaluate(node => ({
            viewport: innerWidth, panelWidth: node.getBoundingClientRect().width,
            documentWidth: document.documentElement.scrollWidth,
            tableClient: node.querySelector('.printer-inventory__table-wrap').clientWidth,
            tableScroll: node.querySelector('.printer-inventory__table-wrap').scrollWidth
        }));
        assert(dimensions.panelWidth <= dimensions.viewport + 1 && dimensions.documentWidth <= dimensions.viewport + 1,
            'Printer inventory overflows mobile viewport: ' + JSON.stringify(dimensions));
        assert(dimensions.tableClient <= dimensions.panelWidth + 1 && dimensions.tableScroll > dimensions.tableClient,
            'Wide printer table should scroll inside the panel without widening it: ' + JSON.stringify(dimensions));
        await page.screenshot({path: path.join(artifactDir, 'printer-inventory-mobile.png'), fullPage: true});
        assert.deepEqual(pageErrors, [], 'Endpoint page must not produce JavaScript errors.');
        console.log('PASS printer inventory browser: endpoint inventory tab, authenticated synthetic read-only refresh, collected queue details, desktop/mobile layout and no remote write operations. Screenshots: ' + artifactDir);
        await context.close();
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.log('PRINTER_INVENTORY_BROWSER_FAILURE=' + JSON.stringify({phase, error_type: error.name,
        message: String(error.message).slice(0, 200)}));
    process.exitCode = 1;
});
