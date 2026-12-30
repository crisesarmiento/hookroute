# hookroute MVP specification

Local, testable webhook routing for coding-agent events. No hookroute daemon.
Secrets never live in versioned config or in logs.

This document is the contract for the first four implementation issues. Each
issue is one branch and one small, ready-for-review pull request.

## Goal

Given an agent event, decide locally whether a webhook should fire:

- match by repository or workspace, by agent state, and by an optional
  condition (for example “the branch has an open pull request”);
- drop the event when it is a state flap, a start screen, a duplicate, or a
  route that is cooling down or has an open circuit;
- only then POST, resolving the secret from a store that is not the config
  file.

The public project is not coupled to any proprietary plugin, bot, or hosted
service.

## Architecture

Three layers. The core does not import Orca or OpenCode APIs. Each adapter
translates a native event into a canonical event and invokes the hookroute
CLI. The CLI is the single engine: it decides, applies dedupe, cooldown and
the circuit breaker, resolves the secret, and performs the HTTP call.

```
native event (Orca / OpenCode / CLI)
        │
        ▼
  thin adapter  ──►  hookroute CLI  ──►  match + dedupe + cooldown + breaker?
                             │
                             ├─ no  → silence (no HTTP)
                             └─ yes → CLI POSTs
        ▼
  secrets from the environment or a 0600 file (never from versioned config)
```

Canonical event (design, not an Orca type): `repo`, `workspace` / path,
`branch`, `head_sha` when it can be read, `state`, optional conditions such
as `pr_open`, and a timestamp.

### Core router

Versionable rules in `routes.toml`. Orca settings point at that file and a
few flags; they do not duplicate the route table:

- match on folder, git remote, or repository / workspace name;
- filter on state (`working`, `blocked`, `waiting`, `done` — Orca’s official
  vocabulary);
- optional condition, for example `pr_open`, implemented as an opt-in local
  check through `gh` or the Bitbucket Cloud API (#36), not as an Orca API
  (no `git` fallback);
- destination: webhook URL **without** the secret. The CLI supplies the
  secret at send time from `secret_env` or a mode-`0600` `secret_file`.
  The webhook authenticates with an `Authorization: Bearer <secret>` header.

Guarantees from day one:

1. **State stability / debounce.** Do not fire on a flap (for example the
   same terminal moving `done` → `waiting` on the same screen). Persist the
   last send: an Orca worker may stop after it has been idle and start again
   (official docs: it “may also stop when it has been idle for a while”;
   the exact timeout is not documented).
2. **Start-screen filter.** Do not alert a `done` that is only the agent’s
   start screen, with no reply and no question. This is product behavior,
   not an Orca API. The adapter supplies optional plain-text `tail`; hookroute
   does not read terminals. After the first complete route match, a recognized
   start screen suppresses only `done` (`reason: start_screen`), before history
   and the breaker, without fallthrough. Recognition is strict and based on
   committed real, redacted Codex 0.172.0 screen fixtures; unknown layouts or
   additional text do not suppress. Missing/null/empty text, including text
   empty after stripping ANSI and blank lines, is unknown, not a start screen.
   Tail text is never printed, logged, persisted, or included in the POST.
3. **Dedupe** on `(route, repo, branch, head_sha, state)`, until the record
   expires after 24 hours or is pruned by the 1000-entry bound. Terminal and
   session IDs are not part of this key. If `head_sha` is missing, do not
   dedupe permanently: suppress inside the route cooldown, then allow the
   repeat subject to the hourly cap.
4. **Cooldown** across all repos and branches of a route, plus a rolling
   3600-second cap per `(route, repo, branch)`. Optional route fields:
   `cooldown_seconds` (integer ≥ 0, default 300; 0 disables cooldown) and
   `max_per_branch_hour` (integer ≥ 1, default 6). Booleans, floats, and
   unknown fields are rejected.
5. **Circuit breaker** per route: after N consecutive HTTP failures, open
    the circuit for a period, log (without secrets), and do not retry in a
    burst. Optional `breaker_failures` (integer ≥ 1, default 3) and
    `breaker_open_seconds` (integer ≥ 1, default 600) reject booleans,
    floats, and unknown fields. This is hookroute design, not an Orca API.
6. **CLI `--dry-run`.** Print which rule matched and why a send would or
   would not happen, with no POST.

The core is a library plus a CLI (`hookroute event --dry-run` or, once
delivery exists, `--send`; JSON on stdin). Hookroute itself does not run a
background process. Adapters do not import the Python core; they invoke
the CLI.

### Standalone CLI and versioned contract (#24)

The CLI is usable without Orca, OpenCode or cstack; the adapters are not
prerequisites. `pyproject.toml` defines the `hookroute = "hookroute.cli:main"`
console script, Python >=3.11,
MIT licensing, and no runtime dependencies. Setuptools is build-only and
derives the package version from `hookroute.__version__`.
Install from a maintainer-published pinned Git tag (`vX.Y.Z` in README,
not an existing release claim). No tags or PyPI/npm publication are part
of this issue. `bin/hookroute` remains usable from an uninstalled checkout.
Top-level `hookroute --version` prints installed `importlib.metadata`
version information, or `hookroute.__version__` if metadata is absent, and
exits 0.

The event schema and caller-agnostic exit codes 0/2/3/4 are a public versioned
contract: incompatible changes require a major version bump, even in 0.x.
Required event fields remain `repo`, `workspace`, `workspace_path` (absolute
POSIX path without `..`), `branch`, `state`, and timezone-aware ISO/RFC3339
`timestamp`. Optional nullable fields are `head_sha` (40/64 hexadecimal Git
object ID), `git_remote`, boolean `pr_open`, and plain-text `tail`. A non-string,
non-null `tail` is an input error; longer tails keep the suffix of at most
8192 UTF-8 bytes, dropping any incomplete leading codepoint. This optional
field is backward-compatible and does not change the POST body or exit codes.
Running outside a Git repo does not make branch/path optional; generic non-Git
events are out of scope.

All state/breaker locks use `LOCK_EX | LOCK_NB` with retries up to a
monotonic deadline (60 seconds per lock: twice the maximum allowed send timeout
of 30 seconds, derived from the same validation constant). The equal margin
allows for state writes and scheduling; a concurrent send can finish and the
waiting invocation rechecks history and dedupes with exit 0.
The existing route guard encloses
the shared history writer lock, recheck, POST, and `record_sent`; the history
lock is reused during recording, not reacquired. A pre-send timeout is
fail-closed: no POST, exit 2, empty stdout, and
`{"error": "hookroute: state locked <path>"}` on stderr, never a false
corruption error.
The existing single write retry and exit 4 contract after 2xx remain intact.
The breaker write lock is acquired before POST as well. A failed breaker
write after 2xx still attempts history recording and reports incomplete
state persistence with exit 4, never a safe-to-resend input failure.
Directory/file creation modes and atomic writes are unchanged.

If state is not writable or its directory cannot be created, stderr warns
that dedupe, cooldown, and the hourly cap cannot apply across runs without
persistent state. This does not bypass fail-closed delivery. A missing state
file in a usable directory is normal empty history, with no warning.
Read-only modes check writability without creating files. Corrupt/unsafe
state retains exit 2 and empty stdout. Warnings never include event/state
contents, destinations, secrets, or headers.

### Optional PR check (implemented in #10, extended in #36)

`hookroute event --check-pr` injects the CLI resolver into the existing lazy
core protocol. It runs only after all other selectors match a route requiring
`pr_open`, when the event's value is missing; an explicit event boolean wins.
At most one lookup runs per event. Without the flag there is no subprocess or
request. `status` never invokes a lookup.

**Provider selection (#36).** Routes accept an optional `pr_provider`
(`"github"` | `"bitbucket"`); any other value, including a non-string, is
rejected while parsing `routes.toml` exactly like other invalid route fields,
and the field is accepted nowhere else — never on the event. Omitted, the
provider is detected from the host of the event's `git_remote`: a
`bitbucket.org` host — HTTPS, `ssh://` or scp-like SSH, compared
case-insensitively, with or without a trailing `.git` or `/` — selects
Bitbucket Cloud; a missing remote or any other host keeps the `gh` path, so
GitHub events and events without `git_remote` are unchanged. A
`bitbucket.org` remote that does not yield exactly two valid path segments
is unknown, with no fallback to `gh`. `pr_provider = "bitbucket"` forces
Bitbucket Cloud and extracts `workspace/repo_slug` from scp-like, `ssh://`
or HTTPS remote paths, including custom SSH aliases, ignoring embedded
credentials; each segment must match `[A-Za-z0-9][A-Za-z0-9._-]{0,99}`
(rejecting `.`, `..`, empty or extra segments) and is percent-encoded into
the URL. `pr_provider = "github"` forces `gh` even on a `bitbucket.org`
host. The first route in file order that triggers the lookup provides the
`pr_provider`; later `pr_open` routes reuse the single result even when
their own `pr_provider` differs, and no second lookup runs.
`pr_provider = "bitbucket"` always means Bitbucket Cloud
(`https://api.bitbucket.org`), never Bitbucket Server / Data Center.

**Bitbucket Cloud request (#36).** The token is read only from
`$HOME/.config/hookroute/bitbucket-token` — never from `routes.toml` or an
environment variable — with the same safety rules as `secret_file`: regular,
non-symlink (`O_NOFOLLOW`), owned by the current user, no group or world
permission bits (normally `0600`), at most 4096 bytes of printable ASCII
33–126, one trailing newline tolerated. Unlike an unusable `secret_file`, a
missing or unusable token file is unknown (`pr_open_unknown`), never exit 2;
no Bitbucket lookup failure changes exit codes 0/2/3/4. The token is opened
only when a Bitbucket Cloud lookup is about to run: not without `--check-pr`,
not without a route that asks for `pr_open`, not when the event already has
the boolean, and not when the provider is `gh`. The branch is validated with
the current rule before the token is read. The request is
`GET https://api.bitbucket.org/2.0/repositories/{workspace}/{repo_slug}/pullrequests?pagelen=100&q=state%3D%22OPEN%22%20AND%20source.branch.name%3D%22<branch>%22`
with `Authorization: Bearer <token>` (never Basic auth) and
`Accept: application/json`, over HTTPS only, with a 10-second timeout, no
retries, a 2 MiB read bound, and redirects never followed (the
`Authorization` header must never reach another host). The open state lives
inside `q`; `state=OPEN` is not sent as a query parameter. Drafts stay
`state: "OPEN"` and count as open. Fork pull requests — a
`source.repository.full_name` different from the queried repository — do
not count; a branch match whose source repository cannot be determined is
unknown. An empty `values` list is `false`; an unvisited non-empty `next`
page is unknown. Every failure degrades to unknown without exceptions or
tracebacks, and the token, headers, URL, remote and response body are never
printed or logged. Minimum token scope: `read:pullrequest:bitbucket`.

Run `gh pr list --head <branch> --state open --json number --limit 1` as an
argument list, without a shell, in the existing event `workspace_path`.
Use the user's authenticated `gh` on `PATH`, inherited environment plus
`GH_PROMPT_DISABLED=1`, and a 10-second timeout. Run `gh` in its own process
group and kill that group on timeout, including descendants holding stdout open.
Validate the branch against
`[A-Za-z0-9._/@+-]+`, rejecting a leading `-`, before invoking anything.
`[]` means false; a nonempty list means true, including draft PRs.
Missing executable/directory, command failure (including expired login or rate
limits), timeout, invalid branch, or malformed/non-list JSON means unknown.
The existing `pr_open_unknown` reason applies when no other rule matches.
Never echo/log child stdout, stderr, or repository URLs. No direct GitHub API,
fork PR lookup, or `git` fallback.

This value is an instant snapshot, never persisted in send history or breaker
state. A PR opened later does not resend an already-sent tuple with the same
`head_sha` while dedupe retains it.

### Local send history (implemented in #3)

`hookroute/state.py` provides `StateStore(path=None)` and
`record_sent(event, route, now)` as a store method. `now` is injected
wall-clock time in seconds, not the event timestamp. The CLI calls
`record_sent` only after a 2xx delivery; recording and deciding are
separate operations, not an atomic send reservation.

Delivery is **at-least-once**, not exactly-once. After a 2xx, if `record_sent`
raises `StateError`, the CLI retries that write once with the same send
timestamp, never repeating the POST. If the retry succeeds, exit `0` and the
existing success JSON are unchanged. If both writes fail, exit `4`, with one
stdout decision object retaining `rule`, `would_send`, `reason: "sent"`,
`sent: true`, and `http_status`, plus `state_saved: false`. Stderr is
`{"error": "hookroute: could not write state file <path>"}`: only the state
path, never contents, tokens, headers, or exception details.
Decision-only and dry-run output do not gain a `state_saved` field.
All callers, including future adapters, must treat exit `4` as delivered
and **must not retry the send**. Repeated events while state is broken, or
callers ignoring exit `4`, can still cause duplicates. Other state/input
errors retain exit `2` with empty stdout; the retry is scoped only to
`record_sent` after a confirmed 2xx.

Secret exit codes are unchanged: an absent, empty, or invalid `secret_env`
value produces `reason: "secret_unavailable"`, `sent: false`, exit `0`,
empty stderr, no HTTP, and no state writes (fail-soft). An unusable
`secret_file` produces exit `2`, empty stdout, no HTTP or state writes,
and stderr `{"error": "hookroute: secret file <path> is unreadable or has unsafe permissions"}`
(fail-closed), with no contents or underlying exception details.
See the caller-agnostic [CLI exit-code table](../README.md#cli-exit-codes)
for exit `3` (`send_failed`) and caller retry guidance.

The JSON file defaults to `$XDG_STATE_HOME/hookroute/state.json` or
`~/.local/state/hookroute/state.json`; the CLI accepts `--state PATH`.
New containing directories use mode `0700`; state, sidecar lock, and
temporary files use `0600`, set at creation rather than chmod afterwards.
Group/world-accessible state files are refused; writes also refuse an
accessible containing directory or sidecar lock.
Each read-modify-write holds an advisory `fcntl.flock` on the sidecar,
then writes a same-directory temporary file and uses `os.replace`.
This store targets Linux/macOS; Windows is out of scope.

Persist only route name, repo, branch, head_sha, state, and send timestamp.
No URL, workspace path, terminal text, or secret belongs in the state.
SHA comparison is case-insensitive. Each write removes records aged
24 hours or more and retains at most the newest 1000 entries. Reads
ignore expired records but never prune the file.

After the first full route match and the `start_screen` check, evaluate
`deduped`, then `cooldown`, then `hourly_cap`; each means `would_send: false`, with no fallthrough
to later routes. Window boundaries are exclusive: a send exactly 300
seconds old no longer counts for a 300-second cooldown, and one exactly
3600 seconds old no longer counts toward the hourly cap.
Decision-only and dry-run modes read history without writing anything, including locks or
directories. Missing state means empty history. Corrupt, unreadable, or
unsafe state fails closed even if no rule matches: exit 2, empty stdout,
and stderr `{"error": "hookroute: state file <path> is corrupt or unreadable"}`.
The message identifies the failed state path, never file contents, tokens,
headers, or underlying exception details. Inspect that file privately and
repair it before retrying.

### Per-route circuit breaker and read-only status (implemented in #9)

The CLI evaluates send history before the breaker: `deduped`, `cooldown`,
`hourly_cap`, then `circuit_open`, without fallthrough. A network error,
timeout, or any non-2xx response (including `401`/`403`) increments the
route's consecutive failures; it never calls `record_sent`. A 2xx resets
the count, clears `open_until`, and records successful delivery normally.
Secret resolution failures do not count as failed sends.

At the threshold, persist `open_until = now + breaker_open_seconds`.
While `now < open_until`, no HTTP is allowed. At the boundary the route
is `half_open`: the next `--send` is one probe, serialized with other
sends on that route. A failed probe reopens immediately; success closes.
Discarded events are not queued or replayed: recovery must not create
a burst. Decision-only and `--dry-run` never write breaker state or send:
while open they report `circuit_open`; after expiry they report
`would_send: true` when history permits.

`hookroute status [--routes PATH] [--state PATH]` returns a JSON array
for configured routes, containing only `route`, `state` (`closed`, `open`,
`half_open`), `consecutive_failures`, `open_until`, `last_failure_time`,
and `last_sent_time`. Timestamps are wall-clock seconds or `null`.
It does not read secrets or print URLs, headers, secrets, or paths.
State errors follow #3: exit 2, empty stdout, an error naming only the
failed state path and never contents or underlying exception details.
Both history and breaker state are validated even without a matching route.
Missing state means a closed circuit. `status` creates/changes no files,
directories, or locks.

`hookroute/breaker.py` stores only route identifiers and these four
breaker fields in `<state path>.breaker`, not in send-history records.
It survives process restarts, with `0700` directories and `0600` state,
temporary, and lock files set at creation, atomic same-directory
`os.replace`, and `fcntl.flock`. The per-route guard spans the send and
result, rechecking state after lock acquisition; a separate short write
lock prevents lost updates across routes. Time is injected.
Last-send time starts with breaker tracking; existing history is unchanged.
Opening/reopening emits one stderr JSON line with only route name,
failure count, and `open_until`; never URL, token, headers, or body.

### Orca plugin

Implemented in `adapters/orca/`, plain JavaScript ESM without a build or npm
dependencies. The plugin root is `adapters/orca/`; manifest v2 lives at
`adapters/orca/orca-plugin.json`, with `main: "main.mjs"` relative to that root.
Orca rejects symlinks in plugin content, so the repository's guidance symlinks
stay outside the plugin root, unchanged. Runtime imports and files stay inside
that folder; Python's CLI is invoked only as an external executable via the
worker's PATH or a configured absolute path.
Its version equals `hookroute.__version__`. The install identity would be
`crisesarmiento.hookroute` (`id`: `hookroute`, no `publisher`); a development
folder is `local.hookroute`. Publication remains out of scope.

The default export is `async activate(orca)`, with `async deactivate()` for
cleanup. The worker subscribes to `agent.status.changed`, translates the event,
and invokes the CLI, the **only** routing, dedupe, secret-resolution and POST
engine. It requests exactly `agent:read`, `workspace:read`, `terminal:read`,
and `settings:own`. Do not request `secrets:own` or `storage:own`, nor put a token
or `Authorization` value in settings. No hooks, commands or panels.

| Setting | Type | Default |
| --- | --- | --- |
| `routes_path` | string | `~/.config/hookroute/routes.toml` |
| `hookroute_bin` | string | `hookroute` |
| `state_path` | string | empty |
| `dry_run` | boolean | `true` |
| `settle_ms` | integer ≥0 | `3000` |

Settings are read for every event, invalid values fall back with a log, and `~/`
is expanded. Route/state paths must be absolute POSIX paths without `..`.
The executable is resolved only by the worker's PATH, an absolute path or `~/`,
with a single `--version` probe at activation; Python 3.11+ must be available.
Missing/permission-denied binary setup logs only once per activation.
Activation also logs the expanded state path, or the CLI default
`$HOME/.local/state/hookroute/state.json`. The worker does not inherit
`XDG_STATE_HOME`, shell-rc variables or tokens. Use mode-`0600` route
`secret_file`, not `secret_env`; the worker never opens it. An explicit
`state_path` is passed as `--state`. If a terminal CLI and the worker use
different state files, **dedupe does not cross between them**.

The argv is `event --dry-run --check-pr --routes <absolute-path>` with optional
`--state <absolute-path>`; `dry_run=false` replaces `--dry-run` with `--send`.
JSON goes through stdin only, with `execFile`, argument arrays, no shell or
extra environment. Dry-run safely coexists with another notification setup.
Orca cutover and rollback are documented in [INSTALL.md](INSTALL.md).

Workspace lookup tries `workspaceListId`, then `workspaceId`. Skip absent
workspaces, non-local `hostId` (except `local`/null), non-absolute POSIX paths or
null branches. After the settle delay, `agents.list` checks `terminalId` against
the event state; a changed state logs `flap` and drops the event. It first tries
`workspaceListId ?? workspaceId`, then the other once if rejected. Both failing
means no guard, with a log. An unknown terminal logs `flap_check_unknown` and
continues; missing `terminalId` skips guard and tail with a log. `paneKey` is
never passed to `terminal.read`. The guard is best-effort: stopping a worker can
lose pending events, so persistent dedupe belongs exclusively to the CLI.

Create worktrees used with the plugin via Orca (`orca-ide worktree create` or
the Orca UI). `workspace.list` omits external worktrees when the repository has
`externalWorktreeVisibility: hide`; such events are skipped with the log
`workspace not found; skipped (may be an external worktree hidden by externalWorktreeVisibility: hide)`.
If worktrees are created outside Orca, set `externalWorktreeVisibility: show`
for that repository. `hookroute --version` prints bare semver (`0.1.0`); the
version probe accepts it or `hookroute <semver>`, and logs
`hookroute version probe failed` for anything else.

Canonical fields and sources (no extra keys):

- `repo`: origin's last two path segments, without `.git` (HTTPS, scp-like SSH,
  `ssh://`); fallback to workspace `project`. Final format must be exactly
  `owner/name`, or skip with `repo is not owner/name; skipped`.
- `workspace`: workspace `name`; `workspace_path`: workspace `path`;
  `branch`: workspace non-null `branch`.
- `state`: top-level native state, all four forwarded without a state filter;
  `mainAgent` and outcome are not consulted.
- `timestamp`: native `receivedAt` milliseconds, `toISOString()`.
- Optional `head_sha`: `git rev-parse HEAD`, only 40/64 hex; optional
  `git_remote`: `git remote get-url origin`, omitted on failure.
  Git uses workspace cwd, no shell, and a 5-second timeout.
- Optional `tail`: only for `done` with `terminalId`, up to 200 lines from
  `terminal.read`, joined by newlines. No `pr_open`: the CLI resolves it.

The CLI timeout is 225 seconds: floor of
`3 * 2 * 30 + 30 + 10.4 + 5` seconds. Three lock waits
(`state.py LOCK_TIMEOUT_SECONDS = 2 * core.py MAX_SEND_TIMEOUT_SECONDS`),
POST, and PR lookup/cleanup (`pr_resolver.py`) total 220.4 seconds before
margin. The `gh` and Bitbucket Cloud lookups share that single 10-second
budget; only one provider lookup runs per event. A test reads those Python
constants to catch budget drift.
Timeout kills child/group, logs failure, and never retries (POST may have
occurred). Exit 0 logs the decision; 2 logs invalid input/state; 3 logs
`send_failed, no retry`; 4 logs a WARNING, `sent but state not saved: DO NOT retry`.
Other exits log `unexpected exit N`. No path retries delivery.

FIFO concurrency is one active event/CLI plus at most 20 pending events;
overflow discards oldest pending and logs `queue_full`. Deactivation disposes
the listener, cancels settle timers, empties the queue, aborts host calls and
kills active CLI/git children and their groups. Every host/spawn failure is
contained so later events can run. Logs allow only typed decision fields
(`rule`, `would_send`, `reason`, `sent`, `http_status`, `state_saved`), exit
classification and one bounded structured stderr diagnostic (`error`, `warning`
or `circuit_open` as sole key), dropped entirely if it contains a URL or a
header marker (`Authorization`, `Proxy-Authorization`, `Bearer`, `Cookie`,
`header`/`headers`). No events, raw output, tails, destinations,
headers or tokens.

`node --test 'adapters/orca/*.test.mjs'` and `orca-ide plugin test adapters/orca` run mocked-host and
loopback-only real-CLI integration tests; `verify` also validates the manifest
when the Orca CLI is available. `orca-ide plugin dev load adapters/orca` changes Orca config
and requires Cristian's explicit approval before it is run. Only he approves
access and configures example routes in Settings; never approve on his behalf.
Real-host workspace ID acceptance, project fallback and native payload shape
remain manual evidence gates, not conclusions from mocks.

Official references:

- [Writing an Orca plugin](https://github.com/stablyai/orca/blob/main/docs/reference/plugin-authoring.md)
- [Manifest v2](https://github.com/stablyai/orca/blob/main/docs/reference/plugin-manifest.md)
- [Host API 1](https://github.com/stablyai/orca/blob/main/docs/reference/plugin-host-api.md)
- Official example: `examples/plugins/hello-worker-panel` in
  [stablyai/orca](https://github.com/stablyai/orca)
- Schema: `https://raw.githubusercontent.com/stablyai/orca/main/docs/schemas/plugins/orca-plugin.v2.schema.json`

Verified minimum for the MVP:

| Item | Requirement |
| --- | --- |
| Manifest | `manifestVersion: 2`, `execution: "trusted-worker"`, `id`, `name`, `version`, `engines.orca`, `pluginApi: 1`, `main`, `contributes`, `capabilities` |
| `main` | `.js` / `.mjs`, or `.ts` / `.mts` (TypeScript needs `engines.orca` `>=1.4.246`) |
| `contributes.events` | `[{ "on": "agent.status.changed" }]` |
| `contributes.settings` | Routes file path, hookroute binary, optional state path, dry-run flag, settle delay (no secrets) |
| Capabilities | `agent:read`, `workspace:read`, `terminal:read`, `settings:own` — and no more for the MVP |
| Worker API | Default export `activate(orca)`; `deactivate()` disposes listener, timers and children |
| Event payload | `state` is `working` \| `blocked` \| `waiting` \| `done`; `terminalId` is optional; `paneKey` is **not** (yet) a terminal id accepted by `terminal.sendText` or `terminal.read` |

Do not request `terminal:send`, `agent:launch`, or `workspace:write` in the
MVP. Do not use `contributes.hooks` for routing; hooks intercept actions,
events report status. `contributes.skills` is reserved by Orca and must stay
empty.

Minimum `engines.orca` is `>=1.4.260` for `agents.list({ workspaceId })`
(host API 1.10), covering 1.7 `workspaceListId`, 1.3 `workspace.list` /
`terminal.read`, manifest v2 (1.4.245) and omitted publisher (1.4.246).
Validate/inspect with `orca-ide plugin validate adapters/orca`, `orca-ide plugin inspect adapters/orca`;
development loading requires approval as above. In an Orca-managed session,
use its supplied CLI executable.
There is no separate “create an Orca plugin” skill in cstack; use those
commands and the docs above.

**Official gaps** (do not invent; record evidence in the issue):

- Exact worker idle timeout is undocumented; persist send state in the
  CLI's `0600` state file, not in the worker process.
- If `terminalId` is missing from an event, do not guess; skip the
  start-screen filter and say so in the log.
- `pr_open` is a local check, not an Orca API.

### OpenCode adapter

`adapters/opencode/` is a local V2 server plugin targeting OpenCode v2.6.7.
Load the directory from a checkout via `plugins` in `opencode.json(c)`.
`Plugin.define` uses the SDK provided by OpenCode; no npm install, publish,
TUI plugin or RPC is needed. The server subscribes via `ctx.event.subscribe`
and aborts on unload. Unexpected stream termination logs an error.

| OpenCode event | Canonical state |
| --- | --- |
| `session.execution.started` | `working` |
| `session.execution.succeeded` | `done` |
| `session.execution.failed` | `blocked` (no error payload forwarded or logged) |
| `session.execution.interrupted` | none |
| `permission.asked`, `form.created` | `waiting` |

Only roots emit. `ctx.session.get` identifies a root by absence of `parentID`
(including forks); a child execution never emits. A child interaction resolves
its ancestor chain and uses the root's session data. If more than one OpenCode
location inherits the config, only the root's own location instance emits.
A form with owner `global` is ignored. Lookup failure logs a generic error
and skips emission.
`done` and `waiting` wait `settle_ms`: a new execution cancels pending `done`
for that root, a permission reply cancels its pending `waiting`, and a form
reply or cancellation cancels that form's pending `waiting`. `working` and
`blocked` do not wait. Other events are ignored; `ORCA_PANE_KEY` is not used.

Use the root session's `location.directory` and normalize it to the Git
worktree root with Git. Missing directory, non-Git checkout, or detached HEAD
is skipped. `workspace` is the worktree directory name; `branch` and
`head_sha` come from Git. The origin remote is passed through unchanged
and the repository identity uses the same `owner/name` parser as Orca.
If no such identity is available, skip. The timestamp is the native event's
creation time. There is no `tail` or `pr_open` on the canonical event; the
start-screen filter is a no-op.

| Option | Type | Default |
| --- | --- | --- |
| `routes_path` | absolute path or `~/` path | `~/.config/hookroute/routes.toml` |
| `hookroute_bin` | executable on PATH, absolute path or `~/` path | `hookroute` |
| `state_path` | absolute path, `~/` path or empty | empty (CLI default) |
| `dry_run` | boolean | `true` |
| `settle_ms` | nonnegative integer | `4000` |

Options are read at activation. Invalid values fall back to their default.
Invoke `hookroute event --dry-run --check-pr --routes PATH`, adding `--state PATH`
if configured. `dry_run=false` replaces `--dry-run` with `--send`. The adapter
uses stdin for the event, reports only sanitized decision JSON and generic
diagnostics, and never retries. The CLI handles routing, dedupe, secrets and
POSTs. To dedupe across Orca and OpenCode, configure the same `routes_path`
and explicit `state_path`; the two hosts can resolve the CLI default
differently. Match shared routes by `repo`, `folder` or `git_remote`,
not `workspace`, so both adapters reach the same
`(route, repo, branch, head_sha, state)` key. Orca's `workspace` is the
workspace name; OpenCode's is the worktree directory name. Compare both
adapters' decisions on the same Orca session before OpenCode real delivery;
see [INSTALL.md](INSTALL.md).

Docs: [Building plugins](https://opencode.ai/docs/build/plugins),
[Server plugins](https://opencode.ai/docs/build/plugins/server),
[Configure plugins](https://opencode.ai/docs/plugins/).

## Publishing (later)

Not part of the functional MVP. Requires an explicit maintainer ok.

**Orca** has an official community directory:
[orca.dev/plugins](https://orca.dev/plugins). Steps:
[Add your plugin](https://orca.dev/plugins/add) and the
[listing policy](https://github.com/stablyai/orca/blob/main/docs/reference/plugin-listing-policy.md).

1. Public GitHub repository with manifest v2 at
   `adapters/orca/orca-plugin.json`, plus a license.
2. `orca-ide plugin validate adapters/orca` is green.
3. Annotated tag `vX.Y.Z` on the commit whose manifest `version` matches,
   then push the tag.
4. GitHub topic `orca-plugin`.
5. Status page: `https://orca.dev/plugins/crisesarmiento/hookroute`.

The automatic directory flow requires a repository-root manifest, which this
plugin deliberately does not provide. A separate Orca *catalog*
(`orca-catalog.json`) can pin `adapters/orca` via `source.path`; choosing a
publication path is deferred and requires a separate maintainer decision.

**OpenCode** has no official plugin marketplace or submission form in the
public docs. The documented path is `npm publish` of a package that exports
the plugin, then `opencode plugin add <package>@<version>` or a `plugins`
entry in `opencode.json(c)`. Git specs (`github:crisesarmiento/hookroute`)
also work. The MVP uses a local load only.

## Implementation slices

1. **Core + CLI `--dry-run`.** Parse `routes.toml`, match, print the
   decision, no HTTP. Unit tests. Introduce the first `verify` command
   (test runner).
2. **Dedupe, cooldown, hourly cap, persistence (#3).** File mode `0600`
   for the CLI state store, shared by every adapter. Tests for the tuple,
   cooldown, cap, and secret-free state.
   HTTP and circuit breaking follow in separate issues.
3. **Orca plugin (implemented).** Manifest in `adapters/orca/`, default `activate`, `deactivate`,
   events, settings (no secrets), bounded FIFO and CLI-only delivery.
   Offline validation, mocked-host tests and real-CLI loopback dedupe tests;
   approved real-host development evidence is a separate manual gate.
4. **OpenCode adapter (#5).** Map execution and interaction events into the
   same CLI. OpenCode does not supply `tail`, so the start-screen filter is
   a no-op for it. Install, cutover, and troubleshooting are in
   [INSTALL.md](INSTALL.md). OpenCode real send stays off until both
   adapters' logs are compared on one Orca session and the maintainer
   approves.

An Orca routes panel, npm publish, and the `orca-plugin` topic are out of
scope until a later decision.
