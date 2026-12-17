const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
class El {
 constructor(){this.children=[];this.dataset={};this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.textContent='';this.title='';this.elements={};}
 append(...items){this.children.push(...items)} prepend(...items){this.children.unshift(...items)}
 replaceChildren(...items){this.children=items} setAttribute(){} focus(){}
 addEventListener(name,handler){this.listeners[name]=handler}
 querySelector(selector){return this.nodes?.[selector]||null}
}
const root=new El(),context=new El(),indicator=new El(),compactAgent=new El(),compactLastTest=new El(),summary=new El(),historyList=new El(),reason=new El(),openButton=new El(),diagnoseButton=new El(),followButton=new El(),form=new El(),modal=new El(),title=new El(),restartOption=new El(),known=new El(),cancel=new El(),feedback=new El(),submit=new El(),body=new El();
context.dataset={endpoint:'e1',user:'u1',agentStatus:'Offline',statusUrl:'/status/'};
root.nodes={'[data-winrm-indicator]':indicator,'[data-winrm-compact-agent]':compactAgent,'[data-winrm-compact-last-test]':compactLastTest,'[data-winrm-recovery-summary]':summary,'[data-winrm-history]':historyList,'[data-winrm-recovery-reason]':reason,
 '[data-winrm-recovery-open]':openButton,'[data-winrm-diagnose-open]':diagnoseButton,'[data-winrm-modal-title]':title,'[data-winrm-submit]':submit,'[data-winrm-restart-option]':restartOption,
 '[data-winrm-recovery-follow]':followButton,'[data-winrm-recovery]':form,'[data-recovery-modal]':modal};
form.nodes={'[data-recovery-known]':known,'[data-recovery-cancel]':cancel,'[data-winrm-recovery-status]':feedback,'button[type="submit"]':submit};
form.elements={username:new El(),password:new El(),restart_running:{checked:false},csrfmiddlewaretoken:{value:'csrf'}};form.action='/recover/';form.dataset={recoveryUrl:'/recover/',diagnoseUrl:'/diagnose/'};
const documentEvents={};
const doc={body,querySelector:s=>s==='[data-endpoint-detail]'?root:s==='[data-winrm-context]'?context:null,
 getElementById:()=>({textContent:'{}'}),createElement:()=>new El(),addEventListener:(name,fn)=>{documentEvents[name]=fn},removeEventListener(){}};
let complete,calls=[],statusReads=0;const job={id:'j1',status:'FAILED',stage:'WAITING_HEARTBEAT',error_code:'HEARTBEAT_TIMEOUT',created_at:'2026-01-01T00:00:00Z',started_at:'2026-01-01T00:00:00Z',finished_at:'2026-01-01T00:00:01Z'};
const diagnosticFailure={id:'d1',status:'FAILED',stage:'REMOTE_PARSE',created_at:'2026-01-02T00:00:00Z',failure:{stage:'REMOTE_PARSE',category:'POWERSHELL_SYNTAX',remote_exit_code:1,code:'REMOTE_POWERSHELL_SYNTAX_ERROR',stderr:'ParserError [redacted]'}};
const store=new Map(),ctx={document:doc,window:{addEventListener(){}},location:{protocol:'https:'},AbortController,Date,JSON,Number,Math,setTimeout,clearTimeout,
 localStorage:{getItem:k=>store.get(k),setItem:(k,v)=>store.set(k,v)},
 fetch:(url,opts)=>{calls.push({url,opts});if(url==='/status/'){statusReads++;return Promise.resolve({ok:true,json:async()=>({can_recover:true,can_diagnose:true,latest_recovery:job,latest_diagnostic:diagnosticFailure,history:statusReads===1?[]:[{operation:'winrm_connectivity',created_at:'2026-11-06T12:00:00Z',status:'COMPLETED',stage:'COMPLETED',tcp:'reachable',wsman:'not_verified',authentication:'not_checked',requested_by:'operator'}]})});}return new Promise(r=>complete=r);}};
vm.runInNewContext(fs.readFileSync('static/js/endpoint_winrm_recovery.js','utf8'),ctx);
(async()=>{
 await new Promise(setImmediate);
 assert.equal(openButton.disabled,false,'backend eligibility enables recovery only after status response');
 assert.equal(diagnoseButton.disabled,false,'diagnostics are independently enabled by backend eligibility');
 assert.match(compactAgent.textContent,/Agente: Offline/);
 assert.equal(compactLastTest.textContent,'Último teste: não realizado');
 assert.match(summary.textContent,/Agente: Offline/);
 assert.match(historyList.children[0].textContent,/Nenhuma operação WinRM registrada/);
 assert.equal(reason.hidden,true);
 documentEvents['nightowl:winrm-checking']();assert.match(indicator.textContent,/Verificando/);
 documentEvents['nightowl:winrm-checked']({detail:{tcp:'open',wsman:'reachable',authentication:'not_tested',checked_at:'2026-11-06T12:00:00Z'}});
 assert.equal(compactLastTest.textContent,'Último teste: 2026-11-06T12:00:00Z');
 assert.match(indicator.title,/TCP: open/);
 await new Promise(setImmediate);
 assert.match(historyList.children[0].textContent,/TCP alcançável; WS-Man desafiou autenticação; autenticação não verificada/);
 assert.match(historyList.children[0].textContent,/operador operator/);
 openButton.listeners.click();assert.equal(modal.hidden,false);
 form.elements.username.value='LAB\\admin';form.elements.password.value='fixture-secret';
 const inflight=form.listeners.submit({preventDefault(){}});assert.equal(form.elements.password.value,'');
 assert.equal(JSON.parse(calls.at(-1).opts.body).restart_running,false);
 complete({ok:true,json:async()=>({status:'HEARTBEAT_TIMEOUT',job_id:'j1'})});await inflight;await new Promise(setImmediate);
 const drawer=body.children[1],content=drawer.children[1];assert.equal(drawer.hidden,false);
 assert(content.children.some(x=>x.textContent.includes('sem confirmação')));
 assert(!JSON.stringify([...store]).includes('fixture-secret'));
 assert.equal(calls.filter(x=>x.url==='/recover/').length,1);
 diagnoseButton.listeners.click();
 assert.equal(form.action,'/diagnose/');assert.equal(title.textContent,'Diagnosticar agente');
 assert.equal(restartOption.hidden,true,'diagnosis does not expose recovery controls');
 followButton.listeners.click();await new Promise(setImmediate);await new Promise(setImmediate);
 const diagnosticDrawer=body.children[1],diagnosticContent=diagnosticDrawer.children[1];
 const textTree=node=>[node.textContent,...(node.children||[]).map(textTree)].join(' ');
 const diagnosticText=textTree(diagnosticContent);
 assert(diagnosticText.includes('Análise sintática do PowerShell'));
 assert(diagnosticText.includes('Exit code remoto: 1'));
 assert(diagnosticText.includes('ParserError [redacted]'));
 console.log('WinRM recovery/diagnosis: independent eligibility, shared credentials and mode routing OK');
})().catch(e=>{console.error(e);process.exitCode=1});
