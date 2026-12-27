import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import activate, { deactivate, createWorker, DEFAULTS, QUEUE_LIMIT } from './main.mjs';
import { createProcesses, CLI_TIMEOUT_MS } from './cli.mjs';

const workspace = {
  id: 'list-id', hostId: 'local', name: 'Review', path: '/repo',
  project: 'fallback/repo', branch: 'feat/review',
};
const payload = {
  workspaceListId: 'list-id', workspaceId: 'legacy-id', terminalId: 'terminal-1',
  paneKey: 'NOT-A-TERMINAL', state: 'done', receivedAt: 1780000000000,
  mainAgent: { state: 'blocked', outcome: 'failure' },
};

function harness(options = {}) {
  const logs = [];
  const calls = [];
  const spawns = [];
  let listener;
  let disposed = false;
  let values = { settle_ms: 0, ...options.settings };
  const orca = {
    log(message) { logs.push(message); },
    events: { on(name, handler) {
      assert.equal(name, 'agent.status.changed');
      listener = handler;
      return { dispose() { disposed = true; } };
    } },
    host: { async call(method, params) {
      calls.push({ method, params });
      if (options.host) {
        const response = await options.host(method, params);
        if (response !== undefined) return response;
      }
      if (method === 'settings.get') return { settings: values };
      if (method === 'workspace.list') return { workspaces: [{ ...workspace, ...options.workspace }] };
      if (method === 'agents.list') return { agents: [{ terminalId: 'terminal-1', state: options.agentState ?? 'done' }] };
      if (method === 'terminal.read') return { lines: ['reply', 'complete'], truncated: false };
      throw new Error('unexpected method');
    } },
  };
  const processes = options.processes ?? createProcesses({
    execFile(bin, args, opts, callback) {
      const record = { bin, args, options: opts };
      spawns.push(record);
      const child = new EventEmitter();
      child.stdin = new EventEmitter();
      child.stdin.end = (input) => {
        record.input = input;
        if (options.spawn) {
          const result = options.spawn(record, callback);
          if (result === false) return;
        }
        if (args[0] === '--version') callback(null, 'hookroute 0.1.0\n', '');
        else if (bin === 'git') callback(null, args[0] === 'remote' ? 'git@host:owner/name.git\n' : `${'a'.repeat(40)}\n`, '');
        else callback(null, '{"rule":"attention","would_send":true,"reason":"rule_matched","sent":false,"http_status":null}', '');
      };
      child.kill = () => {};
      return child;
    },
  });
  const worker = createWorker(orca, { processes, home: '/home/test', ...options.dependencies });
  return {
    worker, logs, calls, spawns, orca,
    get disposed() { return disposed; },
    emit: (event = payload) => listener(event),
    setSettings(next) { values = next; },
    events: () => spawns.filter((s) => s.args[0] === 'event'),
  };
}

test('activation and exact stdin event/argv; settings refresh for each event', async (t) => {
  const h = harness();
  t.after(() => h.worker.stop());
  await h.worker.start();
  assert.deepEqual(h.spawns[0].args, ['--version']);
  assert.ok(h.logs.includes('hookroute 0.1.0'));
  assert.ok(h.logs.includes('state path: CLI default: /home/test/.local/state/hookroute/state.json'));
  await h.emit();
  const first = h.events()[0];
  assert.equal(h.events().length, 1);
  assert.deepEqual(first.args, ['event', '--dry-run', '--check-pr', '--routes', '/home/test/.config/hookroute/routes.toml']);
  assert.equal(first.options.timeout, CLI_TIMEOUT_MS);
  assert.deepEqual(JSON.parse(first.input), {
    repo: 'owner/name', workspace: 'Review', workspace_path: '/repo', branch: 'feat/review',
    state: 'done', timestamp: '2026-05-28T20:26:40.000Z',
    git_remote: 'git@host:owner/name.git', head_sha: 'a'.repeat(40), tail: 'reply\ncomplete',
  });
  assert.ok(h.logs.some((line) => line.includes('"would_send":true')));
  h.setSettings({ settle_ms: 0, dry_run: false, state_path: '~/shared/state', routes_path: '/routes', hookroute_bin: '~/bin/hookroute' });
  await h.emit();
  assert.equal(h.events()[1].bin, '/home/test/bin/hookroute');
  assert.deepEqual(h.events()[1].args, ['event', '--send', '--check-pr', '--routes', '/routes', '--state', '/home/test/shared/state']);
  assert.equal(h.calls.filter((call) => call.method === 'settings.get').length, 3);
  const terminalCalls = h.calls.filter((call) => call.method === 'terminal.read');
  assert.deepEqual(terminalCalls.map((call) => call.params), [
    { terminalId: 'terminal-1', maxLines: 200 }, { terminalId: 'terminal-1', maxLines: 200 },
  ]);
  for (const spawn of h.spawns.filter((s) => s.bin === 'git')) {
    assert.equal(spawn.options.cwd, '/repo');
    assert.equal(spawn.options.timeout, 5000);
    assert.equal(spawn.options.shell, false);
  }
});

test('all four top-level states forwarded; tail only done; no terminal means no guard/tail', async (t) => {
  const h = harness({ host(method) { if (method === 'agents.list') return { agents: [] }; } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  for (const state of ['working', 'blocked', 'waiting', 'done']) await h.emit({ ...payload, state });
  assert.deepEqual(h.events().map((s) => JSON.parse(s.input).state), ['working', 'blocked', 'waiting', 'done']);
  assert.equal(h.calls.filter((c) => c.method === 'terminal.read').length, 1);
  assert.equal(h.logs.filter((line) => line === 'flap_check_unknown').length, 4);
  h.calls.length = 0;
  await h.emit({ ...payload, terminalId: undefined });
  assert.equal(h.calls.some((c) => ['agents.list', 'terminal.read'].includes(c.method)), false);
  assert.equal(Object.hasOwn(JSON.parse(h.events()[4].input), 'tail'), false);
  assert.ok(h.logs.includes('no terminalId: flap guard and tail skipped'));
});

test('invalid/missing/remote workspaces and flap do not spawn any per-event child', async (t) => {
  const cases = [
    { event: { ...payload, workspaceId: null, workspaceListId: undefined } },
    { event: { ...payload, workspaceId: 'missing', workspaceListId: 'missing' } },
    { workspace: { hostId: 'ssh:remote' } }, { workspace: { hostId: 'runtime:wsl' } },
    { workspace: { branch: null } }, { workspace: { path: 'relative' } },
    { workspace: { path: '//wsl.localhost/repo' } }, { workspace: { path: '/a/../b' } },
    { agentState: 'working' },
    { event: { ...payload, receivedAt: 'invalid' } },
  ];
  for (const options of cases) {
    const h = harness(options);
    await h.worker.start();
    await h.emit(options.event ?? payload);
    assert.equal(h.spawns.length, 1, 'only activation probe may spawn');
    await h.worker.stop();
  }
  const local = harness({ workspace: { hostId: null } });
  t.after(() => local.worker.stop());
  await local.worker.start();
  await local.emit();
  assert.equal(local.events().length, 1);
});

test('version probe logs bare semver, prefixed semver, and failure for invalid output', async () => {
  for (const [output, expected] of [
    ['0.1.0\n', '0.1.0'],
    ['hookroute 0.1.0\n', 'hookroute 0.1.0'],
    ['not a version', 'hookroute version probe failed'],
  ]) {
    const h = harness({ spawn(record, cb) {
      if (record.args[0] === '--version') { cb(null, output, ''); return false; }
    } });
    await h.worker.start();
    assert.ok(h.logs.includes(expected), `${output} -> ${expected}`);
    if (expected !== 'hookroute version probe failed') assert.ok(!h.logs.includes('hookroute version probe failed'));
    await h.worker.stop();
  }
});

test('workspace missing from workspace.list is skipped with a hidden-worktree hint', async (t) => {
  const h = harness();
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.emit({ ...payload, workspaceListId: 'absent-1', workspaceId: 'absent-2' });
  assert.equal(h.events().length, 0);
  assert.ok(h.logs.includes('workspace not found; skipped (may be an external worktree hidden by externalWorktreeVisibility: hide)'));
});

test('workspace id fallback and agents.list fallback only on rejection', async (t) => {
  const h = harness({ host(method, params) {
    if (method === 'agents.list' && params.workspaceId === 'missing-list-id') throw new Error('not found');
  } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.emit({ ...payload, workspaceListId: 'missing-list-id', workspaceId: 'list-id' });
  assert.equal(h.events().length, 1);
  assert.deepEqual(h.calls.filter((c) => c.method === 'agents.list').map((c) => c.params.workspaceId),
    ['missing-list-id', 'list-id']);
});

test('invalid repo fallback rejects with clear log; optional git failure and invalid SHA omitted', async (t) => {
  for (const project of ['name', 'one/two/three']) {
    const h = harness({
      workspace: { project },
      spawn(record, cb) { if (record.bin === 'git') { cb(new Error('private'), '', 'private'); return false; } },
    });
    await h.worker.start();
    await h.emit();
    assert.equal(h.events().length, 0);
    assert.ok(h.logs.includes('repo is not owner/name; skipped'));
    await h.worker.stop();
  }
  const h = harness({ spawn(record, cb) {
    if (record.bin === 'git') { cb(null, 'bad', ''); return false; }
  } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.emit();
  const event = JSON.parse(h.events()[0].input);
  assert.equal(event.repo, 'fallback/repo');
  assert.equal(Object.hasOwn(event, 'head_sha'), false);
});

test('settings type/path validation falls back safely and logs only setting names', async (t) => {
  const timers = [];
  const h = harness({
    settings: { routes_path: 'relative', hookroute_bin: '../private', state_path: 9, dry_run: 'false', settle_ms: -1 },
    dependencies: { setTimer(fn, ms) { timers.push(ms); queueMicrotask(fn); return 1; }, clearTimer() {} },
  });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.emit();
  assert.deepEqual(timers, [3000]);
  for (const key of Object.keys(DEFAULTS)) assert.ok(h.logs.includes(`invalid setting ${key}; using default`));
  assert.ok(h.events()[0].args.includes('--dry-run'));
  assert.equal(h.events()[0].args.includes('--state'), false);
  assert.equal(h.spawns[0].bin, 'hookroute');
  assert.equal(h.logs.join('\n').includes('../private'), false);
});

test('activation logs explicit expanded state path', async (t) => {
  const h = harness({ settings: { state_path: '~/shared/state' } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  assert.ok(h.logs.includes('state path: /home/test/shared/state'));
});

test('malformed event is contained and null setting is invalid, not silently absent', async (t) => {
  const h = harness({ settings: { dry_run: null } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  await h.emit(null);
  await h.emit();
  assert.equal(h.events().length, 1);
  assert.ok(h.logs.includes('event handler failed; no retry'));
  assert.ok(h.logs.includes('invalid setting dry_run; using default'));
  assert.ok(h.events()[0].args.includes('--dry-run'));
});

test('each host rejection is caught; the next event still gets processed', async () => {
  for (const failedMethod of ['settings.get', 'workspace.list', 'agents.list', 'terminal.read']) {
    let fail = false;
    const h = harness({ host(method) {
      if (fail && method === failedMethod) throw new Error('private host payload');
    } });
    await h.worker.start();
    fail = true;
    await h.emit();
    fail = false;
    await h.emit();
    assert.ok(h.events().length >= 1);
    assert.ok(h.logs.includes(`${failedMethod} failed`));
    assert.equal(h.logs.join('\n').includes('private host payload'), false);
    if (failedMethod === 'agents.list') assert.ok(h.logs.includes('flap guard unavailable'));
    await h.worker.stop();
  }
});

test('spawn rejection and exit 2/3/4/other/timeout never retry; next event survives', async () => {
  for (const result of [{ code: 2 }, { code: 3 }, { code: 4 }, { code: 77 },
    { timeout: true }, { error: { code: 'ENOENT' } }, { error: { code: 'EACCES' } }, 'reject']) {
    let events = 0;
    const processes = {
      async run(bin, args) {
        if (bin === 'git') return { code: 0, stdout: args[0] === 'remote' ? 'git@host:owner/name.git' : 'a'.repeat(40) };
        if (args[0] === '--version') return { code: 0, stdout: 'hookroute 0.1.0' };
        events++;
        if (events === 1) {
          if (result === 'reject') throw new Error('private spawn output');
          return result;
        }
        return { code: 0 };
      },
      stop() {},
    };
    const h = harness({ processes });
    await h.worker.start();
    await h.emit();
    assert.equal(events, 1);
    await h.emit();
    assert.equal(events, 2);
    assert.equal(h.logs.join('\n').includes('private spawn output'), false);
    await h.worker.stop();
  }
});

test('burst uses bounded FIFO, discards oldest pending, never two active CLI children', async (t) => {
  const releases = [];
  let active = 0;
  let maximum = 0;
  let started;
  const firstStarted = new Promise((resolve) => { started = resolve; });
  const h = harness({ spawn(record, callback) {
    if (record.args[0] !== 'event') return;
    active++;
    maximum = Math.max(maximum, active);
    releases.push(() => { active--; callback(null, '{}', ''); });
    started();
    return false;
  } });
  t.after(() => h.worker.stop());
  await h.worker.start();
  const first = h.emit();
  await firstStarted;
  const rest = Array.from({ length: 30 }, (_, index) => h.emit({ ...payload, receivedAt: payload.receivedAt + index + 1 }));
  assert.equal(h.events().length, 1);
  assert.equal(h.logs.filter((line) => line.includes('queue_full')).length, 30 - QUEUE_LIMIT);
  // Each queued event starts only after releasing the previous CLI.
  for (let index = 0; index <= QUEUE_LIMIT; index++) {
    const next = index < QUEUE_LIMIT ? new Promise((resolve) => { started = resolve; }) : null;
    releases.shift()();
    if (next) await next;
  }
  await Promise.all([first, ...rest]);
  assert.equal(maximum, 1);
  assert.equal(h.events().length, QUEUE_LIMIT + 1);
  const timestamps = h.events().map((s) => JSON.parse(s.input).timestamp);
  assert.deepEqual(timestamps, [0, ...Array.from({ length: 20 }, (_, i) => i + 11)]
    .map((offset) => new Date(payload.receivedAt + offset).toISOString()));
});

test('stop disposes listener, cancels settle timer, empties queue; later events do nothing', async () => {
  let waiting;
  const ready = new Promise((resolve) => { waiting = resolve; });
  let cancelled = 0;
  const h = harness({ dependencies: {
    setTimer() { waiting(); return 'timer'; },
    clearTimer(id) { if (id === 'timer') cancelled++; },
  } });
  await h.worker.start();
  const first = h.emit();
  await ready;
  const queued = h.emit();
  await h.worker.stop();
  await Promise.all([first, queued]);
  assert.equal(h.disposed, true);
  assert.equal(cancelled, 1);
  await h.emit();
  assert.equal(h.spawns.length, 1);
});

test('stop kills active CLI or git child and its group without starting queued events', async () => {
  for (const target of ['git', 'event']) {
    let started;
    const ready = new Promise((resolve) => { started = resolve; });
    const kills = [];
    let count = 0;
    const processes = createProcesses({
      execFile(bin, args, options, cb) {
        count++;
        const stdin = new EventEmitter();
        stdin.end = () => {
          if (bin === target || args[0] === target) { started(); return; }
          cb(null, args[0] === '--version' ? 'hookroute 0.1.0' : 'git@host:owner/name.git', '');
        };
        return { pid: 424242, stdin, kill: () => kills.push('child') };
      },
      killGroup: (pid) => kills.push(pid),
    });
    const h = harness({ processes });
    await h.worker.start();
    const first = h.emit();
    await ready;
    const queued = h.emit();
    const before = count;
    await h.worker.stop();
    await Promise.all([first, queued]);
    assert.equal(h.disposed, true);
    assert.deepEqual(kills, [424242, 'child']);
    assert.equal(count, before);
  }
});

test('default activate/deactivate entry points dispose their real subscription', async () => {
  const h = harness({ settings: { hookroute_bin: new URL('../../bin/hookroute', import.meta.url).pathname } });
  await activate(h.orca);
  await deactivate();
  assert.equal(h.disposed, true);
  await h.emit();
  await deactivate();
});
