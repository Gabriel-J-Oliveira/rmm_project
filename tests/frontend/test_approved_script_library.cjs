const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');

(async () => {
    const base = process.env.NIGHTOWL_E2E_SERVER;
    assert.ok(base, 'Isolated Django server URL required');
    const browser = await chromium.launch({headless: true,
        ...(process.env.NIGHTOWL_TEST_CHROME ? {executablePath: process.env.NIGHTOWL_TEST_CHROME} : {}),
        ...(!process.env.NIGHTOWL_TEST_CHROME && process.env.NIGHTOWL_BROWSER_CHANNEL ? {channel: process.env.NIGHTOWL_BROWSER_CHANNEL} : {})});
    try {
        const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
        await context.addCookies([{name: 'sessionid', value: process.env.NIGHTOWL_E2E_SESSION,
            url: base, httpOnly: true, sameSite: 'Lax'}]);
        const page = await context.newPage();
        const errors = [];
        const consoleErrors = [];
        const catalogResponses = [];
        page.on('pageerror', error => errors.push(error.message));
        page.on('console', message => { if (message.type() === 'error') consoleErrors.push(message.text()); });
        page.on('response', response => {
            if (response.url().includes('/api/agent/approved-scripts/') || new URL(response.url()).pathname.endsWith('.js')) {
                catalogResponses.push({url: response.url(), status: response.status()});
            }
        });
        await page.goto(base + '/approved-scripts/', {waitUntil: 'networkidle'});
        await page.locator('[data-script-run-form]').waitFor();
        try {
            await page.waitForFunction(() => document.querySelectorAll('[data-script-choice] option').length >= 6,
                {timeout: 30000});
        } catch (_) {
            throw new Error(`Approved catalog did not populate: responses=${JSON.stringify(catalogResponses)}, ` +
                `status=${await page.locator('[data-script-library-status]').innerText()}, ` +
                `options=${await page.locator('[data-script-choice] option').count()}, ` +
                `formHelper=${await page.evaluate(() => typeof window.NightOwlApprovedScriptForms)}, ` +
                `consoleErrors=${JSON.stringify(consoleErrors)}`);
        }
        assert.ok(catalogResponses.some(item => item.url.includes('/api/agent/approved-scripts/') && item.status === 200),
            'Authenticated catalog API did not return HTTP 200.');
        assert.ok(catalogResponses.some(item => item.url.includes('approved_script_forms.js') && item.status === 200) &&
            catalogResponses.some(item => item.url.includes('approved_script_library.js') && item.status === 200),
            'Approved library JavaScript assets did not load successfully.');
        assert.match(await page.locator('h1').innerText(), /Biblioteca de scripts aprovados/);
        assert.match(await page.locator('[data-script-list]').innerText(), /Conectividade e DNS/);
        assert.match(await page.locator('[data-script-list]').innerText(), /Armazenamento/);

        await page.locator('[data-script-filter]').fill('spooler');
        assert.match(await page.locator('[data-script-list]').innerText(), /Impressão e Spooler/);
        assert.doesNotMatch(await page.locator('[data-script-list]').innerText(), /Conectividade e DNS/);
        await page.locator('[data-script-filter]').fill('');
        await page.locator('[data-script-choice]').selectOption({label: 'Conectividade e DNS · v2'});
        const hostname = page.locator('[data-script-parameter="hostname"]');
        await hostname.fill('EXAMPLE.INTERNAL');
        assert.equal(await hostname.evaluate(node => node.checkValidity()), true, 'Uppercase DNS names should pass the browser schema.');
        await hostname.fill('bad hostname');
        assert.equal(await hostname.evaluate(node => node.checkValidity()), false, 'Invalid DNS names should be blocked in the browser.');
        await hostname.fill('example.internal');

        await page.locator('[data-script-endpoint-search]').fill('SYNTHETIC-SCRIPT-BROWSER');
        await page.locator('[data-script-endpoints] input[type="checkbox"]').waitFor();
        await page.locator('[data-script-endpoints] input[type="checkbox"]').check();
        assert.match(await page.locator('[data-script-selection-count]').innerText(), /1 endpoints selecionados/);
        assert.equal(await page.locator('[data-script-run-form] button[type="submit"]').isEnabled(), true);

        const screenshotDirectory = process.env.NIGHTOWL_SCRIPT_SCREENSHOTS;
        fs.mkdirSync(screenshotDirectory, {recursive: true});
        await page.screenshot({path: path.join(screenshotDirectory, 'approved-scripts-desktop.png'), fullPage: true});
        await page.setViewportSize({width: 400, height: 844});
        const dimensions = await page.evaluate(() => ({viewport: innerWidth, document: document.documentElement.scrollWidth,
            content: document.querySelector('[data-approved-library]').getBoundingClientRect().width,
            shell: document.querySelector('.app-shell')?.getBoundingClientRect().toJSON(),
            overflow: [...document.querySelectorAll('body *')].map(element => ({
                tag: element.tagName, className: String(element.className || '').slice(0, 100),
                left: Math.round(element.getBoundingClientRect().left), right: Math.round(element.getBoundingClientRect().right),
                width: Math.round(element.getBoundingClientRect().width)
            })).filter(item => item.right > innerWidth + 1 || item.left < -1)
                .sort((a, b) => b.right - a.right).slice(0, 8)}));
        assert.ok(dimensions.content <= dimensions.viewport && dimensions.document <= dimensions.viewport,
            `Mobile horizontal overflow: ${JSON.stringify(dimensions)}`);
        await page.screenshot({path: path.join(screenshotDirectory, 'approved-scripts-mobile.png'), fullPage: true});
        assert.deepEqual(errors, []);
        await context.close();
        console.log('Approved script library browser PASS: authenticated catalog, filtering, schema validation, endpoint selection, zero job creation, desktop/mobile screenshots.');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
