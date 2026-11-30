const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const V={AnalyzerViews:{register(){}}};vm.runInNewContext(fs.readFileSync('app/static/js/analyzer-waveform.js','utf8'),{window:{VEXT:V},VEXT:V});
const {channel,triggerStart}=V.AnalyzerWaveformMath;
assert.equal(channel(1,-1,'mid',0),0);assert.equal(channel(1,-1,'mid',1),1);
const r={l:Float32Array.from([-1,-1,1,1,-1,-1,1,1,-1,-1,1,1]),head:12,count:12};
const start=triggerStart(r,12,4,'rising',0);assert.equal(start,6);assert.equal(r.l[start],1);assert.equal(r.l[start+3],-1);
assert.equal(triggerStart(r,12,4,'free',0),8);
console.log('PASS: waveform mid/side and fixed-span triggering');

// Exact summaries must preserve narrow peaks, stereo relationships, and wrapped
// ranges. Compare the optimized path to a direct sample scan after ring writes.
const {rangePeaks} = V.AnalyzerWaveformMath;
const leftSamples = new Float32Array(1024), rightSamples = new Float32Array(1024);
let seed = 7;
const random = () => { seed = (Math.imul(seed,1664525)+1013904223) >>> 0; return seed / 4294967296; };
for (let i=0;i<1024;i++) { leftSamples[i]=random()*2-1; rightSamples[i]=random()*2-1; }
const summary = rangePeaks(leftSamples,rightSamples);
summary.update(0,1024);
for (let round=0;round<300;round++) {
  const start=Math.floor(random()*1024), count=1+Math.floor(random()*1024);
  const expected=[Infinity,-Infinity,Infinity,-Infinity,Infinity,-Infinity,Infinity,-Infinity];
  for (let i=0;i<count;i++) {
    const k=(start+i)%1024, l=leftSamples[k], r=rightSamples[k];
    [l,r,(l+r)/2,(l-r)/2].forEach((v,ch) => {
      expected[ch*2]=Math.min(expected[ch*2],v); expected[ch*2+1]=Math.max(expected[ch*2+1],v);
    });
  }
  assert.deepEqual(Array.from(summary.query(start,count)),expected);
  for (const mode of ['rising','falling']) {
    const level=random()*2-1;
    let crossing=null;
    for (let age=0;age<count;age++) {
      const k=(start-age+1024)%1024, a=leftSamples[(k+1023)%1024], b=leftSamples[k];
      if (mode==='rising' ? a<level&&b>=level : a>level&&b<=level) { crossing=k; break; }
    }
    assert.equal(summary.crossing(start,count,mode,level),crossing);
  }
  if (round%20===0) {
    for (let i=0;i<100;i++) { const k=(1000+i)%1024; leftSamples[k]=random(); rightSamples[k]=-leftSamples[k]; }
    summary.update(1000,100);
  }
}
// A large, aligned query uses summaries, and arbitrary endpoints touch no more
// than two partial blocks. This keeps work bounded as the time span increases.
let reads=0;
const observed = data => new Proxy(data,{get(target,key) {
  if (typeof key==='string' && /^\d+$/.test(key)) reads++;
  return Reflect.get(target,key,target);
}});
const indexed = rangePeaks(observed(leftSamples),observed(rightSamples));
indexed.update(0,1024); reads=0;
assert.equal(indexed.query(0,1024)[3],summary.query(0,1024)[3]);
assert.equal(reads,0,'whole blocks never rescan audio during drawing');
indexed.query(13,900);
assert.ok(reads<=2*2*63,'only partial block edges read raw samples');
console.log('PASS: exact cached waveform extrema and triggers, wraparound, and bounded range reads');

const page = (total, span) => JSON.parse(JSON.stringify(V.AnalyzerWaveformMath.pageWindow(total, span)));
assert.deepEqual(page(0, 100), {start:0, end:100, live:true});
assert.deepEqual(page(25, 100), {start:0, end:100, live:true});
assert.deepEqual(page(100, 100), {start:0, end:100, live:true});
assert.deepEqual(page(101, 100), {start:100, end:200, live:true});

// Exercise the real view's sample placement and drawing, including redraws without feeds.
class Element {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase(); this.listeners = new Map(); this.children = [];
    this.classList = {toggle() {}}; this.style = {}; this.value = ''; this.checked = false;
  }
  append(el) { this.children.push(el); }
  addEventListener(type, fn) { this.listeners.set(type, fn); }
  removeEventListener(type) { this.listeners.delete(type); }
  remove() {}
  set innerHTML(_) {
    this.inputs = ['overlay', '1', '1', 'rising', '0', false].map((value, i) => {
      const el = new Element(i < 4 ? 'select' : 'input');
      el.type = i === 5 ? 'checkbox' : i === 4 ? 'number' : 'select-one';
      el.value = value; el.options = [{value:String(value)}];
      return el;
    });
  }
  querySelectorAll() { return this.inputs; }
  querySelector() { return this.inputs[5]; }
}
class CanvasContext {
  constructor() { this.clearRect(); }
  clearRect() { this.clearCount=(this.clearCount||0)+1; this.strokes = []; this.labels = []; }
  beginPath() { this.path = []; }
  moveTo(x,y) { this.path.push(['M',x,y]); }
  lineTo(x,y) { this.path.push(['L',x,y]); }
  stroke() { this.strokes.push({color:this.strokeStyle, path:this.path}); }
  arc(x,y,r) { this.path.push(['A',x,y,r]); }
  fill() { this.fills = (this.fills || []).concat([{color:this.fillStyle, path:[...this.path]}]); }
  fillText(...args) { this.labels.push(args); }
}
const document = {createElement: tag => new Element(tag), addEventListener() {}, removeEventListener() {}};
let definition;
const registerFixture = {AnalyzerViews:{register: (_, def) => definition = def}};
vm.runInNewContext(fs.readFileSync('app/static/js/analyzer-waveform.js','utf8'), {
  window:{VEXT:registerFixture}, VEXT:registerFixture, document,
  localStorage:{getItem:() => null},
});
const graphics = new CanvasContext(), root = new Element();
const viewport = {x0:0, x1:1, y0:0, y1:1};
let clock = 0.25;
const canvas = {width:100, height:100, getContext:() => graphics};
const view = definition.create({el:root, canvas}, {
  viewport:() => viewport, setViewport:patch => Object.assign(viewport,patch), clock:() => ({time:clock,playing:true}),
  signals:() => ['after'], theme:() => ({grid:'grid',text:'text'}), color:() => 'signal', dpr:() => 1,
});
const frames = (n, value) => new Float32Array(n*2).fill(value);
const traces = () => graphics.strokes.filter(s => s.color === 'signal');
const playhead = () => graphics.strokes.find(s => s.color === 'text')?.path[0][1];
view.feed('after',frames(25,0.5),25,100);
view.draw();
assert.equal(playhead(),25);
assert.equal(Math.max(...traces()[0].path.map(p => p[1])),24,'a quarter-page of audio occupies a quarter of the canvas');
canvas.width=30; view.draw();
assert(traces()[0].path.some(p => p[0] === 'L'), 'near the envelope transition samples are connected');
canvas.width=100; view.draw();
const original = JSON.stringify(traces());
clock = 0.5; view.draw();
assert.equal(playhead(),50,'time advances through intervals without analysis frames');
assert.equal(JSON.stringify(traces()),original,'existing samples remain at the same coordinates');
const paused = JSON.stringify(graphics.strokes);
const pausedClears=graphics.clearCount;
view.reset(false); view.draw();
assert.equal(JSON.stringify(graphics.strokes),paused,'a stopped-clock redraw and soft reset preserve the complete picture');
assert.equal(graphics.clearCount,pausedClears,'an unchanged paused frame does not repaint');
clock = 0.7; view.feed('after',frames(10,1),10,100); view.draw();
const left = traces()[0].path;
assert.equal(left.find(p => p[1] === 20)[2],25,'old audio remains in place');
assert.equal(left.find(p => p[1] === 40)[2],50,'a no-frame gap occupies time as silence');
assert.equal(left.find(p => p[1] === 65)[2],0,'new audio follows the gap at its clock position');
clock = 1.1; view.draw();
assert.equal(playhead(),10,'the next page starts at the left edge');
assert.equal(traces().length,0,'a new empty page never repeats old samples');

// Returning to a view replays recent samples ending at the current analysis clock.
view.reset(); clock = 5.5;
view.feed('after',frames(10,0.25),10,100,{replay:true});
view.feed('after',frames(10,0.5),10,100,{replay:true});
view.draw();
const replayed = traces()[0].path;
assert.equal(replayed[0][1],30);
assert.equal(replayed.find(p => p[1] === 35)[2],37.5);
assert.equal(replayed.find(p => p[1] === 45)[2],25);
assert.equal(playhead(),50);
viewport.x0=0.90; viewport.x1=0.99; view.draw();
const history = JSON.stringify(traces());
clock = 6.5; view.draw();
assert.equal(JSON.stringify(traces()),history,'inspecting history retains the selected absolute time range');
assert.equal(playhead(),undefined);
view.feed('after',frames(10,0.9),10,100); view.draw();
assert.equal(JSON.stringify(traces()),history,'appending outside a frozen window preserves its waveform');
viewport.x0 = .970; viewport.x1 = .975; graphics.fills = []; view.draw();
assert(graphics.fills.some(fill => fill.color === 'signal' && fill.path.some(point => point[0] === 'A')), 'deep zoom draws individual sample points');
assert(traces().some(stroke => stroke.path.some(point => point[0] === 'L')), 'deep zoom connects the samples');
viewport.x0=.90; viewport.x1=.99; view.draw();
clock = 50000; view.feed('after',frames(10,1),10,100); view.draw();
assert.equal(traces().length,0,'expired history never displays newer samples from the same ring slots');
const controls=root.children[0].inputs;
controls[5].checked=true; viewport.x0=0; viewport.x1=1; view.draw();
assert.equal(traces().length,2,'switching to continuous mode redraws both channels');
const continuousClears=graphics.clearCount;
clock+=1; view.draw();
assert.equal(graphics.clearCount,continuousClears,'continuous mode ignores clock-only changes without new audio');
controls[2].value='0.5'; view.draw();
assert.ok(graphics.labels[0][0].endsWith('±0.5'),'scale changes invalidate the paused picture');
assert.equal(Math.min(...traces()[0].path.map(p=>p[2])),-50,'cached extrema map through the new vertical scale');
const beforeZoom=graphics.clearCount;
viewport.y1=0.5; view.draw();
assert.equal(graphics.clearCount,beforeZoom+1,'vertical zoom invalidates the paused picture');
view.destroy();
console.log('PASS: fixed waveform pages, independent clock, gaps, pause, replay, and history');
