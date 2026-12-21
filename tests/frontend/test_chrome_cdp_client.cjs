const assert=require('node:assert/strict');
const {CDP}=require('./chrome_test_launcher.cjs');

class FakeSocket {
    constructor(){this.readyState=WebSocket.OPEN;this.bufferedAmount=0;this.listeners={};this.sent=[];}
    addEventListener(name,fn){(this.listeners[name]??=[]).push(fn);}
    emit(name,event={}){for(const fn of this.listeners[name]||[])fn(event);}
    send(payload){this.sent.push(JSON.parse(payload));}
    respond(index,result){const request=this.sent[index];this.emit('message',{data:JSON.stringify({id:request.id,result})});}
}

(async()=>{
    const ws=new FakeSocket(),cdp=new CDP(ws);
    const first=cdp.call('Network.setCookie',{name:'synthetic',value:'redacted'});
    const second=cdp.call('Browser.getVersion');
    ws.respond(1,{product:'Chrome/test'});
    ws.respond(0,{success:true});
    assert.deepEqual(await Promise.all([first,second]),[{success:true},{product:'Chrome/test'}]);

    const pending=cdp.call('Page.enable');
    ws.emit('close',{code:1006});
    await assert.rejects(pending,error=>error.message==='cdp_socket_closed'&&error.method==='Page.enable');

    const closed=new FakeSocket();closed.readyState=WebSocket.CLOSED;
    await assert.rejects(new CDP(closed).call('Runtime.enable'),error=>error.message==='cdp_socket_not_open');
    const diagnosticSocket=new FakeSocket(),diagnostics=[],originalLog=console.log;
    console.log=(...args)=>diagnostics.push(args.join(' '));
    try {
        const diagnosticClient=new CDP(diagnosticSocket,{commandTimeoutMs:10});
        await assert.rejects(diagnosticClient.call('Network.setCookie',{name:'synthetic',value:'never-logged'}),error=>error.message==='cdp_timeout'&&error.method==='Network.setCookie');
        diagnosticSocket.respond(0,{success:true});
    } finally {console.log=originalLog;}
    const late=diagnostics.find(line=>line.startsWith('CHROME_CDP_LATE_RESPONSE='));
    assert(late&&late.includes('"method":"Network.setCookie"')&&late.includes('"status":"ok"'));
    assert(!diagnostics.some(line=>line.includes('never-logged')));
    console.log('PASS CDP response correlation, out-of-order replies, close rejection, late-response diagnostics, and closed-socket guard');
})().catch(error=>{console.error('CDP client contract failed:',error.message);process.exitCode=1;});
