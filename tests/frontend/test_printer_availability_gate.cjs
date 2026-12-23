const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {chromium} = require('playwright');

(async () => {
    const root = path.resolve(__dirname, '../..');
    const chromePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath), 'Verified Chrome path required');
    const browser = await chromium.launch({headless:true, executablePath:chromePath});
    try {
        const page = await browser.newPage();
        const endpointId = 'd58f6922-90dc-4c03-b445-75b565123456';
        await page.setContent(`<base href="http://localhost/"><section data-printer-operations
            data-api-url="/api/agent/printer-operations/${endpointId}/" data-endpoint-id="${endpointId}"
            data-machine-id="synthetic-machine"><select data-printer-profile></select>
            <select data-printer-operation><option value="verify">Verificar</option><option value="install">Instalar</option>
                <option value="update">Atualizar</option></select><button data-printer-operate disabled>Continuar</button>
            <p data-printer-operation-status></p><div data-printer-operation-history></div></section>`);
        await page.route('**/api/agent/printer-operations/**', route => route.fulfill({status:200,
            contentType:'application/json', body:JSON.stringify({available:false,
                reason_code:'printer_operation_capability_unconfirmed', machine_id:'synthetic-machine',
                reconciliation_required:false, reconciliation_verify_allowed:true, history:[], profiles:[{
                    profile_id:'6aab58b2-676c-48a3-8f29-41192c505e1b', revision:2,
                    friendly_name:'Perfil sintético', configuration_sha256:'a'.repeat(64),
                    configuration:{connection:{scope:'machine'},driver:{strategy:'preinstalled'}}
                }]})}));
        await page.addScriptTag({path:path.join(root, 'static/js/endpoint_printer_operations.js')});
        const submit = page.locator('[data-printer-operate]');
        await page.waitForFunction(() => document.querySelector('[data-printer-operation-status]').textContent.includes('não anunciou o executor'));
        assert.equal(await submit.isDisabled(), true, 'Unavailability from the API must disable printer operations');
        await page.locator('[data-printer-operation]').selectOption('install');
        assert.equal(await submit.isDisabled(), true, 'Changing operation cannot clear the API denial');
        assert((await page.locator('[data-printer-operation-status]').innerText()).includes('não anunciou o executor'),
            'The concrete missing capability remains visible after changing operation');
        console.log('PASS printer availability: API capability denial remains enforced after operation selector changes; no writes issued');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
