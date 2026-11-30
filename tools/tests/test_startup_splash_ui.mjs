// Splash handoff uses actual data/assets and visible frames, never a timer alone.
import assert from 'node:assert/strict';import fs from 'node:fs';import vm from 'node:vm';
const source=fs.readFileSync('app/static/js/startup.js','utf8');
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve}};
const settle=async()=>{for(let i=0;i<30;i++)await Promise.resolve()};
function runtime({desktop=true,fail=false}={}){
 const data=deferred(),image=deferred(),frames=[],calls=[],events=[];
 const V={isTauri:()=>desktop,startupData:data.promise};
 const window={VEXT:V,__TAURI__:{core:{invoke:async name=>{calls.push(name);if(fail&&name==='startup_complete')throw Error('Shell failed');return true}}}};
 const document={fonts:{ready:Promise.resolve()},querySelectorAll:()=>[{decode:()=>image.promise}],getElementById:()=>({getBoundingClientRect:()=>calls.push('layout')}),dispatchEvent:e=>events.push(e.type)};
 vm.runInNewContext(source,{window,...window,document,Promise,console,Event:class{constructor(type){this.type=type}},setTimeout:()=>0,requestAnimationFrame:fn=>frames.push(fn)});
 return{V,data,image,frames,calls,events};
}
const rt=runtime();const reveal=rt.V.revealStartup();await settle();assert.deepEqual(rt.calls,[]);
rt.data.resolve();await settle();assert.deepEqual(rt.calls,[],'Wait for logo decoding before showing the main window');
rt.image.resolve();await settle();assert.deepEqual(rt.calls,['layout','startup_complete']);
rt.frames.shift()();await settle();assert(!rt.calls.includes('startup_presented'));
rt.frames.shift()();await reveal;assert.deepEqual(rt.calls,['layout','startup_complete','startup_presented']);
assert.deepEqual(rt.events,['vext:ready']);await rt.V.revealStartup();assert.equal(rt.calls.length,3);
const browser=runtime({desktop:false});await browser.V.revealStartup();assert.deepEqual(browser.calls,[]);assert.deepEqual(browser.events,['vext:ready']);
const bad=runtime({fail:true});bad.data.resolve();bad.image.resolve();await assert.rejects(bad.V.revealStartup(),/Shell failed/);assert(bad.calls.includes('startup_failed'));assert(!bad.calls.includes('startup_presented'));
console.log('Splash: data, assets, frame acknowledgment, one-time reveal and failure recovery passed.');
