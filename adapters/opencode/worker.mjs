// OpenCode V2 server plugin worker.
//
// The entry point (main.mjs) owns the host-provided `@opencode/plugin` import;
// this module stays plain Node so `node --test` can import it directly. The
// worker only translates native OpenCode events into the canonical hookroute
// event and invokes the CLI: the CLI decides, stores state, and performs the
// POST. Reused from the Orca adapter without editing it: the safe process
// runner and the decision sanitizer (`../orca/cli.mjs`) and the
// canonical event builder with the same owner/name repo parser
// (`../orca/canonical.mjs`).
import { homedir } from 'node:os';
import { posix } from 'node:path';
import {
  absolutePath, cliArgs, CLI_TIMEOUT_MS, createProcesses, decisionLog, expandHome,
} from '../orca/cli.mjs';
import { canonicalEvent } from '../orca/canonical.mjs';

export const DEFAULTS = Object.freeze({
  routes_path: '~/.config/hookroute/routes.toml',
  hookroute_bin: 'hookroute',
  state_path: '',
  dry_run: true,
  settle_ms: 4000,
});

// Only the mapped types are subscribed. `session.execution.interrupted` emits
// nothing, so it is not even delivered; every other native type is ignored,
// and `ORCA_PANE_KEY` is never read.
export const EVENT_TYPES = Object.freeze([
  'session.execution.started',
  'session.execution.succeeded',
  'session.execution.failed',
  'permission.asked',
  'permission.replied',
  'form.created',
  'form.replied',
  'form.cancelled',
]);

export const GLOBAL_FORM_OWNER = 'global';
export const ROOT_CHAIN_LIMIT = 100;

// OpenCode plugin options are static per load (a config change reloads the
// plugin), so they are read once at activation. Same validation rules as the
// Orca settings: invalid values fall back to defaults with a log that carries
// only the option name, and `~/` is expanded. Unknown keys are ignored.
export function readOptions(values, { log = () => {}, home = homedir() } = {}) {
  const source = values && typeof values === 'object' && !Array.isArray(values) ? values : {};
  const result = {};
  for (const [key, fallback] of Object.entries(DEFAULTS)) {
    const value = Object.hasOwn(source, key) ? source[key] : fallback;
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
    if (!valid) log(`invalid option ${key}; using default`);
    result[key] = typeof fallback === 'string' ? expandHome(valid ? value : fallback, home) : valid ? value : fallback;
  }
  return result;
}

// Same CLI invocation contract as the Orca adapter (argv, stdin-only event,
// sanitized decision JSON, no retry). Diagnostics are fixed messages, never
// the CLI's stderr (which can include sensitive paths).
export function createDispatcher(log, processes) {
  let missingLogged = false;
  function missing(result) {
    if (!['ENOENT', 'EACCES'].includes(result.error?.code)) return false;
    if (!missingLogged) {
      missingLogged = true;
      log("hookroute not found: set hookroute_bin or put it on OpenCode server's PATH (Python 3.11+ required)");
    }
    return true;
  }
  return {
    async probe(bin) {
      const result = await processes.run(bin, ['--version']);
      if (result.cancelled || missing(result)) return;
      const version = String(result.stdout ?? '').trim();
      log(result.code === 0 && /^(?:hookroute )?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$/.test(version)
        ? 'hookroute version probe succeeded' : 'hookroute version probe failed');
    },
    async event(settings, event) {
      const result = await processes.run(settings.hookroute_bin, cliArgs(settings), {
        input: JSON.stringify(event), timeout: CLI_TIMEOUT_MS,
      });
      if (result.cancelled || missing(result)) return;
      // Node's own timeout may win the timer race.
      if (result.timeout || result.error?.killed) {
        log('timeout, no retry (delivery may have occurred)');
        return;
      }
      const messages = {
        0: 'CLI exit 0',
        2: 'CLI exit 2: input or state invalid',
        3: 'CLI exit 3: send_failed, no retry',
        4: 'WARNING CLI exit 4: sent but state not saved: DO NOT retry',
      };
      log(messages[result.code] ?? `unexpected exit ${Number.isInteger(result.code) ? result.code : 'unknown'}`);
      const decision = decisionLog(result.stdout);
      if (decision) log(decision);
    },
  };
}

export function createWorker(ctx, {
  processes = createProcesses(),
  home = homedir(),
  setTimer = setTimeout,
  clearTimer = clearTimeout,
  log = (message) => console.log(`hookroute: ${message}`),
} = {}) {
  let stopped = false;
  let settings = readOptions(undefined, { home });
  const hostAbort = new AbortController();
  const dispatcher = createDispatcher(log, processes);
  // Pending settles by key: `done:<sessionID>`, `perm:<owner>:<requestID>`,
  // `form:<owner>:<formID>`. Scheduling the same key again replaces the older wait.
  const pending = new Map();

  function cancelPending(key) {
    const cancel = pending.get(key);
    if (!cancel) return;
    pending.delete(key);
    try { cancel(); } catch {}
  }

  // `done` and `waiting` wait out settle_ms; `working` and `blocked` never
  // settle. The key is cancellable until its timer fires.
  function settle(key, ms, action) {
    cancelPending(key);
    let timer;
    let settled = false;
    const cancel = () => {
      if (settled) return;
      settled = true;
      pending.delete(key);
      try { if (timer !== undefined) clearTimer(timer); } catch {}
    };
    pending.set(key, cancel);
    const fire = () => {
      if (settled) return;
      settled = true;
      pending.delete(key);
      void Promise.resolve().then(action).catch(() => log('event processing failed; no retry'));
    };
    try { timer = setTimer(fire, ms); } catch { cancel(); log('settle timer failed'); }
  }

  // `ctx.session.get` resolves the Session.Info directly. A failed lookup logs
  // a generic error and skips emission; the host payload never reaches a log.
  async function sessionInfo(sessionID) {
    if (stopped) return null;
    if (typeof sessionID !== 'string' || !sessionID) { log('session lookup failed'); return null; }
    try {
      const info = await ctx.session.get({ sessionID }, { signal: hostAbort.signal });
      if (info && typeof info === 'object') return info;
    } catch {}
    if (!stopped) log('session lookup failed');
    return null;
  }

  // A root session has no `parentID`; forks are session copies without
  // `parentID` and count as roots. A child interaction resolves its ancestor
  // chain to the root, with cycle and depth protection.
  async function rootOf(sessionID) {
    const seen = new Set();
    let current = sessionID;
    while (seen.size < ROOT_CHAIN_LIMIT) {
      if (seen.has(current)) { log('session parent chain has a cycle; skipped'); return null; }
      seen.add(current);
      const info = await sessionInfo(current);
      if (!info) return null;
      const parent = info.parentID;
      if (parent == null) return info;
      if (typeof parent !== 'string' || !parent) { log('invalid parent session id; skipped'); return null; }
      current = parent;
    }
    log('session parent chain too deep; skipped');
    return null;
  }

  async function git(args, cwd) {
    try {
      if (stopped) return undefined;
      const result = await processes.run('git', args, { cwd });
      if (stopped || result.cancelled) return undefined;
      // Git adds one LF. Preserve any whitespace that is part of the value.
      if (result.code !== 0) return undefined;
      const stdout = String(result.stdout ?? '');
      return stdout.endsWith('\n') ? stdout.slice(0, -1) : stdout;
    } catch { log('git failed'); return undefined; }
  }

  // Canonical event from the ROOT session's directory, normalized to the Git
  // worktree root. Detached HEAD (no symbolic ref) is skipped. The origin
  // remote passes through unchanged and the repo identity must parse as
  // owner/name through the same parser the Orca adapter uses; there is no
  // undocumented project fallback, and no `tail` or `pr_open`.
  async function dispatch(state, session, createdMs) {
    if (stopped) return;
    const location = session?.location;
    const directory = location?.directory;
    if (!absolutePath(directory)) {
      log('missing or invalid session directory; skipped');
      return;
    }
    // The stream can deliver one event to multiple active plugin locations.
    // Match the root's Location.Ref to this instance before discovering the
    // worktree: nested locations can share a worktree but not ownership.
    const instance = ctx.location;
    if (instance?.directory !== directory
        || instance.workspaceID !== location.workspaceID) return;
    if (!Number.isFinite(createdMs) || !Number.isFinite(new Date(createdMs).getTime())) {
      log('invalid event timestamp; skipped');
      return;
    }
    const worktree = await git(['rev-parse', '--show-toplevel'], directory);
    if (stopped) return;
    const name = worktree ? posix.basename(worktree) : '';
    if (!worktree || !absolutePath(worktree) || !name) { log('not a git worktree; skipped'); return; }
    const ref = await git(['symbolic-ref', '--quiet', 'HEAD'], worktree);
    if (stopped) return;
    const prefix = 'refs/heads/';
    const branch = ref?.startsWith(prefix) ? ref.slice(prefix.length) : '';
    if (!branch) { log('detached HEAD; skipped'); return; }
    const sha = await git(['rev-parse', 'HEAD'], worktree);
    const remote = await git(['remote', 'get-url', 'origin'], worktree);
    if (stopped) return;
    const event = canonicalEvent(
      { state, receivedAt: createdMs },
      { name, path: worktree, branch, project: null },
      { remote, sha },
    );
    if (!event) { log('repo is not owner/name; skipped'); return; }
    await dispatcher.event(settings, event);
  }

  async function onEvent(event) {
    if (stopped) return;
    if (!event || typeof event !== 'object') { log('invalid event; skipped'); return; }
    const { type, created, data } = event;
    switch (type) {
      case 'session.execution.started': {
        // A new turn for the same session cancels its pending done first,
        // before doing any asynchronous work.
        cancelPending(`done:${data?.sessionID}`);
        const session = await sessionInfo(data?.sessionID);
        if (!session) return;
        if (session.parentID != null) { log('child execution; skipped'); return; }
        await dispatch('working', session, created);
        return;
      }
      case 'session.execution.succeeded': {
        // Arm at intake so a start can cancel during the settle window, even
        // before any session lookup. Once the timer fires, the window is over.
        const sessionID = data?.sessionID;
        settle(`done:${sessionID}`, settings.settle_ms, async () => {
          const session = await sessionInfo(sessionID);
          if (!session) return;
          if (session.parentID != null) { log('child execution; skipped'); return; }
          await dispatch('done', session, created);
        });
        return;
      }
      case 'session.execution.failed': {
        // blocked, with the native error payload neither forwarded nor logged.
        const session = await sessionInfo(data?.sessionID);
        if (!session) return;
        if (session.parentID != null) { log('child execution; skipped'); return; }
        await dispatch('blocked', session, created);
        return;
      }
      case 'permission.asked': {
        const owner = data?.sessionID;
        const requestID = data?.id;
        if (typeof owner !== 'string' || !owner || typeof requestID !== 'string' || !requestID) {
          log('invalid permission event; skipped');
          return;
        }
        // A reply during the timer interval cancels this pending waiting.
        settle(`perm:${owner}:${requestID}`, settings.settle_ms, async () => {
          const root = await rootOf(owner);
          if (!root) return;
          await dispatch('waiting', root, created);
        });
        return;
      }
      case 'permission.replied':
        // Scoped to the owning session and the request id.
        cancelPending(`perm:${data?.sessionID}:${data?.requestID}`);
        return;
      case 'form.created': {
        const form = data?.form;
        const owner = form?.sessionID;
        const formID = form?.id;
        if (owner === GLOBAL_FORM_OWNER) { log('global form; skipped'); return; }
        if (typeof owner !== 'string' || !owner || typeof formID !== 'string' || !formID) {
          log('invalid form event; skipped');
          return;
        }
        settle(`form:${owner}:${formID}`, settings.settle_ms, async () => {
          const root = await rootOf(owner);
          if (!root) return;
          await dispatch('waiting', root, created);
        });
        return;
      }
      case 'form.replied':
      case 'form.cancelled':
        cancelPending(`form:${data?.sessionID}:${data?.id}`);
        return;
      default:
        return;
    }
  }

  // Consume the stream continuously: each event becomes an independent task,
  // so a reply arriving during a settle window can still cancel it. The loop
  // itself never waits on timers, host calls, or the CLI. An unexpected end of
  // the stream or an iteration error is logged, never silent, and never
  // retried.
  async function pump() {
    let stream;
    try {
      stream = ctx.event.subscribe({ types: [...EVENT_TYPES], signal: hostAbort.signal });
    } catch { log('event subscription failed'); return; }
    try {
      for await (const event of stream) {
        if (stopped) break;
        try { onEvent(event).catch(() => log('event handler failed; no retry')); } catch { log('event handler failed; no retry'); }
      }
      if (!stopped) log('ERROR: event stream ended unexpectedly; no retry');
    } catch {
      if (!stopped) log('ERROR: event stream failed; no retry');
    }
  }

  return {
    async start() {
      try {
        settings = readOptions(ctx.options, { log, home });
        await dispatcher.probe(settings.hookroute_bin);
        if (!stopped) void pump();
      } catch { log('activation failed'); }
    },
    // Direct event intake; the subscription loop uses the same path.
    handle: (event) => onEvent(event).catch(() => log('event handler failed; no retry')),
    async stop() {
      if (stopped) return;
      stopped = true;
      hostAbort.abort();
      for (const cancel of [...pending.values()]) { try { cancel(); } catch {} }
      pending.clear();
      try { processes.stop(); } catch { log('child cleanup failed'); }
    },
  };
}
