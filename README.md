# hookroute

A local webhook router for coding agents (Orca, OpenCode, and later
other harnesses). It matches an agent event by repository, workspace, state,
and optional conditions (for example “the branch has an open pull request”),
then reports whether a rule would send. The CLI makes a webhook POST only
with explicit `--send`. Local dedupe, cooldown, and a per-branch hourly cap
are implemented; a circuit breaker is planned for a later issue.

hookroute is a starting point for this project, not an official product of
Orca, OpenCode, or any other organization.

## Why

A machine-wide “notify on every `done` / `waiting` / `blocked`” filter wakes
the wrong receivers and burns tokens. hookroute keeps routing on the local
machine, with no footprint in other people’s repositories, and drops events
before any HTTP call when they do not match a rule.

## Architecture

Three layers share one testable core. There is no hookroute daemon.

1. **Core router and CLI** — versionable `routes.toml` rules, event matching,
   optional `pr_open` checks, and `--dry-run`. Secrets are never in the config
   file. Private send history supports dedupe, cooldown, and an hourly cap.
   State stability, start-screen filtering, and circuit breaking are not
   implemented yet.
2. **Orca plugin (planned)** — a `trusted-worker` plugin (`orca-plugin.json` manifest
   v2 at the repository root) that listens for `agent.status.changed` and
   invokes the hookroute CLI. Secrets come from a mode-`0600` file named in
   `routes.toml`; dedupe state lives in the CLI's state file.
3. **OpenCode adapter (planned)** — a thin OpenCode plugin that invokes the
   same CLI. During the MVP the OpenCode plugin will load from a local
   path, not from npm.

See [docs/SPEC.md](docs/SPEC.md) for the MVP contract, verified Orca plugin
requirements, and the planned publishing steps.

## Status

The core router, CLI with opt-in `--send`, and file-backed send history are
implemented. Adapters and circuit breaking are not. Implementation is split into
small issues, one branch and one pull request each, in this order:

1. Core router, `routes.toml`, and CLI `--dry-run`, with unit tests.
2. Dedupe, cooldown, hourly cap, and persistence across restarts (implemented).
   Opt-in delivery is implemented; circuit breaking follows separately.
3. Orca plugin layer, validated with `orca plugin validate`.
4. OpenCode adapter, start-screen filter, and local usage docs.

## Try the CLI

From the repository root:

```sh
./bin/hookroute event --dry-run --file examples/event.json
# Equivalent stdin input:
cat examples/event.json | python3 -m hookroute event --dry-run
```

The CLI reads `routes.toml` by default; use `--routes PATH` for another file.
It prints JSON containing `rule`, `would_send`, `reason`, `sent`, and
`http_status` (a number or `null`).
`would_send` describes routing eligibility, not a delivery attempt.
Without `--send`, including with `--dry-run`, it only prints a decision and
never sends, resolves secrets, or writes history. `--send` and `--dry-run`
are mutually exclusive.
Invalid input exits nonzero with a generic error, without echoing input.

### Explicit delivery

`--send` delivers once only after routing and history approve. A 2xx response
sets `sent: true`, `reason: sent`, and records the send. A non-2xx response,
timeout, or connection failure sets `sent: false`, `reason: send_failed`,
exits `3`, and records nothing. Redirects are never followed; there are no retries.
Successful sends and intentional silence exit `0`; invalid input or unusable
state exits `2`.

Optional route fields:

- `secret_env`: an environment variable name matching `[A-Z_][A-Z0-9_]*`.
  Unset, empty, or invalid values produce `secret_unavailable` without sending.
- `secret_file`: an absolute path to a regular, non-symlink file owned by
  the current user, with no group/world permission bits (normally `0600`)
  and at most 4096 bytes. One trailing newline is removed.
  Unusable files exit `2`; stderr names only the file path, not its contents.
- At most one secret source is allowed. Values must be nonempty printable
  ASCII without whitespace or control characters. Without either source,
  delivery has no authentication header.
- `secret_header`: defaults to `Authorization`, sent as `Bearer <secret>`.
  Other valid header names receive the raw value; transport headers such
  as `Host` and `Content-Type` cannot be used as secret headers.
- `timeout_seconds`: integer `1`–`30`, default `10`.

Use HTTPS for authenticated delivery; HTTP with a secret is allowed only
for loopback hosts. The JSON body contains only `rule`, `repo`, `workspace`,
`branch`, `head_sha`, `state`, `pr_open`, and `timestamp`. No response body,
destination, header value, or underlying transport exception is printed.
File permission checks require POSIX semantics; network or FAT filesystems
may not report meaningful ownership or modes.

### Rules and events

The sample [`routes.toml`](routes.toml) and
[`examples/event.json`](examples/event.json) are safe local examples.
Each `[[routes]]` entry has a unique `name`, a `states` array, a `url`, and
at least one selector: `folder`, `git_remote`, `repo`, or `workspace`.
Selectors in the same rule are combined with **AND**; rules are evaluated
in file order and the first complete match wins.
Rule names are public identifiers matching `[a-z][a-z0-9_-]{0,31}` and
appear in the decision output. Unknown fields and duplicate rule names
are rejected.

- `repo`, `workspace`, and `git_remote` use exact, case-sensitive matching.
  Git remotes are not normalized between SSH and HTTPS forms.
- `folder` matches an absolute POSIX workspace path at that folder or below
  it, by path segment (not a string prefix). It does not inspect the
  filesystem or resolve symlinks.
- `states` accepts `working`, `blocked`, `waiting`, and `done`.
- Optional `pr_open = true` or `false` requires a known matching boolean.
  Unknown does not match either value. The core accepts an injected resolver
  for local checks; the CLI only uses the event's optional `pr_open` and
  does not invoke `git` or `gh`.
- Optional `cooldown_seconds` is an integer ≥ 0 (default `300`); `0` disables
  the cooldown. It applies across all repos and branches of the same route.
- Optional `max_per_branch_hour` is an integer ≥ 1 (default `6`), counted
  over a rolling 3600 seconds per `(route, repo, branch)`.

Events require `repo`, `workspace` (name), `workspace_path` (absolute POSIX
path), `branch`, `state`, and a timezone-aware ISO/RFC3339 `timestamp`.
`head_sha`, `git_remote`, and boolean `pr_open` are optional.
Optional fields may also be `null`; `head_sha`, when provided, must be a
full 40- or 64-character hexadecimal Git object ID. The router does not
discover missing metadata itself.

Keep destination URLs secret-free: no credentials, query strings, fragments,
or secret-bearing paths. The parser rejects credentials, query strings, and
fragments; it cannot determine whether an arbitrary path contains a secret.
Do not put tokens or headers in this format. Destination URLs and event
metadata are never included in CLI decisions.

### Private send history

The CLI reads `$XDG_STATE_HOME/hookroute/state.json`, falling back to
`~/.local/state/hookroute/state.json`; override it with `--state PATH`.
Decision-only and `--dry-run` modes are read-only: neither creates a directory, a lock,
or a state file, and leaves existing state byte-identical. A missing file
means empty history. Only successful `--send` delivery calls
`StateStore.record_sent(event, route, now)`.

For the first matching route, suppression reasons take precedence in this order:

1. `deduped`: `(route, repo, branch, head_sha, state)` was already sent within
   the retained 24-hour history. A later repeat on the same commit is
   intentionally suppressed.
2. `cooldown`: the route sent inside its cooldown window. Without `head_sha`,
   there is no permanent dedupe: a repeat is eligible after cooldown, subject
   to the hourly cap.
3. `hourly_cap`: the route/repo/branch reached its rolling hourly limit.

All three set `would_send: false` and `sent: false`.
A suppressed first match does not fall through to another route.
Time uses injected wall-clock seconds, not the event's timestamp.

Writes use a sidecar advisory lock and an atomic same-directory replacement.
The store creates its directory as `0700`, and state, lock, and temporary
files as `0600`, never by a later chmod. Existing group/world-accessible
state files are refused. Writes also refuse an accessible containing
directory or lock file; use a private directory for `--state`.
On write, records aged 24 hours or more are removed, then only the newest
1000 remain. Reads ignore expired records without rewriting the file.
Stored fields are only route name, repo, branch, head SHA, state, and send
timestamp — never destination URLs, workspace paths, or terminal text.

Corrupt, unreadable, or unsafe state fails closed: exit `2`, no decision on
stdout, and stderr identifying the failed state file:
`{"error": "hookroute: state file <path> is corrupt or unreadable"}`.
Inspect that file privately and repair it before retrying. Only its path is
reported, never file contents, tokens, headers, or underlying exception details.
The store targets Linux and macOS (`fcntl.flock`); Windows is unsupported.

## Development

Python 3.11+ is required. No dependencies or installation are needed.

Run the single verification command from the repository root:

```sh
./verify
```

This runs the core, CLI, state, and local delivery unit tests. For focused delivery
verification, run `python3 -m unittest tests.test_send -v`.
There is no separate build or
typecheck step, and no plugin manifest to validate yet.

Agent and review rules: [AGENTS.md](AGENTS.md). Implementation checklist:
[docs/PRINCIPLES.md](docs/PRINCIPLES.md). Shared skills are pinned with
[cstack](https://github.com/crisesarmiento/cstack) v0.1.1
(`.opencode/cstack.lock.json`).

## Publishing (later)

Not part of the functional MVP. After the plugin works and the maintainer
agrees:

- **Orca** has an official community directory:
  [orca.dev/plugins](https://orca.dev/plugins). Listing steps:
  [Add your plugin](https://orca.dev/plugins/add) (validate, push a `vX.Y.Z`
  tag, add the `orca-plugin` topic).
- **OpenCode** has no official plugin marketplace. A later release may
  publish an npm package, installed with `opencode plugin add` or a
  `plugins` entry in `opencode.json`. Docs:
  [Building plugins](https://opencode.ai/docs/build/plugins),
  [Configure plugins](https://opencode.ai/docs/plugins/).

## License

MIT. See [LICENSE](LICENSE). Contributions follow
[CONTRIBUTING.md](CONTRIBUTING.md). Security reports go through
[SECURITY.md](SECURITY.md).
