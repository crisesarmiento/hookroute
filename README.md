# hookroute

A local webhook router for coding agents (Orca, OpenCode, and later
other harnesses). It matches an agent event by repository, workspace, state,
and optional conditions (for example “the branch has an open pull request”),
then reports whether a rule would send. The CLI makes a webhook POST only
with explicit `--send`. Local dedupe, cooldown, and a per-branch hourly cap
and a per-route circuit breaker are implemented.

hookroute is a starting point for this project, not an official product of
Orca, OpenCode, or any other organization.
The CLI works on its own for agent hooks, cron, and scripts; Orca and
OpenCode integrations are future adapters of this same CLI, not prerequisites.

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
    A persistent circuit breaker stops repeated failures. A strict, fixture-based
    start-screen filter uses optional event `tail` text for `done` events.
    State stability is not implemented yet.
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
implemented, including circuit breaking and read-only `status`. Adapters are not. Implementation is split into
small issues, one branch and one pull request each, in this order:

1. Core router, `routes.toml`, and CLI `--dry-run`, with unit tests.
2. Dedupe, cooldown, hourly cap, and persistence across restarts (implemented).
   Opt-in delivery, circuit breaking, and `status` are implemented.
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

## Install

Python 3.11+ is required. Install from a pinned Git tag with either tool:

```sh
uv tool install git+https://github.com/crisesarmiento/hookroute.git@vX.Y.Z
pipx install git+https://github.com/crisesarmiento/hookroute.git@vX.Y.Z
hookroute --version
```

`vX.Y.Z` is a placeholder: replace it with a tag published by the maintainer,
not an assertion that a release already exists. No Orca or cstack install is
required. There are no runtime dependencies beyond Python's standard library;
setuptools is used only by the build system. No PyPI/npm publishing is planned
until the contract is stable.

`./bin/hookroute` still works from a checkout without installation.
`--version` reads installed package metadata, falling back to
`hookroute.__version__` in a checkout. Build metadata derives its version
from that same attribute.

## Standalone usage

These three runnable examples use only the local fixtures, with `.invalid`
destinations, from the repository root. Each starts in `--dry-run` mode and
is exercised by `./verify`. With an installed CLI, replace `./bin/hookroute`
or `python3 -m hookroute` with `hookroute`, and supply your own event and
route paths. For scheduled jobs use absolute paths, including a private,
persistent `--state` path. Enable `--send` only after checking the decision;
the fixtures are not real receivers.

### Agent hook

Pass the canonical event on stdin (the adapter produces this JSON):

```sh
cat examples/event.json | ./bin/hookroute event --dry-run --routes routes.toml
```

### Script / cron

Read one event file explicitly, without depending on stdin:

```sh
./bin/hookroute event --dry-run --routes routes.toml --file examples/no-match.json
```

### OpenCode

A script called from OpenCode can invoke the same CLI today; this is not an
implemented OpenCode hook or plugin. The fixture already supplies `pr_open`,
so this example does not need `gh`:

```sh
python3 -m hookroute event --dry-run --check-pr --routes routes.toml --file examples/event.json
```

### Explicit delivery

`--send` delivers once only after routing and history approve. A 2xx response
sets `sent: true`, `reason: sent`, and records the send. A non-2xx response,
timeout, or connection failure sets `sent: false`, `reason: send_failed`,
exits `3`, and updates only breaker state, not send history.
Redirects are never followed; the HTTP request is never retried by the CLI.
If recording a 2xx send fails, the CLI retries `record_sent` once without
another POST. A successful retry keeps the existing success output and exit `0`.
If both writes fail, it exits `4` with the usual decision JSON plus
`"sent": true, "state_saved": false`; `reason` remains `"sent"`.
Stderr contains `{"error": "hookroute: could not write state file <path>"}`,
never contents, tokens, headers, or underlying exception details.

Delivery is **at-least-once**, not exactly-once: sending and saving history are
not atomic. A duplicate is still possible if the same event fires again while
state is broken, or a caller ignores exit `4`. Exit `4` avoids treating a
confirmed delivery as an input failure that prompts another POST.

### CLI exit codes

This contract applies to any caller, including cron, scripts, and other agents.
The event schema below and these exit codes are a **public, versioned
contract**: an incompatible schema or exit-code change requires a major
version bump, including during `0.x` development.

| Code | Meaning | Retry the send? |
| --- | --- | --- |
| `0` | Success or intentional silence (including `secret_unavailable`) | Not applicable / not needed |
| `2` | Invalid input or unusable state (including an unusable `secret_file`) | Do not resend blindly; repair the input or state first |
| `3` | `send_failed`: non-2xx, timeout, or connection failure | Caller decides; the circuit breaker still applies |
| `4` | POST returned 2xx, but state could not be saved after one write retry | **Do not retry the send** |

### Delivery options

Optional route fields:

- `secret_env`: an environment variable name matching `[A-Z_][A-Z0-9_]*`.
  Unset, empty, or invalid values fail soft: `reason: secret_unavailable`,
  `sent: false`, exit `0`, empty stderr, no HTTP, and no state writes.
- `secret_file`: an absolute path to a regular, non-symlink file owned by
  the current user, with no group/world permission bits (normally `0600`)
  and at most 4096 bytes. One trailing newline is removed.
  Unusable files (unsafe permissions, wrong owner, unreadable, non-regular,
  symlink, invalid content, or too large) fail closed: exit `2`, empty stdout,
  no HTTP or state writes, and stderr
  `{"error": "hookroute: secret file <path> is unreadable or has unsafe permissions"}`.
  Only the path is reported, never contents or underlying exception details.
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
For two independent flows, see [`examples/routes.generic.toml`](examples/routes.generic.toml),
the [route field reference](docs/ROUTES.md), and the [exact POST payload](docs/PAYLOAD.md).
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
  for local checks; the CLI uses the event's optional `pr_open` first.
  Opt in to a lookup for missing values with `--check-pr` (see below).
- Optional `cooldown_seconds` is an integer ≥ 0 (default `300`); `0` disables
  the cooldown. It applies across all repos and branches of the same route.
- Optional `max_per_branch_hour` is an integer ≥ 1 (default `6`), counted
  over a rolling 3600 seconds per `(route, repo, branch)`.

Events require `repo`, `workspace` (name), `workspace_path` (absolute POSIX
path without `..`), `branch`, `state`, and a timezone-aware ISO/RFC3339 `timestamp`.
`head_sha`, `git_remote`, boolean `pr_open`, and plain-text `tail` are optional.
Optional fields may also be `null`; `head_sha`, when provided, must be a
full 40- or 64-character hexadecimal Git object ID. The router does not
discover missing metadata itself.
`branch` and `workspace_path` remain required even when the caller runs
outside a Git repository. The scope is coding agents and Git workspaces,
not a generic non-Git event bus.

`tail` is used only by the start-screen filter, never printed, logged, saved in
state, or included in the POST body. Missing/null or empty text (including text
empty after ANSI/blank-line cleanup) means unknown and does not suppress a send.
Non-string, non-null values are input errors. Longer text keeps only the last
8192 UTF-8 bytes, discarding any incomplete leading codepoint.
After the first complete route match, a recognized start screen suppresses only
`done`, with `reason: start_screen`, before history or the breaker, without
fallthrough. Other states are unaffected. Recognition is deliberately limited
to the captured Codex 0.172.0 initial layout; extra text or unrecognized layouts
do not suppress. This does not read terminals or implement an adapter.
Try `./bin/hookroute event --dry-run --file examples/event-start-screen.json`.

Keep destination URLs secret-free: no credentials, query strings, fragments,
or secret-bearing paths. The parser rejects credentials, query strings, and
fragments; it cannot determine whether an arbitrary path contains a secret.
Do not put tokens or headers in this format. Destination URLs and event
metadata are never included in CLI decisions.

### Optional open-PR lookup

```sh
./bin/hookroute event --dry-run --check-pr --file /private/event.json
```

Off by default. With `--check-pr`, the CLI invokes
`gh pr list --head <branch> --state open --json number --limit 1` only when
a route matches every other selector, requires `pr_open`, and the event
does not already supply it. At most one lookup runs per event. The committed
`examples/event.json` already has `pr_open: true`, so it never triggers a lookup.
`status` never invokes `gh`.

The command runs without a shell in the event's existing `workspace_path`,
using `gh` from `PATH`, the user's existing authentication, a 10-second timeout,
and `GH_PROMPT_DISABLED=1`. Branch names must match `[A-Za-z0-9._/@+-]+`
and must not start with `-`. An empty JSON list means false; a nonempty list
means true. **Draft PRs count as open.** Fork PR lookup is not supported.
There is no `git` fallback or direct GitHub API call.

Missing `gh`, an invalid branch or directory, failed command, timeout, or bad
JSON leaves the value unknown (`pr_open_unknown` when no other route matches).
Expired login and rate limits also degrade to unknown; check authentication
privately with `gh auth status`. Child stdout/stderr and repository URLs are
never echoed or logged.

The lookup is a snapshot, not persisted in send history or breaker state.
Opening a PR afterwards does not resend an already-sent dedupe tuple with the
same `head_sha`; normal history expiry and pruning still apply.

### Private send history

The CLI reads `$XDG_STATE_HOME/hookroute/state.json`, falling back to
`~/.local/state/hookroute/state.json`; override it with `--state PATH`.
Decision-only and `--dry-run` modes are read-only: neither creates a directory, a lock,
or a state file, and leaves existing state byte-identical. A missing file
means empty history. Only successful `--send` delivery calls
`StateStore.record_sent(event, route, now)`.
If the path cannot be written or its directory cannot be created, stderr
warns that dedupe, cooldown, and the hourly cap will not apply across runs
without persistent state. This warning does not enable stateless delivery:
an attempted send still fails closed when the state cannot be persisted.
A missing file under a writable directory is normal first use, with no warning.
Read-only modes check writability without creating files; actual creation
failures during `--send` also warn. Corrupt or unsafe state still exits `2`,
with no decision on stdout.

After the `start_screen` check on the first matching route, history suppression
reasons take precedence in this order:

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
All locks use nonblocking `fcntl.flock` attempts with a **60-second maximum
wait per lock**, measured by a monotonic clock: twice the maximum allowed
`timeout_seconds` (30 seconds), derived from the same constant that validates
send timeouts. The extra send-time-sized margin allows for state writes and
scheduling, so a concurrent invocation can wait for an in-flight POST and then
dedupe normally with exit `0`. The CLI holds the send-history
writer lock before the eligibility recheck and POST through history recording,
inside the existing route guard. If a lock wait expires before sending, no
POST occurs: exit `2`, empty stdout, and stderr
`{"error": "hookroute: state locked <path>"}`. Lock contention is not reported
as corrupt state. The error identifies only the state path, never event contents
or lock/transport exception details.
Repair the state/lock contention rather than blindly retrying a send.
After a confirmed 2xx, a failed history lock/write still gets one write retry,
then exit `4` with no second POST.
The breaker write lock is also acquired before POST; if its write fails after
a 2xx, history recording is still attempted and exit `4` reports incomplete
state persistence, never a safe-to-resend input failure.
The store creates its directory as `0700`, and state, lock, and temporary
files as `0600`, never by a later chmod. Existing group/world-accessible
state files are refused. Writes also refuse an accessible containing
directory or lock file; use a private directory for `--state`.
On write, records aged 24 hours or more are removed, then only the newest
1000 remain. Reads ignore expired records without rewriting the file.
Stored fields are only route name, repo, branch, head SHA, state, and send
timestamp — never destination URLs, workspace paths, or terminal text.

At startup, corrupt, unreadable, or unsafe state fails closed: exit `2`, no decision on
stdout, and stderr identifying the failed state file:
`{"error": "hookroute: state file <path> is corrupt or unreadable"}`.
Inspect that file privately and repair it before retrying. Only its path is
reported, never file contents, tokens, headers, or underlying exception details.
The store targets Linux and macOS (`fcntl.flock`); Windows is unsupported.

### Circuit breaker and status

Optional route fields `breaker_failures` (integer ≥ 1, default `3`) and
`breaker_open_seconds` (integer ≥ 1, default `600`) control the per-route
breaker. Booleans, floats, and unknown fields are rejected.
Network errors, timeouts, and every non-2xx response, including `401` and
`403`, count as consecutive failures. A 2xx resets the count and closes
the circuit. Missing/unusable secrets do not count as attempted sends.

After the threshold, subsequent events return `circuit_open` with
`would_send: false`, without HTTP. History checks still take precedence:
dedupe, cooldown, hourly cap, then breaker. Events discarded while open
are never queued or replayed, intentionally avoiding a recovery burst.
At `open_until`, the next `--send` may make one probe. A failed probe
reopens immediately; success closes the circuit. Decision-only and
`--dry-run` report eligibility for that probe without sending or changing
any state. Opening/reopening emits one JSON stderr line containing only
the route name, failure count, and `open_until`.

```sh
./bin/hookroute status --routes routes.toml --state /private/directory/state.json
```

`status` prints a JSON array, one object per configured route:
`route`, `state` (`closed`, `open`, `half_open`), `consecutive_failures`,
`open_until`, `last_sent_time`, and `last_failure_time`. Times are injected
wall-clock seconds or `null` when absent. Output never contains destinations,
secrets, headers, or file paths. The command is read-only, including when
state is missing; corrupt/unsafe history or breaker state exits `2` with
only the failed state path in the error, never its contents.

Breaker data lives in a separate `state.json.breaker` sibling (or
`<--state PATH>.breaker`), preserving the send-history allowlist.
It uses the same private creation modes (`0700` directories, `0600`
files), atomic temporary-file replacement, and advisory locking.
A per-route send lock covers the eligibility recheck, HTTP attempt, and
result, preventing concurrent probes; a separate short write lock preserves
updates across routes. Read-only snapshots need no lock or filesystem writes.
Both stores must remain available: unusable breaker state fails closed even
when no route matches. `last_sent_time` reflects successful deliveries
observed since breaker tracking was introduced, not a historical backfill.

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
