# Real terminal screen fixtures

Captured locally on 2026-12-06 with Codex CLI **0.172.0** and Orca **1.4.291**.
These are rendered terminal frames from `orca terminal read --screen`, not
invented terminal output or reconstructed agent transcripts.

- `codex-0.172.0-start-1.txt` and `codex-0.172.0-start-2.txt`: two freshly
  launched sessions, before any task prompt. The first was captured after the
  maintainer reviewed and accepted the hook trust prompt.
- `codex-0.172.0-reply.txt`: the first session after a controlled request to
  reply `CAPTURE_REPLY_OK`, with no repository changes.
- `codex-0.172.0-question.txt`: the second session after a controlled request
  to ask `CAPTURE_QUESTION: Continue?`. The agent reported the request instead
  of asking it verbatim; this is still a completed turn containing real text,
  not an initial screen. Do not mistake the quoted question for a separately
  verified waiting state.

The controlled requests arrived through Orca mail; their retrieval added tool
activity to the completed screens. No completed screen was edited to remove
activity or make a classifier pass. Paths and runtime message/terminal IDs were
replaced with explicit redaction placeholders before saving; no credential
files were read. The screen reads were not line-limited. A retired scrollback
prefix may be marked truncated by Orca; these fixtures are the current rendered
frames, not claims to contain the entire scrollback.

Both initial frames have the same ordered banner, directory, permissions,
Braille-only logo, idle prompt, model/directory footer, and shortcut footer.
The completed frames retain the banner but add user/tool/reply text. The filter
therefore requires the whole observed initial layout, not just a banner or the
absence of a reply marker. Unrecognized versions, layouts, and extra content
are not suppressed. This deliberately does not claim support for other agents,
models, terminal sizes, or arbitrary truncated tails.
