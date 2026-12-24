# Webhook payload reference

Only an eligible, explicit `--send` attempts delivery. Routing configuration
is described in [ROUTES.md](ROUTES.md); the attention-only placeholder example is
[`examples/routes.generic.toml`](../examples/routes.generic.toml).

## Method and headers

- Method: `POST` to the route URL.
- `Content-Type: application/json`; the body is JSON encoded as UTF-8.
- `User-Agent: hookroute/<version>`, using `hookroute.__version__`.
- With a configured and resolved secret, the configured `secret_header` is
  added. When its name is `Authorization` (case-insensitive), its value is
  `Bearer <secret>`; other allowed header names receive the raw secret.
  These are format placeholders, not credentials. Without a secret source,
  no authentication header is added.

Standard transport headers such as `Host` and `Content-Length` are managed
by Python's HTTP client, not additional payload fields.
Secrets belong only in the configured header, never in the body or URL.

## Body fields

The body is one object with exactly these keys, including nullable fields.
No event fields are automatically copied beyond this explicit list.

| Field | JSON type | Value |
| --- | --- | --- |
| `rule` | string | Matched route name. |
| `repo` | string | Event repository identifier. |
| `workspace` | string | Event workspace name, not its filesystem path. |
| `branch` | string | Event branch. |
| `head_sha` | string or null | Event's full 40- or 64-character hexadecimal Git object ID, or null if missing. Preserves the event's letter case. |
| `state` | string | Event state: `working`, `blocked`, `waiting`, or `done`. |
| `pr_open` | boolean or null | Event PR status, or null if missing. A lazy `--check-pr` lookup affects matching only; it does not replace this event value in the body. |
| `timestamp` | string | `Event.timestamp.isoformat()`, retaining the event's timezone offset. UTC input ending in `Z` is serialized with `+00:00`; nonzero microseconds use six digits and zero microseconds are omitted. |

For example, an input timestamp `2026-01-01T12:00:00Z` becomes
`2026-01-01T12:00:00+00:00`, not a fresh send timestamp. Routing timers use
current wall-clock time instead.

Deliberately absent: `workspace_path`, `git_remote`, the destination URL,
secret source paths/names, header values, secrets, `tail` (terminal text), and decision
metadata such as `would_send`, `reason`, `sent`, or `http_status`. Receivers
must not expect these fields. CLI decision output is not the POST body.

The optional event `tail` is local decision input only: a string or null.
It retains at most the last 8192 UTF-8 bytes without splitting a codepoint.
Missing/null or text empty after ANSI/blank-line cleanup does not suppress.
Only a recognized start screen on a matched `done` event yields `start_screen`,
before history and the breaker. The text is never echoed, logged, or persisted.

## Delivery expectations

Delivery is **at-least-once**, not exactly-once: a successful POST and saving
local history are not atomic, so duplicates remain possible. This is not a
guarantee that every input event reaches a receiver: unmatched, suppressed,
or failed events are not queued or replayed. Receivers should tolerate
duplicates.

The CLI makes one HTTP attempt, with the configured `timeout_seconds`. It
does not retry HTTP or follow redirects. Every non-2xx response, timeout,
or transport failure counts as a failed send (`send_failed`, exit 3);
response bodies and underlying transport exception details are not printed.
A receiver may have processed a request even if the client sees a failure.

A 2xx response means `sent`, and the CLI then records successful-send
history. A failed history write is retried once without another POST.
If history still cannot be saved, or breaker persistence fails after the
2xx, the CLI returns exit **4**, retaining `sent: true`, `reason: sent`,
and adding `state_saved: false`. **Callers must not retry the send on
exit 4.** Repeated events while local state is broken can still duplicate
delivery. See the [CLI exit-code contract](../README.md#cli-exit-codes).

After consecutive failures reach `breaker_failures`, the circuit opens for
`breaker_open_seconds`. The route can therefore stay silent for a while.
Events discarded during this period are not replayed. At expiry, the next
eligible `--send` makes one serialized probe; failure reopens immediately,
and success closes the circuit. Successful-send history can suppress an
event before the breaker check. Secret resolution failures do not count
as HTTP failures.
