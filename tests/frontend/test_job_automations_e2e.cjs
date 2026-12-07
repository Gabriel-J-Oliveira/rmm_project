const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');
let phase='initialization';
(async()=>{
    const server=process.env.NIGHTOWL_E2E_SERVER;
    assert(/^http:\/\/(localhost|127\.0\.0\.1):\d+$/.test(server));
    const chromePath=process.env.NIGHTOWL_TEST_CHROME;
    assert(chromePath && path.isAbsolute(chromePath) && fs.existsSync(chromePath),
        'NIGHTOWL_TEST_CHROME must point to the verified browser executable');
    const browser=await chromium.launch({headless:true,executablePath:chromePath});
    try {
        const context=await browser.newContext({viewport:{width:1920,height:1080}});
        await context.addCookies([{name:'sessionid',value:process.env.NIGHTOWL_E2E_SESSION,url:server}]);
        const page=await context.newPage();
        const apiFailures=[];
        page.on('response',response=>{
            if(response.url().includes('/jobs/automations/') && response.request().method()==='POST' && !response.ok()){
                apiFailures.push({status:response.status(),url:new URL(response.url()).pathname});
            }
        });
        page.on('dialog',dialog=>dialog.accept());
        const root=path.resolve(__dirname,'../..');
        await page.route('**/*',async route=>{
            const url=new URL(route.request().url());
            if(url.origin!==server)return route.abort();
            if(!url.pathname.startsWith('/static/'))return route.continue();
            const file=path.resolve(root,'static',decodeURIComponent(url.pathname.slice(8)));
            assert(file.startsWith(path.join(root,'static')+path.sep));
            if(!fs.existsSync(file))return route.fulfill({status:404,body:''});
            return route.fulfill({body:fs.readFileSync(file),contentType:file.endsWith('.js')?'application/javascript':file.endsWith('.css')?'text/css':'application/octet-stream'});
        });
        await page.goto(server+'/jobs/?tab=automations');
        const panel=page.locator('[data-automations-root]'),form=panel.locator('[data-automation-form]');
        assert.equal(await page.locator('h1.page-title').innerText(),'Políticas de Execução');
        assert.equal(await page.locator('.nav-item[href="/jobs/?tab=automations"]').evaluate(n=>n.classList.contains('active')),true);
        assert.equal(await panel.locator('table').first().locator('thead th').count(),7);
        phase='targets';
        const rendered=await page.evaluate(()=>{
            const container=document.createElement('div');
            const schema={type:'object',required:['label','limit','enabled','mode','targets'],properties:{
                label:{type:'string',title:'Label',minLength:2,default:'ok'},
                limit:{type:'integer',title:'Limit',minimum:1,maximum:5,default:3},
                enabled:{type:'boolean',title:'Enabled',default:true},
                mode:{type:'enum',title:'Mode',choices:['safe','full'],default:'safe'},
                targets:{type:'multiselect',title:'Targets',choices:['a','b'],default:['b'],minItems:1},
                detail:{type:'string',title:'Detail',visible_when:[{field:'mode',equals:'full'}]}
            }};
            window.NightOwlNativeActionForm.render(container,schema);
            const before=container.querySelector('[data-native-field="detail"]').hidden;
            container.querySelector('[data-native-field="mode"] select').value='full';
            container.querySelector('[data-native-field="mode"] select').dispatchEvent(new Event('change',{bubbles:true}));
            container.querySelector('[data-native-field="detail"] input').value='conditional';
            return {before,after:!container.querySelector('[data-native-field="detail"]').hidden,
                values:window.NightOwlNativeActionForm.read(container,schema)};
        });
        assert.equal(rendered.before,true,'Conditional fields should start hidden');
        assert.equal(rendered.after,true,'Conditional fields should appear when their condition matches');
        assert.deepEqual(rendered.values,{label:'ok',limit:3,enabled:true,mode:'full',targets:['b'],detail:'conditional'});
        await page.waitForFunction(()=>document.querySelectorAll('[name="targets"] option').length>=2);
        await page.waitForFunction(()=>document.querySelector('[data-native-action-select] option[value="collect_logs"]'));
        const ids=await form.locator('[name="targets"] option').evaluateAll(nodes=>nodes.slice(0,2).map(n=>n.value));
        const name='<img src=x onerror=alert(1)> Automation';
        await form.locator('[name="name"]').fill(name);
        await form.locator('[name="job_type"]').selectOption('collect_logs');
        await form.locator('[data-native-field="max_lines"] [data-native-input]').fill('24');
        await form.locator('[name="kind"]').selectOption('once');
        await form.locator('[name="timezone"]').fill('UTC');
        await form.locator('[name="starts_at"]').fill(new Date(Date.now()+600000).toISOString().slice(0,16));
        await form.locator('[name="targets"]').selectOption(ids);
        phase='create_future';
        await form.locator('button[type="submit"]').click();
        const row=panel.locator('[data-automation-definitions] tr').filter({hasText:name});
        try{await row.waitFor({timeout:10000});}
        catch(error){
            const message=await panel.locator('[data-automation-message]').textContent();
            throw new Error(`Future policy was not rendered; UI message=${JSON.stringify(message)}; API failures=${JSON.stringify(apiFailures)}; ${error.message}`);
        }
        assert((await row.innerText()).includes('Sem execução registrada'),'New future policy must not display a fabricated execution result');
        assert.equal(await panel.locator('img').count(),0,'Untrusted names must remain text');
        await row.getByRole('button',{name:'Pausar',exact:true}).click();
        await page.waitForFunction(()=>document.querySelector('[data-automation-definitions]').textContent.includes('Pausada'));
        await row.getByRole('button',{name:'Reativar',exact:true}).click();
        await page.waitForFunction(()=>!document.querySelector('[data-automation-definitions]').textContent.includes('Pausada'));
        phase='edit';
        const previousRow=await row.elementHandle();
        await row.getByRole('button',{name:'Editar',exact:true}).click();
        // Editing triggers a definitions refresh. Wait for that operation to finish
        // replacing the row before submitting, rather than racing the UI's busy guard.
        await previousRow.waitForElementState('hidden');
        assert(await form.locator('[name="id"]').inputValue(),'Edit must select a persisted definition');
        assert.equal(await form.locator('[name="revision"]').inputValue(),'1');
        await form.locator('[name="name"]').fill('Reviewed synthetic automation');
        await form.locator('button[type="submit"]').click();
        await panel.locator('[data-automation-definitions]').getByText('Reviewed synthetic automation / r2',{exact:true}).waitFor();
        phase='cancel_next';
        await panel.getByRole('button',{name:'Cancelar proxima ocorrencia',exact:true}).click();
        await page.waitForFunction(()=>document.querySelectorAll('[data-automation-occurrences] tr').length===2);
        assert((await panel.locator('[data-automation-occurrences]').innerText()).includes('Cancelada'));
        phase='recurrence_controls';
        for(const kind of ['weekly','monthly','interval']) {
            await form.locator('[name="kind"]').selectOption(kind);
            assert(await panel.locator('[data-recurrence="'+kind+'"]').isVisible());
        }
        await form.locator('[name="kind"]').selectOption('immediate');
        await form.locator('[name="name"]').fill('Immediate synthetic automation');
        await form.locator('[name="targets"]').selectOption(ids);
        phase='create_immediate';
        await form.locator('button[type="submit"]').click();
        await panel.locator('[data-automation-definitions]').getByText('Immediate synthetic automation / r1',{exact:true}).waitFor();
        assert.equal(await panel.getByRole('link',{name:'Abrir job'}).count(),2);
        await page.screenshot({path:path.join(process.env.TEMP,'nightowl-automations-1920.png'),fullPage:true});
        await page.setViewportSize({width:390,height:844});
        await page.waitForTimeout(250);
        assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'Mobile page overflow');
        await page.screenshot({path:path.join(process.env.TEMP,'nightowl-automations-390.png'),fullPage:true});
        phase='job_link';
        await panel.getByRole('link',{name:'Abrir job'}).first().click();
        await page.locator('[data-job-drawer].is-open').waitFor();
        assert((await page.locator('[data-job-field="status"]').textContent()).includes('fila'));
        console.log('PASS actual Django API and Chrome: schedule, pause/resume, edit, future cancellation, immediate jobs, recurrence fields, XSS, desktop/mobile and job deep link.');
    }finally{await browser.close();}
})().catch(error=>{console.log('AUTOMATION_BROWSER_FAILURE='+JSON.stringify({phase,error_type:error.name,message:error.message.slice(0,220)}));process.exitCode=1;});
