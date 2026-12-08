import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  defaultExeCandidates,
  findEasyedaExe,
  launch,
  launchWaitMs,
  MAX_WAIT_SEC,
  readHealth,
} from '../src/launch.mjs';

const WINDOW = { windowId: 'w1', connectorVersion: '1.15.3', easyedaVersion: '4.1.78', context: { projectName: 'P', documentType: 'pcb' } };
const found = windows => ({ ok: true, result: { status: 'found', found: { raw: { windows } } } });
const notFound = { ok: false, error: { code: 1, stdout: { status: 'not_found', checks: [] } } };

/** Fake side effects: health answers come from a queue, the clock moves on each sleep. */
function fakeDeps({ healthQueue, running = false, daemonOk = true }) {
  let clock = 0;
  const calls = { startDaemon: 0, start: 0 };
  return {
    calls,
    deps: {
      health: async () => (healthQueue.length > 1 ? healthQueue.shift() : healthQueue[0]),
      startDaemon: async () => { calls.startDaemon++; return daemonOk ? { ok: true, result: null } : { ok: false, error: { message: 'boom' } }; },
      findExe: async () => 'C:/Program Files/lceda-pro/lceda-pro.exe',
      isRunning: async () => running,
      start: () => { calls.start++; return 4242; },
      sleep: async ms => { clock += ms; },
      now: () => clock,
    },
  };
}

test('readHealth reads windows from ok and failed health runs', () => {
  assert.deepEqual(readHealth(found([WINDOW])).windows, [WINDOW]);
  assert.equal(readHealth(found([])).daemon, true);
  assert.equal(readHealth(notFound).daemon, false);
  assert.equal(readHealth({ ok: false, error: { stdout: 'garbage' } }).daemon, false);
});

test('launch returns at once when a window is already connected', async () => {
  const { deps, calls } = fakeDeps({ healthQueue: [found([WINDOW])] });
  const out = await launch({}, deps);
  assert.equal(out.ok, true);
  assert.equal(out.result.windows[0].windowId, 'w1');
  assert.deepEqual(calls, { startDaemon: 0, start: 0 });
});

test('launch starts the daemon and EasyEDA, then waits for the window', async () => {
  const { deps, calls } = fakeDeps({ healthQueue: [notFound, found([]), found([]), found([WINDOW])] });
  const out = await launch({}, deps);
  assert.equal(out.ok, true);
  assert.equal(out.result.pid, 4242);
  assert.equal(out.result.windows[0].projectName, 'P');
  assert.deepEqual(calls, { startDaemon: 1, start: 1 });
});

test('launch does not start a second EasyEDA when one is already running', async () => {
  const { deps, calls } = fakeDeps({ healthQueue: [found([]), found([WINDOW])], running: true });
  const out = await launch({}, deps);
  assert.equal(out.ok, true);
  assert.equal(out.result.pid, null);
  assert.equal(calls.start, 0);
});

test('launch reports a timeout without starting again', async () => {
  const { deps, calls } = fakeDeps({ healthQueue: [found([])] });
  const out = await launch({ waitSec: 10 }, deps);
  assert.equal(out.ok, false);
  assert.match(out.error.message, /within 10s/);
  assert.equal(calls.start, 1);
});

test('launch stops when the daemon cannot start', async () => {
  const { deps, calls } = fakeDeps({ healthQueue: [notFound], daemonOk: false });
  const out = await launch({}, deps);
  assert.equal(out.ok, false);
  assert.match(out.error.message, /daemon did not start/);
  assert.equal(calls.start, 0);
});

test('launchWaitMs defaults and clamps', () => {
  assert.equal(launchWaitMs({}), 120_000);
  assert.equal(launchWaitMs({ waitSec: 30 }), 30_000);
  assert.equal(launchWaitMs({ waitSec: 99_999 }), MAX_WAIT_SEC * 1000);
});

test('findEasyedaExe uses EASYEDA_PRO_EXE and refuses a missing one', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'easyeda-launch-'));
  const exe = join(dir, 'lceda-pro.exe');
  await writeFile(exe, '');
  assert.equal(await findEasyedaExe({ EASYEDA_PRO_EXE: exe }), exe);
  await assert.rejects(findEasyedaExe({ EASYEDA_PRO_EXE: join(dir, 'nope.exe') }), /does not exist/);
  assert.ok(defaultExeCandidates('win32', { ProgramFiles: 'C:\\Program Files' }).includes('C:\\Program Files\\lceda-pro\\lceda-pro.exe'));
});
