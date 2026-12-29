const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');

function encodeMsiTableStreamName(name) {
    const alphabet = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._';
    const units = [0x4840];
    for (let index = 0; index < name.length;) {
        const first = alphabet.indexOf(name[index]);
        assert.notEqual(first, -1, 'MSI fixture stream names use the CFB encoding alphabet');
        if (index + 1 < name.length) {
            const second = alphabet.indexOf(name[index + 1]);
            assert.notEqual(second, -1, 'MSI fixture stream names use the CFB encoding alphabet');
            units.push(0x3800 + first + (second << 6));
            index += 2;
        } else {
            units.push(0x4800 + first);
            index += 1;
        }
    }
    return Buffer.concat(units.map(unit => {
        const encoded = Buffer.alloc(2);
        encoded.writeUInt16LE(unit);
        return encoded;
    }));
}

(async () => {
    const server = process.env.NIGHTOWL_E2E_SERVER;
    assert.match(server || '', /^http:\/\/(localhost|127\.0\.0\.1):\d+$/);
    const executablePath = process.env.NIGHTOWL_TEST_CHROME;
    assert(executablePath && path.isAbsolute(executablePath) && fs.existsSync(executablePath), 'Verified Chrome executable required');
    const artifactRoot = process.env.NIGHTOWL_E2E_ARTIFACT_DIR;
    assert(artifactRoot, 'Screenshot artifact directory is required');
    const out = path.join(artifactRoot, 'nightowl-software-center');
    fs.mkdirSync(out, {recursive: true});
    const browser = await chromium.launch({headless: true, executablePath});
    try {
        const context = await browser.newContext({viewport: {width: 1440, height: 1000}});
        await context.addCookies([{name: 'sessionid', value: process.env.NIGHTOWL_E2E_SESSION, url: server}]);
        const page = await context.newPage();
        const errors = [];
        const writes = [];
        let reconcilePost = null;
        await page.route('**/software-operations/*/reconcile/', async route => {
            if (route.request().method() === 'POST') {
                reconcilePost = {body: route.request().postData(), method: route.request().method()};
                await route.fulfill({status: 201, contentType: 'application/json', body: JSON.stringify({
                    operation_id: '00000000-0000-4000-8000-000000000001',
                    outcome: 'target_state_reached', created: true, job_history_preserved: true,
                })});
                return;
            }
            await route.continue();
        });
        page.on('pageerror', error => errors.push(error.name));
        page.on('request', request => {
            if (request.url().includes('/software/') && !request.url().includes('/software/data/') && request.method() !== 'GET') {
                writes.push({method: request.method(), path: new URL(request.url()).pathname});
            }
        });
        await page.goto(server + '/software/');
        assert.equal(await page.getByRole('heading', {name: 'Central de Softwares'}).count(), 1);
        assert.equal(await page.getByRole('tab').count(), await page.locator('[data-software-root]').getAttribute('data-can-execute-operations') === 'true' ? 6 : 5);
        await page.getByText('Visual App', {exact: true}).waitFor();
        assert.equal(await page.locator('[data-software-inventory] .software-collected-card').count(), 2);
        assert.equal(await page.getByText('Visual Vendor', {exact: true}).count(), 1);
        assert.equal(await page.getByText('1 atual(is)', {exact: true}).count(), 1);
        assert.equal(await page.getByText('0 atual(is)', {exact: true}).count(), 1);
        assert.equal(await page.getByText('1 antigo(s)', {exact: true}).count(), 2);
        await page.locator('[data-software-freshness]').selectOption('stale');
        assert.equal(await page.locator('[data-software-inventory] .software-collected-card').count(), 2);
        await page.locator('[data-software-freshness]').selectOption('current');
        assert.equal(await page.locator('[data-software-inventory] .software-collected-card').count(), 1);
        await page.locator('[data-software-search]').fill('not-installed');
        await page.getByText('Nenhum software corresponde aos filtros.').waitFor();
        await page.locator('[data-software-search-clear]').click();
        await page.getByText('Visual App', {exact: true}).waitFor();
        await page.screenshot({path: path.join(out, 'software-inventory-desktop.png'), fullPage: true});

        await page.getByRole('tab', {name: 'Publishers confiáveis'}).click();
        await page.getByRole('heading', {name: 'Publishers confiáveis'}).waitFor();
        await page.waitForFunction(() => {
            const state = document.querySelector('[data-publishers-state]');
            return state && !state.textContent.includes('Carregando');
        });
        const publisherList = page.locator('[data-publishers-list]');
        assert.equal(await publisherList.locator('.software-publisher-card').count(), 0,
            'The synthetic fixture must not invent approved publisher records');
        assert.equal(await page.locator('[data-publishers-list] > .software-data-state').innerText(),
            'Nenhum publisher cadastrado. Não há dados demonstrativos.',
            'The empty publisher state remains explicit while endpoint synchronization and policy history render below it');
        await page.getByText(/Reconciliação pelo timer de manutenção existente: desabilitada; padrão seguro/).waitFor();
        await page.getByRole('button', {name: 'Cadastrar certificado'}).click();
        assert.equal(await page.locator('[data-publisher-replacement]').count(), 1,
            'Certificate renewal links to an existing publisher record explicitly.');
        assert.equal(await page.locator('[data-publisher-replacement] option').count(), 1,
            'The empty synthetic fixture must not invent prior publishers.');

        await page.getByRole('tab', {name: 'Uploads'}).click();
        await page.getByRole('heading', {name: 'Instaladores cadastrados'}).waitFor();
        await page.getByRole('link', {name: 'Visual Installer'}).waitFor();
        const inventoryTab = page.locator('[data-software-tab="inventory"]');
        await inventoryTab.click();
        assert.match(await inventoryTab.innerText(), /Softwares coletados/, 'The inventory tab keeps its visible label after switching tabs');
        assert.equal(await inventoryTab.getAttribute('aria-selected'), 'true');

        const visualAppCard = page.locator('[data-software-inventory] .software-collected-card').filter({hasText: 'Visual App'});
        await visualAppCard.getByRole('button', {name: /Ver endpoints/}).click();
        await page.locator('[data-software-drawer]').getByRole('link', {name: 'LAB-SOFTWARE-BROWSER'}).waitFor();
        await page.locator('[data-software-drawer]').getByText(/1\.4, 1\.5/).waitFor();
        await page.locator('[data-software-drawer]').getByRole('link', {name: 'LAB-SOFTWARE-STALE'}).waitFor();
        await page.locator('[data-software-drawer-close]').click();
        await page.getByRole('tab', {name: 'Uploads'}).click();
        await page.getByRole('heading', {name: 'Instaladores cadastrados'}).waitFor();
        const uploadGrid = page.locator('[data-software-packages]');
        assert.equal(await uploadGrid.locator('.software-upload-card').count(), 1);
        assert.match(await uploadGrid.locator('.software-upload-card h3 a').getAttribute('href'), /tab=uploads&package_id=/,
            'The friendly package link opens the central drawer state, not an API JSON route');
        const columns = await uploadGrid.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
        assert.equal(columns, 2, 'Uploads must use two columns on desktop');
        await uploadGrid.getByRole('link', {name: 'Visual Installer'}).click();
        const drawer = page.locator('[data-software-drawer]');
        await drawer.getByText('Anexe primeiro um instalador válido.').waitFor();
        await drawer.getByText(/Erro original: SOFTWARE_INSTALLED_STATE_UNCONFIRMED/).waitFor();
        await drawer.getByText('Estado desejado confirmado', {exact: true}).waitFor();
        const reconcileButton = drawer.getByRole('button', {name: 'Reconciliar novamente com inventário atual'});
        assert.equal(await reconcileButton.count(), 1, 'Operators can reconcile from the package drawer without the developer console');
        const reconciliationResponse = page.waitForResponse(response => response.url().includes('/software-operations/') && response.url().endsWith('/reconcile/') && response.request().method() === 'POST');
        await reconcileButton.click();
        assert.equal((await reconciliationResponse).status(), 201);
        assert.deepEqual(reconcilePost, {body: '{}', method: 'POST'});
        await drawer.getByText('Estado desejado confirmado', {exact: true}).waitFor();
        await page.waitForFunction(() => {
            const current = document.querySelector('[data-software-drawer]');
            const close = current && current.querySelector('[data-software-drawer-close]');
            return current && current.dataset.packageMutationPending !== 'true' && close && !close.disabled;
        });
        assert.equal(await drawer.locator('[data-package-form="profile"]').count(), 0, 'A profile cannot be saved without an artifact');
        assert.equal(await drawer.locator('[data-package-action="approve-profile"]').count(), 0, 'A profile cannot be approved without an artifact');
        await drawer.locator('[data-software-drawer-close]').click();
        await drawer.waitFor({state: 'hidden'});
        assert.equal(await page.getByRole('button', {name: /Adicionar arquivo de instalação/}).isDisabled(), false);
        await page.getByRole('button', {name: /Adicionar arquivo de instalação/}).click();
        await drawer.getByRole('heading', {name: 'Adicionar arquivo de instalação'}).waitFor();
        const msi = Buffer.alloc(512);
        Buffer.from('d0cf11e0a1b11ae1', 'hex').copy(msi, 0);
        msi.writeUInt16LE(3, 26);
        msi.writeUInt16LE(0xfffe, 28);
        msi.writeUInt16LE(9, 30);
        msi.writeUInt16LE(6, 32);
        let msiOffset = 64;
        for (const entry of ['_Tables', '_Columns', '_StringPool', '_StringData']) {
            const encoded = encodeMsiTableStreamName(entry);
            encoded.copy(msi, msiOffset);
            msiOffset += encoded.length + 1;
        }
        await drawer.locator('input[name="friendly_name"]').fill('E2E Package MSI');
        await drawer.locator('input[type="file"]').setInputFiles({name: 'e2e-package.msi', mimeType: 'application/octet-stream', buffer: msi});
        const createResponse = page.waitForResponse(response => response.url().includes('/software/packages/create/') && response.request().method() === 'POST');
        await drawer.getByRole('button', {name: 'Enviar e salvar como rascunho'}).click();
        assert.equal((await createResponse).status(), 201);
        await page.getByRole('link', {name: 'E2E Package MSI'}).waitFor();
        await drawer.locator('[data-software-drawer-kicker]').getByText('Cadastro de instalador', {exact: true}).waitFor();
        await drawer.getByRole('heading', {name: 'Análise estática do instalador'}).waitFor();
        await drawer.getByText('MSI Property table.ProductName', {exact: false}).waitFor();
        await drawer.getByText('Não confirma a versão instalada.', {exact: false}).waitFor();
        await drawer.getByText(/Detecção:.*sugestão disponível/).waitFor();
        assert.equal(await drawer.locator('[data-package-action="approve-profile"]').count(), 0,
            'Static analysis suggestions do not approve an operational profile');
        const analyzeResponse = page.waitForResponse(response => response.url().endsWith('/analyze/') && response.request().method() === 'POST');
        await drawer.getByRole('button', {name: 'Reanalisar arquivo atual'}).click();
        assert.equal((await analyzeResponse).status(), 200);
        await page.waitForFunction(() => {
            const button = document.querySelector('[data-package-analyze]');
            return button && !button.disabled;
        }, null, {timeout: 5000});
        await drawer.getByRole('button', {name: 'Aplicar sugestões ao formulário'}).click();
        const assistedProfileForm = drawer.locator('[data-package-form="profile"]');
        assert.equal(await assistedProfileForm.locator('input[name="product_code"]').inputValue(), '11111111-1111-4111-8111-111111111111');
        assert.equal(await assistedProfileForm.locator('[data-detection-check-row]').first().locator('input[name="check_product_code"]').inputValue(),
            '11111111-1111-4111-8111-111111111111', 'The MSI detection suggestion must include its exact ProductCode');
        assert.equal(await assistedProfileForm.locator('input[name="expected_version"]').inputValue(), '',
            'A package ProductVersion is not copied into the installed-product target without version-capable detection evidence');
        assert.equal(await assistedProfileForm.locator('input[name="uninstall_enabled"]').isChecked(), true);
        assert.equal(await assistedProfileForm.locator('[data-detection-check-row]').count(), 1,
            'The analyzer suggestion is projected into the v3 evidence editor for operator review');
        assert.equal(await uploadGrid.locator('.software-upload-card').count(), 2);
        const firstHash = await drawer.locator('.software-mono').textContent();
        await drawer.locator('[data-package-reason]').fill('Origem revisada pelo operador');
        const artifactApprovalResponse = page.waitForResponse(response => response.url().endsWith('/approve/') && response.request().method() === 'POST');
        await drawer.locator('[data-package-action="approve"]').click();
        const artifactApproval = await artifactApprovalResponse;
        assert.equal(artifactApproval.status(), 200, 'Package approval response: ' + await artifactApproval.text());
        await drawer.locator('.software-detail-grid').getByText('Aprovado', {exact: true}).waitFor();
        const profileForm = drawer.locator('[data-package-form="profile"]');
        await drawer.getByRole('button', {name: 'Aplicar sugestões ao formulário'}).click();
        assert.equal(await profileForm.locator('input[name="product_code"]').inputValue(), '11111111-1111-4111-8111-111111111111');
        await profileForm.getByRole('button', {name: 'Adicionar evidência'}).click();
        assert.equal(await profileForm.locator('[data-detection-check-row]').count(), 2,
            'The v3 profile supports multiple ANDed detection evidence rows');
        assert.equal(await profileForm.locator('[data-detection-check-row]').first().locator('input[name="check_product_code"]').inputValue(),
            '11111111-1111-4111-8111-111111111111', 'Adding a second detection must preserve the first exact MSI ProductCode');
        await profileForm.locator('[data-detection-check-row]').nth(1).locator('select[name="check_method"]').selectOption('registry_uninstall');
        assert.equal(await profileForm.locator('[data-detection-check-row]').first().locator('input[name="check_product_code"]').inputValue(),
            '11111111-1111-4111-8111-111111111111', 'Editing a later evidence row must preserve earlier detection values');
        await profileForm.locator('[data-detection-check-row]').nth(1).locator('input[name="check_registry_key"]').fill('SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\VisualProduct');
        await profileForm.locator('[data-detection-check-row]').nth(1).locator('input[name="check_display_name"]').fill('Visual MSI Product');
        await profileForm.locator('input[name="expected_version"]').fill('2.4.1');
        await profileForm.locator('input[name="reason"]').fill('Perfil MSI documentado para o fixture visual');
        const profileValidity = await profileForm.evaluate(form => ({
            valid: form.checkValidity(),
            invalid: Array.from(form.elements).filter(element => element.willValidate && !element.checkValidity())
                .map(element => ({name: element.name, value: element.value, type: element.type}))
        }));
        assert.equal(profileValidity.valid, true, JSON.stringify(profileValidity));
        const profileResponse = page.waitForResponse(response => response.url().endsWith('/profile/') && response.request().method() === 'POST', {timeout: 5000});
        await profileForm.getByRole('button', {name: 'Salvar perfil v3 como rascunho'}).click();
        const msiProfileSaved = await profileResponse;
        assert.equal(msiProfileSaved.status(), 200);
        const savedMsiProfile = await msiProfileSaved.json();
        assert.equal(savedMsiProfile.item.execution_profile.schema_version, 3);
        assert.equal(savedMsiProfile.item.execution_profile.detection.checks.length, 2,
            'The saved profile retains both exact detection evidences');
        await drawer.locator('[data-profile-state="draft"]').waitFor();
        await drawer.locator('[data-package-reason]').fill('Revisão do perfil MSI de teste');
        const profileApprovalResponse = page.waitForResponse(response => response.url().endsWith('/profile/approve/') && response.request().method() === 'POST');
        await drawer.locator('[data-package-action="approve-profile"]').click();
        assert.equal((await profileApprovalResponse).status(), 200);
        await drawer.locator('[data-profile-state="approved"]').waitFor();
        await page.waitForFunction(() => {
            const current = document.querySelector('[data-software-drawer]');
            const button = current && current.querySelector('[data-use-profile-suggestions]');
            return current && current.dataset.packageMutationPending !== 'true' && button && !button.disabled;
        });
        assert.equal(await drawer.getByRole('button', {name: /Instalar|Atualizar|Desinstalar/}).count(), 0, 'Package details remain read-only; manual operations live in the separately authorized operation panel');
        await page.screenshot({path: path.join(out, 'software-profile-desktop.png'), fullPage: true});
        await drawer.locator('input[name="file"]').setInputFiles({name: 'e2e-package.exe', mimeType: 'application/octet-stream', buffer: (() => {
            const exe = Buffer.alloc(512);
            exe.write('MZ', 0, 'ascii');
            exe.writeUInt32LE(128, 0x3c);
            exe.write('PE\0\0', 128, 'binary');
            exe.writeUInt16LE(1, 134);
            exe.writeUInt16LE(2, 150);
            return exe;
        })()});
        await drawer.locator('[data-package-form="replace"] input[name="reason"]').fill('Substituição funcional de teste');
        const replaceResponse = page.waitForResponse(response => response.url().includes('/software/packages/') && response.url().endsWith('/replace/') && response.request().method() === 'POST');
        await drawer.getByRole('button', {name: 'Substituir arquivo'}).click();
        assert.equal((await replaceResponse).status(), 200);
        await drawer.locator('dd').filter({hasText: 'e2e-package.exe'}).waitFor();
        await drawer.locator('.software-detail-grid').getByText('Rascunho', {exact: true}).waitFor();
        const exeProfileForm = drawer.locator('[data-package-form="profile"]');
        await drawer.getByText(/perfil histórico contém operações de outro tipo de instalador/).waitFor();
        assert.equal(await exeProfileForm.locator('input[name="uninstall_enabled"]').isChecked(), false,
            'A stale MSI ProductCode removal must not appear as a configured EXE uninstaller');
        while (await exeProfileForm.locator('[data-detection-check-row]').count() > 1) {
            await exeProfileForm.locator('[data-detection-check-row]').last().locator('[data-remove-detection-check]').click();
        }
        assert.equal(await exeProfileForm.locator('[data-detection-check-row]').count(), 1,
            'The operator can remove stale MSI evidence after replacing an artifact with an EXE');
        await exeProfileForm.locator('input[name="install_enabled"]').check();
        await exeProfileForm.locator('textarea[name="install_arguments"]').fill('["/vendor-silent", "install"]');
        await exeProfileForm.locator('input[name="install_timeout_seconds"]').fill('180');
        await exeProfileForm.locator('textarea[name="install_accepted_exit_codes"]').fill('[0, 3010]');
        await exeProfileForm.locator('textarea[name="install_reboot_exit_codes"]').fill('[3010]');
        await exeProfileForm.locator('[data-detection-check-row]').nth(0).locator('input[name="check_registry_key"]').fill('SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Visual EXE App');
        await exeProfileForm.locator('[data-detection-check-row]').nth(0).locator('input[name="check_display_name"]').fill('Visual EXE App');
        await exeProfileForm.getByRole('button', {name: 'Adicionar evidência'}).click();
        await exeProfileForm.locator('[data-detection-check-row]').nth(1).locator('select[name="check_method"]').selectOption('file_version');
        await exeProfileForm.locator('[data-detection-check-row]').nth(1).locator('input[name="check_path"]').fill('%ProgramFiles%\\Visual EXE App\\app.exe');
        await exeProfileForm.locator('input[name="expected_version"]').fill('2.0.0');
        await exeProfileForm.locator('input[name="reason"]').fill('Perfil EXE específico do fornecedor para fixture visual');
        const exeProfileValidity = await exeProfileForm.evaluate(form => ({
            valid: form.checkValidity(),
            invalid: Array.from(form.elements).filter(element => element.willValidate && !element.checkValidity())
                .map(element => ({name: element.name, value: element.value, type: element.type}))
        }));
        assert.equal(exeProfileValidity.valid, true, JSON.stringify(exeProfileValidity));
        const profileRevisionBeforeSave = await drawer.getAttribute('data-package-revision');
        const exeProfileResponse = page.waitForResponse(response => response.url().endsWith('/profile/') && response.request().method() === 'POST');
        await exeProfileForm.getByRole('button', {name: 'Salvar perfil v3 como rascunho'}).click();
        const savedExeProfileResponse = await exeProfileResponse;
        assert.equal(savedExeProfileResponse.status(), 200, 'EXE profile save response: ' + await savedExeProfileResponse.text());
        const profilePayload = await savedExeProfileResponse.json();
        assert.equal(profilePayload.item.execution_profile.schema_version, 3);
        assert.equal(profilePayload.item.execution_profile.detection.checks.length, 2);
        assert.ok(profilePayload.item && profilePayload.item.revision > Number(profileRevisionBeforeSave), 'Saving an execution profile must advance the package revision');
        await page.waitForFunction(expectedRevision => {
            const currentDrawer = document.querySelector('[data-software-drawer]');
            return currentDrawer && currentDrawer.dataset.packageRevision === String(expectedRevision);
        }, profilePayload.item.revision);
        await drawer.locator('[data-profile-state="draft"]').waitFor();
        assert.equal(await exeProfileForm.locator('input[name="update_enabled"]').isChecked(), false,
            'The EXE profile allows install without requiring update configuration');
        assert.equal(await exeProfileForm.locator('input[name="uninstall_enabled"]').isChecked(), false,
            'The EXE profile allows install without requiring uninstall configuration');
        const replacementHash = await drawer.locator('.software-mono').textContent();
        assert.notEqual(replacementHash, firstHash, 'Replacement must receive a new server-computed hash');
        const packageLinkId = await uploadGrid.getByRole('link', {name: 'E2E Package MSI'}).getAttribute('data-package-details');
        assert.equal(await drawer.getAttribute('data-package-id'), packageLinkId, 'The open drawer must retain the package identity after profile edits');
        await drawer.locator('[data-package-reason]').fill('Teste de revogação');
        assert.equal(await drawer.locator('[data-package-action="revoke"]').isDisabled(), false);
        const revokeResponse = page.waitForResponse(response => response.url().endsWith('/revoke/') && response.request().method() === 'POST');
        await drawer.locator('[data-package-action="revoke"]').click();
        const revoked = await revokeResponse;
        assert.equal(revoked.status(), 200, 'Package revocation response: ' + await revoked.text());
        await drawer.locator('.software-detail-grid').getByText('Revogado', {exact: true}).waitFor();
        await drawer.locator('[data-software-drawer-close]').click();
        await uploadGrid.locator('.software-upload-card').filter({hasText: 'Visual Installer'}).click({position: {x: 20, y: 15}});
        assert.equal(await page.locator('[data-software-drawer]').getAttribute('aria-hidden'), 'true', 'The whole upload card must not open the drawer');
        await uploadGrid.getByRole('link', {name: 'E2E Package MSI'}).click();
        await drawer.locator('dd').filter({hasText: 'e2e-package.exe'}).waitFor();
        await drawer.getByText('SHA-256').waitFor();
        await drawer.getByText('Não verificada', {exact: true}).waitFor();
        await drawer.getByText('Instalador aprovado', {exact: true}).waitFor();
        await page.screenshot({path: path.join(out, 'software-uploads-desktop.png'), fullPage: true});
        await drawer.locator('[data-software-drawer-close]').click();
        const campaignsTab = page.getByRole('tab', {name: 'Distribuição'});
        await campaignsTab.click();
        await page.getByRole('heading', {name: 'Campanhas de software'}).waitFor();
        await page.getByText(/Campanhas desabilitadas por configuração/).waitFor();
        assert.equal(await page.locator('[data-campaign-preview]').isDisabled(), true,
            'Campaign creation remains disabled when the server flag is off');
        await page.screenshot({path: path.join(out, 'software-campaigns-desktop.png'), fullPage: true});

        const printerProfilesTab = page.getByRole('tab', {name: 'Perfis de impressão'});
        const printerProfilesResponse = page.waitForResponse(response =>
            response.url().endsWith('/software/printer-profiles/') && response.request().method() === 'GET');
        await printerProfilesTab.click();
        await page.getByRole('heading', {name: 'Catálogo de perfis de impressão'}).waitFor();
        const printerProfilesPayload = await (await printerProfilesResponse).json();
        assert.equal(printerProfilesPayload.items.length, 2, 'The API returns both persisted synthetic profile fixtures');
        const printerProfileGrid = page.locator('[data-printer-profiles-list]');
        await page.waitForFunction(() => document.querySelectorAll('[data-printer-profiles-list] .printer-profile-card').length === 2);
        assert.equal(await printerProfileGrid.locator('.printer-profile-card').count(), 2);
        assert.equal(await printerProfileGrid.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length), 2,
            'Printer profiles use two columns on desktop');
        await printerProfileGrid.getByRole('button', {name: 'Finance Queue'}).click();
        await page.locator('[data-software-drawer]').getByText('Fila compartilhada UNC · \\\\print01.example.test\\Finance').waitFor();
        await page.locator('[data-software-drawer]').getByText('Histórico imutável').waitFor();
        await page.locator('[data-software-drawer-close]').click();
        await page.getByRole('button', {name: 'Novo perfil'}).click();
        const printerForm = page.locator('[data-printer-profile-form]');
        await printerForm.locator('input[name="friendly_name"]').fill('Desktop Test Queue');
        await printerForm.locator('input[name="reason"]').fill('Cadastro de teste visual');
        await printerForm.locator('[data-connection-type]').selectOption('tcp_ip');
        assert.equal(await printerForm.locator('[data-connection-ip]').isVisible(), true);
        assert.equal(await printerForm.locator('[data-connection-unc]').isVisible(), false);
        await printerForm.locator('input[name="address"]').fill('192.0.2.90');
        await printerForm.locator('input[name="queue_name"]').fill('Desktop Queue RAW');
        await printerForm.locator('[name="protocol"]').selectOption('raw');
        assert.equal(await printerForm.locator('[data-raw-parameters]').isVisible(), true);
        assert.equal(await printerForm.locator('[data-lpr-parameters]').isVisible(), false);
        await printerForm.locator('input[name="raw_port"]').fill('9100');
        await printerForm.locator('input[name="driver_name"]').fill('Test Universal Driver');
        await printerForm.locator('[name="driver_strategy"]').selectOption('preinstalled');
        assert.equal(await printerForm.locator('[name="architecture"]').getAttribute('required'), '',
            'A preinstalled driver profile requires its target architecture');
        await printerForm.locator('[name="architecture"]').selectOption('x64');
        const profileCreateResponse = page.waitForResponse(response => response.url().endsWith('/software/printer-profiles/create/') && response.request().method() === 'POST');
        await printerForm.getByRole('button', {name: 'Salvar como nova revisão'}).click();
        const createdProfile = await profileCreateResponse;
        assert.equal(createdProfile.status(), 200, 'Profile create response: ' + await createdProfile.text());
        await printerProfileGrid.getByRole('button', {name: 'Desktop Test Queue'}).waitFor();
        await page.getByRole('button', {name: 'Novo perfil'}).click();
        const lprForm = page.locator('[data-printer-profile-form]');
        await lprForm.locator('input[name="friendly_name"]').fill('LPR Test Queue');
        await lprForm.locator('input[name="reason"]').fill('Cadastro de teste visual LPR');
        await lprForm.locator('[data-connection-type]').selectOption('tcp_ip');
        await lprForm.locator('input[name="address"]').fill('192.0.2.91');
        await lprForm.locator('input[name="queue_name"]').fill('Desktop Queue LPR');
        await lprForm.locator('[name="protocol"]').selectOption('lpr');
        assert.equal(await lprForm.locator('[data-lpr-parameters]').isVisible(), true);
        assert.equal(await lprForm.locator('[data-raw-parameters]').isVisible(), false);
        await lprForm.locator('input[name="lpr_port"]').fill('515');
        await lprForm.locator('input[name="lpr_queue_name"]').fill('RemoteFollowMe');
        await lprForm.locator('input[name="lpr_byte_counting"]').check();
        await lprForm.locator('input[name="driver_name"]').fill('Test Universal Driver');
        await lprForm.locator('[name="driver_strategy"]').selectOption('preinstalled');
        await lprForm.locator('[name="architecture"]').selectOption('x64');
        const lprCreateResponse = page.waitForResponse(response => response.url().endsWith('/software/printer-profiles/create/') && response.request().method() === 'POST');
        await lprForm.getByRole('button', {name: 'Salvar como nova revisão'}).click();
        const createdLpr = await lprCreateResponse;
        assert.equal(createdLpr.status(), 200, 'LPR profile create response: ' + await createdLpr.text());
        await printerProfileGrid.getByRole('button', {name: 'LPR Test Queue'}).waitFor();
        await printerProfileGrid.getByRole('button', {name: 'LPR Test Queue'}).click();
        await page.locator('[data-software-drawer]').getByText(/LPR · porta 515 · fila remota RemoteFollowMe · byte counting ativado/).waitFor();
        await page.locator('[data-software-drawer-close]').click();
        await page.screenshot({path: path.join(out, 'printer-profiles-desktop.png'), fullPage: true});
        assert.equal(await page.locator('[data-printer-profile-approve]').count(), 0,
            'Profile list does not present operational or hidden approval actions without opening the draft');

        const printerCampaignRoot = page.locator('[data-printer-campaign-root]');
        await printerCampaignRoot.scrollIntoViewIfNeeded();
        await printerCampaignRoot.locator('[data-campaign-profile]').selectOption({label: 'Finance Queue · revisão 1'});
        await printerCampaignRoot.locator('[data-campaign-endpoint-query]').fill('LAB-PRINTER-CAMPAIGN');
        await printerCampaignRoot.locator('[data-campaign-endpoint-search]').click();
        const campaignEndpoint = printerCampaignRoot.locator('[data-campaign-endpoint="' + process.env.NIGHTOWL_E2E_PRINTER_ENDPOINT + '"]');
        await campaignEndpoint.waitFor();
        await campaignEndpoint.check();
        const previewResponse = page.waitForResponse(response => response.url().endsWith('/software/printer-campaigns/preview/') && response.request().method() === 'POST');
        await printerCampaignRoot.locator('[data-printer-campaign-preview]').click();
        const previewResult = await previewResponse;
        assert.equal(previewResult.status(), 200);
        const previewData = await previewResult.json();
        assert.equal(previewData.targets[0].state, 'ready', 'Preview keeps the machine-readable eligibility state');
        assert.match(await printerCampaignRoot.locator('[data-printer-campaign-preview-result]').innerText(), /A prévia não materializa jobs/);
        const previewText = await printerCampaignRoot.locator('[data-printer-campaign-preview-result]').innerText();
        assert.match(previewText, /Pronto/, 'Preview presents the translated eligibility state');
        assert.match(previewText, /1 Pronto/, 'Preview summary presents the translated eligibility count');
        assert.doesNotMatch(previewText, /\bready\b/i, 'Preview does not expose the internal state label');
        await printerCampaignRoot.locator('[data-campaign-confirm-check]').check();
        await printerCampaignRoot.locator('[data-campaign-reason]').fill('Campanha sintética de validação visual');
        const campaignCreate = page.waitForResponse(response => response.url().endsWith('/software/printer-campaigns/create/') && response.request().method() === 'POST');
        await printerCampaignRoot.locator('[data-campaign-create]').click();
        const campaignCreateResponse = await campaignCreate;
        assert.equal(campaignCreateResponse.status(), 201);
        const createdCampaign = await campaignCreateResponse.json();
        assert.equal(createdCampaign.campaign.state, 'running', 'Campaign API keeps the machine-readable state');
        const printerCampaignCard = printerCampaignRoot.locator('[data-printer-campaign-list] [data-printer-campaign-open]');
        await printerCampaignCard.waitFor();
        const campaignCardText = await printerCampaignCard.innerText();
        assert.match(campaignCardText, /Em execução/, 'Campaign card presents the translated state');
        assert.doesNotMatch(campaignCardText, /\brunning\b/i, 'Campaign card does not expose the internal state label');
        await printerCampaignCard.click();
        await page.locator('[data-software-drawer]').getByText(/Página 1 de 1 · 1 alvos/).waitFor();
        await page.screenshot({path: path.join(out, 'printer-campaigns-desktop.png'), fullPage: true});
        await page.locator('[data-software-drawer-close]').click();
        await page.setViewportSize({width: 390, height: 844});
        const campaignColumns = await printerCampaignRoot.locator('[data-printer-campaign-list]').evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
        assert.equal(campaignColumns, 1, 'Printer campaign cards collapse to one mobile column');
        const printerCampaignBounds = await page.locator('[data-software-root]').evaluate(node => ({width: node.clientWidth, scroll: node.scrollWidth}));
        assert.ok(printerCampaignBounds.scroll <= printerCampaignBounds.width + 1,
            'Printer campaign UI must not overflow horizontally on mobile: ' + JSON.stringify(printerCampaignBounds));
        await page.screenshot({path: path.join(out, 'printer-campaigns-mobile.png'), fullPage: true});
        await campaignsTab.click();
        await page.keyboard.press('Escape');

        await page.setViewportSize({width: 390, height: 844});
        assert.equal(await campaignsTab.getAttribute('aria-selected'), 'true',
            'The selected campaigns panel remains active when switching to the mobile viewport');
        await page.getByRole('heading', {name: 'Campanhas de software'}).waitFor();
        const endpointColumns = await page.locator('[data-campaign-endpoints]').evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
        assert.equal(endpointColumns, 1, 'Campaign endpoint selection must collapse to one mobile column');
        const campaignBounds = await page.locator('[data-software-root]').evaluate(node => ({width: node.clientWidth, scroll: node.scrollWidth}));
        await page.screenshot({path: path.join(out, 'software-campaigns-mobile.png'), fullPage: true});
        assert.ok(campaignBounds.scroll <= campaignBounds.width + 1,
            'Campaign UI must not overflow horizontally on mobile: ' + JSON.stringify(campaignBounds));
        const mobileGridColumns = await uploadGrid.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
        assert.equal(mobileGridColumns, 1, 'Uploads must use one column on mobile');
        const mobileBounds = await page.locator('[data-software-root]').evaluate(node => ({width: node.clientWidth, scroll: node.scrollWidth}));
        await page.screenshot({path: path.join(out, 'software-uploads-mobile.png'), fullPage: true});
        const uploadsTab = page.getByRole('tab', {name: 'Uploads'});
        await uploadsTab.scrollIntoViewIfNeeded();
        await uploadsTab.click();
        await uploadGrid.getByRole('link', {name: 'E2E Package MSI'}).click();
        await drawer.locator('[data-profile-state="draft"]').waitFor();
        await page.screenshot({path: path.join(out, 'software-profile-mobile.png'), fullPage: true});
        if (mobileBounds.scroll > mobileBounds.width + 1) {
            const overflow = await page.locator('[data-software-root]').evaluate(root => {
                const bounds = root.getBoundingClientRect();
                return Array.from(root.querySelectorAll('*')).filter(node => !node.closest('[hidden]')).map(node => {
                    const rect = node.getBoundingClientRect();
                    const style = getComputedStyle(node);
                    return {
                        tag: node.tagName.toLowerCase(), className: typeof node.className === 'string' ? node.className : '',
                        text: (node.textContent || '').trim().slice(0, 48), position: style.position,
                        left: Math.round(rect.left), right: Math.round(rect.right),
                        clientWidth: node.clientWidth, scrollWidth: node.scrollWidth
                    };
                }).filter(item => item.position !== 'fixed' && (item.right > bounds.right + 1 || item.left < bounds.left - 1 || item.scrollWidth > item.clientWidth + 1)).slice(0, 20);
            });
            assert.fail('Software page must not overflow horizontally on mobile: ' + JSON.stringify({mobileBounds, overflow}));
        }
        await drawer.locator('[data-software-drawer-close]').click();
        assert.equal(await drawer.getAttribute('aria-hidden'), 'true', 'The mobile profile drawer closes before switching tabs');
        await inventoryTab.click();
        assert.match(await inventoryTab.innerText(), /Softwares coletados/, 'The inventory tab remains labeled on mobile');
        await page.screenshot({path: path.join(out, 'software-inventory-mobile.png'), fullPage: true});

        await printerProfilesTab.scrollIntoViewIfNeeded();
        await printerProfilesTab.click();
        const profileMobileColumns = await printerProfileGrid.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
        assert.equal(profileMobileColumns, 1, 'Printer profiles collapse to one column on mobile');
        const profileMobileBounds = await page.locator('[data-software-root]').evaluate(node => ({width: node.clientWidth, scroll: node.scrollWidth}));
        await page.screenshot({path: path.join(out, 'printer-profiles-mobile.png'), fullPage: true});
        assert.ok(profileMobileBounds.scroll <= profileMobileBounds.width + 1,
            'Printer profile UI must not overflow horizontally on mobile: ' + JSON.stringify(profileMobileBounds));

        if (await page.locator('[data-software-tab="operations"]').count()) {
            const endpointId = process.env.NIGHTOWL_E2E_PRINTER_ENDPOINT;
            assert.match(endpointId || '', /^[0-9a-f-]{36}$/i, 'The browser fixture provides one isolated endpoint UUID');
            const duplicateHostnameEndpointId = 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee';
            const packageId = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
            const jobIds = new Map();
            let raceMode = false;
            let duplicateOptionsCalls = 0;
            let releaseDelayedOptions;
            const delayedOptions = new Promise(resolve => { releaseDelayedOptions = resolve; });
            let markDelayedEndpointRequestStarted;
            const delayedEndpointRequestStarted = new Promise(resolve => { markDelayedEndpointRequestStarted = resolve; });
            let markDelayedResponseFinished;
            const delayedResponseFinished = new Promise(resolve => { markDelayedResponseFinished = resolve; });
            await page.route('**/api/software/endpoints/' + endpointId + '/operation-options/', route => route.fulfill({
                status: 200, contentType: 'application/json', body: JSON.stringify({
                    endpoint: {id: endpointId, hostname: 'LAB-SOFTWARE-MANUAL', machine_id: 'lab-manual-machine-01', status: 'online', identity_valid: true, online: true, active_job: false},
                    publisher_policy: {state: 'current', sequence: 1},
                    items: [{id: packageId, friendly_name: 'Synthetic Approved MSI', package_type: 'msi', version: '1.0.0',
                        artifact_sha256: 'a'.repeat(64), artifact_revision: 2, profile_revision: 3, profile_sha256: 'b'.repeat(64),
                        operations: {install: {available: true}, update: {available: true}, uninstall: {available: true}}}]
                })
            }));
            await page.route('**/api/software/endpoints/' + duplicateHostnameEndpointId + '/operation-options/', async route => {
                duplicateOptionsCalls += 1;
                const versionMismatch = duplicateOptionsCalls === 1;
                await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
                    endpoint: {id: duplicateHostnameEndpointId, hostname: 'LAB-SOFTWARE-MANUAL', machine_id: 'lab-manual-machine-02', status: 'online', identity_valid: true, online: true, active_job: false,
                        registered_agent_version: '0.1.1.0-rc49.10', heartbeat_agent_version: versionMismatch ? '0.1.1.0-rc49.9' : '0.1.1.0-rc49.10', agent_version_matches: !versionMismatch},
                    publisher_policy: {state: 'current', sequence: 1},
                    items: [{id: packageId, friendly_name: 'Synthetic Approved MSI', package_type: 'msi', version: '1.0.0',
                        artifact_sha256: 'a'.repeat(64), artifact_revision: 2, profile_revision: 3, profile_sha256: 'b'.repeat(64),
                        operations: Object.fromEntries(['install', 'update', 'uninstall'].map(operation => [operation,
                            versionMismatch ? {available: false, reason: 'agent_capability_unconfirmed'} : {available: true}]))}]
                })});
            });
            await page.route('**/api/software/operation-endpoints/**', route => route.fulfill({
                status: 200, contentType: 'application/json', body: JSON.stringify({items: [
                    {id: duplicateHostnameEndpointId, hostname: 'LAB-SOFTWARE-MANUAL', machine_id: 'lab-manual-machine-02', status: 'online'}
                ]})
            }));
            await page.route('**/api/software/packages/' + packageId + '/operations/*/', async route => {
                const operation = route.request().postDataJSON().operation;
                const jobId = 'cccccccc-cccc-4ccc-8ccc-' + ({install:'000000000001', update:'000000000002', uninstall:'000000000003'}[operation]);
                jobIds.set(operation, jobId);
                await route.fulfill({status: 202, contentType: 'application/json', body: JSON.stringify({job_id: jobId, operation_id: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd', status: 'queued', created: true})});
            });
            await page.route(url => url.pathname.startsWith('/api/endpoints/'), async route => {
                const job = Array.from(jobIds.entries()).at(-1);
                const phase = job && ({install:'download', update:'verification', uninstall:'verified'}[job[0]]);
                const state = phase === 'verified' ? 'completed' : 'failed';
                await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({jobs: job ? [{id: job[1], status: state, rawStatus: state, progressMessage: 'Evidência do executor recebida', result: state === 'completed' ? 'Estado confirmado pelo agente' : 'Verificação não concluída', exitCode: phase === 'verified' ? 0 : 1, resultJson: {output: {schema_version: 2, phase, exit_code: 0}}}] : []})});
            });
            await page.setViewportSize({width: 1440, height: 1000});
            await page.goto(server + '/endpoints/' + endpointId + '/');
            await page.getByRole('button', {name: 'Ações e Jobs'}).click();
            const endpointOperationLink = page.getByRole('link', {name: 'Operar software neste endpoint'});
            await endpointOperationLink.waitFor();
            await endpointOperationLink.click();
            await page.getByRole('heading', {name: 'Central de Softwares'}).waitFor();
            assert.equal(new URL(page.url()).searchParams.get('endpoint_id'), endpointId,
                'The endpoint action opens manual operations preselected by UUID');
            await page.locator('[data-software-root]').evaluate(node => { node.dataset.manualOperationDispatchEnabled = 'true'; });
            const manualTab = page.getByRole('tab', {name: 'Operação manual'});
            await manualTab.waitFor();
            await page.getByRole('heading', {name: 'Operação manual de software'}).waitFor();
            const manualForm = page.locator('[data-manual-operation-form]');
            const endpointSelect = manualForm.locator('[data-operation-endpoint]');
            await endpointSelect.locator('option').evaluateAll((options, id) => {
                const option = document.createElement('option');
                option.value = id;
                option.textContent = 'LAB-SOFTWARE-MANUAL · lab-manual-machine-02 · online';
                options[0].parentElement.append(option);
            }, duplicateHostnameEndpointId);
            await page.unroute('**/api/software/endpoints/' + endpointId + '/operation-options/');
            await page.route('**/api/software/endpoints/' + endpointId + '/operation-options/', async route => {
                const delayed = raceMode;
                if (raceMode) {
                    markDelayedEndpointRequestStarted();
                    await delayedOptions;
                }
                await route.fulfill({status: 200, contentType: 'application/json', body: JSON.stringify({
                    endpoint: {id: endpointId, hostname: 'LAB-SOFTWARE-MANUAL', machine_id: 'lab-manual-machine-01', status: 'online', identity_valid: true, online: true, active_job: false},
                    publisher_policy: {state: 'current', sequence: 1},
                    items: [{id: packageId, friendly_name: 'Synthetic Approved MSI', package_type: 'msi', version: '1.0.0',
                        artifact_sha256: 'a'.repeat(64), artifact_revision: 2, profile_revision: 3, profile_sha256: 'b'.repeat(64),
                        operations: {install: {available: true}, update: {available: true}, uninstall: {available: true}}}]
                })});
                if (delayed) markDelayedResponseFinished();
            });
            raceMode = true;
            await endpointSelect.selectOption(endpointId);
            await delayedEndpointRequestStarted;
            await endpointSelect.selectOption(duplicateHostnameEndpointId);
            await page.getByText(new RegExp('UUID ' + duplicateHostnameEndpointId)).waitFor();
            releaseDelayedOptions();
            await delayedResponseFinished;
            assert.equal(await endpointSelect.inputValue(), duplicateHostnameEndpointId,
                'A delayed response for an older UUID cannot replace the selected endpoint');
            assert.match(await manualForm.locator('[data-operation-endpoint-identity]').innerText(), new RegExp(duplicateHostnameEndpointId));
            assert.match(await manualForm.locator('[data-operation-endpoint-identity]').innerText(), /versão do heartbeat difere/,
                'A stale heartbeat version is explained separately from physical endpoint identity');
            raceMode = false;
            await manualForm.locator('[data-operation-endpoint-query]').fill('LAB-SOFTWARE-MANUAL');
            await manualForm.locator('[data-operation-endpoint-search]').click();
            await page.waitForFunction(expectedPackageId => {
                const options = Array.from(document.querySelectorAll('[data-operation-package] option'));
                return options.some(option => option.value === expectedPackageId);
            }, packageId);
            assert.equal(duplicateOptionsCalls, 2, 'Repeating endpoint search refreshes current eligibility options');
            await manualForm.locator('[data-operation-package]').selectOption(packageId);
            await manualForm.locator('[data-operation-profile-select]').selectOption('3:' + 'b'.repeat(64));
            assert.match(await manualForm.locator('[data-operation-profile]').innerText(), /Perfil aprovado rev\. 3/);
            await page.screenshot({path: path.join(out, 'software-manual-operation-desktop.png'), fullPage: true});
            const confirmationMessages = [];
            page.on('dialog', async dialog => { confirmationMessages.push(dialog.message()); await dialog.accept(); });
            for (const operation of ['install', 'update', 'uninstall']) {
                await manualForm.locator('[data-operation-kind]').selectOption(operation);
                await manualForm.locator('[data-operation-package]').selectOption(packageId);
                const operationResponse = page.waitForResponse(response => response.url().includes('/api/software/packages/' + packageId + '/operations/' + duplicateHostnameEndpointId + '/') && response.request().method() === 'POST');
                await manualForm.locator('[data-operation-submit]').click();
                assert.equal((await operationResponse).status(), 202, operation + ' uses the existing authenticated manual operation API');
                await manualForm.locator('[data-job-status="' + (operation === 'uninstall' ? 'completed' : 'failed') + '"]').waitFor();
                const resultText = await manualForm.locator('[data-operation-result]').innerText();
                if (operation === 'install') assert.match(resultText, /Falha antes da execução do instalador; não há código de saída/);
                if (operation === 'update') assert.match(resultText, /Código de saída do instalador: 0 · verificação posterior não confirmada/);
                if (operation === 'uninstall') assert.match(resultText, /Código informado pelo agente: 0 · o contrato não distingue execução de estado já atendido/);
                await manualForm.locator('[data-operation-new]').waitFor();
                if (operation !== 'uninstall') await manualForm.locator('[data-operation-new]').click();
            }
            assert.equal(confirmationMessages.length, 3);
            assert.ok(confirmationMessages.every(message => message.includes('UUID: ' + duplicateHostnameEndpointId)),
                'Each confirmation names the exact UUID used by the POST, even when hostnames duplicate');
            const mobileOperationColumns = await manualForm.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length);
            await page.setViewportSize({width: 390, height: 844});
            assert.equal(await manualForm.evaluate(node => getComputedStyle(node).gridTemplateColumns.split(' ').length), 1,
                'Manual operation form collapses to one mobile column');
            const manualBounds = await page.locator('[data-software-root]').evaluate(node => ({width: node.clientWidth, scroll: node.scrollWidth}));
            assert.ok(manualBounds.scroll <= manualBounds.width + 1, 'Manual operations do not overflow on mobile: ' + JSON.stringify(manualBounds));
            await page.screenshot({path: path.join(out, 'software-manual-operation-mobile.png'), fullPage: true});
            assert.equal(mobileOperationColumns, 2, 'Manual operation form uses two desktop columns');
            assert.equal(writes.filter(item => item.path.startsWith('/api/software/packages/' + packageId + '/operations/')).length, 3,
                'Install, update and uninstall each call the manual endpoint API once; no campaign API is used');
        }
        assert.deepEqual(errors, []);
        assert.ok(writes.filter(item => item.path.startsWith('/software/packages/')).length >= 4,
            'Existing package operations must continue using the authenticated package APIs');
        assert.equal(writes.filter(item => item.path === '/software/printer-profiles/create/').length, 2,
            'RAW and LPR profiles must persist through the authenticated typed profile API');
        assert.equal(writes.filter(item => item.path === '/software/printer-campaigns/preview/').length, 1,
            'Printer campaign creation must obtain a fresh server-side eligibility preview');
        assert.equal(writes.filter(item => item.path === '/software/printer-campaigns/create/').length, 1,
            'Printer campaigns must use the authenticated explicit-confirmation API');
        assert.ok(writes.every(item => item.path.startsWith('/software/packages/')
                || item.path.startsWith('/api/software/packages/')
                || item.path.startsWith('/software/printer-profiles/')
                || item.path.startsWith('/software/printer-campaigns/')),
            'Central Software mutations must use existing package, typed profile, or typed campaign APIs: ' + JSON.stringify(writes));
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error.stack);
    process.exitCode = 1;
});
