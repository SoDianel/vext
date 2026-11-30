// Control ordering and cancellation, no browser/audio device/server required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const V = {};
const context = { window: { VEXT: V }, VEXT: V, setTimeout, clearTimeout, setInterval, clearInterval };
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../app/static/js/signal-player.js'), 'utf8'), context);
const create = context.window.VEXT.SignalPlayer.create;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };

(async () => {
  let calls = [], states = [];
  let controller = create({ live: async (patch, on) => { calls.push({ patch, on }); return { on }; },
    liveStatus: async () => ({ on: false }) }, s => states.push(s), () => {}, e => { throw Error(e); });
  controller.update({ frequency: 100 });
  await sleep(40);
  assert.equal(calls.length, 0, 'editing while stopped must not start audio or render a file');
  await controller.start();
  assert.equal(controller.playing(), true);
  for (let frequency = 200; frequency < 500; frequency++) controller.update({ frequency });
  await sleep(50);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].patch.frequency, 499);
  await controller.stop();
  assert.equal(controller.playing(), false);
  await controller.destroy();

  const start = deferred(); calls = [];
  controller = create({ live: async (patch, on) => {
    calls.push(on);
    return on ? start.promise : { on: false };
  }, liveStatus: async () => ({ on: false }) }, () => {}, () => {}, () => {});
  const opening = controller.start({ frequency: 440 });
  const stopping = controller.stop();
  start.resolve({ on: true });
  await Promise.all([opening, stopping]);
  assert.deepEqual(calls, [true, false], 'Stop must follow a delayed Start');
  assert.equal(controller.playing(), false);
  await controller.destroy();

  const pending = deferred(); calls = [];
  controller = create({ live: async (patch, on) => { calls.push(on); return on ? pending.promise : { on }; },
    liveStatus: async () => ({ on: false }) }, () => {}, () => {}, () => {});
  const begun = controller.start({});
  const destroyed = controller.destroy();
  pending.resolve({ on: true });
  await Promise.all([begun, destroyed]);
  assert.deepEqual(calls, [true, false]);

  let errors = []; calls = [];
  controller = create({ live: async (patch, on) => {
    calls.push(on); if (on) throw Error('device refused'); return { on };
  }, liveStatus: async () => ({ on: false }) }, () => {}, () => {}, e => errors.push(e));
  await controller.start({});
  assert.deepEqual(calls, [true, false], 'failed starts must attempt to release a possibly opened device');
  assert.deepEqual(errors, ['device refused']);
  await controller.destroy();

  const poll = deferred();
  controller = create({ live: async (patch, on) => ({ on }), liveStatus: () => poll.promise }, () => {}, () => {}, () => {});
  const reading = controller.refresh();
  await controller.start({}); await controller.stop();
  poll.resolve({ on: true }); await reading;
  assert.equal(controller.playing(), false, 'an old poll must not undo a later Stop');
  await controller.destroy();
  console.log('Signal control: coalescing, stopped edits, Start/Stop races, destruction, errors and stale polls passed.');
})().catch(e => { console.error(e); process.exitCode = 1; });
