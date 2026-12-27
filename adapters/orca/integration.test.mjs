import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createProcesses, createCli } from './cli.mjs';
import { createWorker } from './main.mjs';

test('real CLI: dry-run privacy and one POST across two independent worker activations', async (t) => {
  // Synthetic test-only credentials, never the user's route or secret file.
  const directory = await mkdtemp(join(tmpdir(), 'hookroute-orca-test-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const sentinels = {
    token: 'TEST_ONLY_TOKEN_74e51c',
    repo: 'test-owner/TEST_ONLY_REPO_38d1',
    sha: '9f13a0b4c65e71d892ba3169dc23e87a4f1bc2de',
    tail: 'TEST_ONLY_TAIL_af69',
  };
  const secret = join(directory, 'synthetic.secret');
  await writeFile(secret, sentinels.token, { mode: 0o600 });
  let posts = 0;
  const server = createServer((request, response) => {
    if (request.method === 'POST') posts++;
    request.resume();
    response.writeHead(204);
    response.end();
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  sentinels.url = `http://127.0.0.1:${server.address().port}/TEST_ONLY_URL_9cf0`;
  const routes = join(directory, 'routes.toml');
  await writeFile(routes, [
    '[[routes]]', 'name = "attention"', `repo = "${sentinels.repo}"`,
    'states = ["done"]', `url = "${sentinels.url}"`, `secret_file = "${secret}"`,
    'cooldown_seconds = 0',
  ].join('\n'));
  const logs = [];
  const spawns = [];
  const decisions = [];
  const payload = { workspaceId: 'real-cli-test', paneKey: 'never-terminal',
    terminalId: 'terminal', state: 'done', receivedAt: 1780000000000 };
  async function activation(dry_run) {
    let listener;
    const processes = createProcesses({
      execFile(bin, args, options, callback) {
        const record = { bin, args, options };
        spawns.push(record);
        if (bin === 'git') {
          const stdin = new EventEmitter();
          stdin.end = () => callback(null,
            args[0] === 'remote' ? `git@host:${sentinels.repo}.git` : sentinels.sha, '');
          return { stdin };
        }
        return execFile(bin, args, options, (error, stdout, stderr) => {
          if (args[0] === 'event' && !error) decisions.push(JSON.parse(stdout));
          callback(error, stdout, stderr);
        });
      },
    });
    const worker = createWorker({
      log: (message) => logs.push(message),
      events: { on(name, handler) { listener = handler; return { dispose() {} }; } },
      host: { async call(method) {
        if (method === 'settings.get') return { settings: {
          routes_path: routes, state_path: join(directory, 'state.json'),
          hookroute_bin: new URL('../../bin/hookroute', import.meta.url).pathname, dry_run, settle_ms: 0,
        } };
        if (method === 'workspace.list') return { workspaces: [{
          id: 'real-cli-test', name: 'Test', path: directory, branch: 'feat/test',
          hostId: null, project: 'fallback/repo',
        }] };
        if (method === 'agents.list') return { agents: [{ terminalId: 'terminal', state: 'done' }] };
        if (method === 'terminal.read') return { lines: [sentinels.tail], truncated: false };
        throw new Error('unexpected host method');
      } },
    }, { processes });
    try {
      await worker.start();
      await listener(payload);
    } finally { await worker.stop(); }
  }
  await activation(true);
  assert.equal(posts, 0);
  assert.equal(decisions[0].reason, 'rule_matched');
  assert.equal(decisions[0].would_send, true);
  assert.equal(decisions[0].sent, false);
  await activation(false);
  await activation(false); // Nothing in worker memory survives this boundary.
  assert.equal(posts, 1);
  assert.equal(decisions[1].reason, 'sent');
  assert.equal(decisions[1].sent, true);
  assert.equal(decisions[2].reason, 'deduped');
  assert.equal(decisions[2].sent, false);
  assert.equal(spawns.filter((record) => record.args[0] === 'event').length, 3);
  // The real CLI prints bare semver; the probe must log it, not a failure.
  assert.ok(logs.includes('0.1.0'), 'real bare semver is logged as the version');
  assert.ok(!logs.includes('hookroute version probe failed'));
  const publicSurface = JSON.stringify({ logs, spawns });
  for (const sentinel of Object.values(sentinels)) {
    assert.ok(!publicSurface.includes(sentinel), 'private sentinel must not enter argv, options/env or logs');
  }
  assert.ok(spawns.every((record) => !Object.hasOwn(record.options, 'env')), 'no extra environment');
  assert.ok(logs.some((line) => line.includes('"would_send":true') && line.includes('"reason":"rule_matched"')));
});

test('real CLI: --version is bare semver; probe accepts it, prefixed form, and rejects invalid output', async () => {
  const bin = new URL('../../bin/hookroute', import.meta.url).pathname;
  const real = await new Promise((resolve, reject) => execFile(bin, ['--version'],
    (error, stdout) => (error ? reject(error) : resolve(stdout.trim()))));
  assert.match(real, /^\d+\.\d+\.\d+$/);
  for (const [stdout, expected] of [
    [real, real], [`hookroute ${real}`, `hookroute ${real}`], ['garbage', 'hookroute version probe failed'],
  ]) {
    const logs = [];
    await createCli((message) => logs.push(message), { async run() { return { code: 0, stdout }; } }).probe(bin);
    assert.deepEqual(logs, [expected]);
  }
});
