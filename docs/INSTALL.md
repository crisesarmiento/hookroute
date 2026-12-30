# Install and daily use

Installation, daily checks, cutover, and troubleshooting for hookroute.
The CLI is the only process that decides, stores state, resolves secrets, and
POSTs. The Orca plugin and the OpenCode adapter only translate native events
and invoke that CLI. hookroute has no daemon.

Generic wording only: destinations are **webhook receivers**. Example hosts
use `.invalid`. Do not put tokens, receiver URLs with credentials, or private
paths in versioned files, issues, or logs.

See also: [README](../README.md), [route reference](ROUTES.md),
[payload](PAYLOAD.md), [MVP contract](SPEC.md).

## Prerequisites

- Python **3.11+** on `PATH`. The Orca worker inherits `PATH` and does not
  read shell rc files. Put `hookroute` on that same `PATH`, or set
  `hookroute_bin` to an absolute path or a `~/` path.
- Optional: `gh` logged in (`gh auth status`) when a route uses
  `pr_open` and the `--check-pr` lookup uses the GitHub provider. Bitbucket
  Cloud lookup reads `$HOME/.config/hookroute/bitbucket-token` instead; see
  [ROUTES.md](ROUTES.md#pr-lookup-providers).
- Node is required only to run adapter tests
  (`node --test 'adapters/orca/*.test.mjs'` and
  `node --test 'adapters/opencode/*.test.mjs'`). Loading either adapter does
  not need a separate Node install beyond the host that already runs it.
- Orca **>=1.4.260** for the Orca plugin. OpenCode **v2.6.7** for the
  OpenCode adapter.

No Orca or OpenCode install is required to use the CLI on its own.

## Where files live

| File | Default location | Notes |
| --- | --- | --- |
| Routes | `~/.config/hookroute/routes.toml` | Versionable rules. Destinations stay secret-free. |
| Route secret | a mode-`0600` file under `~/.config/hookroute/` | Named by the route's `secret_file`. Never commit the value. |
| Bitbucket token | `~/.config/hookroute/bitbucket-token` | Same permission rules as `secret_file`. Used only for a Bitbucket Cloud `--check-pr` lookup. |
| Send history | `$XDG_STATE_HOME/hookroute/state.json`, else `~/.local/state/hookroute/state.json` | Override with `--state` or adapter `state_path`. |
| Breaker state | `<state path>.breaker` | Sibling of the send-history file. |

The CLI default state path honors `XDG_STATE_HOME`. The Orca worker does
**not** inherit `XDG_STATE_HOME`, shell-rc variables, or tokens. With an empty
Orca `state_path`, the CLI inside that worker uses
`$HOME/.local/state/hookroute/state.json`. OpenCode and a terminal CLI can
also resolve the default differently. To share dedupe, set the **same**
explicit `state_path` on every adapter and pass the same `--state` to any
manual CLI call.

Create the config directory privately, then install a routes file. Replace
the example destinations with your own `.invalid` placeholders until you
are ready to point at a real webhook receiver:

```sh
mkdir -p -m 700 "$HOME/.config/hookroute"
# Copy a routes file you control; keep destinations secret-free.
# Example placeholders live in examples/routes.generic.toml.
```

Write each secret to a regular file owned by the current user, with no
group or world permission bits:

```sh
# After writing the file privately (never echo the value into logs):
chmod 600 "$HOME/.config/hookroute/receiver.secret"
stat -c "%a %n" "$HOME/.config/hookroute/"*.secret
```

The `stat` line must show `600`. An unusable `secret_file` fails closed
(exit `2`) and reports only the path.

## CLI install

From a checkout, `./bin/hookroute` needs no install. Optional install from a
maintainer-published Git tag is in the [README](../README.md#install).
`vX.Y.Z` there is a placeholder, not a claim that a release already exists.

```sh
./bin/hookroute --help
./bin/hookroute --version
```

## Checking `hookroute status`

`status` is read-only. It prints one JSON object per configured route:
`route`, `state` (`closed`, `open`, `half_open`), `consecutive_failures`,
`open_until`, `last_sent_time`, and `last_failure_time`. Times are
wall-clock seconds or `null`. Output never contains destinations, secrets,
headers, or file paths.

```sh
./bin/hookroute status --routes "$HOME/.config/hookroute/routes.toml" \
  --state "$HOME/.local/state/hookroute/state.json"
```

Use the same `--state` path the adapters use. Corrupt or unsafe history or
breaker state exits `2` and names only the failed state path.

## Shared routes and cross-adapter dedupe

Dedupe keys a successful send as `(route, repo, branch, head_sha, state)`.
The route **name** is part of that key. Both adapters must therefore select
the **same** route for the same Git work.

Orca sets `workspace` to the Orca workspace **name**. OpenCode sets
`workspace` to the Git worktree **directory name**. Those strings often
differ, so a shared route that filters on `workspace` can match in one host
and miss in the other. The two adapters would then record different route
names, and the second send would not be treated as a duplicate.

Match shared routes by `repo`, `folder`, or `git_remote`, not `workspace`.
Both adapters emit `repo` as `owner/name` through the same parser, pass
`git_remote` from `origin`, and set `workspace_path` to the worktree path
(`folder` matches that path). Configure the same `routes_path` and the same
explicit `state_path` on both adapters.

A `workspace` selector remains valid for a route used by only one host.

## Orca plugin

The plugin root is `adapters/orca/` (manifest `adapters/orca/orca-plugin.json`,
entry `main.mjs`). Orca rejects symlinks in plugin content. On Linux the
Orca CLI is often `orca-ide`; public docs use `orca`. Use whichever
executable the session provides.

Development load **changes Orca configuration** and needs the maintainer's
explicit approval. An agent must not pass an approval flag or change Orca
settings on the maintainer's behalf.

```sh
orca plugin validate adapters/orca
orca plugin inspect adapters/orca
# Maintainer only, after explicit approval:
# orca plugin dev load adapters/orca
orca plugin list
orca plugin logs local.hookroute
```

A development folder identity is `local.hookroute`. Inspect only sanitized
log lines: exit classification and allowlisted decision keys (`rule`,
`would_send`, `reason`, `sent`, `http_status`, `state_saved`). Logs never
include the native event, terminal tail, destinations, headers, or tokens.

### Orca settings

Settings are read on every event. Invalid types or paths fall back to
defaults with a log that names the setting, never its value. `~/` expands
to the worker's home. Routes and explicit state paths must be absolute
POSIX paths without `..`.

| Setting | Type | Default |
| --- | --- | --- |
| `routes_path` | string | `~/.config/hookroute/routes.toml` |
| `hookroute_bin` | string | `hookroute` |
| `state_path` | string | empty (CLI default) |
| `dry_run` | boolean | `true` |
| `settle_ms` | integer, ≥0 | `3000` |

`dry_run` defaults to `true`. While it stays true, the plugin invokes
`hookroute event --dry-run --check-pr` and does not POST. Set `dry_run` to
`false` only after the cutover checklist below; that replaces `--dry-run`
with `--send`. Use route `secret_file` (mode `0600`), not `secret_env`: the
worker never opens the secret file.

All four native states (`working`, `blocked`, `waiting`, `done`) are
forwarded unchanged. Routes, not the worker, select states.

Create worktrees used with the plugin via Orca. If worktrees are created
outside Orca, set `externalWorktreeVisibility: show` for that repository;
otherwise `workspace.list` can omit them and the worker logs
`workspace not found; skipped (may be an external worktree hidden by externalWorktreeVisibility: hide)`.

## OpenCode adapter

`adapters/opencode/` is a local V2 server plugin (`Plugin.define`,
`setup(ctx)`, `ctx.event.subscribe`). There is no npm install. The host
supplies `@opencode/plugin`. Target OpenCode **v2.6.7**.

### Local load path

Load the checkout directory. Relative paths in `plugins` resolve from the
config file that contains the entry. Configured local paths must be
directories.

Documented load paths (OpenCode):

1. **`plugins` in `opencode.json(c)`** — required when you need `options`.
   Point `package` at the checkout directory
   (`/path/to/hookroute/adapters/opencode`).
2. **`.opencode/plugins/`** in the project — OpenCode discovers immediate
   plugin package directories there. A directory with `package.json` `name`
   and `exports` loads through them; `adapters/opencode` has both.
3. **`~/.config/opencode/plugins/`** — the same discovery layout for global
   plugins.

A `plugins/` directory beside a project-root `opencode.json(c)` is **not**
discovered automatically. Prefer the `plugins` object form so `options` are
set. Discovery without `options` uses the defaults below.

Replace the example paths. Keep the rest of the project's OpenCode config:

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

`opencode plugin list` from the target project shows whether the local
plugin loaded. Leave `dry_run` true until the OpenCode cutover gate below.

### OpenCode options

Options are read once at activation (a config change reloads the plugin).
Invalid values fall back to defaults with a log that names the option,
never its value. Unknown keys are ignored. `~/` is expanded. `routes_path`
and a nonempty `state_path` must be absolute POSIX paths or `~/` paths
without `..`. `hookroute_bin` is an executable on `PATH`, an absolute path,
or a `~/` path.

| Option | Type | Default |
| --- | --- | --- |
| `routes_path` | absolute path or `~/` path | `~/.config/hookroute/routes.toml` |
| `hookroute_bin` | executable on PATH, absolute path or `~/` path | `hookroute` |
| `state_path` | absolute path, `~/` path or empty | empty (CLI default) |
| `dry_run` | boolean | `true` |
| `settle_ms` | nonnegative integer | `4000` |

With `dry_run` true (the default), the adapter runs
`hookroute event --dry-run --check-pr --routes PATH`, adding `--state PATH`
when `state_path` is set. Explicit `dry_run: false` selects `--send`
instead. The two flags are never combined. Defaults when options are
omitted: `hookroute` on `PATH`, `~/.config/hookroute/routes.toml`, the
CLI's default state path if `state_path` is empty or omitted,
`dry_run: true`, and `settle_ms: 4000`.

### OpenCode event mapping

Only the mapped types are subscribed. `session.execution.interrupted` is
not subscribed and emits nothing. Every other native type is ignored.
`ORCA_PANE_KEY` is never read.

| OpenCode event | Canonical state |
| --- | --- |
| `session.execution.started` | `working` |
| `session.execution.succeeded` | `done` |
| `session.execution.failed` | `blocked` (the error payload is neither forwarded nor logged) |
| `session.execution.interrupted` | none |
| `permission.asked`, `form.created` | `waiting` |

A root session has no `parentID`. Forks count as roots. `working`, `done`,
and `blocked` emit only for the root; a child execution is skipped. A child
permission or form resolves its ancestor chain and emits `waiting` with the
**root** session's data. A failed session lookup logs a generic error and
skips emission. A form whose owner is `global` is ignored.

`done` and `waiting` wait `settle_ms`. A new `session.execution.started`
cancels pending `done` for that root. `permission.replied` cancels its
pending `waiting`. `form.replied` or `form.cancelled` cancels that form's
pending `waiting`. `working` and `blocked` do not wait.

The directory comes from the root session's `location.directory`, then Git
normalizes it to the worktree root. Only the plugin instance whose location
matches that root emits, so nested locations that inherit the config do not
duplicate events. A missing directory, a non-Git checkout, or a detached
HEAD skips emission. `workspace` is the worktree directory name. `branch`
and `head_sha` come from Git. The origin remote is passed through
unchanged. `repo` uses the same `owner/name` parser as Orca; if that
identity is unavailable, the event is skipped. There is no `tail` or
`pr_open` on the canonical event, so the start-screen filter is a no-op.
`--check-pr` still lets the CLI resolve `pr_open` when a route asks for it.

If the event stream ends or fails unexpectedly, the adapter logs an error
and does not retry.

## Daily use

1. Keep `dry_run` true on any adapter that is not yet approved for real
   delivery.
2. After an agent event, read the sanitized decision in the adapter logs
   (Orca: `orca plugin logs local.hookroute`) or run the CLI yourself with
   `--dry-run`.
3. Check breaker state with `hookroute status` and the same routes and
   state paths the adapters use.
4. Confirm secret files are still mode `0600` after any edit.
5. Treat `would_send: true` in dry-run as eligibility, not as a delivery.

Standalone CLI examples (dry-run, local fixtures) are in the
[README](../README.md#standalone-usage). Enable `--send` only after the
decision looks right.

## Cutover checklist

hookroute has no daemon. Rollback never needs to stop a background
hookroute process.

### Orca (completed on the maintainer machine)

The Orca plugin already ran this sequence. Keep it as the procedure for a
later machine or a rollback.

1. **Side by side, `dry_run` true.** Load the plugin, point `routes_path`
   at the real routes file, set an explicit `state_path`, and leave
   `dry_run` true. The previous machine-wide notifier can stay enabled:
   dry-run never POSTs, so the two setups do not double-deliver.
2. **Compare decisions** for a few days. For the same events, check that
   hookroute's `rule`, `would_send`, and `reason` match the intended
   receiver, and that suppressed reasons (`deduped`, `cooldown`,
   `hourly_cap`, `circuit_open`, `start_screen`, `no_rule_matched`) look
   right.
3. **Turn `dry_run` off.** Back up the plugin settings first. Set
   `dry_run` to `false` so the plugin passes `--send`. Confirm a real
   event logs `reason: sent` and HTTP 2xx, or a suppression reason you
   expect.
4. **Uninstall the previous machine-wide notifier** only after real
   delivery is confirmed. Keep a local backup of that notifier's config.
5. **Rollback.** Set `dry_run` back to `true`, or restore the plugin
   settings from the backup. Reinstall the previous notifier from its
   catalog if it was removed. Nothing else needs undoing.

On the maintainer machine, the plugin ran side by side in dry-run, real
send was enabled on 2026-12-30 (`dry_run=false` in the plugin settings,
with a settings backup first), and the previous machine-wide notifier was
uninstalled the same day with a local backup. Rollback remains: set
`dry_run` back to `true` or restore the settings backup; reinstall the
previous notifier from its catalog.

### OpenCode (real send not enabled)

The OpenCode adapter is merged and starts in dry-run. Real send is **not**
enabled.

Before setting OpenCode `dry_run` to `false`:

1. Load the adapter with `dry_run: true`, the same `routes_path` as Orca,
   and the same explicit `state_path`.
2. Run **one Orca session** that both adapters can observe, with Orca
   already in its current delivery mode and OpenCode still in dry-run.
3. Compare the two adapters' sanitized logs for that session: same
   `repo` / `branch` / `head_sha` / `state` where both emit, matching
   route names, and decisions that agree once settle windows have passed.
4. Obtain the **maintainer's explicit OK**. Only then set OpenCode
   `dry_run` to `false`.

Until that comparison and OK, leave OpenCode in dry-run. Shared routes
must follow [Shared routes and cross-adapter dedupe](#shared-routes-and-cross-adapter-dedupe).

## Troubleshooting

Every decision `reason` the CLI can emit is listed here. Adapter logs that
never invoke the CLI (skipped workspace, flap, detached HEAD) are host
limits, not CLI reasons; see the Orca and OpenCode sections above.

| Reason | What it means | What to check |
| --- | --- | --- |
| `rule_matched` | The first complete route match is eligible. Dry-run and decision-only modes stop here without sending. | If you expected a POST, the caller is still in `--dry-run` / adapter `dry_run: true`. |
| `no_rule_matched` | No route matched. `rule` is null. | Selectors (`repo`, `folder`, `git_remote`, `workspace`), `states`, and file order. Shared routes should not depend on `workspace`. |
| `pr_open_unknown` | No complete match, but a route matched the other selectors and needed a PR status that stayed unknown. `rule` is null. | Pass `--check-pr`. For GitHub, `gh auth status`. For Bitbucket Cloud, the token file mode and the remote shape. See [ROUTES.md](ROUTES.md#pr-lookup-providers). |
| `start_screen` | A matched `done` event's optional `tail` is a recognized agent start screen. | Expected for that layout. Missing, empty, or unrecognized `tail` does not suppress. OpenCode never sends `tail`, so this reason does not appear there. |
| `deduped` | The same `(route, repo, branch, head_sha, state)` was already sent and is still in retained history (24 hours, newest 1000). | Same `state_path` / `--state` on every caller. A new commit (`head_sha`) is a new key. Without `head_sha` there is no permanent dedupe. |
| `cooldown` | This route already sent inside `cooldown_seconds` (default 300) across all repos and branches. | Wait for the window, or set `cooldown_seconds` to `0` to disable. A send exactly at the boundary no longer counts. |
| `hourly_cap` | This `(route, repo, branch)` reached `max_per_branch_hour` (default 6) in the rolling hour. | Wait, or raise the cap. Counted from successful sends only. |
| `circuit_open` | The route's circuit is open after consecutive HTTP failures. No POST. Discarded events are not queued. | `hookroute status`. After `open_until`, the next `--send` may probe once. Fix the webhook receiver before expecting recovery. |
| `secret_unavailable` | `--send` was eligible, but `secret_env` was unset, empty, or invalid. Exit `0`, no HTTP, no state write. | The Orca worker does not inherit shell environment; use `secret_file`. An unusable `secret_file` is exit `2`, not this reason. |
| `sent` | `--send` received a 2xx and recorded the send. | If the process exits `4`, the POST succeeded but state was not saved (`state_saved: false`). **Do not retry the send.** |
| `send_failed` | `--send` got a non-2xx, timeout, or connection failure. Exit `3`. Counts toward the breaker, not send history. | Receiver availability and auth. The CLI never retries and never follows redirects. |

Input and state failures that print no decision (`could not read routes`,
corrupt state, unsafe `secret_file`, lock timeout) exit `2`. Repair the
named path privately; do not resend blindly.

## Publishing

Publishing to the Orca directory or npm is out of scope. See
[SPEC.md](SPEC.md#publishing-later).
