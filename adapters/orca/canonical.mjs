export function validRepo(value) {
  return typeof value === 'string' && /^[^/\s\x00-\x1f\x7f]+\/[^/\s\x00-\x1f\x7f]+$/.test(value);
}

export function deriveRepo(remote, project) {
  let path;
  if (typeof remote === 'string' && !/\s/.test(remote)) {
    try {
      if (/^(https|ssh):\/\//.test(remote)) {
        const url = new URL(remote);
        if (url.hostname && !url.search && !url.hash) path = url.pathname;
      } else {
        path = /^[^@/\s]+@[^:/\s]+:(.+)$/.exec(remote)?.[1];
      }
    } catch {}
  }
  const segments = path?.replace(/\.git$/, '').split('/');
  const repo = segments?.length >= 2 ? segments.slice(-2).join('/') : null;
  return validRepo(repo) ? repo : validRepo(project) ? project : null;
}

export function canonicalEvent(payload, workspace, { remote, sha, tail } = {}) {
  const repo = deriveRepo(remote, workspace.project);
  if (!repo) return null;
  const event = {
    repo,
    workspace: workspace.name,
    workspace_path: workspace.path,
    branch: workspace.branch,
    state: payload.state,
    timestamp: new Date(payload.receivedAt).toISOString(),
  };
  if (typeof sha === 'string' && /^(?:[a-f\d]{40}|[a-f\d]{64})$/i.test(sha)) event.head_sha = sha;
  if (typeof remote === 'string' && remote) event.git_remote = remote;
  if (payload.state === 'done' && payload.terminalId && typeof tail === 'string') event.tail = tail;
  return event;
}
