import { execFile as nodeExecFile } from 'node:child_process';
import { homedir } from 'node:os';
import { posix } from 'node:path';

// core.py MAX_SEND_TIMEOUT_SECONDS=30; state.py LOCK_TIMEOUT_SECONDS=2*MAX.
// cli.py takes 3 locks; pr_resolver.py: 10s + 2*_CLEANUP_TIMEOUT (0.2s).
// Round down 225.4 to 225 seconds: still 4.6 seconds above the 220.4s bound.
export const CLI_TIMEOUT_MS = Math.floor(3 * 2 * 30 + 30 + 10.4 + 5) * 1000;
export const SHORT_TIMEOUT_MS = 5000;
export const MAX_BUFFER = 32 * 1024;

export function expandHome(path, home = homedir()) {
  return path.startsWith('~/') ? posix.join(home, path.slice(2)) : path;
}

export function absolutePath(path) {
  return typeof path === 'string' && path.startsWith('/') && !path.startsWith('//')
    && !path.split('/').includes('..') && !/[\x00-\x1f\x7f]/.test(path);
}

export function cliArgs(settings) {
  return ['event', settings.dry_run ? '--dry-run' : '--send', '--check-pr',
    '--routes', settings.routes_path,
    ...(settings.state_path ? ['--state', settings.state_path] : [])];
}

// Own every child and timer, including git/version probes. Never use a shell or
// add env: the worker's filtered environment is inherited unchanged.
export function createProcesses({
  execFile = nodeExecFile, killGroup = (pid) => process.kill(-pid, 'SIGKILL'),
  setTimer = setTimeout, clearTimer = clearTimeout,
} = {}) {
  const pending = new Set();
  let stopped = false;
  function run(bin, args, { input = '', cwd, timeout = SHORT_TIMEOUT_MS } = {}) {
    if (stopped) return Promise.resolve({ cancelled: true });
    return new Promise((resolve) => {
      let child;
      let timer;
      let finished = false;
      const kill = () => {
        // detached gives this child its own POSIX group; never signal ours.
        try { if (child?.pid > 0) killGroup(child.pid); } catch {}
        try { child?.kill('SIGKILL'); } catch {}
      };
      const finish = (result) => {
        if (finished) return;
        finished = true;
        clearTimer(timer);
        pending.delete(cancel);
        resolve(result);
      };
      const cancel = () => { kill(); finish({ cancelled: true }); };
      pending.add(cancel);
      try {
        child = execFile(bin, args, {
          cwd, shell: false, detached: true, encoding: 'utf8',
          maxBuffer: MAX_BUFFER, timeout, killSignal: 'SIGKILL',
        }, (error, stdout = '', stderr = '') => {
          if (error?.killed) kill();
          finish({ error, stdout, stderr,
            code: error ? (Number.isInteger(error.code) ? error.code : null) : 0 });
        });
        // Also contain a rejecting injected executor; production execFile
        // returns a ChildProcess, not a Promise.
        if (typeof child?.catch === 'function') child.catch((error) => finish({ error }));
        if (!finished) {
          timer = setTimer(() => {
            try { kill(); finish({ timeout: true }); }
            catch { finish({ timeout: true }); }
          }, timeout);
        }
        child?.stdin?.on('error', () => {
          // EPIPE commonly precedes the exit callback; do not retry or log it.
        });
        child?.stdin?.end(input);
      } catch (error) {
        kill();
        finish({ error });
      }
    });
  }
  return {
    run,
    stop() {
      stopped = true;
      for (const cancel of [...pending]) cancel();
    },
  };
}

const DECISION_KEYS = ['rule', 'would_send', 'reason', 'sent', 'http_status', 'state_saved'];
export function decisionLog(stdout) {
  try {
    const data = JSON.parse(stdout);
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
    // Validate values too: an object nested under an allowed key is not a
    // decision. In particular, never echo arbitrary strings as reasons.
    const result = {};
    for (const key of DECISION_KEYS) {
      const value = data[key];
      if (key === 'rule' && (value === null || (typeof value === 'string' && /^[a-z][a-z0-9_-]{0,31}$/.test(value)))) result[key] = value;
      if (key === 'reason' && typeof value === 'string'
          && /^(rule_matched|no_rule_matched|pr_open_unknown|start_screen|deduped|cooldown|hourly_cap|circuit_open|secret_unavailable|sent|send_failed)$/.test(value)) result[key] = value;
      if (['would_send', 'sent', 'state_saved'].includes(key) && typeof value === 'boolean') result[key] = value;
      if (key === 'http_status' && (value === null || (Number.isInteger(value) && value >= 100 && value <= 599))) result[key] = value;
    }
    return Object.keys(result).length ? JSON.stringify(result) : null;
  } catch { return null; }
}

// Defense in depth: a diagnostic that carries a URL or a header/credential
// marker is dropped instead of logged, even if the CLI never emits one.
const SENSITIVE_DIAGNOSTIC = /[a-z][a-z0-9+.-]*:\/\/|\b(?:authorization|proxy-authorization|bearer|cookie|set-cookie|headers?)\b/i;

export function diagnosticLog(stderr) {
  for (const line of String(stderr ?? '').split('\n')) {
    try {
      const data = JSON.parse(line);
      if (!data || typeof data !== 'object' || Array.isArray(data)) continue;
      const keys = Object.keys(data);
      if (keys.length === 1 && ['error', 'warning', 'circuit_open'].includes(keys[0])) {
        const diagnostic = JSON.stringify(data);
        return SENSITIVE_DIAGNOSTIC.test(diagnostic) ? null : diagnostic.slice(0, 400);
      }
    } catch {}
  }
  return null;
}

export function createCli(log, processes) {
  let missingLogged = false;
  function missing(result) {
    if (!['ENOENT', 'EACCES'].includes(result.error?.code)) return false;
    if (!missingLogged) {
      missingLogged = true;
      log("hookroute not found: set hookroute_bin or put it on Orca's PATH (Python 3.11+ required)");
    }
    return true;
  }
  return {
    async probe(bin) {
      const result = await processes.run(bin, ['--version']);
      if (result.cancelled || missing(result)) return;
      const version = String(result.stdout ?? '').trim();
      log(result.code === 0 && /^(?:hookroute )?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?$/.test(version)
        ? version : 'hookroute version probe failed');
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
      const diagnostic = diagnosticLog(result.stderr);
      if (diagnostic) log(diagnostic);
    },
  };
}
