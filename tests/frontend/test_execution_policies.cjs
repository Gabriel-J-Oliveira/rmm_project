const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');

(async () => {
    const server = process.env.NIGHTOWL_E2E_SERVER;
    const chromePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(/^http:\/\/(localhost|127\.0\.0\.1):\d+$/.test(server || ''), 'Isolated Django test server required');
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath), 'Verified Chrome path required');
    const browser = await chromium.launch({headless: true, executablePath: chromePath});
    const errors = [];
    const failedRequests = [];
    const badResponses = [];
    try {
        const context = await browser.newContext({viewport: {width: 1440, height: 900}});
        await context.addCookies([{name: 'sessionid', value: process.env.NIGHTOWL_E2E_SESSION, url: server}]);
        const page = await context.newPage();
        const repo = path.resolve(__dirname, '../..');
        await page.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (url.origin !== server) return route.abort();
            if (!url.pathname.startsWith('/static/')) return route.continue();
            const file = path.resolve(repo, 'static', decodeURIComponent(url.pathname.slice('/static/'.length)));
            assert(file.startsWith(path.join(repo, 'static') + path.sep), 'Static path escaped the project');
            if (!fs.existsSync(file)) return route.fulfill({status: 404, body: ''});
            const type = file.endsWith('.js') ? 'application/javascript' : file.endsWith('.css') ? 'text/css' : 'application/octet-stream';
            return route.fulfill({body: fs.readFileSync(file), contentType: type});
        });
        await page.goto(server + '/jobs/?tab=automations');
        assert.equal(await page.locator('.execution-policy-workspace h2').innerText(), 'Políticas inteligentes');
        assert.equal(await page.locator('[data-automation-form]').count(), 1, 'Legacy automations remain available');
        await page.waitForFunction(() => document.querySelector('[data-policy-action] option[value="collect_logs"]'));
        await page.waitForFunction(() => document.querySelector('[data-policy-targets] option'));
        await page.waitForFunction(() => document.querySelector('[data-scope-domains="include"] option[value="isolated.invalid"]'));
        // The shared site shell performs unrelated configuration and CDN requests at boot.
        // Observe browser errors from this feature only after its initial catalog is ready.
        page.on('pageerror', error => errors.push({message: error.message, stack: error.stack?.split('\n').slice(0, 4)}));
        page.on('requestfailed', request => failedRequests.push({path: new URL(request.url()).pathname, error: request.failure()?.errorText}));
        page.on('response', response => { if (response.status() >= 400) badResponses.push({path: new URL(response.url()).pathname, status: response.status()}); });

        const root = page.locator('[data-execution-policy-root]');
        const form = root.locator('[data-policy-form]');
        const policyName = '<img src=x onerror=alert(1)> Synthetic policy';
        await form.locator('[name="name"]').fill(policyName);
        await form.locator('[name="description"]').fill('Visual e2e only');
        await form.locator('[name="action_id"]').selectOption('collect_logs');
        await form.locator('[data-native-field="max_lines"] [data-native-input]').fill('24');
        await form.locator('[name="trigger"]').selectOption('recurring');
        await form.locator('[name="schedule_kind"]').selectOption('daily');
        await form.locator('[name="timezone"]').fill('UTC');
        await form.locator('[name="starts_at"]').fill(new Date(Date.now() + 3600000).toISOString().slice(0, 16));
        await form.locator('[name="endpoint_ids"]').selectOption(process.env.NIGHTOWL_E2E_ENDPOINT);
        await form.locator('[data-scope-domains="include"]').selectOption('isolated.invalid');
        await form.locator('[data-scope-sub-ous="include"]').check();
        assert.equal(await form.locator('[data-scope-sub-ous="exclude"]').isChecked(), false,
            'Sub-OU expansion is explicit independently for exclusions');
        await root.locator('[data-policy-add-condition]').click();
        const rule = root.locator('.policy-condition-row').first();
        await rule.locator('select').nth(0).selectOption('telemetry.cpu_percent');
        await rule.locator('select').nth(1).selectOption('lt');
        await rule.locator('input[type="number"]').fill('80');

        await root.locator('[data-policy-preview]').click();
        await root.locator('[data-policy-preview-panel]').waitFor({state: 'visible'});
        assert((await root.locator('[data-policy-preview-summary]').innerText()).includes('Aguardando condição'));
        assert.equal(await root.locator('[data-policy-list] tr').count(), 0, 'Preview must not persist policies');

        await form.locator('button[type="submit"]').click();
        const row = root.locator('[data-policy-list] tr').filter({hasText: policyName});
        await row.waitFor({timeout: 12000});
        assert((await row.innerText()).includes('escopo dinâmico AD'), 'AD selectors must be represented by the saved policy');
        assert.equal(await root.locator('img').count(), 0, 'Policy names are rendered as text');
        await row.getByRole('button', {name: 'Ver revisões e snapshot'}).click();
        await root.locator('[data-policy-detail-dialog][open]').waitFor();
        assert((await root.locator('[data-policy-detail-body]').innerText()).includes('SHA-256'));
        await root.locator('[data-policy-detail-close]').click();
        await row.getByRole('button', {name: 'Pausar política'}).click();
        await page.waitForFunction(() => document.querySelector('[data-policy-list]').textContent.includes('Pausada'));
        await row.getByRole('button', {name: 'Retomar política'}).click();
        await page.waitForFunction(() => !document.querySelector('[data-policy-list]').textContent.includes('Pausada'));
        const bindingComputer = root.locator('[data-scope-binding-computer]');
        const bindingEndpoint = root.locator('[data-scope-binding-endpoint]');
        await bindingComputer.selectOption({index: 0});
        await bindingEndpoint.selectOption(process.env.NIGHTOWL_E2E_ENDPOINT);
        await root.locator('[data-scope-binding-reason]').fill('Explicit browser binding confirmation');
        page.once('dialog', async dialog => {
            assert(dialog.message().includes(process.env.NIGHTOWL_E2E_ENDPOINT), 'Confirmation identifies the exact endpoint UUID');
            assert(dialog.message().includes('AD:'), 'Confirmation identifies the AD object');
            await dialog.accept();
        });
        const bindingResponse = page.waitForResponse(response => response.url().includes('/scope-bindings/') && response.status() === 201);
        await root.locator('[data-scope-bind]').click();
        await bindingResponse;
        await page.waitForFunction(() => document.querySelector('[data-ad-scope-status]').textContent.includes('Snapshot completo'));
        const actionSelect = root.locator('[data-policy-action]');
        await page.waitForFunction(() => document.querySelector('[data-policy-action] option[value="printer_operation_campaign"]'));
        await actionSelect.selectOption('printer_operation_campaign');
        await root.locator('[name="printer_profile_id"]').waitFor({state: 'visible'});
        assert.equal(await root.locator('[name="printer_operation"]').locator('option').count(), 4,
            'Print policy exposes the four typed operations');
        assert((await root.locator('[data-policy-selected]').innerText()).includes('/ 1000'),
            'Print policy uses its bounded 1,000-endpoint cohort limit');
        assert((await form.innerText()).includes('Não há revisões de perfil aprovadas disponíveis.') ||
            await root.locator('[name="printer_profile_id"] option').count() > 1,
            'Only approved printer profile revisions are offered');
        await actionSelect.selectOption('collect_logs');
        assert.deepEqual(errors, [], 'No uncaught browser errors; failed=' + JSON.stringify(failedRequests) + '; HTTP=' + JSON.stringify(badResponses));

        const output = process.env.RUNNER_TEMP || process.env.TEMP || require('node:os').tmpdir();
        const shots = path.join(output, 'nightowl-execution-policies');
        fs.mkdirSync(shots, {recursive: true});
        await page.screenshot({path: path.join(shots, 'execution-policies-1440x900.png'), fullPage: true});
        await page.setViewportSize({width: 400, height: 844});
        await page.waitForTimeout(150);
        const overflow = await page.evaluate(() => ({
            viewport: innerWidth,
            document: document.documentElement.scrollWidth,
            roots: ['.app-shell', '.sidebar', '.main-area', '.content', '.jobs-page', '.jobs-tab-panel', '.execution-policy-workspace', '.section-heading', '.table-wrap'].map(selector => {
                const element = document.querySelector(selector);
                const rect = element?.getBoundingClientRect();
                return {selector, width: rect && Math.round(rect.width), right: rect && Math.round(rect.right), display: element && getComputedStyle(element).display, minWidth: element && getComputedStyle(element).minWidth};
            }),
            elements: [...document.querySelectorAll('body *')].map(element => ({
                tag: element.tagName,
                className: typeof element.className === 'string' ? element.className : '',
                width: Math.round(element.getBoundingClientRect().width),
                right: Math.round(element.getBoundingClientRect().right),
            })).filter(item => item.right > innerWidth + 1).slice(0, 12),
        }));
        await page.screenshot({path: path.join(shots, 'execution-policies-400x844.png'), fullPage: true});
        assert(overflow.document <= overflow.viewport, 'Mobile page must not scroll horizontally: ' + JSON.stringify(overflow));
        console.log('PASS execution policy editor: dynamic catalog fields, preview-only conditions, immutable revision history, pause/resume, XSS safety, desktop/mobile layout.');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error('EXECUTION_POLICY_BROWSER_FAILURE=' + JSON.stringify({name: error.name, message: error.message.slice(0, 1800)}));
    process.exitCode = 1;
});
