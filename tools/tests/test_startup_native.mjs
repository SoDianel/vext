// Native startup integration check; pass a built VEXT.exe and an isolated fixture backend.
// The fixture delays /api/dashboard by three seconds and never opens real plugins/MIDI.
import assert from 'node:assert/strict';import {spawn,spawnSync} from 'node:child_process';import fs from 'node:fs';import os from 'node:os';import path from 'node:path';import net from 'node:net';
if(!process.argv[2]){console.log("SKIP test_startup_native.mjs: integration test, pass the built VEXT.exe path as the first argument.");process.exit(0)}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const root=fs.mkdtempSync(path.join(os.tmpdir(),'vext-splash-native-'));
const server=net.createServer();await new Promise(r=>server.listen(0,'127.0.0.1',r));const debug=server.address().port;await new Promise(r=>server.close(r));
const backend=process.env.VEXT_SPLASH_FIXTURE_PORT||'8137';
const env={...process.env,VEXT_DEV_BACKEND:'1',VEXT_BACKEND_PORT:backend,VEXT_ROOT:root,WEBVIEW2_USER_DATA_FOLDER:path.join(root,'webview'),WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS:`--remote-debugging-port=${debug}`};
const proc=spawn(path.resolve(process.argv[2]),[],{env,windowsHide:true,stdio:'ignore'});
let id=0;const sockets=[],pending=new Map();
async function targets(){try{return await(await fetch(`http://127.0.0.1:${debug}/json/list`)).json()}catch{return[]}}
async function connect(target){const ws=new WebSocket(target.webSocketDebuggerUrl);await new Promise(r=>ws.addEventListener('open',r));sockets.push(ws);ws.addEventListener('message',e=>{const m=JSON.parse(e.data);if(pending.has(m.id)){pending.get(m.id)(m);pending.delete(m.id)}});return ws;}
async function evaluate(ws,expression){const seq=++id;const m=await new Promise((r,no)=>{const timer=setTimeout(()=>no(Error('CDP timeout')),10000);pending.set(seq,m=>{clearTimeout(timer);r(m)});ws.send(JSON.stringify({id:seq,method:'Runtime.evaluate',params:{expression,awaitPromise:true,returnByValue:true}}))});if(m.result?.exceptionDetails)throw Error(JSON.stringify(m.result.exceptionDetails));return m.result?.result?.value;}
try{
 let main,splash;for(let i=0;i<400;i++){const list=await targets();main=list.find(t=>t.url.includes('tauri.localhost')&&!t.url.includes('/static/'));splash=list.find(t=>t.url.includes('splash.html'));if(main&&splash)break;await sleep(30)}
 assert(main&&splash,'Main and splash WebViews must both exist during startup');
 const ws=await connect(main),sw=await connect(splash);
 assert.equal(await evaluate(sw,'getComputedStyle(document.documentElement).backgroundColor'),'rgba(0, 0, 0, 0)');
 assert.equal(await evaluate(sw,'getComputedStyle(document.body).backgroundColor'),'rgba(0, 0, 0, 0)');
 assert.equal(await evaluate(sw,'document.body.innerText.trim()'),'');
 for(let i=0;i<50;i++){if(await evaluate(sw,'document.querySelector(".logo").complete'))break;await sleep(20)}
 assert.equal(await evaluate(sw,'document.querySelector(".logo").naturalWidth'),540);
 if(process.env.VEXT_SPLASH_CAPTURE){
   const seq=++id;
   const capture=await new Promise((resolve,reject)=>{
     const timer=setTimeout(()=>reject(Error('Screenshot timeout')),5000);
     pending.set(seq,m=>{clearTimeout(timer);resolve(m)});
     sw.send(JSON.stringify({id:seq,method:'Page.captureScreenshot',params:{format:'png'}}));
   });
   fs.writeFileSync(process.env.VEXT_SPLASH_CAPTURE,Buffer.from(capture.result.data,'base64'));
 }
 let hiddenLoading=false,presented=false;
 for(let i=0;i<250;i++){
   const state=await evaluate(ws,`(async()=>({visible:window.__TAURI__?.window ? await __TAURI__.window.getCurrentWindow().isVisible() : false,loading:!document.querySelector('.mx-dashboard,.mx-empty-state'),ready:!!document.querySelector('.mx-dashboard'),text:document.getElementById('dashboard-root')?.innerText||''}))()`);
   assert(!(state.visible&&state.loading),'Main window must stay hidden during skeleton/Loading states');
   if(!state.visible&&state.loading)hiddenLoading=true;
   if(process.argv.includes('--failure')){
     const failure=await evaluate(sw,`!document.getElementById('retry').hidden`);
     if(failure){assert(!state.visible);console.log('Native startup failure: splash offers recovery; main stays hidden.');await evaluate(sw,`void __TAURI__.core.invoke('startup_quit');true`);presented=true;break;}
   }else if(state.visible&&state.ready){
     await sleep(180);
     assert(!(await targets()).some(t=>t.url.includes('splash.html')),'Splash must close after visible dashboard frames');
     assert(state.text.includes('918'));presented=true;console.log('Native startup: transparent PNG splash, hidden loading states, populated dashboard and splash dismissal passed.');break;
   }
   await sleep(30);
 }
 assert(hiddenLoading,'The delayed fixture must exercise hidden loading');assert(presented,'Startup must finish or offer failure recovery');
}finally{for(const ws of sockets)ws.close();if(proc.exitCode===null)spawnSync('taskkill',['/F','/T','/PID',String(proc.pid)],{windowsHide:true,stdio:'ignore'});}
