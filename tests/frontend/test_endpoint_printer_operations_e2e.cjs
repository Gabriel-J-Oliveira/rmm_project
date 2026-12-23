const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {chromium} = require('playwright');

let phase = 'initialization';
let pageForDiagnostics = null;
let requestsForDiagnostics = null;
(async () => {
    const server = process.env.NIGHTOWL_E2E_SERVER;
    assert(/^http:\/\/(localhost|127\.0\.0\.1):\d+$/.test(server));
    const chromePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath),
        'NIGHTOWL_TEST_CHROME must point to the verified browser executable');
    const endpointId = process.env.NIGHTOWL_E2E_ENDPOINT;
    const machineId = process.env.NIGHTOWL_E2E_MACHINE_ID;
    assert(endpointId && machineId, 'Synthetic endpoint identity is required');
    const apiPath = '/api/agent/printer-operations/' + endpointId + '/';
    const profile = {profile_id:'6aab58b2-676c-48a3-8f29-41192c505e1b', revision:2,
        friendly_name:'Fila de teste (dados sintéticos)', configuration_sha256:'a'.repeat(64),
        configuration:{schema_version:2, connection:{type:'shared_unc', scope:'machine', path:'\\\\print.invalid\\FollowMe'},
            driver:{strategy:'server_managed'}}};
    let reconciliationRequired = false;
    let operationsAvailable = true;
    let availabilityReason = '';
    const browser = await chromium.launch({headless:true, executablePath:chromePath});
    try {
        const context = await browser.newContext({viewport:{width:1440,height:1000}});
        await context.addCookies([{name:'sessionid', value:process.env.NIGHTOWL_E2E_SESSION, url:server}]);
        const page = await context.newPage();
        pageForDiagnostics = page;
        const pageErrors = [];
        const requests = {get:0, post:0, jobPoll:0, csrf:'', body:null, unrelatedWrites:0};
        requestsForDiagnostics = requests;
        page.on('pageerror', error => pageErrors.push(error.name));
        page.on('dialog', dialog => dialog.accept());
        await page.route('**/api/agent/printer-operations/**', async route => {
            const request = route.request();
            const url = new URL(request.url());
            if (request.method() === 'GET' && url.pathname === apiPath) {
                requests.get++;
                return route.fulfill({status:200, contentType:'application/json', body:JSON.stringify({
                    available:operationsAvailable, reason_code:availabilityReason, machine_id:machineId, reconciliation_required:reconciliationRequired,
                    reconciliation_verify_allowed:true,
                    profiles:[profile], history:[]
                })});
            }
            if (request.method() === 'POST' && url.pathname === apiPath) {
                requests.post++;
                requests.csrf = request.headers()['x-csrftoken'] || '';
                requests.body = request.postDataJSON();
                return route.fulfill({status:202, contentType:'application/json', body:JSON.stringify({
                    job_id:'2e4c746a-3e34-4a56-8b92-9bd02a3f38d1', status:'queued', request_id:requests.body.request_id
                })});
            }
            if (request.method() === 'GET' && url.pathname === apiPath + 'jobs/2e4c746a-3e34-4a56-8b92-9bd02a3f38d1/') {
                requests.jobPoll++;
                return route.fulfill({status:200, contentType:'application/json', body:JSON.stringify({
                    job_id:'2e4c746a-3e34-4a56-8b92-9bd02a3f38d1', status:'completed', result:{result:{output:{
                        state:'pending_install', operation:requests.body.operation, queue_name:'\\\\print.invalid\\FollowMe'
                    }}}
                })});
            }
            if (request.method() !== 'GET') requests.unrelatedWrites++;
            return route.fulfill({status:404, contentType:'application/json', body:'{"error":"unexpected_request"}'});
        });
        const repoRoot = path.resolve(__dirname, '../..');
        await page.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (url.origin !== server) return route.abort();
            if (!url.pathname.startsWith('/static/')) return route.fallback();
            const staticRoot = path.join(repoRoot, 'static');
            const file = path.resolve(staticRoot, decodeURIComponent(url.pathname.slice('/static/'.length)));
            assert(file.startsWith(staticRoot + path.sep), 'Static path escaped the source tree');
            if (!fs.existsSync(file)) return route.fulfill({status:404, body:''});
            const contentType = file.endsWith('.js') ? 'application/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream';
            return route.fulfill({body:fs.readFileSync(file), contentType});
        });

        phase = 'endpoint_page';
        await page.goto(server + process.env.NIGHTOWL_E2E_ENDPOINT_URL);
        assert.equal(await page.locator('[data-endpoint-detail]').getAttribute('data-endpoint-id'), endpointId);
        await page.locator('[data-endpoint-tab="inventory"]').click();
        const panel = page.locator('[data-endpoint-tab-panel="inventory"]');
        const root = panel.locator('[data-printer-operations]');
        await root.waitFor({state:'visible'});
        await page.getByLabel('Perfil aprovado').selectOption(profile.profile_id + '|2');
        await root.locator('[data-printer-operation]').selectOption('install');
        const action = root.locator('[data-printer-operate]');
        await page.waitForFunction(() => document.querySelector('[data-printer-operate]')?.disabled === false);
        phase = 'explicit_endpoint_confirmation';
        await action.click();
        await page.getByText(/A conexão por máquina foi registrada/).waitFor({timeout:10000});
        assert.equal(requests.post, 1, 'One explicit confirmation should create one endpoint operation.');
        assert.equal(requests.body.confirmed_endpoint_id, endpointId);
        assert.equal(requests.body.profile_id, profile.profile_id);
        assert.equal(requests.body.revision, 2);
        assert.equal(requests.body.operation, 'install');
        assert.match(requests.body.request_id, /^[0-9a-f-]{36}$/i);
        assert(requests.csrf, 'Operation request must carry CSRF protection.');
        assert.equal(requests.unrelatedWrites, 0, 'The browser must not perform other remote writes.');
        assert(requests.jobPoll >= 1, 'The UI must read the persisted AgentJob result.');
        assert((await root.innerText()).includes('revisão 2'));

        reconciliationRequired = true;
        await page.reload();
        await page.locator('[data-endpoint-tab="inventory"]').click();
        await root.waitFor({state:'visible'});
        const operation = root.locator('[data-printer-operation]');
        await operation.selectOption('verify');
        await page.waitForFunction(() => document.querySelector('[data-printer-operate]')?.disabled === false);
        await operation.selectOption('install');
        assert.equal(await action.isDisabled(), true,
            'A conflict receipt must allow read-only verification but block another mutation.');
        assert.equal(requests.post, 1, 'Changing the operation selector must never create a job.');

        reconciliationRequired = false;
        operationsAvailable = false;
        availabilityReason = 'printer_operation_capability_unconfirmed';
        await page.reload();
        await page.locator('[data-endpoint-tab="inventory"]').click();
        await root.waitFor({state:'visible'});
        const unavailableOperation = root.locator('[data-printer-operation]');
        await unavailableOperation.selectOption('install');
        assert.equal(await root.locator('[data-printer-operate]').isDisabled(), true,
            'Changing the operation must not override a backend availability denial.');
        assert((await root.locator('[data-printer-operation-status]').innerText()).includes('não anunciou o executor'),
            'The exact capability blocker must remain visible after changing operation.');
        assert.equal(requests.post, 1, 'Availability changes and selector updates must not enqueue another job.');
        reconciliationRequired = false;
        operationsAvailable = true;
        availabilityReason = '';
        await page.reload();
        await page.locator('[data-endpoint-tab="inventory"]').click();
        await root.waitFor({state:'visible'});

        const artifacts = process.env.NIGHTOWL_E2E_ARTIFACT_DIR || os.tmpdir();
        const artifactDir = path.join(artifacts, 'nightowl-printer-operations');
        fs.mkdirSync(artifactDir, {recursive:true});
        phase = 'desktop_screenshot';
        await page.screenshot({path:path.join(artifactDir, 'printer-operations-desktop.png'), fullPage:true});
        phase = 'mobile_layout';
        await page.setViewportSize({width:390,height:844});
        const dimensions = await panel.evaluate(node => ({viewport:innerWidth, panelWidth:node.getBoundingClientRect().width,
            documentWidth:document.documentElement.scrollWidth, controlsWidth:node.querySelector('.printer-operations__controls').scrollWidth,
            controlsClient:node.querySelector('.printer-operations__controls').clientWidth}));
        assert(dimensions.panelWidth <= dimensions.viewport + 1 && dimensions.documentWidth <= dimensions.viewport + 1,
            'Printer operations overflow the mobile viewport: ' + JSON.stringify(dimensions));
        assert(dimensions.controlsWidth <= dimensions.controlsClient + 1,
            'Printer operation controls overflow their mobile container: ' + JSON.stringify(dimensions));
        await page.screenshot({path:path.join(artifactDir, 'printer-operations-mobile.png'), fullPage:true});
        assert.deepEqual(pageErrors, [], 'Endpoint page must not produce JavaScript errors.');
        console.log('PASS printer operations browser: endpoint identity, explicit confirmation, CSRF, one API job, persisted pending-logon state, desktop/mobile. Fixture is synthetic; no remote operation occurred. Screenshots: ' + artifactDir);
        await context.close();
    } finally { await browser.close(); }
})().catch(async error => {
    let statusText = '';
    try { statusText = pageForDiagnostics ? await pageForDiagnostics.locator('[data-printer-operation-status]').innerText({timeout:1000}) : ''; }
    catch (_) { statusText = ''; }
    const requestSummary = requestsForDiagnostics ? {get:requestsForDiagnostics.get, post:requestsForDiagnostics.post,
        jobPoll:requestsForDiagnostics.jobPoll, hasCsrf:Boolean(requestsForDiagnostics.csrf),
        hasBody:Boolean(requestsForDiagnostics.body), unrelatedWrites:requestsForDiagnostics.unrelatedWrites} : null;
    console.log('PRINTER_OPERATIONS_BROWSER_FAILURE=' + JSON.stringify({phase, error_type:error.name,
        message:String(error.message).slice(0,200), status_text:statusText,
        requests:requestSummary}));
    process.exitCode = 1;
});
