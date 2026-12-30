# Route reference

[`examples/routes.generic.toml`](../examples/routes.generic.toml) shows the
attention-only default (decision D1): one `needs-attention` route for a
waiting or blocked branch. It does not route `done`.
All destinations are placeholders. Secret file paths are placeholders too:
dry-run never reads them. Do not enable `--send` against these fixtures.

## Shared selectors across adapters

Orca and OpenCode can share one `routes.toml` and one explicit state file.
Dedupe uses `(route, repo, branch, head_sha, state)`, so both adapters must
select the same route name for the same work. Match shared routes by `repo`,
`folder`, or `git_remote`, not `workspace`: Orca sets `workspace` to the
workspace name, and OpenCode sets it to the Git worktree directory name.
Install and cutover: [INSTALL.md](INSTALL.md).

## Orca adapter selectors

The plugin root is `adapters/orca/`, with manifest
`adapters/orca/orca-plugin.json` and relative entry `main.mjs`; this excludes
the repository guidance symlinks, which Orca rejects in plugin content.

The implemented Orca worker sends `repo` as **`owner/name`**: the last two path
segments of origin (HTTPS, scp-like SSH or `ssh://`), without `.git`, falling back
to the workspace `project` only if that already has exactly two nonempty segments.
An invalid final repo is skipped, never given an invented owner. Use that format
in Orca `repo = "..."` rules, or select by `git_remote` / `folder`.
Standalone fixtures retain their explicit `project-a` / `project-b` values and
are not ready-to-match Orca selectors.

For attention-only Orca routing, use `states = ["waiting", "blocked"]`.
The worker forwards all four states; only routes filter them. The generic
example follows that attention-only default (decision D1) and does not
include `done`. No example distinguishes success from failed `done`.
The worker does not inspect `mainAgent.outcome`.

## Route fields

Use a TOML `[[routes]]` array, with no other top-level fields. The table
below lists every accepted route field. Unknown fields, missing required
fields, duplicate names, and duplicate states are rejected. An empty routes
array is allowed. Optional fields can be omitted; TOML has no null literal.

| Field | Type | Default | Validation / meaning |
| --- | --- | --- | --- |
| `name` | string | Required | Unique in the file; matches `[a-z][a-z0-9_-]{0,31}`. Public identifier included in decisions and payloads. |
| `states` | array of strings | Required | Nonempty, without duplicates; values are `working`, `blocked`, `waiting`, `done`. |
| `url` | string | Required | HTTP(S) URL with a host, without credentials, query, or fragment. Valid DNS-style host or bracketed IPv6 and optional port 1–65535; valid percent escapes only. No whitespace or characters outside the URL character allowlist described below. HTTP with a configured secret requires a loopback IP or `localhost`. Use HTTPS and keep paths secret-free. |
| `folder` | string | Omitted (no constraint) | Absolute POSIX path, not starting with `//`, with no `..` path segment. Matches the event workspace path at this folder or below it, by path segment. |
| `git_remote` | string | Omitted (no constraint) | Nonempty printable text with no leading/trailing whitespace; exact, case-sensitive match. No SSH/HTTPS normalization. |
| `repo` | string | Omitted (no constraint) | Nonempty printable text with no leading/trailing whitespace; exact, case-sensitive match. |
| `workspace` | string | Omitted (no constraint) | Nonempty printable text with no leading/trailing whitespace; exact, case-sensitive match against the workspace name, not its path. |
| `pr_open` | boolean | Omitted (no constraint) | Only `true` or `false`; requires a known matching boolean. |
| `pr_provider` | string | Omitted (host detection) | Only `"github"` or `"bitbucket"`; any other value, including a non-string, is rejected. Chooses the `--check-pr` lookup provider when this route triggers the lookup: `"github"` runs the `gh` path; `"bitbucket"` queries Bitbucket Cloud, extracting `workspace/repo_slug` from scp-like, `ssh://` or HTTPS remotes, including SSH aliases. Omitted: detect from the host of the event's `git_remote` — `bitbucket.org`, compared case-insensitively, means Bitbucket Cloud; a missing remote or any other host keeps `gh`. The Bitbucket token is not a route secret and never belongs in `routes.toml`; see [PR lookup providers](#pr-lookup-providers). |
| `cooldown_seconds` | integer | `300` | At least 0; 0 disables cooldown. Applies across all repos and branches of the route. |
| `max_per_branch_hour` | integer | `6` | At least 1; rolling 3600-second limit per `(route, repo, branch)`. |
| `secret_file` | string | Omitted (no file source) | Absolute POSIX path, not starting with `//`, with no `..` path segment. Mutually exclusive with `secret_env`; see runtime checks below. |
| `secret_env` | string | Omitted (no environment source) | Variable name matching `[A-Z_][A-Z0-9_]*`, not its value. Mutually exclusive with `secret_file`. |
| `secret_header` | string | `"Authorization"` | Nonempty HTTP token name using letters, digits, or the punctuation listed below; transport header names are forbidden case-insensitively. Only used when a secret is supplied. |
| `timeout_seconds` | integer | `10` | From 1 through 30, inclusive; HTTP timeout in seconds. |
| `breaker_failures` | integer | `3` | At least 1; consecutive failed HTTP sends before opening the route's circuit. |
| `breaker_open_seconds` | integer | `600` | At least 1; how long the route's circuit stays open after opening/reopening. |

All integer fields reject booleans and floats. Path fields must also be
nonempty printable text without leading/trailing whitespace. Path matching
is lexical: redundant separators and `.` segments are normalized for folder
matching; symlinks are not resolved and no filesystem lookup is needed.

The URL character allowlist is ASCII letters, digits, and
`` : / . % @ ! [ ] $ & ' ( ) * + , ; = _ ~ - ``. Percent signs must introduce
two hexadecimal digits. Host labels start/end with an ASCII letter or digit,
may contain interior hyphens, and are at most 63 characters; a trailing dot
is permitted. IPv6 addresses must be bracketed. Credentials are not allowed
even though `@` may occur in the path. The parser cannot tell whether a
syntactically valid path contains a secret: never put secrets there.

Header token punctuation is `` ! # $ % & ' * + . ^ _ ` | ~ - ``.
Forbidden secret header names are `Host`, `Content-Type`, `Content-Length`,
`User-Agent`, `Connection`, `Transfer-Encoding`, and `Proxy-Authorization`,
regardless of case.

### Secret resolution at send time

Neither parsing nor `--dry-run` resolves secrets. An eligible `--send`
requires a secret file to be a regular, non-symlink file owned by the current
user, with no group/world permission bits (normally mode `0600`), and at most
4096 bytes. Its contents must be ASCII; one final newline is removed.
Both sources require a nonempty value made only of ASCII characters 33–126
(no whitespace or controls). Never commit such values.

An unset, empty, or invalid environment value yields `secret_unavailable`,
exit 0, no HTTP, and no state writes. An unusable file instead fails closed
with exit 2 and no decision on stdout, HTTP, or state writes; the error
identifies only the path, not contents or underlying exception details.
Without either source no authentication header is added.
See [the payload reference](PAYLOAD.md) for header formatting.

### PR lookup providers

The optional `--check-pr` lookup resolves a missing event `pr_open` through
`gh` or the Bitbucket Cloud REST API. It runs at most once per event,
lazily, only after a route matched every other selector and requires
`pr_open`, and only when the event does not already carry the boolean. The
first such route in file order chooses the provider from its `pr_provider`;
later `pr_open` routes reuse that single result, even when their own
`pr_provider` differs, and no second lookup runs.

With `pr_provider` omitted, the provider is detected from the host of the
event's `git_remote`: a `bitbucket.org` host (HTTPS, `ssh://` or scp-like
SSH, compared case-insensitively, with or without a trailing `.git` or `/`)
selects Bitbucket Cloud; a missing remote or any other host keeps the `gh`
path, so GitHub events and events without `git_remote` are unchanged.
`git_remote` as a route selector stays an exact, case-sensitive match.

`pr_provider = "bitbucket"` extracts `workspace/repo_slug` from the remote
path even when the host is a custom SSH alias: scp-like
(`user@alias:workspace/repo`), SSH URL
(`ssh://[user@]alias[:port]/workspace/repo`), and HTTPS
(`https://[user[:secret]@]host/workspace/repo`) forms, ignoring embedded
credentials. Exactly two valid segments are required; a missing remote or
any other shape is unknown with no request made. `pr_provider = "bitbucket"`
always means Bitbucket Cloud (`https://api.bitbucket.org`), never Bitbucket
Server / Data Center. `pr_provider = "github"` runs `gh` even on a
`bitbucket.org` host.

The Bitbucket token is not a route secret: it never appears in `routes.toml`
and is read only from the fixed user-level file
`$HOME/.config/hookroute/bitbucket-token`, with the same safety checks as
`secret_file` (regular, non-symlink file owned by the current user, no
group/world permission bits — normally `0600` — at most 4096 bytes of
printable ASCII 33–126, one trailing newline tolerated). A missing or
unusable token degrades the lookup to unknown (`pr_open_unknown`); unlike an
unusable `secret_file` it is never exit 2, and no lookup failure changes an
exit code. The request uses `Authorization: Bearer <token>` (never Basic
auth) over HTTPS to `api.bitbucket.org` only, with a 10-second timeout, no
retries, and redirects never followed. Draft pull requests count as open;
pull requests whose `source.repository.full_name` differs from the queried
repository are forks and do not count. Every failure degrades to unknown.

## Matching and ordering

At least one of `folder`, `git_remote`, `repo`, or `workspace` is required.
Selectors within one rule combine with **AND**, along with the state and
optional PR condition. Routes are evaluated in file order: **first complete
match wins**. The generic example has a single route; with several routes,
order still forms part of the routing contract.

An unknown event `pr_open` (missing or null) matches neither `true` nor
`false`. Without `--check-pr`, no lookup runs. With it, the CLI may lazily
resolve an unknown value once, only after all other selectors match a rule
requiring PR status; the first such rule in file order provides the
`pr_provider`, as described under [PR lookup providers](#pr-lookup-providers).
An explicit event boolean wins. A failed lookup leaves
the value unknown; later routes can still match.

After a complete match, start-screen filtering, history suppression, and the breaker
do **not** fall through to a later rule. The precedence is `start_screen` (only
for `done` with recognized optional `tail` text), `deduped`, `cooldown`,
`hourly_cap`, then `circuit_open`. Timers use current wall-clock time, not
the event timestamp. A cooldown or hourly window excludes a send exactly
at its age boundary.

## Decision reasons

`would_send` describes eligibility, not whether delivery happened. Dry-run
reads history and breaker state but never sends, resolves secrets, or writes
files, directories, or locks. Missing state means empty history; unsafe or
corrupt state fails closed even if no rule matches.

| Reason | Meaning |
| --- | --- |
| `rule_matched` | First complete match is eligible; decision-only and dry-run stop here without sending. |
| `no_rule_matched` | No complete match and no otherwise matching PR-constrained rule with unknown PR status. Rule is null. |
| `pr_open_unknown` | No complete match, but at least one rule matched the other selectors and required an unknown PR status. Rule is null. |
| `start_screen` | A `done` event's optional `tail` is a recognized agent start screen with no reply or question. Retains the first complete matching rule, sets `would_send: false`, and runs before history and the breaker, without fallthrough. Missing/empty/unknown text and other states are not filtered. |
| `deduped` | Same `(route, repo, branch, head_sha, state)` already sent in retained history. SHA comparison is case-insensitive; missing SHA does not dedupe. History expires at 24 hours and is bounded to the newest 1000 entries on writes. No fallthrough. |
| `cooldown` | A successful send on this route is still inside its cooldown window. No fallthrough. |
| `hourly_cap` | The route/repo/branch has reached its successful-send limit in the rolling hour. No fallthrough. |
| `circuit_open` | Route circuit is open after consecutive HTTP failures; no HTTP and no fallthrough. |
| `secret_unavailable` | Eligible `--send` has an absent/empty/invalid environment secret; no HTTP, exit 0. An unusable secret file is an input error instead. |
| `sent` | `--send` received a 2xx response. If persistence is incomplete, output additionally has `state_saved: false`, exit 4; do not retry the send. |
| `send_failed` | `--send` encountered a non-2xx response or transport failure; exit 3. Counts toward the breaker, not successful-send history. |

For the exact delivery body and receiver expectations, see [PAYLOAD.md](PAYLOAD.md).
