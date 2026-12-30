# hookroute

A local webhook router for coding agents (Orca, OpenCode, and later
other harnesses). It matches an agent event by repository, workspace, state,
and optional conditions (for example “the branch has an open pull request”),
then reports whether a rule would send. The CLI makes a webhook POST only
with explicit `--send`. Local dedupe, cooldown, and a per-branch hourly cap
and a per-route circuit breaker are implemented.

hookroute is a starting point for this project, not an official product of
Orca, OpenCode, or any other organization.
The CLI works on its own for agent hooks, cron, and scripts. Neither the Orca
plugin nor the OpenCode adapter is a CLI prerequisite.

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
2. **Orca plugin (implemented)** — a `trusted-worker` plugin (manifest
   v2 at `adapters/orca/orca-plugin.json`) that listens for `agent.status.changed` and
   invokes the hookroute CLI. Secrets come from a mode-`0600` file named in
   `routes.toml`; dedupe state lives in the CLI's state file. A best-effort
   settle guard drops flaps; dry-run is enabled by default.
3. **OpenCode adapter (implemented)** — a local V2 server plugin that maps
   execution and interaction events to the same CLI. It starts in dry-run;
   no npm install. Real send stays off until the cutover gate in
   [docs/INSTALL.md](docs/INSTALL.md).

See [docs/SPEC.md](docs/SPEC.md) for the MVP contract and verified Orca plugin
requirements. Installation, daily use, cutover, and troubleshooting:
[docs/INSTALL.md](docs/INSTALL.md). Publishing to the Orca directory or npm
is later work, not part of the functional MVP.

## Status

The core router, CLI with opt-in `--send`, and file-backed send history are
implemented, including circuit breaking and read-only `status`. The Orca
plugin and the OpenCode adapter are implemented. Orca cutover (side-by-side
dry-run, real send, uninstall of the previous machine-wide notifier, and
rollback) is documented in [docs/INSTALL.md](docs/INSTALL.md). The OpenCode
adapter remains in dry-run until both adapters' logs are compared on one
Orca session and the maintainer approves real send.

Implementation landed as small issues, one branch and one pull request each:

1. Core router, `routes.toml`, and CLI `--dry-run`, with unit tests.
2. Dedupe, cooldown, hourly cap, and persistence across restarts (implemented).
   Opt-in delivery, circuit breaking, and `status` are implemented.
3. Orca plugin layer (implemented), validated with `orca-ide plugin validate adapters/orca`.
4. OpenCode adapter (implemented). Cross-adapter OpenCode real send waits on
   the comparison and maintainer OK in [docs/INSTALL.md](docs/INSTALL.md).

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

Python 3.11+ is required. Full install, file layout, adapter load, and
daily checks: [docs/INSTALL.md](docs/INSTALL.md). Install from a pinned Git
tag with either tool:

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

These three CLI examples use only the local fixtures, with `.invalid`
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

### OpenCode plugin

For OpenCode **v2.6.7**, add the local directory from a hookroute checkout to
the `plugins` list in the target project's `opencode.json` (or `.jsonc`).
Keep the rest of your configuration. Replace the example paths:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": [
    {
      "package": "/path/to/hookroute/adapters/opencode",
      "options": {
        "hookroute_bin": "/path/to/hookroute/bin/hookroute",
        "routes_path": "/path/to/routes.toml",
        "state_path": "/path/to/private/state.json",
        "dry_run": true,
        "settle_ms": 4000
      }
    }
  ]
}
```

Check the local server plugin with `opencode plugin list` from the target
project. A matching event runs the CLI with `--dry-run --check-pr` and logs
the decision without sending. The defaults are `hookroute` on PATH,
`~/.config/hookroute/routes.toml`, the CLI's default state path if `state_path`
is empty or omitted, `dry_run: true`, and `settle_ms: 4000`. Use absolute or
`~/` paths for route and state files. Leave dry-run on until the OpenCode
cutover gate in [docs/INSTALL.md](docs/INSTALL.md); explicit `dry_run: false`
selects `--send` instead.

Root execution start, success and failure map to `working`, `done` and
`blocked`; interruption emits nothing. Forks count as roots because they have
no `parentID`. Permission requests and session forms map to `waiting` using
the root's session data even when raised by a child. Only the root's own
location instance emits, so nested locations that inherit the config do not
duplicate events. Global forms are ignored.
The settle delay applies to `done` and `waiting`: a new turn cancels `done`,
and resolving the permission or form cancels its `waiting`.
Failed session lookups, missing directories and detached HEADs produce no
event. The plugin uses the Git worktree root, forwards the origin remote
unchanged, reports a broken event stream, and does not filter on Orca pane
identity. There is no terminal text, so the start-screen filter is a no-op.

Use the same `routes_path` and explicit `state_path` as Orca to share dedupe;
the two hosts can resolve the default state path differently. Match shared
routes by `repo`, `folder` or `git_remote`, not `workspace`: Orca's
`workspace` is the workspace name and OpenCode's is the worktree directory
name, so a `workspace` selector can match in one host and miss in the other,
and the dedupe key `(route, repo, branch, head_sha, state)` would then differ.
See the [adapter contract](docs/SPEC.md#opencode-adapter) for the mapping and
CLI flags, and [docs/INSTALL.md](docs/INSTALL.md) for load paths and options.

To try only the CLI from the hookroute checkout, without loading the plugin,
use the fixture's built-in `pr_open` value (no `gh` lookup):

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

The Orca plugin never retries any invocation. Exit `0` logs the sanitized
decision; `2` logs input/state invalid; `3` logs `send_failed, no retry`;
`4` logs **WARNING: sent but state not saved: DO NOT retry**. Other codes log
`unexpected exit N`. ENOENT/EACCES log the executable setup message once per
activation. A subprocess timeout kills the child and its POSIX process group,
logs `timeout`, and does not retry: the POST may already have occurred.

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
For the attention-only default (`waiting`, `blocked`; no `done`), see [`examples/routes.generic.toml`](examples/routes.generic.toml),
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
- Optional `pr_provider` is `"github"` or `"bitbucket"`; any other value is
  rejected while parsing. It chooses the `--check-pr` lookup provider for
  the route. Omitted, the provider is detected from the host of the event's
  `git_remote` (see [Optional open-PR lookup](#optional-open-pr-lookup)).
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

Off by default. With `--check-pr`, the CLI resolves a missing `pr_open` only
when a route matches every other selector, requires `pr_open`, and the event
does not already supply it. At most one lookup runs per event; an explicit
event boolean wins, and `status` never performs a lookup.

The provider comes from the optional route field `pr_provider` (`"github"`
or `"bitbucket"`; any other value, including a non-string, is rejected while
parsing `routes.toml`). The first route, in file order, that matched every
other selector and asks for `pr_open` chooses the provider; later `pr_open`
routes reuse that single result, even when their own `pr_provider` differs,
and no second lookup runs.

- Omitted: detect from the host of the event's `git_remote`. A
  `bitbucket.org` host — HTTPS, `ssh://`, or scp-like SSH, compared
  case-insensitively, with or without a trailing `.git` or `/` — uses the
  Bitbucket Cloud API. A missing remote or any other host keeps the `gh`
  path, so GitHub events and events without `git_remote` are unchanged.
  `git_remote` as a route selector stays an exact, case-sensitive match.
- `pr_provider = "bitbucket"`: query Bitbucket Cloud even when the remote
  host is a custom SSH alias. `workspace/repo_slug` is extracted from
  scp-like (`user@alias:workspace/repo`), SSH URL
  (`ssh://[user@]alias[:port]/workspace/repo`), and HTTPS
  (`https://[user[:secret]@]host/workspace/repo`) forms, ignoring embedded
  credentials. Exactly two valid segments are required; otherwise the result
  is unknown and no request is made. `pr_provider = "bitbucket"` always
  means Bitbucket Cloud (`https://api.bitbucket.org`), never Bitbucket
  Server / Data Center.
- `pr_provider = "github"`: use the `gh` path even when the remote host is
  `bitbucket.org`.

**GitHub (`gh`).** The CLI invokes
`gh pr list --head <branch> --state open --json number --limit 1` only when
the chosen provider is GitHub, the route matched, and the event lacks
`pr_open`. The committed `examples/event.json` already has `pr_open: true`,
so it never triggers a lookup. `status` never invokes `gh`.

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

**Bitbucket Cloud.** The token is read only from the fixed file
`$HOME/.config/hookroute/bitbucket-token` — never from `routes.toml` and
never from an environment variable — and only when a Bitbucket Cloud lookup
is actually about to run. The file must be a regular, non-symlink file owned
by the current user, with no group/world permission bits (normally `0600`),
at most 4096 bytes of printable ASCII 33–126; one trailing newline is
tolerated. The minimum scope is `read:pullrequest:bitbucket`. A missing or
unusable token file degrades the lookup to unknown (`pr_open_unknown`); it
is never exit 2, and no Bitbucket lookup failure changes the exit code —
`0`, `2`, `3`, and `4` keep their meanings.

The request is
`GET https://api.bitbucket.org/2.0/repositories/{workspace}/{repo_slug}/pullrequests?pagelen=100&q=state%3D%22OPEN%22%20AND%20source.branch.name%3D%22<branch>%22`
over HTTPS only, with `Authorization: Bearer <token>` (never Basic auth) and
`Accept: application/json`, a 10-second timeout, no retries, and a 2 MiB
bound on the response body. Redirects are never followed, so the token can
never reach another host. The branch is validated with the rule above before
the token is read or any request is made. Draft pull requests stay
`state: "OPEN"` on Bitbucket Cloud and count as open. Pull requests whose
`source.repository.full_name` differs from the queried repository are forks
and do not count; a branch match whose source repository cannot be
determined is unknown.

Every failure degrades to unknown: token problems, a remote that does not
yield `workspace/repo_slug`, an invalid branch, any non-200 status (including
401, 403, 404, 429, 5xx and redirects), timeout, network or TLS errors,
malformed JSON, a non-list `values`, an oversized body, or an unvisited
`next` page.

Check the token and the remote privately:
`stat "$HOME/.config/hookroute/bitbucket-token"` shows the mode, owner, and
size without contents, and a `--check-pr` decision for a repository you
control never prints the token, header, URL, remote, or response body. Run
`git remote get-url origin` in the workspace to see the remote, and do not
paste remotes with embedded credentials into issues or logs.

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

This runs the Python core, CLI, state, manifest and local delivery tests, then
`node --test 'adapters/orca/*.test.mjs'`, `node --test 'adapters/opencode/*.test.mjs'`
and offline `orca-ide plugin validate adapters/orca`
(fallback: `orca plugin validate adapters/orca`). Missing tools print `NOT RUN: node not found`
or `NOT RUN: orca CLI not found`; an available validator's nonzero exit fails
verification. For focused delivery
verification, run `python3 -m unittest tests.test_send -v`.
There is no separate build or typecheck step, no npm dependencies and no install
needed for development. `orca-ide plugin test adapters/orca` runs the same `.test.mjs`
adapter tests without loading the plugin into Orca.

CI runs `./verify` on every pull request and on pushes to `main`
(`.github/workflows/verify.yml`, Python 3.11 and Node 24). The Orca CLI is not
installed on the runner, so the manifest validation prints
`NOT RUN: orca CLI not found` there; run it locally with the Orca CLI available.
Making this check required is a separate branch-rules change.

Agent and review rules: [AGENTS.md](AGENTS.md). Implementation checklist:
[docs/PRINCIPLES.md](docs/PRINCIPLES.md). Shared skills are pinned with
[cstack](https://github.com/crisesarmiento/cstack) v0.1.1
(`.opencode/cstack.lock.json`).

## Orca plugin

The plugin root is `adapters/orca/`; its `orca-plugin.json` is manifest v2,
versioned with `hookroute.__version__`, with `main: "main.mjs"` relative to that root.
Orca rejects symlinks in plugin content, so this root excludes the repository's
guidance symlinks without changing them. There is no manifest at the repository root.
The runtime is self-contained in that folder; Python's CLI is an external process,
resolved via the worker's `PATH` or the configured absolute executable path.
Its worker is plain JavaScript ESM with default `activate(orca)` and `deactivate()`.
It requests exactly `agent:read`, `workspace:read`, `terminal:read`, and
`settings:own`; there are no hooks, panels, commands or secret settings.
Orca **>=1.4.260** is required: host API 1.10 adds `agents.list({ workspaceId })`;
host API 1.7 supplies `workspaceListId`, and 1.3 supplies `workspace.list` and
`terminal.read`. Manifest v2 and omission of `publisher` require 1.4.245/1.4.246,
both covered by that minimum.

Create worktrees used with the plugin via Orca (`orca-ide worktree create` or
the Orca UI). `workspace.list` omits external worktrees when the repository has
`externalWorktreeVisibility: hide`; such events are skipped with the log
`workspace not found; skipped (may be an external worktree hidden by externalWorktreeVisibility: hide)`.
If worktrees are created outside Orca, set `externalWorktreeVisibility: show`
for that repository. `hookroute --version` prints bare semver (`0.1.0`); the
plugin's version probe accepts it or `hookroute <semver>`, and logs
`hookroute version probe failed` for anything else.

### Settings and runtime

| Setting | Type | Default |
| --- | --- | --- |
| `routes_path` | string | `~/.config/hookroute/routes.toml` |
| `hookroute_bin` | string | `hookroute` |
| `state_path` | string | empty (CLI default) |
| `dry_run` | boolean | `true` |
| `settle_ms` | integer, ≥0 | `3000` |

Settings are read on every event. Invalid types/paths fall back to defaults with
a log naming the setting, never its value. `~/` expands to the worker's home;
routes and explicit state paths must be absolute POSIX paths without `..`.
The executable is found only through the worker's `PATH`, an absolute path, or
`~/`; no other locations are searched. Python 3.11+ and `hookroute` must be
available on that worker's `PATH` unless `hookroute_bin` names the executable.
Activation runs `<bin> --version` once and logs the version or setup failure.
The missing-binary message appears at most once per activation.

The worker inherits a filtered environment, **not** shell-rc variables, tokens
or `XDG_STATE_HOME`. Use route `secret_file` (mode `0600`), not `secret_env`;
the worker never opens the secret file or reads the token. With empty `state_path`,
the CLI uses `$HOME/.local/state/hookroute/state.json`; an explicit expanded
path is passed as `--state`. Activation logs the resolved state path.
**If the worker and a terminal CLI use different state files, dedupe does not
cross between them**: each deduplicates only against its own file.

Every event invokes, without a shell or extra environment:
`hookroute event --dry-run --check-pr --routes <absolute-path>`,
optionally `--state <absolute-path>`. With `dry_run=false`, `--send` replaces
`--dry-run`; they are never combined. Event JSON goes only through stdin.
While `dry_run=true`, the plugin can coexist with another notification setup
without duplicate deliveries. Cutover and rollback are in
[docs/INSTALL.md](docs/INSTALL.md).

### Event translation and limits

All four states are forwarded unchanged. Routes, not the worker, select states;
for attention-only notifications use `states = ["waiting", "blocked"]`.
Only top-level `state` is used; `mainAgent` and its outcome are not inspected.

| Canonical field | Source |
| --- | --- |
| `repo` | Last two path segments of origin remote, without `.git`; fallback to workspace `project` |
| `workspace` | Workspace `name`, never the path |
| `workspace_path` | Workspace absolute POSIX `path` |
| `branch` | Non-null workspace `branch` |
| `state` | Native top-level `state` |
| `timestamp` | `receivedAt` epoch milliseconds converted with `toISOString()` |
| `head_sha` (optional) | `git rev-parse HEAD`, only 40/64 hex characters |
| `git_remote` (optional) | `git remote get-url origin`, omitted on failure |
| `tail` (optional) | `terminal.read({ terminalId, maxLines: 200 })`, joined with newlines; only for `done` |

`pr_open` is never supplied: `--check-pr` leaves resolution to the CLI.
Git uses argument arrays, workspace `cwd`, and a 5-second timeout.
HTTPS, scp-like SSH and `ssh://` origin forms are supported. The final `repo`
must be exactly `owner/name`; otherwise the event is skipped with
`repo is not owner/name; skipped`. Orca routes using `repo = "..."` must use
that format (or select by `git_remote` / `folder`). Existing standalone
fixtures use their own explicit repo values; do not assume those match Orca.

Workspace lookup tries `workspaceListId`, then `workspaceId`. Missing
workspaces, non-local `hostId` (anything except `local`/null), relative paths
and null branches are skipped. After `settle_ms`, `agents.list` checks the
event's `terminalId`: changed state logs `flap` and drops the event; missing
agent logs `flap_check_unknown` and continues. It tries
`workspaceListId ?? workspaceId`; on failure, the other ID is tried once.
If both fail, processing continues without the guard and logs that limit.
A missing `terminalId` skips both guard and tail, with a log; **`paneKey` is
never used as a terminal ID**.

The guard is best-effort: a worker can stop at any time and lose pending
events/timers. Only the CLI's persistent state protects against repeated sends
across worker restarts. A FIFO holds at most 20 pending events plus one active
event; overflow drops the oldest pending event and logs `queue_full`.
Only one CLI runs at a time. Deactivation disposes the listener, cancels settle
timers, clears the pending queue, aborts host calls, and kills active CLI/git
children and their POSIX process groups.

The CLI spawn timeout is **225 seconds**, not the default 10-second HTTP timeout:
three locks × (2 × 30 seconds maximum POST timeout) + 30 seconds POST +
10.4 seconds PR lookup/cleanup = 220.4 seconds, plus about 5 seconds margin.
The `gh` and Bitbucket Cloud lookups share that single 10-second budget;
only one provider lookup runs per event.
`adapters/orca/cli.mjs` expresses that formula; tests read the Python constants
and fail if the budget no longer covers them. No adapter retry occurs.

Logs contain exit classification, allowlisted decision keys (`rule`, `would_send`,
`reason`, `sent`, `http_status`, `state_saved`), and at most one bounded stderr
JSON diagnostic with a sole `error`/`warning`/`circuit_open` key, dropped
entirely if it contains a URL or a header marker (`Authorization`,
`Proxy-Authorization`, `Bearer`, `Cookie`, `header`/`headers`). Never the
native/canonical event, terminal tail, raw stdout/stderr, destinations, headers
or tokens.

### Development load (maintainer approval required)

First run `./verify`, `node --test 'adapters/orca/*.test.mjs'`, `orca-ide plugin test adapters/orca`,
`orca-ide plugin validate adapters/orca`, and `orca-ide plugin inspect adapters/orca`.
On Linux the executable is normally `orca-ide`; in an Orca-managed terminal,
use the CLI executable supplied by that session.

`orca-ide plugin dev load adapters/orca` **changes Orca configuration and requires Cristian's
explicit OK before running it**. It returns approval-required (exit 3) and a
fingerprint for the trusted worker. Only Cristian approves that access; an
agent must never pass the approval flag or change Orca settings on his behalf.
Cristian then keeps `dry_run=true`, chooses an example `.invalid` routes file in
Settings and provides a real local workspace ID for `plugin dev emit`.
Inspect only sanitized output with `orca-ide plugin logs local.hookroute`.
An unknown example ID only exercises the workspace-not-found path.
Real-host ID acceptance, repo derivation and event-shape evidence remain
unverified until that approved smoke test; mock-host tests are not a substitute.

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
