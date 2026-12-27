import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { readFile } from 'node:fs/promises';
import {
  CLI_TIMEOUT_MS, MAX_BUFFER, createProcesses, createCli, cliArgs, decisionLog, diagnosticLog,
} from './cli.mjs';

test('argv modes and optional state are exclusive and contain no event', () => {
  for (const dry_run of [true, false]) {
    for (const state_path of ['', '/private/state']) {
      assert.deepEqual(cliArgs({ dry_run, state_path, routes_path: '/routes' }), [
        'event', dry_run ? '--dry-run' : '--send', '--check-pr', '--routes', '/routes',
        ...(state_path ? ['--state', state_path] : []),
      ]);
    }
  }
});

test('timeout budget is derived from current Python constants, not POST default', async () => {
  const root = new URL('../../', import.meta.url);
  const core = await readFile(new URL('hookroute/core.py', root), 'utf8');
  const state = await readFile(new URL('hookroute/state.py', root), 'utf8');
  const resolver = await readFile(new URL('hookroute/pr_resolver.py', root), 'utf8');
  const max = Number(/MAX_SEND_TIMEOUT_SECONDS = (\d+)/.exec(core)[1]);
  const lockMultiplier = Number(/LOCK_TIMEOUT_SECONDS = (\d+) \* MAX_SEND_TIMEOUT_SECONDS/.exec(state)[1]);
  const gh = Number(/timeout: float = ([\d.]+)/.exec(resolver)[1]);
  const cleanup = Number(/_CLEANUP_TIMEOUT = ([\d.]+)/.exec(resolver)[1]);
  const worstSeconds = 3 * lockMultiplier * max + max + gh + 2 * cleanup;
  assert.ok(CLI_TIMEOUT_MS > worstSeconds * 1000);
  assert.equal(CLI_TIMEOUT_MS, 225000);
});

test('execFile stdin, no shell/env, small buffer; EPIPE is caught', async () => {
  const records = [];
  const runner = createProcesses({
    execFile(bin, args, options, callback) {
      const stdin = new EventEmitter();
      stdin.end = (input) => {
        records.push({ bin, args, options, input });
        stdin.emit('error', Object.assign(new Error('private'), { code: 'EPIPE' }));
        callback(null, '{"reason":"no_rule_matched"}', '');
      };
      return { stdin };
    },
  });
  const result = await runner.run('hookroute', ['event'], { input: '{"repo":"owner/name"}' });
  assert.equal(result.code, 0);
  assert.equal(records[0].input, '{"repo":"owner/name"}');
  assert.equal(records[0].options.shell, false);
  assert.equal(records[0].options.maxBuffer, MAX_BUFFER);
  assert.equal(records[0].options.timeout, 5000);
  assert.equal(records[0].options.detached, true);
  assert.equal(Object.hasOwn(records[0].options, 'env'), false);
  runner.stop();
});

test('short injected timeout kills process and group exactly once, without retry', async () => {
  let expire;
  let cleared = 0;
  let spawns = 0;
  const killed = [];
  const runner = createProcesses({
    execFile() { spawns++; return { pid: 424242, kill: (signal) => killed.push(signal) }; },
    killGroup: (pid) => killed.push(pid),
    setTimer(fn, ms) { assert.equal(ms, 7); expire = fn; return 1; },
    clearTimer() { cleared++; },
  });
  const pending = runner.run('fake', [], { timeout: 7 });
  expire();
  assert.deepEqual(await pending, { timeout: true });
  assert.deepEqual(killed, [424242, 'SIGKILL']);
  assert.equal(spawns, 1);
  assert.equal(cleared, 1);
  runner.stop();
  assert.equal(spawns, 1);
});

test('Node timeout callback also kills descendants; spawn throws/rejects stay contained', async () => {
  let callback;
  const killed = [];
  const runner = createProcesses({
    execFile(bin, args, options, cb) { callback = cb; return { pid: 42, kill: () => killed.push('child') }; },
    killGroup: (pid) => killed.push(pid),
  });
  const pending = runner.run('fake', []);
  callback({ killed: true, code: null }, '', '');
  assert.equal((await pending).error.killed, true);
  assert.deepEqual(killed, [42, 'child']);
  for (const execFile of [() => { throw new Error('private'); }, () => Promise.reject(new Error('private'))]) {
    const failing = createProcesses({ execFile });
    assert.ok((await failing.run('fake', [])).error);
    failing.stop();
  }
  runner.stop();
});

test('exit classification never retries and missing binary logs once per activation', async () => {
  const cases = [
    [{ code: 2 }, 'input or state invalid'],
    [{ code: 3 }, 'send_failed, no retry'],
    [{ code: 4 }, 'WARNING CLI exit 4: sent but state not saved: DO NOT retry'],
    [{ code: 17 }, 'unexpected exit 17'],
    [{ timeout: true }, 'timeout'],
    [{ error: { killed: true } }, 'timeout'],
    [{ error: { code: 'ENOENT' } }, 'hookroute not found'],
    [{ error: { code: 'EACCES' } }, 'hookroute not found'],
    [{ error: { code: 'EPIPE' } }, 'unexpected exit unknown'],
  ];
  for (const [result, expected] of cases) {
    let count = 0;
    const logs = [];
    const cli = createCli((message) => logs.push(message), { async run() { count++; return result; } });
    await cli.event({ routes_path: '/routes' }, {});
    assert.equal(count, 1);
    assert.ok(logs.some((line) => line.includes(expected)));
  }
  const logs = [];
  const processes = { async run() { return { error: { code: 'ENOENT' } }; } };
  for (let activation = 1; activation <= 2; activation++) {
    const cli = createCli((message) => logs.push(message), processes);
    await cli.probe('missing');
    await cli.event({ routes_path: '/routes' }, {});
    await cli.event({ routes_path: '/routes' }, {});
    assert.equal(logs.filter((line) => line.includes('not found')).length, activation);
  }
});

test('only typed decision allowlist and single structured stderr diagnostic are logged', () => {
  assert.equal(decisionLog('raw private output'), null);
  assert.equal(decisionLog(JSON.stringify({
    rule: 'attention', would_send: true, reason: 'rule_matched', sent: false,
    http_status: null, state_saved: false, repo: 'private', tail: 'private', token: 'private',
  })), '{"rule":"attention","would_send":true,"reason":"rule_matched","sent":false,"http_status":null,"state_saved":false}');
  assert.equal(decisionLog('{"rule":{},"reason":"https://private","would_send":{}}'), null);
  assert.equal(diagnosticLog('raw private\n{"error":"safe","token":"private"}'), null);
  assert.equal(diagnosticLog('{"warning":"safe"}\n{"error":"other"}'), '{"warning":"safe"}');
  assert.equal(diagnosticLog(JSON.stringify({ error: 'x'.repeat(900) })).length, 400);
});

test('diagnosticLog never logs a webhook URL or headers, including Authorization', async () => {
  const url = 'https://example.invalid/webhook/secret-path';
  const headerName = 'Authorization';
  const headerValue = 'Bearer fake-token-for-test';
  const forbidden = [url, 'example.invalid', 'secret-path', headerName.toLowerCase(), 'bearer', 'fake-token-for-test'];
  const stderrs = [
    JSON.stringify({ error: `POST ${url} failed` }),
    JSON.stringify({ error: `${headerName}: ${headerValue}` }),
    JSON.stringify({ warning: `request headers: {"${headerName}":"${headerValue}"} to ${url}` }),
    JSON.stringify({ circuit_open: `receiver ${url}` }),
    JSON.stringify({ error: { url, headers: { [headerName]: headerValue } } }),
    `raw ${url}\n${headerName}: ${headerValue}`,
  ];
  for (const stderr of stderrs) {
    const diagnostic = diagnosticLog(stderr);
    const logs = [];
    const cli = createCli((message) => logs.push(message), {
      async run() { return { code: 3, stdout: '', stderr }; },
    });
    await cli.event({ routes_path: '/routes' }, {});
    const output = [diagnostic ?? '', ...logs].join('\n').toLowerCase();
    for (const needle of forbidden) {
      assert.ok(!output.includes(needle.toLowerCase()), `diagnostic output leaked ${needle}`);
    }
  }
  // Benign CLI diagnostics are still logged.
  assert.equal(diagnosticLog('{"error":"hookroute: invalid JSON event"}'), '{"error":"hookroute: invalid JSON event"}');
});

test('version probe accepts bare and prefixed semver; invalid output logs failure', async () => {
  const cases = [
    [{ code: 0, stdout: '0.1.0\n' }, '0.1.0'],
    [{ code: 0, stdout: 'hookroute 0.1.0\n' }, 'hookroute 0.1.0'],
    [{ code: 0, stdout: 'hookroute 0.1.0-rc.1' }, 'hookroute 0.1.0-rc.1'],
    [{ code: 0, stdout: 'something else' }, 'hookroute version probe failed'],
    [{ code: 0, stdout: 'v0.1.0' }, 'hookroute version probe failed'],
    [{ code: 1, stdout: '0.1.0' }, 'hookroute version probe failed'],
  ];
  for (const [result, expected] of cases) {
    const logs = [];
    await createCli((message) => logs.push(message), { async run() { return result; } }).probe('hookroute');
    assert.deepEqual(logs, [expected]);
  }
});
