import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile as realExecFile } from 'node:child_process';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createProcesses } from '../orca/cli.mjs';
import { createWorker } from './worker.mjs';

// Real git and the real hookroute CLI, loopback only, dry-run only: no real
// sends. Test-only identities; the only example host is .invalid.
const BIN = new URL('../../bin/hookroute', import.meta.url).pathname;

const run = (bin, args, options = {}) => new Promise((resolve, reject) => {
  realExecFile(bin, args, options, (error, stdout = '') => (error ? reject(error) : resolve(String(stdout))));
});

async function makeRepo(parent) {
  const repo = join(parent, 'repo');
  await mkdir(repo, { recursive: true });
  const git = (args) => run('git', ['-C', repo, ...args]);
  await git(['init', '-q', '-b', 'main']);
  await git(['config', 'user.email', 'probe@example.invalid']);
  await git(['config', 'user.name', 'probe']);
  await writeFile(join(repo, 'README.md'), 'probe\n');
  await git(['add', '-A']);
  await git(['commit', '-q', '-m', 'init']);
  await git(['remote', 'add', 'origin', 'https://github.invalid/probe-owner/probe-repo.git']);
  await git(['checkout', '-q', '-b', 'feature/probe']);
  return { repo, git };
}

function recordingProcesses(spawns) {
  return createProcesses({
    execFile(bin, args, opts, callback) {
      const record = { bin, args, options: opts };
      spawns.push(record);
      if (bin === 'git') return realExecFile(bin, args, opts, callback);
      const child = realExecFile(bin, args, opts, (error, stdout, stderr) => {
        if (args[0] === 'event') record.output = stdout;
        callback(error, stdout, stderr);
      });
      const originalEnd = child.stdin.end.bind(child.stdin);
      child.stdin.end = (input) => { record.input = input; return originalEnd(input); };
      return child;
    },
  });
}

function idleStream(signal) {
  // A stream that only ends on abort, like the host's live subscription.
  return (async function* () {
    await new Promise((_, reject) => {
      signal?.addEventListener('abort', () => reject(new Error('This operation was aborted')));
    });
  })();
}

test('real git and real CLI: nested checkout, same-name branch/tag, dry-run decision, no HTTP', async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'hookroute-opencode-test-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const { repo, git } = await makeRepo(directory);
  const nested = join(repo, 'nested', 'deep');
  await mkdir(nested, { recursive: true });
  const sha = (await git(['rev-parse', 'HEAD'])).trim();
  await git(['tag', 'feature/probe', sha]);

  let posts = 0;
  const server = createServer((request, response) => {
    if (request.method === 'POST') posts++;
    request.resume();
    response.writeHead(204);
    response.end();
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  const secret = join(directory, 'synthetic.secret');
  await writeFile(secret, 'TEST_ONLY_TOKEN_74e51c', { mode: 0o600 });
  const routes = join(directory, 'routes.toml');
  await writeFile(routes, [
    '[[routes]]', 'name = "attention"', 'repo = "probe-owner/probe-repo"',
    'states = ["working"]', `url = "http://127.0.0.1:${server.address().port}/TEST_ONLY_URL_9cf0"`,
    `secret_file = "${secret}"`, 'cooldown_seconds = 0',
  ].join('\n'));
  const state = join(directory, 'state.json');

  const spawns = [];
  const logs = [];
  let subscribeOptions;
  const ctx = {
    options: { routes_path: routes, state_path: state, hookroute_bin: BIN, dry_run: true, settle_ms: 4000 },
    location: { directory: nested, project: { id: 'prj_example', directory: repo, canonical: repo } },
    session: { async get({ sessionID }) { return { id: sessionID, location: { directory: nested } }; } },
    event: { subscribe(opts) { subscribeOptions = opts; return idleStream(opts?.signal); } },
  };
  const worker = createWorker(ctx, { processes: recordingProcesses(spawns), home: directory, log: (m) => logs.push(m) });
  t.after(() => worker.stop());
  await worker.start();
  await worker.handle({ type: 'session.execution.started', data: { sessionID: 'ses_root' }, created: 1780000000000 });

  const events = spawns.filter((s) => s.args[0] === 'event');
  assert.equal(events.length, 1);
  assert.deepEqual(events[0].args, ['event', '--dry-run', '--check-pr', '--routes', routes, '--state', state]);
  assert.deepEqual(JSON.parse(events[0].input), {
    repo: 'probe-owner/probe-repo', workspace: 'repo', workspace_path: repo,
    branch: 'feature/probe', state: 'working',
    timestamp: new Date(1780000000000).toISOString(),
    git_remote: 'https://github.invalid/probe-owner/probe-repo.git', head_sha: sha,
  });
  const decision = JSON.parse(events[0].output);
  assert.equal(decision.reason, 'rule_matched');
  assert.equal(decision.would_send, true);
  assert.equal(decision.sent, false);
  assert.ok(logs.some((line) => line.includes('"would_send":true')));
  assert.equal(posts, 0);
  // The subscription is live, not ended: no stream-cut error.
  assert.equal(logs.join('\n').includes('ERROR: event stream'), false);
  assert.ok(subscribeOptions.signal instanceof AbortSignal);
});

test('real git: detached HEAD and a non-Git directory are skipped without any CLI spawn', async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'hookroute-opencode-test-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const { repo, git } = await makeRepo(directory);
  await git(['checkout', '-q', '--detach', 'HEAD']);
  const plain = join(directory, 'plain');
  await mkdir(plain);

  const cases = [
    ['detached HEAD; skipped', repo],
    ['not a git worktree; skipped', plain],
  ];
  for (const [expected, sessionDirectory] of cases) {
    const spawns = [];
    const logs = [];
    const ctx = {
      options: { hookroute_bin: BIN },
      location: { directory: sessionDirectory, project: { id: 'prj_example', directory: repo, canonical: repo } },
      session: { async get({ sessionID }) { return { id: sessionID, location: { directory: sessionDirectory } }; } },
      event: { subscribe(opts) { return idleStream(opts?.signal); } },
    };
    const worker = createWorker(ctx, { processes: recordingProcesses(spawns), home: directory, log: (m) => logs.push(m) });
    await worker.start();
    await worker.handle({ type: 'session.execution.started', data: { sessionID: 'ses_root' }, created: 1780000000000 });
    await worker.stop();
    assert.equal(spawns.filter((s) => s.args[0] === 'event').length, 0, expected);
    assert.ok(logs.includes(expected), expected);
  }
});
