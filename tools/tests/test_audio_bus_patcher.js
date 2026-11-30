const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
let socket, time = 1000;
class Socket { constructor() { socket = this; } close() {} }
const V = {playground:{isPatcher:()=>true}};
const context = {window:{VEXT:V}, VEXT:V, location:{origin:'http://fixture'}, WebSocket:Socket, performance:{now:()=>time}, setInterval:()=>1, clearInterval(){}, setTimeout:()=>1, clearTimeout(){}, console, ArrayBuffer, DataView, Float32Array};
vm.runInNewContext(fs.readFileSync('app/static/js/audio-bus.js','utf8'), context);
let latest, statuses=[];
V.audioBus.subscribe(f=>latest=f); V.audioBus.onStatus(s=>statuses.push(s));
function frame(flags, a=0, b=0) { const buf=new ArrayBuffer(48), d=new DataView(buf); d.setUint32(0,0x4e415856,true); d.setUint32(4,48000,true); d.setUint32(8,6,true); d.setUint32(12,flags,true); d.setUint32(16,1,true); d.setUint32(28,1,true); new Float32Array(buf,32,4).set([a,a,b,b]); socket.onmessage({data:buf}); }
frame(4|1,0,0);
assert.equal(latest.quiet,true); assert.equal(latest.after,null); assert.equal(V.audioBus.status().patcher,true); assert.equal(V.audioBus.status().has_before,true); assert.equal(V.audioBus.status().has_after,false);
frame(4|8,0,0);
assert.equal(latest.before,null); assert.ok(latest.after); assert.equal(V.audioBus.status().has_before,false); assert.equal(V.audioBus.status().has_after,true);
assert.ok(statuses.some(s=>s.patcher && !s.has_before && s.has_after));
socket.onmessage({data:JSON.stringify({status:{patcher:true,has_before:true,has_after:false,source:null}})});
assert.equal(V.audioBus.status().has_before,true); assert.equal(V.audioBus.status().has_after,false);
console.log('PASS: silent patcher frames and idle status update A/B presence');
