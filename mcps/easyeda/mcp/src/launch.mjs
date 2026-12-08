// Launch tool for the MCP adapter.
//
// Every other tool needs a running daemon and a connected EasyEDA Pro window.
// `daemon start` is refused through easyeda_cli, dev builds never auto-start
// the daemon, and nothing could start EasyEDA itself, so a closed EasyEDA left
// the agent stuck asking the user. This module brings the whole chain up:
// daemon in the background, then the EasyEDA Pro desktop app, then waits until
// the connector window reports in. It only ever starts the configured EasyEDA
// executable, never a path given by the model.

import { execFile, spawn } from 'node:child_process';
import { access } from 'node:fs/promises';
import { basename } from 'node:path';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

export const DEFAULT_WAIT_SEC = 120;
export const MAX_WAIT_SEC = 600;
export const POLL_MS = 2000;

/** Install locations tried in order when EASYEDA_PRO_EXE is not set. */
export function defaultExeCandidates(platform = process.platform, env = process.env) {
  if (platform === 'win32') {
    const roots = [env.ProgramFiles, env['ProgramFiles(x86)'], env.LOCALAPPDATA && `${env.LOCALAPPDATA}\\Programs`]
      .filter(Boolean);
    const names = [['lceda-pro', 'lceda-pro.exe'], ['easyeda-pro', 'easyeda-pro.exe']];
    return roots.flatMap(root => names.map(([dir, exe]) => `${root}\\${dir}\\${exe}`));
  }
  if (platform === 'darwin') {
    return ['/Applications/lceda-pro.app', '/Applications/easyeda-pro.app', '/Applications/JLCEDA Pro.app'];
  }
  return ['/opt/lceda-pro/lceda-pro', '/opt/easyeda-pro/easyeda-pro'];
}

export async function findEasyedaExe(env = process.env, platform = process.platform) {
  const configured = env.EASYEDA_PRO_EXE;
  const candidates = configured ? [configured] : defaultExeCandidates(platform, env);
  for (const path of candidates) {
    try { await access(path); return path; }
    catch { /* try the next one */ }
  }
  throw new Error(configured
    ? `EASYEDA_PRO_EXE=${configured} does not exist`
    : `EasyEDA Pro not found in ${candidates.join(', ')}; set EASYEDA_PRO_EXE in the MCP server env`);
}

/** Pull the connector windows out of a `daemon health` execution (ok or not). */
export function readHealth(execution) {
  const body = execution.ok ? execution.result : execution.error?.stdout;
  if (!body || typeof body !== 'object') return { daemon: false, windows: [], raw: body ?? null };
  const daemon = body.status === 'found';
  const windows = daemon && Array.isArray(body.found?.raw?.windows) ? body.found.raw.windows : [];
  return { daemon, windows, raw: body };
}

export function summarizeWindows(windows) {
  return windows.map(w => ({
    windowId: w.windowId,
    connectorVersion: w.connectorVersion,
    easyedaVersion: w.easyedaVersion,
    projectName: w.context?.projectName,
    documentType: w.context?.documentType,
  }));
}

/** Whether a process with this executable's file name is running. */
export async function isProcessRunning(exePath, platform = process.platform) {
  const name = basename(exePath).replace(/\.app$/, '');
  try {
    if (platform === 'win32') {
      const { stdout } = await execFileAsync('tasklist.exe', ['/FI', `IMAGENAME eq ${name}`, '/FO', 'CSV', '/NH'], { encoding: 'utf8' });
      return stdout.toLowerCase().includes(`"${name.toLowerCase()}"`);
    }
    await execFileAsync('pgrep', ['-x', name]);
    return true;
  }
  catch { return false; }
}

/** Start EasyEDA detached so it outlives this MCP server. */
export function startEasyeda(exePath, platform = process.platform) {
  const [command, args] = platform === 'darwin' ? ['open', ['-a', exePath]] : [exePath, []];
  const child = spawn(command, args, { detached: true, stdio: 'ignore', windowsHide: false });
  // A failed spawn surfaces as an 'error' event; unhandled it would kill the server.
  child.on('error', err => process.stderr.write(`easyeda-agent-mcp: cannot start ${exePath}: ${err.message}\n`));
  child.unref();
  return child.pid;
}

export function launchWaitMs(input = {}) {
  const sec = Number.isInteger(input.waitSec) && input.waitSec > 0 ? Math.min(input.waitSec, MAX_WAIT_SEC) : DEFAULT_WAIT_SEC;
  return sec * 1000;
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

/**
 * Bring daemon + EasyEDA + connector up. `deps` carries the side effects so
 * the sequence can be tested without a desktop:
 * { health(), startDaemon(), findExe(), isRunning(exe), start(exe), sleep(ms), now() }.
 */
export async function launch(input = {}, deps) {
  const { health, startDaemon, findExe, isRunning, start } = deps;
  const wait = deps.sleep || sleep;
  const now = deps.now || Date.now;
  const began = now();
  const steps = [];

  let state = readHealth(await health());
  if (!state.daemon) {
    const started = await startDaemon();
    if (!started.ok) return { ok: false, error: { message: 'daemon did not start', steps, daemon: started.error ?? started } };
    steps.push('daemon started in the background');
    state = readHealth(await health());
    if (!state.daemon) return { ok: false, error: { message: 'daemon started but /health does not answer', steps, health: state.raw } };
  }
  if (state.windows.length > 0) {
    steps.push('EasyEDA already connected');
    return { ok: true, result: { status: 'ready', steps, windows: summarizeWindows(state.windows), elapsedSec: 0 } };
  }

  const exe = await findExe();
  let pid = null;
  if (await isRunning(exe)) {
    steps.push('EasyEDA is running but no connector window yet; waiting');
  }
  else {
    pid = start(exe);
    steps.push(`started ${exe}`);
  }

  const deadline = began + launchWaitMs(input);
  while (now() < deadline) {
    await wait(POLL_MS);
    state = readHealth(await health());
    if (state.windows.length > 0) {
      steps.push('connector window connected');
      return {
        ok: true,
        result: { status: 'ready', steps, exe, pid, windows: summarizeWindows(state.windows), elapsedSec: Math.round((now() - began) / 1000) },
      };
    }
  }
  return {
    ok: false,
    error: {
      message: `no EasyEDA connector window within ${launchWaitMs(input) / 1000}s`,
      steps,
      exe,
      pid,
      hint: 'EasyEDA may still be loading, waiting at login, or the easyeda-agent connector extension is disabled. Call easyeda_launch again (it will not start a second copy) or easyeda_health; do not start it another way.',
    },
  };
}
