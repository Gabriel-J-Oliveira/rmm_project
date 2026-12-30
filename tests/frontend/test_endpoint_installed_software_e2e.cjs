const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');

(async () => {
  const server = process.env.NIGHTOWL_E2E_SERVER;
  const chromePath = process.env.NIGHTOWL_TEST_CHROME;
  const endpointUrl = process.env.NIGHTOWL_E2E_ENDPOINT_URL;
  const endpointUuid = process.env.NIGHTOWL_E2E_ENDPOINT;
  const session = process.env.NIGHTOWL_E2E_SESSION;
  assert(server && chromePath && endpointUrl && endpointUuid && session, 'Isolated endpoint browser fixture is required');
  const artifacts = path.join(process.env.NIGHTOWL_E2E_ARTIFACT_DIR || path.join(process.cwd(), 'artifacts'), 'endpoint-installed-software');
  fs.mkdirSync(artifacts, {recursive:true});
  const browser = await chromium.launch({headless:true, executablePath:chromePath});
  try {
    const context = await browser.newContext({viewport:{width:1440,height:1000}});
    await context.addCookies([{name:'sessionid', value:session, url:server}]);
    const page = await context.newPage();
    const errors = [];
    const consoleErrors = [];
    page.on('pageerror', error => errors.push(String(error.message)));
    page.on('console', message => { if (message.type() === 'error') consoleErrors.push(message.text().slice(0,180)); });
    const response = await page.goto(server + endpointUrl, {waitUntil:'domcontentloaded'});
    assert.equal(response.status(), 200, 'Endpoint detail must load for the synthetic authorized operator');
    await page.locator('[data-endpoint-tab="software"]').click();
    try { await page.getByRole('heading', {name:'Softwares instalados'}).waitFor(); }
    catch (error) { throw new Error('software panel did not render; selected=' + await page.locator('[data-endpoint-tab="software"]').getAttribute('class') + '; panel=' + (await page.locator('[data-endpoint-tab-panel="software"]').innerText()).slice(0,400) + '; pageErrors=' + JSON.stringify(errors) + '; consoleErrors=' + JSON.stringify(consoleErrors) + '; original=' + error.message); }
    await page.getByRole('button', {name:'Synthetic App 2.1 Example Publisher'}).waitFor().catch(async () => {
      await page.getByRole('button', {name:/Synthetic App/}).waitFor();
    });
    assert.equal(await page.locator('[data-endpoint-detail]').getAttribute('data-endpoint-id'), endpointUuid);
    await page.screenshot({path:path.join(artifacts,'endpoint-installed-software-desktop.png'), fullPage:true});

    await page.getByRole('button', {name:/Synthetic App/}).click();
    await page.getByRole('heading', {name:'Synthetic App'}).waitFor();
    await page.getByText('1,5 MB').first().waitFor();
    assert.match(await page.locator('.endpoint-installed-software__identity').innerText(), new RegExp(endpointUuid));
    const uninstall = page.getByRole('button', {name:'Desinstalar deste endpoint'});
    assert.equal(await uninstall.isDisabled(), true, 'No operation API is integrated in this isolated UI increment');
    assert.match(await uninstall.getAttribute('title'), /ainda não está conectado/i);
    assert.equal(await page.locator('.endpoint-installed-software__history-section').innerText().then(text => text.includes('Nenhuma operação registrada')), true);

    await page.getByLabel('Pesquisar programas').fill('No Version');
    await page.getByRole('button', {name:/No Version/}).waitFor();
    assert.equal(await page.getByRole('button', {name:/Synthetic App/}).count(), 0, 'Search filters the installed inventory');
    await page.getByRole('button', {name:/No Version/}).click();
    await page.getByRole('heading', {name:'No Version'}).waitFor();
    await page.screenshot({path:path.join(artifacts,'endpoint-installed-software-selection.png'), fullPage:true});

    await page.setViewportSize({width:390,height:844});
    await page.screenshot({path:path.join(artifacts,'endpoint-installed-software-mobile.png'), fullPage:true});
    const sizes = await page.evaluate(() => ({viewport:innerWidth, document:document.documentElement.scrollWidth}));
    assert.ok(sizes.document <= sizes.viewport + 1, 'Installed software view must not overflow mobile width: ' + JSON.stringify(sizes));

    // Contract-only adapter fixture. It captures the exact target and returns
    // synthetic job state in memory; it performs no HTTP write or AgentJob.
    let confirmationText = '';
    page.on('dialog', async dialog => { confirmationText = dialog.message(); await dialog.accept(); });
    await page.addInitScript((uuid) => {
      window.__sw06bRequests = [];
      window.NightOwlInstalledSoftwareOperations = {
        request: async payload => { window.__sw06bRequests.push(payload); return {job_id:'synthetic-job-1', status:'queued'}; },
        watch: async options => { options.onUpdate({status:'completed', result_label:'Fixture: evidência sintética'}); }
      };
      const nativeFetch = window.fetch.bind(window);
      window.fetch = function (input, init) {
        return nativeFetch(input, init).then(response => {
          const url = new URL(typeof input === 'string' ? input : input.url, window.location.href);
          if (url.pathname !== '/api/endpoints/' + uuid + '/') return response;
          return response.clone().json().then(payload => {
            payload.software[0].management = {operations:{uninstall:{available:true,
              target:{inventory_item_id:'synthetic-inventory-reference'}}}};
            return new Response(JSON.stringify(payload), {status:response.status, statusText:response.statusText,
              headers:{'Content-Type':'application/json'}});
          });
        });
      };
    }, endpointUuid);
    await page.reload({waitUntil:'domcontentloaded'});
    await page.locator('[data-endpoint-tab="software"]').click();
    await page.getByRole('button', {name:/Synthetic App/}).click();
    const enabledRemove = page.getByRole('button', {name:'Desinstalar deste endpoint'});
    await enabledRemove.waitFor();
    assert.equal(await enabledRemove.isDisabled(), false, 'typed compatible metadata plus provider enables the isolated confirmation flow');
    await enabledRemove.click();
    await page.getByText(/Job synthetic-job-1/).waitFor();
    assert.match(confirmationText, new RegExp(endpointUuid));
    assert.match(confirmationText, /Machine ID: [0-9a-f-]{36}/i);
    const captured = await page.evaluate(() => window.__sw06bRequests);
    assert.equal(captured.length, 1);
    assert.equal(captured[0].endpointUuid, endpointUuid, 'the requested UUID must exactly equal the UUID shown in confirmation');
    assert.equal(captured[0].target.inventory_item_id, 'synthetic-inventory-reference');
    assert.ok(captured[0].requestId, 'the adapter request carries an idempotency key');
    assert.deepEqual(errors, [], 'Endpoint software UI must not raise browser errors');
    console.log('PASS installed software browser: real synthetic inventory, search, details, versionless row, explicit blocked state, endpoint UUID, desktop/mobile; no operation dispatched. Screenshots: ' + artifacts);
    await context.close();
  } finally { await browser.close(); }
})().catch(error => { console.error('INSTALLED_SOFTWARE_BROWSER_FAILURE=' + JSON.stringify({name:error.name, message:String(error.message).slice(0,240)})); process.exitCode=1; });
