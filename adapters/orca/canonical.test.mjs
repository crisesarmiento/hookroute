import test from 'node:test';
import assert from 'node:assert/strict';
import { canonicalEvent, deriveRepo } from './canonical.mjs';

test('repo fixtures: HTTPS, scp-like SSH, SSH URL, suffix and nested paths', () => {
  for (const remote of [
    'https://host/owner/name', 'https://host/owner/name.git',
    'git@host:owner/name', 'git@host:owner/name.git',
    'ssh://git@host/owner/name', 'ssh://git@host/owner/name.git',
    'https://host/group/owner/name.git',
  ]) assert.equal(deriveRepo(remote, 'fallback/repo'), 'owner/name');
  for (const remote of ['', null, undefined, 'not-a-remote', '/local/repo',
    'https://host/owner/', 'https://host/name', 'https://host/a/b?token=no']) {
    assert.equal(deriveRepo(remote, 'fallback/repo'), 'fallback/repo');
  }
  for (const project of ['name', 'one/two/three', '/name', 'owner/', 'owner//name', null, ' owner/name']) {
    assert.equal(deriveRepo('', project), null);
  }
});

test('exact canonical object, top-level state, optional SHA formats and tail', () => {
  const payload = { state: 'done', receivedAt: 1780000000000, terminalId: 'terminal',
    mainAgent: { state: 'blocked', outcome: 'failure' } };
  const workspace = { name: 'Review', path: '/repo', branch: 'feat/review', project: 'fallback/repo' };
  const expected = {
    repo: 'owner/name', workspace: 'Review', workspace_path: '/repo',
    branch: 'feat/review', state: 'done', timestamp: '2026-05-28T20:26:40.000Z',
    head_sha: 'a'.repeat(40), git_remote: 'git@host:owner/name.git', tail: 'reply',
  };
  assert.deepEqual(canonicalEvent(payload, workspace, {
    remote: 'git@host:owner/name.git', sha: 'a'.repeat(40), tail: 'reply',
  }), expected);
  assert.equal(canonicalEvent(payload, workspace, { sha: 'b'.repeat(64) }).head_sha, 'b'.repeat(64));
  const minimal = canonicalEvent({ ...payload, state: 'waiting' }, workspace, { sha: 'bad', tail: 'private' });
  assert.deepEqual(Object.keys(minimal).sort(), ['repo', 'workspace', 'workspace_path', 'branch', 'state', 'timestamp'].sort());
  assert.equal(canonicalEvent(payload, { ...workspace, project: 'name' }), null);
});
