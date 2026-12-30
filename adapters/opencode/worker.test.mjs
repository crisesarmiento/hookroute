import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { createWorker, DEFAULTS, EVENT_TYPES } from './worker.mjs';
import { createProcesses, CLI_TIMEOUT_MS } from '../orca/cli.mjs';
import { canonicalEvent } from '../orca/canonical.mjs';

const SHA = 'a'.repeat(40);
const REMOTE = 'git@host.invalid:owner/name.git';
const CREATED = 1780000000000;
const DECISION = '{"rule":"attention","would_send":true,"reason":"rule_matched","sent":false,"http_status":null}';

const sessions = {
  ses_root: { id: 'ses_root', location: { directory: '/repo' } },
  ses_fork: {
    id: 'ses_fork', location: { directory: '/repo' },
    fork: { sessionID: 'ses_root', boundary: { type: 'through', messageID: 'msg_example' } },
  },
  ses_child: { id: 'ses_child', parentID: 'ses_root', location: { directory: '/repo' } },
  ses_mid: { id: 'ses_mid', parentID: 'ses_root', location: { directory: '/repo' } },
  ses_grand: { id: 'ses_grand', parentID: 'ses_mid', location: { directory: '/repo' } },
  ses_loop_a: { id: 'ses_loop_a', parentID: 'ses_loop_b', location: { directory: '/repo' } },
  ses_loop_b: { id: 'ses_loop_b', parentID: 'ses_loop_a', location: { directory: '/repo' } },
  ses_nodir: { id: 'ses_nodir', location: {} },
  ses_reldir: { id: 'ses_reldir', location: { directory: 'relative' } },
};

function gitReply(args, options) {
  if (args[0] === 'remote') return REMOTE;
  if (args[0] === 'symbolic-ref') return 'refs/heads/feature/probe';
  if (args[0] === 'rev-parse' && args[1] === '--show-toplevel') return options?.cwd ?? '/repo';
  if (args[0] === 'rev-parse') return SHA;
  return '';
}

function eventStream() {
  const events = [];
  let wake = null;
  let failure = null;
  let ended = false;
  return {
    async *[Symbol.asyncIterator]() {
      for (;;) {
        if (events.length) { yield events.shift(); continue; }
        if (failure) throw failure;
        if (ended) return;
        await new Promise((resolve) => { wake = resolve; });
      }
    },
    push(event) { events.push(event); wake?.(); wake = null; },
    end() { ended = true; wake?.(); wake = null; },
    fail(error) { failure = error; wake?.(); wake = null; },
  };
}

function harness(options = {}) {
  const logs = [];
  const lookups = [];
  const spawns = [];
  const timers = [];
  let subscribeOptions;
  let subscriptions = 0;
  const stream = eventStream();
  const ctx = {
    options: options.values,
    location: {
      directory: '/repo', project: { id: 'prj_example', directory: '/repo', canonical: '/repo' },
      ...options.location,
    },
    session: {
      async get({ sessionID }) {
        lookups.push(sessionID);
        if (options.lookupFails?.(sessionID)) throw new Error('PRIVATE_LOOKUP_TEXT');
        return (options.sessions ?? sessions)[sessionID];
      },
    },
    event: {
      subscribe(opts) {
        subscriptions++;
        subscribeOptions = opts;
        opts?.signal?.addEventListener('abort', () => stream.fail(
          Object.assign(new Error('This operation was aborted'), { name: 'AbortError' })));
        return stream;
      },
    },
  };
  const processes = options.processes ?? createProcesses({
    execFile(bin, args, opts, callback) {
      const record = { bin, args, options: opts };
      spawns.push(record);
      const child = new EventEmitter();
      child.stdin = new EventEmitter();
      child.stdin.end = (input) => {
        record.input = input;
        if (options.spawn?.(record, callback) === false) return;
        if (args[0] === '--version') callback(null, '0.1.0\n', '');
        else if (bin === 'git') {
          if (options.gitFails?.(args)) {
            callback(Object.assign(new Error('git exited non-zero'), { code: 128 }), '', 'private git stderr');
            return;
          }
          const reply = options.git ? options.git(args, opts) : gitReply(args, opts);
          callback(null, `${reply}\n`, '');
        } else callback(null, DECISION, '');
      };
      child.kill = () => {};
      return child;
    },
  });
  const worker = createWorker(ctx, {
    processes,
    home: '/home/test',
    log: (message) => logs.push(message),
    ...(options.manualTimers ? {
      setTimer(fn, ms) { const timer = { fn, ms, fired: false }; timers.push(timer); return timer; },
      clearTimer(timer) { if (timer) timer.fired = true; },
    } : {}),
  });
  return {
    worker, logs, lookups, spawns, timers, stream,
    get subscribeOptions() { return subscribeOptions; },
    get subscriptions() { return subscriptions; },
    handle: (event) => worker.handle(event),
    events: () => spawns.filter((s) => s.args[0] === 'event'),
    gitSpawns: () => spawns.filter((s) => s.bin === 'git'),
    event: (type, data = {}, created = CREATED) =>
      ({ type, data, created, id: `evt_${type}`, durable: false }),
  };
}

const tick = (ms = 10) => new Promise((resolve) => setTimeout(resolve, ms));
const flush = () => new Promise((resolve) => setImmediate(resolve));
async function fireAll(h) {
  for (const timer of [...h.timers]) {
    if (!timer.fired) { timer.fired = true; await timer.fn(); }
  }
  await flush();
}

test('activation: one subscription with the mapped types and a signal; generic version probe log', async (t) => {
  const h = harness();
  t.after(() => h.worker.stop());
  await h.worker.start();
  assert.deepEqual(h.spawns[0].args, ['--version']);
  assert.equal(h.subscriptions, 1);
  assert.deepEqual(h.subscribeOptions.types, [...EVENT_TYPES]);
  assert.ok(h.subscribeOptions.signal instanceof AbortSignal);
  assert.equal(h.subscribeOptions.types.includes('session.execution.interrupted'), false);
  assert.equal(h.subscribeOptions.types.includes('session.idle'), false);
  assert.deepEqual(h.logs, ['hookroute version probe succeeded']);
});

test('root execution start maps to working: exact argv, stdin-only event, CLI timeout, no settle', async (t) => {
  const h = harness();
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
  assert.equal(h.events().length, 1);
  const spawn = h.events()[0];
  assert.deepEqual(spawn.args, ['event', '--dry-run', '--check-pr', '--routes', '/home/test/.config/hookroute/routes.toml']);
  assert.equal(spawn.options.timeout, CLI_TIMEOUT_MS);
  assert.equal('env' in spawn.options, false);
  assert.deepEqual(JSON.parse(spawn.input), {
    repo: 'owner/name', workspace: 'repo', workspace_path: '/repo',
    branch: 'feature/probe', state: 'working',
    timestamp: new Date(CREATED).toISOString(),
    git_remote: REMOTE, head_sha: SHA,
  });
  assert.ok(h.logs.some((line) => line === DECISION));
  for (const git of h.gitSpawns()) {
    assert.equal(git.options.cwd, '/repo');
    assert.equal(git.options.shell, false);
    assert.equal(git.options.timeout, 5000);
  }
});

test('parent and nested subscribers share a stream but only the root session location emits', async (t) => {
  const locationSessions = {
    ...sessions,
    ses_nested: { id: 'ses_nested', location: { directory: '/repo/nested' } },
    ses_nested_child: { id: 'ses_nested_child', parentID: 'ses_nested', location: { directory: '/repo' } },
  };
  const options = {
    sessions: locationSessions, manualTimers: true,
    git: (args) => gitReply(args, { cwd: '/repo' }),
  };
  const parent = harness({ ...options, values: { routes_path: '/parent/routes.toml' } });
  const nested = harness({
    ...options, values: { routes_path: '/nested/routes.toml' }, location: { directory: '/repo/nested' },
  });
  for (const h of [parent, nested]) {
    t.after(() => h.worker.stop());
    await h.worker.start();
    h.stream.push(h.event('session.execution.started', { sessionID: 'ses_nested' }));
    h.stream.push(h.event('session.execution.succeeded', { sessionID: 'ses_nested' }, CREATED + 1));
    h.stream.push(h.event('permission.asked', { sessionID: 'ses_nested_child', id: 'per_1' }, CREATED + 2));
  }
  await flush();
  await fireAll(parent);
  await fireAll(nested);
  assert.deepEqual(parent.events(), []);
  assert.deepEqual(parent.gitSpawns(), []);
  assert.deepEqual(nested.events().map(({ args, input }) => {
    assert.equal(args.at(-1), '/nested/routes.toml');
    return JSON.parse(input);
  }), ['working', 'done', 'waiting'].map((state, index) => ({
    repo: 'owner/name', workspace: 'repo', workspace_path: '/repo', branch: 'feature/probe',
    state, timestamp: new Date(CREATED + index).toISOString(), git_remote: REMOTE, head_sha: SHA,
  })));
  assert.deepEqual(nested.gitSpawns().filter(({ args }) => args.includes('--show-toplevel'))
    .map(({ options }) => options.cwd), Array(3).fill('/repo/nested'));
  for (const h of [parent, nested]) {
    h.stream.push(h.event('session.execution.started', { sessionID: 'ses_root' }));
  }
  await flush();
  assert.equal(parent.events().length, 1);
  assert.equal(parent.events()[0].args.at(-1), '/parent/routes.toml');
  assert.equal(nested.events().length, 3);
});

test('same directory in a different or absent workspace does not own the session', async (t) => {
  const locationSessions = {
    ...sessions,
    ses_workspace: { id: 'ses_workspace', location: { directory: '/repo', workspaceID: 'wrk_example' } },
  };
  for (const workspaceID of [undefined, 'wrk_other', 'wrk_example']) {
    const h = harness({ sessions: locationSessions, location: workspaceID ? { workspaceID } : {} });
    t.after(() => h.worker.stop());
    await h.worker.start();
    await h.handle(h.event('session.execution.started', { sessionID: 'ses_workspace' }));
    assert.equal(h.events().length, Number(workspaceID === 'wrk_example'));
    const before = h.events().length;
    await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
    assert.equal(h.events().length - before, Number(workspaceID === undefined));
  }
});

test('execution failure maps to blocked; the native error is never forwarded or logged', async (t) => {
  const h = harness();
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('session.execution.failed', {
    sessionID: 'ses_root', error: { type: 'provider.auth', message: 'PRIVATE_FAILURE_5f31' },
  }));
  assert.equal(h.events().length, 1);
  assert.equal(JSON.parse(h.events()[0].input).state, 'blocked');
  assert.equal(h.events()[0].input.includes('PRIVATE_FAILURE_5f31'), false);
  assert.equal(h.logs.join('\n').includes('PRIVATE_FAILURE_5f31'), false);
});

test('interrupted, deprecated and unknown event types emit nothing', async (t) => {
  const h = harness({ manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  for (const type of ['session.execution.interrupted', 'session.idle', 'question.asked',
    'session.forked', 'made.up.event']) {
    await h.handle(h.event(type, { sessionID: 'ses_root' }));
  }
  await h.handle(null);
  await h.handle({ type: 'session.execution.started' });
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }, 'not-a-number'));
  assert.equal(h.events().length, 0);
  assert.deepEqual(h.timers, []);
  assert.ok(h.logs.includes('invalid event; skipped'));
  assert.ok(h.logs.includes('session lookup failed'));
});

test('done waits out settle_ms; a new start of the same session cancels it', async (t) => {
  const h = harness({ values: { settle_ms: 4000 }, manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_root' }));
  assert.equal(h.events().length, 0);
  assert.deepEqual(h.timers.map((x) => x.ms), [4000]);
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['working']);
  assert.equal(h.timers.filter((x) => x.fired).length, 1);
  await fireAll(h);
  assert.equal(h.events().length, 1);
  // A start of another session does not cancel this session's pending done.
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_fork' }));
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
  await fireAll(h);
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['working', 'working', 'done']);
});

test('a repeated success replaces the pending done instead of stacking timers', async (t) => {
  const h = harness({ values: { settle_ms: 4000 }, manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_root' }, CREATED));
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_root' }, CREATED + 1000));
  assert.deepEqual(h.timers.map((x) => x.ms), [4000, 4000]);
  assert.equal(h.timers.filter((x) => x.fired).length, 1);
  await fireAll(h);
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).timestamp),
    [new Date(CREATED + 1000).toISOString()]);
});

test('child executions never emit; a fork session (no parentID) counts as a root', async (t) => {
  const h = harness({ manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  for (const type of ['session.execution.started', 'session.execution.succeeded', 'session.execution.failed']) {
    await h.handle(h.event(type, { sessionID: 'ses_child' }));
  }
  // Only the child success armed a settle; it resolves to a child and stops there.
  assert.deepEqual(h.timers.map((x) => x.ms), [4000]);
  await fireAll(h);
  assert.equal(h.events().length, 0);
  assert.equal(h.logs.filter((line) => line === 'child execution; skipped').length, 3);
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_fork' }));
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['working']);
  assert.equal(h.lookups.at(-1), 'ses_fork');
});

test('permission from a nested child emits waiting with the root session data; cycles and failed lookups are contained', async (t) => {
  const h = harness({ values: { settle_ms: 4000 }, manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('permission.asked', { sessionID: 'ses_grand', id: 'per_1' }));
  assert.equal(h.events().length, 0);
  assert.deepEqual(h.timers.map((x) => x.ms), [4000]);
  assert.deepEqual(h.lookups, []); // the chain resolves inside the settle
  await fireAll(h);
  assert.deepEqual(h.lookups, ['ses_grand', 'ses_mid', 'ses_root']);
  assert.equal(h.events().length, 1);
  assert.deepEqual(JSON.parse(h.events()[0].input), {
    repo: 'owner/name', workspace: 'repo', workspace_path: '/repo',
    branch: 'feature/probe', state: 'waiting',
    timestamp: new Date(CREATED).toISOString(),
    git_remote: REMOTE, head_sha: SHA,
  });
  h.lookups.length = 0;
  await h.handle(h.event('permission.asked', { sessionID: 'ses_loop_a', id: 'per_2' }));
  await fireAll(h);
  assert.ok(h.logs.includes('session parent chain has a cycle; skipped'));
  assert.equal(h.events().length, 1);
  const failing = harness({ lookupFails: (id) => id === 'ses_root', manualTimers: true });
  t.after(() => failing.worker.stop());
  await failing.worker.start();
  await failing.handle(failing.event('permission.asked', { sessionID: 'ses_root', id: 'per_3' }));
  await fireAll(failing);
  assert.ok(failing.logs.includes('session lookup failed'));
  assert.equal(failing.logs.join('\n').includes('PRIVATE_LOOKUP_TEXT'), false);
  assert.equal(failing.events().length, 0);
});

test('a permission reply during the settle window cancels that waiting; unrelated replies do not', async (t) => {
  const h = harness({ values: { settle_ms: 4000 }, manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('permission.asked', { sessionID: 'ses_child', id: 'per_1' }));
  // An auto-reply lands inside the window, scoped to owning session and request.
  await h.handle(h.event('permission.replied', { sessionID: 'ses_child', requestID: 'per_1' }));
  assert.equal(h.timers.filter((x) => x.fired).length, 1);
  await fireAll(h);
  assert.equal(h.events().length, 0);
  await h.handle(h.event('permission.asked', { sessionID: 'ses_child', id: 'per_2' }));
  await h.handle(h.event('permission.replied', { sessionID: 'ses_child', requestID: 'per_other' }));
  await h.handle(h.event('permission.replied', { sessionID: 'ses_root', requestID: 'per_2' }));
  await fireAll(h);
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['waiting']);
  await h.handle(h.event('permission.asked', { sessionID: 'ses_root' }));
  assert.ok(h.logs.includes('invalid permission event; skipped'));
});

test('forms: waiting on the owning session, global owner ignored, reply and cancellation cancel', async (t) => {
  const h = harness({ values: { settle_ms: 4000 }, manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('form.created', { form: { id: 'frm_1', sessionID: 'ses_child', title: 'PRIVATE_FORM_TITLE' } }));
  assert.equal(h.events().length, 0);
  await fireAll(h);
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['waiting']);
  assert.equal(h.events()[0].input.includes('PRIVATE_FORM_TITLE'), false);
  await h.handle(h.event('form.created', { form: { id: 'frm_2', sessionID: 'ses_root' } }));
  await h.handle(h.event('form.replied', { id: 'frm_2', sessionID: 'ses_root', answer: {} }));
  await h.handle(h.event('form.created', { form: { id: 'frm_3', sessionID: 'ses_root' } }));
  await h.handle(h.event('form.cancelled', { id: 'frm_3', sessionID: 'ses_root' }));
  await fireAll(h);
  assert.equal(h.events().length, 1);
  await h.handle(h.event('form.created', { form: { id: 'frm_5', sessionID: 'ses_child' } }));
  await h.handle(h.event('form.cancelled', { id: 'frm_5', sessionID: 'ses_root' }));
  await fireAll(h);
  assert.equal(h.events().length, 2);
  h.lookups.length = 0;
  await h.handle(h.event('form.created', { form: { id: 'frm_4', sessionID: 'global' } }));
  assert.deepEqual(h.lookups, []);
  assert.equal(h.events().length, 2);
  assert.ok(h.logs.includes('global form; skipped'));
  await h.handle(h.event('form.created', {}));
  await h.handle(h.event('form.created', { form: { id: 'frm_5' } }));
  assert.equal(h.events().length, 2);
  assert.equal(h.logs.filter((line) => line === 'invalid form event; skipped').length, 2);
});

test('missing or invalid directory, non-Git checkout and detached HEAD are skipped', async (t) => {
  const cases = [
    [{}, 'missing or invalid session directory; skipped', 'ses_nodir'],
    [{}, 'missing or invalid session directory; skipped', 'ses_reldir'],
    [{ gitFails: () => true }, 'not a git worktree; skipped', 'ses_root'],
    [{ gitFails: (args) => args[0] === 'symbolic-ref' }, 'detached HEAD; skipped', 'ses_root'],
  ];
  for (const [options, expected, sessionID] of cases) {
    const h = harness(options);
    await h.worker.start();
    await h.handle(h.event('session.execution.started', { sessionID }));
    assert.equal(h.events().length, 0, expected);
    assert.ok(h.logs.includes(expected), expected);
    assert.equal(h.logs.join('\n').includes('private git stderr'), false);
    await h.worker.stop();
  }
});

test('repo identity comes from the origin remote only; the canonical event matches the Orca adapter byte for byte', async (t) => {
  for (const remote of ['not-a-remote', 'https://host.invalid/onlyone', ` ${REMOTE}`, `${REMOTE} `, `${REMOTE}\n`]) {
    const h = harness({ git: (args) => (args[0] === 'remote' ? remote : gitReply(args)) });
    t.after(() => h.worker.stop());
    await h.worker.start();
    await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
    assert.equal(h.events().length, 0, remote);
    assert.ok(h.logs.includes('repo is not owner/name; skipped'));
    await h.worker.stop();
  }
  // Same dedupe key as the Orca event: the full canonical objects are equal.
  const orca = canonicalEvent(
    { state: 'done', receivedAt: CREATED },
    { name: 'repo', path: '/repo', branch: 'feature/probe', project: 'fallback/repo' },
    { remote: REMOTE, sha: SHA },
  );
  const h = harness({ values: { settle_ms: 10 }, manualTimers: true });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_root' }));
  await fireAll(h);
  assert.deepEqual(JSON.parse(h.events()[0].input), orca);
});

test('CLI exit classification, timeouts and spawn failures never retry or leak; the next event survives', async () => {
  const notFound = "hookroute not found: set hookroute_bin or put it on OpenCode server's PATH (Python 3.11+ required)";
  for (const [result, expected] of [
    [{ code: 2 }, 'CLI exit 2: input or state invalid'],
    [{ code: 3 }, 'CLI exit 3: send_failed, no retry'],
    [{ code: 4 }, 'WARNING CLI exit 4: sent but state not saved: DO NOT retry'],
    [{ code: 77 }, 'unexpected exit 77'],
    [{ timeout: true }, 'timeout, no retry (delivery may have occurred)'],
    [{ error: { code: 'ENOENT' } }, notFound],
    [{ error: { code: 'EACCES' } }, notFound],
    ['reject', 'event handler failed; no retry'],
  ]) {
    let calls = 0;
    const processes = {
      async run(bin, args) {
        if (args[0] === '--version') return { code: 0, stdout: '0.1.0' };
        if (bin === 'git') return { code: 0, stdout: gitReply(args) };
        calls++;
        if (calls === 1) {
          if (result === 'reject') throw new Error('private spawn output');
          return result;
        }
        return { code: 0, stdout: '', stderr: '' };
      },
      stop() {},
    };
    const h = harness({ processes });
    await h.worker.start();
    await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
    assert.equal(calls, 1);
    assert.ok(h.logs.includes(expected), expected);
    await h.handle(h.event('session.execution.started', { sessionID: 'ses_fork' }));
    assert.equal(calls, 2);
    assert.equal(h.logs.filter((line) => line === expected).length, 1);
    assert.equal(h.logs.join('\n').includes('private spawn output'), false);
    await h.worker.stop();
  }
});

test('only sanitized decision JSON and fixed diagnostics are logged; all child stderr is ignored', async (t) => {
  const processes = {
    async run(bin, args) {
      if (args[0] === '--version') return { code: 0, stdout: '0.1.0' };
      if (bin === 'git') return { code: 0, stdout: gitReply(args) };
      return {
        code: 0,
        stdout: DECISION,
        stderr: '{"error":"private path /test/private/state"}\n{"warning":"http://private.invalid/hook"}',
      };
    },
    stop() {},
  };
  const h = harness({ processes });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
  assert.deepEqual(h.logs, ['hookroute version probe succeeded', 'CLI exit 0', DECISION]);
});

test('unexpected stream termination and stream failure log generic errors without payload', async (t) => {
  const h = harness();
  t.after(() => h.worker.stop());
  await h.worker.start();
  await tick();
  h.stream.end();
  await tick();
  assert.ok(h.logs.includes('ERROR: event stream ended unexpectedly; no retry'));
  const failing = harness();
  t.after(() => failing.worker.stop());
  await failing.worker.start();
  await tick();
  failing.stream.fail(new Error('PRIVATE_STREAM_TEXT'));
  await tick();
  assert.ok(failing.logs.includes('ERROR: event stream failed; no retry'));
  assert.equal(failing.logs.join('\n').includes('PRIVATE_STREAM_TEXT'), false);
});

test('events flow through the subscription: a reply pushed during the settle window still cancels', async (t) => {
  const h = harness({ values: { settle_ms: 60 } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await tick();
  h.stream.push(h.event('permission.asked', { sessionID: 'ses_child', id: 'per_1' }));
  h.stream.push(h.event('permission.replied', { sessionID: 'ses_child', requestID: 'per_1' }));
  await tick(150);
  assert.equal(h.events().length, 0);
  h.stream.push(h.event('session.execution.started', { sessionID: 'ses_root' }));
  await tick(50);
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['working']);
});

test('stop aborts the subscription signal, cancels pending settles and prevents any new dispatch', async (t) => {
  const h = harness({ values: { settle_ms: 4000 }, manualTimers: true });
  await h.worker.start();
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_root' }));
  assert.equal(h.timers.filter((x) => !x.fired).length, 1);
  await h.worker.stop();
  assert.equal(h.subscribeOptions.signal.aborted, true);
  assert.equal(h.timers.filter((x) => x.fired).length, 1);
  await fireAll(h);
  assert.equal(h.events().length, 0);
  const spawnsBefore = h.spawns.length;
  const lookupsBefore = h.lookups.length;
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
  h.stream.push(h.event('session.execution.started', { sessionID: 'ses_root' }));
  await tick();
  assert.equal(h.spawns.length, spawnsBefore);
  assert.equal(h.lookups.length, lookupsBefore);
  // The abort-induced stream failure is expected, not an error.
  assert.equal(h.logs.join('\n').includes('ERROR: event stream'), false);
});

test('stop kills an active git or CLI child and its process group without starting queued work', async () => {
  for (const target of ['git', 'event']) {
    let started;
    const ready = new Promise((resolve) => { started = resolve; });
    const kills = [];
    const processes = createProcesses({
      execFile(bin, args, opts, callback) {
        const child = new EventEmitter();
        child.pid = 424242;
        child.stdin = new EventEmitter();
        child.stdin.end = () => {
          if (bin === target || args[0] === target) { started(); return; }
          callback(null, args[0] === '--version' ? '0.1.0' : gitReply(args, opts), '');
        };
        child.kill = () => kills.push('child');
        return child;
      },
      killGroup: (pid) => kills.push(pid),
    });
    const h = harness({ processes });
    await h.worker.start();
    const task = h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
    await ready;
    const spawnsBefore = h.spawns.length;
    await h.worker.stop();
    await task;
    assert.deepEqual(kills, [424242, 'child']);
    assert.equal(h.spawns.length, spawnsBefore);
    assert.equal(h.logs.join('\n').includes('not a git worktree'), false);
  }
});

test('option validation falls back to defaults and logs only option names', async (t) => {
  const h = harness({
    values: { routes_path: 'relative', hookroute_bin: '../private', state_path: 9, dry_run: 'false', settle_ms: -1 },
    manualTimers: true,
  });
  t.after(() => h.worker.stop());
  await h.worker.start();
  for (const key of Object.keys(DEFAULTS)) assert.ok(h.logs.includes(`invalid option ${key}; using default`), key);
  assert.equal(h.logs.join('\n').includes('../private'), false);
  await h.handle(h.event('session.execution.succeeded', { sessionID: 'ses_root' }));
  assert.deepEqual(h.timers.map((x) => x.ms), [4000]);
  await fireAll(h);
  assert.equal(h.events()[0].bin, 'hookroute');
  assert.ok(h.events()[0].args.includes('--dry-run'));
  assert.equal(h.events()[0].args.includes('--state'), false);
});

test('explicit options: ~ expansion, --send, --state, absolute binary; unknown options ignored', async (t) => {
  const h = harness({
    values: {
      routes_path: '~/routes.toml', state_path: '~/shared/state',
      hookroute_bin: '~/bin/hookroute', dry_run: false, settle_ms: 0, unknown_option: 'ignored',
    },
  });
  t.after(() => h.worker.stop());
  await h.worker.start();
  assert.equal(h.logs.some((line) => line.includes('/home/test/shared/state')), false);
  assert.equal(h.logs.includes('invalid option unknown_option; using default'), false);
  await h.handle(h.event('session.execution.started', { sessionID: 'ses_root' }));
  const spawn = h.events()[0];
  assert.equal(spawn.bin, '/home/test/bin/hookroute');
  assert.deepEqual(spawn.args, ['event', '--send', '--check-pr', '--routes', '/home/test/routes.toml', '--state', '/home/test/shared/state']);
});
