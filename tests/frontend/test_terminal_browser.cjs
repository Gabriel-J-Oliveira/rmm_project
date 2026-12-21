/* Existing Chrome + Node built-ins only. Real browser/VT/network, no browser or tool installation. */
const assert = require('node:assert/strict');
const {launchChrome,sleep}=require('./chrome_test_launcher.cjs');
let phase='launch';
(async()=>{
    const server=process.env.NIGHTOWL_TEST_SERVER;
    assert(/^http:\/\/127\.0\.0\.1:\d+$/.test(server));
    const browser=await launchChrome();
    const cdp=browser.cdp;
    try {
        phase='chrome_target_create';
        const {targetId}=await cdp.call('Target.createTarget',{url:'about:blank'});
        phase='chrome_target_attach';
        const {sessionId}=await cdp.call('Target.attachToTarget',{targetId,flatten:true});
        const call=(method,params)=>cdp.call(method,params,sessionId);
        async function evaluate(expression) {
            const result=await call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
            if(result.exceptionDetails) {
                console.log('TERMINAL_BROWSER_EVAL_ERROR='+JSON.stringify({class:result.exceptionDetails.exception?.className,line:result.exceptionDetails.lineNumber,column:result.exceptionDetails.columnNumber}));
                throw new Error('browser_evaluation_failed');
            }
            return result.result.value;
        }
        async function until(expression,timeout=30000) {
            const deadline=Date.now()+timeout;
            while(Date.now()<deadline) {if(await evaluate(expression)) return;await sleep(10);}
            throw new Error('browser_condition_timeout');
        }
        phase='chrome_session_enable';
        await call('Page.enable');await call('Network.enable');await call('Runtime.enable');
        await cdp.call('Target.activateTarget',{targetId});await call('Page.bringToFront');
        await call('Network.setCacheDisabled',{cacheDisabled:true});
        await call('Network.setBlockedURLs',{urls:['https://*']}); // No external scripts/styles during smoke.
        await call('Network.setCookie',{name:'sessionid',value:process.env.NIGHTOWL_TEST_COOKIE,url:server,httpOnly:true});
        await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1000,deviceScaleFactor:1,mobile:false});
        await call('Page.addScriptToEvaluateOnNewDocument',{source:`
            window.__terminalMetrics=[];
            document.addEventListener('nightowl:terminal-metric',event=>{
                if(window.__terminalMetrics.length<2000) window.__terminalMetrics.push(event.detail);
            });`});
        phase='endpoint_page';
        await call('Page.navigate',{url:server+process.env.NIGHTOWL_TEST_ENDPOINT_PATH});
        await until(`document.readyState==='complete' && !!document.querySelector('[data-terminal-start]:not(:disabled)')`);
        const externalScriptHosts = await evaluate(`Array.from(document.scripts).filter(s=>s.src && new URL(s.src).origin!==location.origin && new URL(s.src).hostname!=='filtering.adblock360.com').map(s=>new URL(s.src).hostname)`);
        if (externalScriptHosts.length) console.log('EXTERNAL_SCRIPT_HOSTS=' + JSON.stringify(externalScriptHosts));
        assert.deepEqual(externalScriptHosts, [], 'unexpected external script hosts: ' + externalScriptHosts.join(', '));
        async function requestSession() {
            await evaluate(`document.querySelector('[data-terminal-start]').click()`);
            await evaluate(`(()=>{const chooser=document.querySelector('[data-terminal-mode-chooser]');if(chooser&&!chooser.hidden)chooser.querySelector('[data-terminal-mode-select="conpty"]').click()})()`);
            await until(`!document.querySelector('[data-terminal-authorization-modal]').hidden`);
        }
        phase='request_and_consent';
        await requestSession();
        try {await until(`document.querySelector('[data-terminal-state]').textContent==='Conectado'`,45000);}
        catch(error) {
            console.log('TERMINAL_BROWSER_STATE='+JSON.stringify({state:await evaluate(`document.querySelector('[data-terminal-state]').textContent`),
                csrf_cookie_present:await evaluate(`document.cookie.includes('csrftoken=')`)}));
            throw error;
        }
        assert((await evaluate(`document.querySelector('[data-terminal-identity]').textContent`)).includes('não elevado'));
        const text=`Array.from(document.querySelectorAll('[data-terminal-screen] .xterm-rows > div')).map(e=>e.textContent).join(String.fromCharCode(10))`;
        phase='continuity_command_input';
        const sessionBeforeMinimize=await evaluate(`window.__terminalMetrics.find(m=>m.stage==='request_to_authorized')?.session_id`);
        await evaluate(`document.querySelector('[data-terminal-screen] .xterm-helper-textarea').focus()`);
        await call('Input.insertText',{text:`[Console]::WriteLine('CONT_'+'START');Start-Sleep -Seconds 3;[Console]::WriteLine('CONT_'+'LATE')`});
        await call('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13,text:'\r'});
        await call('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});
        phase='continuity_wait_for_command_start';
        await until(`(${text}).includes('CONT_START')`,15000);
        assert(!(await evaluate(`(${text}).includes('CONT_LATE')`)), 'delayed output must not precede the minimize step');
        phase='continuity_tab_switch_and_minimize';
        await evaluate(`document.querySelector('[data-endpoint-tab="inventory"]').click()`);
        await evaluate(`document.querySelector('[data-terminal-minimize]').click()`);
        phase='continuity_wait_while_minimized';
        await until(`document.querySelector('[data-terminal-shell]').hidden && document.querySelector('[data-terminal-state]').textContent==='Conectado'`);
        await sleep(3500); // Allow the command to finish while the xterm DOM is hidden.
        phase='continuity_restore_after_command';
        try {
            assert(await evaluate(`document.querySelector('[data-terminal-shell]').hidden && !document.querySelector('[data-terminal-dock]').hidden`));
            assert.equal(await evaluate(`document.querySelector('[data-terminal-state]').textContent`),'Conectado');
            await evaluate(`document.querySelector('[data-terminal-dock]').click()`);
            await until(`!document.querySelector('[data-terminal-shell]').hidden && document.querySelector('[data-terminal-dock]').hidden && (${text}).includes('CONT_LATE')`);
            assert.equal(await evaluate(`document.querySelector('[data-terminal-state]').textContent`),'Conectado');
            assert.equal(await evaluate(`window.__terminalMetrics.find(m=>m.stage==='request_to_authorized')?.session_id`),sessionBeforeMinimize,
                'minimize and internal-tab change preserve the same terminal session');
        } catch(error) {
            const state=await evaluate(`(()=>({shell_hidden:document.querySelector('[data-terminal-shell]').hidden,dock_hidden:document.querySelector('[data-terminal-dock]').hidden,connected:document.querySelector('[data-terminal-state]').textContent==='Conectado',start_marker:(${text}).includes('CONT_START'),late_marker:(${text}).includes('CONT_LATE'),render_samples:window.__terminalMetrics.filter(m=>m.stage==='receive_to_render').length,session_id_matches:window.__terminalMetrics.find(m=>m.stage==='request_to_authorized')?.session_id===${JSON.stringify(sessionBeforeMinimize)}}))()`);
            console.log('TERMINAL_CONTINUITY_STATE='+JSON.stringify(state));
            throw error;
        }
        async function focus() {await evaluate(`document.querySelector('[data-terminal-screen] .xterm-helper-textarea').focus()`);}
        async function enter() {
            await call('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13,text:'\r'});
            await call('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});
        }
        async function clearLine() {
            await call('Input.dispatchKeyEvent',{type:'keyDown',key:'c',code:'KeyC',windowsVirtualKeyCode:67,modifiers:2,text:'\x03'});
            await call('Input.dispatchKeyEvent',{type:'keyUp',key:'c',code:'KeyC',windowsVirtualKeyCode:67,modifiers:2});
            await sleep(50);
        }
        await focus();
        phase='ansi_input';
        await call('Input.insertText',{text:`[Console]::WriteLine(([string][char]27)+'[32m'+'VT_'+'ação漢字'+([string][char]27)+'[0m')`});
        await enter();
        phase='ansi_render';
        await until(`(${text}).includes('VT_ação漢字')`);
        assert(await evaluate(`Array.from(document.querySelectorAll('.xterm-rows span')).some(e=>e.textContent.includes('VT_ação') && getComputedStyle(e).color!=='rgb(226, 232, 240)')`));
        phase='resize';
        await call('Emulation.setDeviceMetricsOverride',{width:980,height:800,deviceScaleFactor:1,mobile:false});
        await sleep(300);
        await focus();
        const echoes=[],commands=[];
        phase='echo_samples';
        for(let i=0;i<100;i++) {
            const marker=`ECHO_BROWSER_${String(i).padStart(3,'0')}`;
            const at=await evaluate('performance.now()');
            await call('Input.insertText',{text:marker});
            await until(`(${text}).includes(${JSON.stringify(marker)})`,5000);
            await evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))');
            echoes.push((await evaluate('performance.now()'))-at);
            await clearLine();
        }
        phase='command_samples';
        for(let i=0;i<100;i++) {
            const number=String(i).padStart(3,'0'),marker=`BROWSER_${number}_DONE`;
            await call('Input.insertText',{text:`[Console]::WriteLine('BROWSER_'+'${number}_DONE')`});
            const at=await evaluate('performance.now()');
            await enter();
            await until(`(${text}).includes(${JSON.stringify(marker)})`,5000);
            await evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))');
            commands.push((await evaluate('performance.now()'))-at);
        }
        phase='incremental_output';
        await call('Input.insertText',{text:`[Console]::WriteLine('EARLY_'+'BROWSER');Import-Module Microsoft.PowerShell.Utility -ErrorAction Stop;Start-Sleep -Milliseconds 500;[Console]::WriteLine('LATE_'+'BROWSER')`});
        await enter();
        await until(`(${text}).includes('EARLY_BROWSER')`);
        assert(!(await evaluate(`(${text}).includes('LATE_BROWSER')`)));
        await until(`(${text}).includes('LATE_BROWSER')`);
        const metrics=await evaluate('window.__terminalMetrics');
        const render=metrics.filter(m=>m.stage==='receive_to_render').map(m=>m.duration_ms).sort((a,b)=>a-b);
        phase='manual_close';
        const closedAt=await evaluate('performance.now()');
        await evaluate(`document.querySelector('[data-terminal-stop]').click()`);
        await until(`document.querySelector('[data-terminal-state]').textContent==='Encerrado'`);
        assert(await evaluate(`document.querySelector('[data-terminal-screen]').childElementCount===0`));
        assert(await evaluate(`!Object.keys(localStorage).some(k=>/terminal/i.test(k)) && !Object.keys(sessionStorage).some(k=>/terminal/i.test(k))`));
        const screenClearMs=(await evaluate('performance.now()'))-closedAt;
        const firstId=metrics.find(m=>m.stage==='request_to_authorized')?.session_id;
        phase='fresh_session';
        await sleep(1000);
        await requestSession();
        await until(`document.querySelector('[data-terminal-state]').textContent==='Conectado'`,45000);
        const ids=await evaluate(`window.__terminalMetrics.filter(m=>m.stage==='request_to_authorized').map(m=>m.session_id)`);
        assert(ids.length===2 && ids[1]!==firstId,'Reconnect must request a fresh session and consent');
        await focus();
        await call('Input.insertText',{text:`[Console]::WriteLine('CLOSE_'+'TAB')`});await enter();
        await until(`(${text}).includes('CLOSE_TAB')`);
        phase='pagehide_close';
        await call('Page.navigate',{url:'about:blank'});
        const pct=values=>{const s=values.slice().sort((a,b)=>a-b);return{n:s.length,p50_ms:+((s[49]+s[50])/2).toFixed(3),p95_ms:+s[94].toFixed(3)}};
        console.log('BROWSER_TERMINAL_MEASURED='+JSON.stringify({echo:pct(echoes),enter_to_marker_render:pct(commands),
            request_to_authorized_ms:metrics.find(m=>m.stage==='request_to_authorized')?.duration_ms,
            local_screen_clear_ms:screenClearMs,
            render_samples:metrics.filter(m=>m.stage==='receive_to_render').length,
            receive_to_render_p50_ms:render[Math.floor(render.length*.5)],receive_to_render_p95_ms:render[Math.floor(render.length*.95)],
            kind:'real_chrome_vt_real_powershell_loopback_no_tls_consent_click_simulated_in_test',automation_overhead_included:true}));
        console.log('PASS browser VT ANSI Unicode resize real input/output incremental manual close fresh session pagehide ephemeral buffers');
    } finally {
        await browser.cleanup();
    }
})().catch(error=>{console.log('TERMINAL_BROWSER_FAILURE='+JSON.stringify({phase,error_type:error.name,
    code:['browser_evaluation_failed','cdp_command_failed','browser_condition_timeout','cdp_timeout'].includes(error.message)?error.message:'assertion',
    method:typeof error.method==='string'?error.method:''}));process.exitCode=1;});
