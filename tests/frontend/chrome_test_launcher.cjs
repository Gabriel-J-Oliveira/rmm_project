const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
const {spawn,execFileSync}=require('node:child_process');
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
function parseDevToolsActivePort(contents) {
    const rows=String(contents).trim().split(/\r?\n/);
    if(rows.length<2||!/^\d+$/.test(rows[0])||!/^\/devtools\/browser\/[a-z0-9-]+$/i.test(rows[1]))return null;
    return {port:rows[0],endpoint:rows[1]};
}
class CDP {
    constructor(ws,{commandTimeoutMs=20000}={}) {
        this.ws=ws;this.id=0;this.pending=new Map();this.timedOut=new Map();this.commandTimeoutMs=commandTimeoutMs;this.received=0;this.malformed=0;this.recent=[];
        ws.addEventListener('message',event=>{this._message(event.data);});
        ws.addEventListener('close',event=>{this._failPending('cdp_socket_closed',event.code);});
        ws.addEventListener('error',()=>{this._failPending('cdp_socket_error');});
    }
    _record(item) { this.recent.push(item);if(this.recent.length>12)this.recent.shift(); }
    _failPending(code,closeCode=null) {
        if(!this.pending.size)return;
        const outstanding=[...this.pending.entries()].map(([id,p])=>({id,method:p.method,elapsed_ms:Math.round(performance.now()-p.started)}));
        console.log('CHROME_CDP_SOCKET_FAILURE='+JSON.stringify({code,close_code:closeCode,ready_state:this.ws.readyState,received_messages:this.received,malformed_messages:this.malformed,outstanding,recent:this.recent}));
        for(const [id,p] of this.pending){this.pending.delete(id);clearTimeout(p.timer);const error=new Error(code);error.method=p.method;p.reject(error);}
    }
    async _message(data) {
        try {
            let text;
            if(typeof data==='string')text=data;
            else if(Buffer.isBuffer(data))text=data.toString('utf8');
            else if(data instanceof ArrayBuffer)text=Buffer.from(data).toString('utf8');
            else if(data&&typeof data.text==='function')text=await data.text();
            else throw new Error('unsupported_frame');
            const m=JSON.parse(text);this.received++;
            if(!Number.isInteger(m.id))return;
            if(!this.pending.has(m.id)) {
                const timedOut=this.timedOut.get(m.id);
                if(timedOut) {
                    this.timedOut.delete(m.id);
                    this._record({id:m.id,method:timedOut.method,status:'late_response',late_by_ms:Math.max(0,Math.round(performance.now()-timedOut.timedOutAt)),session_id_present:typeof m.sessionId==='string'});
                    console.log('CHROME_CDP_LATE_RESPONSE='+JSON.stringify({id:m.id,method:timedOut.method,late_by_ms:Math.max(0,Math.round(performance.now()-timedOut.timedOutAt)),status:m.error?'protocol_error':'ok',session_id_present:typeof m.sessionId==='string',ready_state:this.ws.readyState}));
                }
                return;
            }
            const p=this.pending.get(m.id);this.pending.delete(m.id);clearTimeout(p.timer);
            const elapsed=Math.round(performance.now()-p.started);this._record({id:m.id,method:p.method,elapsed_ms:elapsed,status:m.error?'protocol_error':'ok'});
            if(typeof m.sessionId==='string'&&p.sessionId&&m.sessionId!==p.sessionId) {
                console.log('CHROME_CDP_SESSION_MISMATCH='+JSON.stringify({id:m.id,method:p.method,expected_session_id_present:true,response_session_id_present:true,ready_state:this.ws.readyState}));
            }
            if(m.error){const error=new Error('cdp_command_failed');error.method=p.method;p.reject(error);}else p.resolve(m.result);
        } catch {
            this.malformed++;
            console.log('CHROME_CDP_PROTOCOL_DIAGNOSTIC='+JSON.stringify({event:'malformed_or_unsupported_message',received_messages:this.received,malformed_messages:this.malformed,ready_state:this.ws.readyState,pending:[...this.pending.entries()].map(([id,p])=>({id,method:p.method}))}));
            this._failPending('cdp_invalid_response');
        }
    }
    call(method,params={},sessionId) {
        const id=++this.id;
        return new Promise((resolve,reject)=>{
            if(this.ws.readyState!==WebSocket.OPEN){const error=new Error('cdp_socket_not_open');error.method=method;reject(error);return;}
            const started=performance.now();
            const timer=setTimeout(()=>{
                const p=this.pending.get(id);if(!p)return;this.pending.delete(id);
                this.timedOut.set(id,{method,timedOutAt:performance.now()});
                for(const [timedOutId,item] of this.timedOut)if(performance.now()-item.timedOutAt>60000)this.timedOut.delete(timedOutId);
                const error=new Error('cdp_timeout');error.method=method;
                console.log('CHROME_CDP_COMMAND_TIMEOUT='+JSON.stringify({id,method,elapsed_ms:Math.round(performance.now()-started),ready_state:this.ws.readyState,buffered_amount:this.ws.bufferedAmount,pending:[...this.pending.entries()].map(([pendingId,item])=>({id:pendingId,method:item.method,elapsed_ms:Math.round(performance.now()-item.started)})),received_messages:this.received,malformed_messages:this.malformed,recent:this.recent}));
                reject(error);
            },this.commandTimeoutMs);
            this.pending.set(id,{resolve,reject,timer,method,started,sessionId});
            try{this.ws.send(JSON.stringify({id,method,params,...(sessionId?{sessionId}:{})}));}
            catch{this.pending.delete(id);clearTimeout(timer);const error=new Error('cdp_send_failed');error.method=method;reject(error);}
        });
    }
}
function countProfileProcesses(profile) {
    const script="@(Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" -ErrorAction Stop | Where-Object { $_.CommandLine -and $_.CommandLine.Contains($env:NIGHTOWL_DIAG_PROFILE) }).Count | ConvertTo-Json -Compress";
    try{return JSON.parse(execFileSync('powershell.exe',['-NoProfile','-NonInteractive','-Command',script],{encoding:'utf8',timeout:8000,stdio:['ignore','pipe','ignore'],env:{...process.env,NIGHTOWL_DIAG_PROFILE:profile}}).trim());}catch{return null;}
}
async function launchChrome({missing=false,commandTimeoutMs=20000}={}) {
    const profile=fs.mkdtempSync(path.join(os.tmpdir(),'nightowl-chrome-'));
    const resolved=fs.realpathSync(profile),temp=fs.realpathSync(os.tmpdir());
    if(path.dirname(resolved)!==temp || !path.basename(resolved).startsWith('nightowl-chrome-')) throw new Error('profile_invalid');
    let chrome,cdp,exitCode=null,spawnError=null;const started=performance.now(),categories=new Set();
    const result={phase:'launch'};
    async function cleanup() {
        if(cdp){try{await cdp.call('Browser.close');}catch{} cdp.ws.close();}
        if(chrome && chrome.pid && chrome.exitCode===null){await Promise.race([new Promise(r=>chrome.once('exit',r)),sleep(5000)]);if(chrome.exitCode===null){try{execFileSync('taskkill.exe',['/PID',String(chrome.pid),'/T','/F'],{timeout:5000,stdio:'ignore'});}catch{} await Promise.race([new Promise(r=>chrome.once('exit',r)),sleep(3000)]);}}
        result.process_exited=!chrome || !chrome.pid || chrome.exitCode!==null;
        // A missing-executable control never spawns Chrome, so there cannot
        // be a process using this freshly-created profile. Avoid turning a
        // transient WMI query failure into a false cleanup failure.
        result.remaining_profile_processes=chrome?.pid?countProfileProcesses(profile):0;
        try{fs.rmSync(resolved,{recursive:true,force:true});result.profile_removed=!fs.existsSync(resolved);}catch{result.profile_removed=false;}
        console.log('CHROME_CDP_CLEANUP='+JSON.stringify({process_exited:result.process_exited,remaining_profile_processes:result.remaining_profile_processes,profile_removed:result.profile_removed}));
        if(!result.process_exited || result.remaining_profile_processes!==0 || !result.profile_removed) throw new Error('cleanup_failed');
    }
    try {
        const executable=missing?path.join(profile,'missing.exe'):process.env.NIGHTOWL_TEST_CHROME;
        if(!executable || !path.isAbsolute(executable)) throw new Error('chrome_not_configured');
        if(!fs.existsSync(executable) || !fs.statSync(executable).isFile()) throw new Error('chrome_not_found');
        chrome=spawn(executable,['--headless=new','--remote-debugging-port=0',`--user-data-dir=${profile}`,'--no-first-run','--no-default-browser-check','--disable-extensions','--disable-sync','--disable-background-networking','--disable-background-timer-throttling','--disable-renderer-backgrounding','--disable-backgrounding-occluded-windows','--disable-features=BackForwardCache','--enable-logging=stderr','about:blank'],{windowsHide:true,stdio:['ignore','ignore','pipe']});
        chrome.stderr.on('data',data=>{const s=data.toString();if(/access is denied|access_denied/i.test(s))categories.add('access_denied');if(/sandbox/i.test(s))categories.add('sandbox');if(/profile|user.data/i.test(s))categories.add('profile');if(/failed|error/i.test(s))categories.add('other_error');});
        chrome.on('exit',code=>{exitCode=code;});chrome.on('error',error=>{spawnError=error.code||'spawn_failed';});
        const portFile=path.join(profile,'DevToolsActivePort');
        const portDeadline=Date.now()+10000;
        let portInfo=null,portFileSeen=false,portReadRetries=0,portIncompleteRetries=0,portReadError='';
        while(Date.now()<portDeadline && !spawnError && exitCode===null) {
            if(fs.existsSync(portFile)) {
                portFileSeen=true;
                try {
                    portInfo=parseDevToolsActivePort(fs.readFileSync(portFile,'utf8'));
                    if(portInfo)break;
                    portIncompleteRetries++;
                } catch(error) {
                    portReadRetries++;
                    const code=String(error?.code||'');
                    portReadError=['ENOENT','EACCES','EBUSY','EPERM'].includes(code)?code:'other';
                }
            }
            await sleep(100);
        }
        result.elapsed_ms=Math.round(performance.now()-started);result.process_running=!!chrome.pid && exitCode===null;result.exit_code=exitCode;result.categories=[...categories];
        result.port_file_seen=portFileSeen;result.port_read_retries=portReadRetries;result.port_incomplete_retries=portIncompleteRetries;
        if(portReadError)result.port_read_error=portReadError;
        if(!portInfo) throw new Error(spawnError?'spawn_failed':exitCode!==null?'chrome_exited_before_cdp':portFileSeen?'cdp_endpoint_invalid':'port_unavailable');
        const {port,endpoint}=portInfo;
        result.phase='cdp_connect';const ws=new WebSocket(`ws://127.0.0.1:${port}${endpoint}`);
        await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',()=>reject(new Error('cdp_connect_failed')),{once:true});});
        cdp=new CDP(ws,{commandTimeoutMs});
        const rows=execFileSync('netstat.exe',['-ano','-p','tcp'],{encoding:'utf8',timeout:5000,stdio:['ignore','pipe','ignore']});
        const owned=rows.split(/\r?\n/).some(row=>{const m=row.trim().match(/^TCP\s+127\.0\.0\.1:(\d+)\s+\S+\s+(?:LISTENING|ESTABLISHED)\s+(\d+)$/i);return m && m[1]===port && Number(m[2])===chrome.pid;});
        if(!owned) throw new Error('cdp_process_mismatch');
        const version=await cdp.call('Browser.getVersion');if(!/^Chrome\//.test(version.product)) throw new Error('cdp_version_invalid');
        result.phase='ready';result.chrome_version=version.product;console.log('CHROME_CDP_LAUNCH='+JSON.stringify(result));
        return {cdp,cleanup};
    } catch(error) {
        const allowed=['chrome_not_configured','chrome_not_found','spawn_failed','chrome_exited_before_cdp','port_unavailable','cdp_endpoint_invalid','cdp_connect_failed','cdp_process_mismatch','cdp_version_invalid','cdp_timeout','cdp_command_failed'];
        result.error=allowed.includes(error.message)?error.message:'launch_failed';
        result.error_stage=result.phase;
        result.error_type=error?.name==='Error'?'Error':'other';
        if(['ENOENT','EACCES','EBUSY','EPERM','ETIMEDOUT'].includes(String(error?.code||'')))result.system_error_code=error.code;
        if(error.method) result.method=error.method;
        console.log('CHROME_CDP_LAUNCH='+JSON.stringify(result));
        await cleanup();throw new Error(result.error);
    }
}
module.exports={CDP,launchChrome,parseDevToolsActivePort,sleep};
