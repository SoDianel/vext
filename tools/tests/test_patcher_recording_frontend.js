const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('app/static/js/playground.js','utf8');
function extract(start,end) { const a=source.indexOf(start), b=source.indexOf(end,a); assert(a>=0&&b>a); return source.slice(a,b); }
const events=[];
const c=vm.createContext({patcherState:{mode:'patcher',status:{recording:true,playing:true,paused:false,source:'audio'}},host:null,audio:{recording:{armed:true}},active:true,keepOn:false,audioTimer:null,AUDIO_POLL_MS:100, setTimeout:fn=>{events.push('poll');return 1},loadAudio:()=>{}, stopRecEl:()=>events.push('stop-page'),pageHold:null,autoEditsPending:false,wantPlay:true,cursor:2,sel:{},dropAutoLoop:()=>{},wv:null, selectedId:null,isOpen:()=>false,audioActive:()=>false,ending:false,patcherTransport:async(action,source,body)=>{events.push([action,source,body]);if(action==='record')c.patcherState.status.recording=false;if(action==='stop')c.patcherState.status.source=null;return {};}});
vm.runInContext(extract('  const patcherActive =', '  async function patcherTransport('),c);
vm.runInContext(extract('  function scheduleAudioPoll()', '\n  async function chooseFile()'),c);
vm.runInContext(extract('  async function beforeNewFile()', '\n  // `edges`'),c);
(async()=>{
  assert.equal(vm.runInContext('fileRecording()',c),true);
  c.scheduleAudioPoll(); assert.equal(events[0],'poll','graph recording must poll without a Single host'); events.length=0;
  assert.equal(await c.beforeNewFile(),true);
  assert.deepEqual(events.slice(0,2).map(x=>x[0]),['record','stop']); assert.equal(events[0][2].on,false);
  c.patcherState.status={recording:true,playing:true,paused:false,source:'audio'}; events.length=0;
  c.patcherTransport=async()=>null;
  assert.equal(await c.beforeNewFile(),false); assert.deepEqual(events,[],'failed flush must not replace the file');
  c.patcherState.status={recording:false,playing:true,paused:true,source:'audio'};
  assert.equal(vm.runInContext('patcherAudioPlaying()',c),false,'paused file remains paused while graph monitor runs');
  console.log('PASS: graph recording polling, flush before replacement, and paused source');
})().catch(e=>{console.error(e);process.exitCode=1});
