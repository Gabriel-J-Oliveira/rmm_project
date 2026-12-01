const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync('static/js/endpoint_detail.js','utf8');
const start = source.indexOf('    function runEndpointAction(action, origin) {');
const end = source.indexOf('    function buildEndpointSummary(',start);
assert(start >= 0 && end > start);
const forms=[], toasts=[];
const startAction={id:'start_service',version:1,name:'Iniciar serviço',category:'operations',confirmation_required:true,
 parameter_schema:{type:'object',required:['service_name'],properties:{service_name:{type:'string'}}},
 availability:{enabled:true,services:['AllowedSvc']}};
const detail={source:'real',nativeActions:{start_service:startAction,gpupdate:{...startAction,id:'gpupdate',name:'Atualizar políticas',availability:{enabled:true}},
 stop_service:{...startAction,id:'stop_service',availability:{enabled:false,reason:'Nenhum serviço autorizado.'}}}};
const ctx={endpointDetail:detail,asObject:x=>x&&typeof x==='object'?x:{},root:{dataset:{endpointId:'endpoint-1'}},
 openNativeActionForm:(action,availability)=>forms.push({action,availability}),
 window:{confirm:()=>true},showToast:x=>toasts.push(x),operational:{showToast:x=>toasts.push(x)},toast:{},schedulePolling(){},reloadEndpoint(){},
 encodeURIComponent,JSON,Error};
vm.runInNewContext(source.slice(start,end)+';this.run=runEndpointAction;',ctx);
ctx.run('start_service');
assert.equal(forms[0].action.id,'start_service');
assert.deepEqual(Array.from(forms[0].availability.services),['AllowedSvc']);
ctx.run('stop_service');
assert.equal(forms.length,1,'Unavailable actions must not open a form');
assert.match(toasts.at(-1),/Nenhum serviço autorizado/);
ctx.run('gpupdate');
assert.equal(forms[1].action.id,'gpupdate');
assert.deepEqual(forms[1].availability.services,undefined);
console.log('operational actions: server catalog metadata, allowlisted values and disabled-state gating OK');
