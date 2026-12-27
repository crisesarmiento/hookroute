import { homedir } from 'node:os';
import { absolutePath, expandHome, createProcesses, createCli } from './cli.mjs';
import { canonicalEvent } from './canonical.mjs';

export const DEFAULTS = Object.freeze({
  routes_path: '~/.config/hookroute/routes.toml',
  hookroute_bin: 'hookroute',
  state_path: '',
  dry_run: true,
  settle_ms: 3000,
});
export const QUEUE_LIMIT = 20;

export function createWorker(orca, {
  processes = createProcesses(), home = homedir(),
  setTimer = setTimeout, clearTimer = clearTimeout,
} = {}) {
  let stopped = false;
  let subscription;
  let draining = false;
  const queue = [];
  const waits = new Set();
  const hostAbort = new AbortController();
  const log = (message) => { try { orca.log(message); } catch {} };
  const cli = createCli(log, processes);
  async function call(method, params = {}) {
    if (stopped) return null;
    try { return await orca.host.call(method, params, { signal: hostAbort.signal }); }
    catch { if (!stopped) log(`${method} failed`); return null; }
  }
  async function settings() {
    const values = (await call('settings.get'))?.settings ?? {};
    const result = {};
    for (const [key, fallback] of Object.entries(DEFAULTS)) {
      const value = Object.hasOwn(values, key) ? values[key] : fallback;
      let valid = typeof value === typeof fallback;
      if (key === 'settle_ms') valid = Number.isSafeInteger(value) && value >= 0 && value <= 2147483647;
      if (typeof fallback === 'string') {
        valid = valid && !/[\x00-\x1f\x7f]/.test(value);
        if (key !== 'state_path') valid = valid && value.trim().length > 0;
      }
      if (valid && ['routes_path', 'state_path'].includes(key) && value) {
        valid = absolutePath(expandHome(value, home));
      }
      if (valid && key === 'hookroute_bin') {
        valid = !value.includes('/') || absolutePath(expandHome(value, home));
      }
      if (!valid) log(`invalid setting ${key}; using default`);
      result[key] = typeof fallback === 'string' ? expandHome(valid ? value : fallback, home) : valid ? value : fallback;
    }
    return result;
  }
  function sleep(ms) {
    if (stopped) return Promise.resolve(false);
    return new Promise((resolve) => {
      let timer;
      const finish = (ready) => { clearTimer(timer); waits.delete(cancel); resolve(ready); };
      const cancel = () => finish(false);
      waits.add(cancel);
      try { timer = setTimer(() => { try { finish(true); } catch { finish(false); } }, ms); }
      catch { finish(false); log('settle timer failed'); }
    });
  }
  async function flap(payload) {
    if (!payload.terminalId) {
      log('no terminalId: flap guard and tail skipped');
      return false;
    }
    const ids = [...new Set([payload.workspaceListId, payload.workspaceId].filter(Boolean))];
    let response;
    for (const workspaceId of ids) {
      response = await call('agents.list', { workspaceId });
      if (response) break;
    }
    if (!response) { log('flap guard unavailable'); return false; }
    const agent = response.agents?.find((item) => item.terminalId === payload.terminalId);
    if (!agent) { log('flap_check_unknown'); return false; }
    if (agent.state !== payload.state) { log('flap'); return true; }
    return false;
  }
  async function git(args, cwd) {
    try {
      if (stopped) return undefined;
      const result = await processes.run('git', args, { cwd });
      return result.code === 0 ? result.stdout.trim() : undefined;
    } catch { log('git failed'); return undefined; }
  }
  async function handle(payload) {
    const config = await settings();
    if (stopped) return;
    const ids = [payload.workspaceListId, payload.workspaceId].filter(Boolean);
    if (!ids.length) { log('no workspace; skipped'); return; }
    const rows = (await call('workspace.list'))?.workspaces ?? [];
    const workspace = ids.map((id) => rows.find((row) => row.id === id)).find(Boolean);
    if (!workspace) { log('workspace not found; skipped (may be an external worktree hidden by externalWorktreeVisibility: hide)'); return; }
    if (workspace.hostId !== null && workspace.hostId !== 'local') { log('non-local workspace; skipped'); return; }
    if (!absolutePath(workspace.path) || typeof workspace.branch !== 'string' || !workspace.branch.trim()) {
      log('invalid workspace path or branch; skipped'); return;
    }
    if (!['working', 'blocked', 'waiting', 'done'].includes(payload.state)
        || !Number.isFinite(payload.receivedAt) || !Number.isFinite(new Date(payload.receivedAt).getTime())) {
      log('invalid event; skipped'); return;
    }
    if (!await sleep(config.settle_ms) || stopped || await flap(payload) || stopped) return;
    const remote = await git(['remote', 'get-url', 'origin'], workspace.path);
    const sha = await git(['rev-parse', 'HEAD'], workspace.path);
    let tail;
    if (payload.state === 'done' && payload.terminalId) {
      const response = await call('terminal.read', { terminalId: payload.terminalId, maxLines: 200 });
      if (Array.isArray(response?.lines) && response.lines.every((line) => typeof line === 'string')) {
        tail = response.lines.join('\n');
      }
    }
    if (stopped) return;
    const event = canonicalEvent(payload, workspace, { remote, sha, tail });
    if (!event) { log('repo is not owner/name; skipped'); return; }
    await cli.event(config, event);
  }
  async function drain() {
    if (draining || stopped) return;
    draining = true;
    try {
      while (queue.length && !stopped) {
        const item = queue.shift();
        try { await handle(item.payload); }
        catch { log('event processing failed; no retry'); }
        finally { item.resolve(); }
      }
    } finally { draining = false; }
  }
  function enqueue(payload) {
    try {
      if (stopped) return Promise.resolve();
      // Project before constructing the Promise: a malformed native event must
      // not turn the handler's returned Promise into an uncaught rejection.
      const { workspaceId, workspaceListId, terminalId, state, receivedAt } = payload;
      return new Promise((resolve) => {
        if (queue.length >= QUEUE_LIMIT) {
          queue.shift().resolve();
          log('queue_full: oldest pending event discarded');
        }
        // Never retain terminal content or the rest of the native payload.
        queue.push({ payload: { workspaceId, workspaceListId, terminalId, state, receivedAt }, resolve });
        void drain().catch(() => log('queue failed; no retry'));
      });
    } catch { log('event handler failed; no retry'); return Promise.resolve(); }
  }
  return {
    async start() {
      try {
        const config = await settings();
        log(config.state_path ? `state path: ${config.state_path}`
          : `state path: CLI default: ${home}/.local/state/hookroute/state.json`);
        await cli.probe(config.hookroute_bin);
        if (!stopped) subscription = orca.events.on('agent.status.changed', enqueue);
      } catch { log('activation failed'); }
    },
    enqueue,
    async stop() {
      stopped = true;
      try { subscription?.dispose(); } catch { log('listener dispose failed'); }
      hostAbort.abort();
      for (const cancel of [...waits]) cancel();
      for (const item of queue.splice(0)) item.resolve();
      try { processes.stop(); } catch { log('child cleanup failed'); }
    },
  };
}

let active;
export default async function activate(orca) {
  if (active) await active.stop();
  active = createWorker(orca);
  await active.start();
}

export async function deactivate() {
  await active?.stop();
  active = undefined;
}
