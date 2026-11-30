// Readiness polls a cheap endpoint; application requests wait for it.
import assert from 'node:assert/strict';
import fs from 'node:fs';import vm from 'node:vm';
const source=fs.readFileSync('app/static/app.js','utf8');
const readiness=source.slice(source.indexOf('async function waitForBackend('),source.indexOf('// Starts on DOMContentLoaded'));
let now=0,attempts=0;const paths=[];
const context=vm.createContext({API_BASE:'http://127.0.0.1:9999',performance:{now:()=>now},AbortSignal,Promise,setTimeout:fn=>{now+=200;fn()},fetch:async path=>{paths.push(path);if(++attempts<3)throw Error('Not ready');return {ok:true,json:async()=>({ready:true})}}});
vm.runInContext(readiness,context);
assert.equal(await context.waitForBackend(),true);
assert.equal(paths.length,3);assert(paths.every(p=>p.endsWith('/api/ready')));
now=0;context.fetch=async()=>{now+=1000;return{ok:false}};
assert.equal(await context.waitForBackend(),false);assert(now<=26000);
let resolve,requests=0;const gate=new Promise(r=>resolve=r);
const apiSource=source.slice(source.indexOf('const api = async'),source.indexOf('// GET /api/settings, cached:'));
const apiContext=vm.createContext({API_BASE:'http://localhost',isTauri:()=>true,backendReady:()=>gate,apiToken:()=>'',fetch:async()=>{requests++;return{ok:true,status:200,json:async()=>({ok:true})}},Headers});
vm.runInContext(apiSource+'\nglobalThis.request=api;',apiContext);
const request=apiContext.request('/api/dashboard');await Promise.resolve();assert.equal(requests,0);
resolve(true);assert.equal((await request).ok,true);assert.equal(requests,1);
console.log('Startup readiness: polling, timeout and request gating passed.');
