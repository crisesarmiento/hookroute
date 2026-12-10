# hookroute

Commands and paths below are what this repository actually has. When a
command does not exist yet, it is written as such; do not invent a green
result.

## Build and test

- Checkout: no install needed. The core and CLI use Python 3.11+ and its
  standard library. Optional standalone installation is documented in README;
  setuptools is build-only.
- Verify from the repository root: `./verify` (Python core, CLI and manifest
  tests; Node adapter tests; offline Orca manifest validation).
- Focused verification: `python3 -m unittest discover -s tests -v`, or the
  narrowest test file the issue names.
- Focused adapter tests: `node --test 'adapters/orca/*.test.mjs'` or
  `orca-ide plugin test adapters/orca` (the same tests, without loading the plugin).
- `verify` skips Node tests with `NOT RUN: node not found` if Node is absent.
  It runs `orca-ide plugin validate adapters/orca` (fallback: `orca plugin validate adapters/orca`);
  if neither exists, it prints `NOT RUN: orca CLI not found`. A validator
  failure fails `verify`. No typechecker or build step is configured.
- Architecture and domain vocabulary: [docs/SPEC.md](docs/SPEC.md).
- Plugin root: `adapters/orca/`, manifest `adapters/orca/orca-plugin.json`,
  entry `main.mjs`. Orca rejects plugin symlinks; keep repository guidance links
  outside that root. Inspect with `orca-ide plugin inspect adapters/orca`.

## Review

Look at evidence before the diff: show the command, exit status and
observable result for the changed behavior. Name checks you could not run
and why. Do not declare work done without that verification.

## Workflow

- One issue = one branch = one small pull request. Stay inside the issue's
  scope; if the work grows, stop and open another issue.
- Never push to the default branch (`main`). Open a PR instead.
- Do not force-push to the default branch, and do not delete it.
- Open pull requests ready for review, never as drafts (for example no
  `gh pr create --draft`); reviews run once, when the PR opens.
- Use conventional commit messages (`feat:`, `fix:`, `docs:`, `test:`,
  `chore:`, `refactor:`, `ci:`).
- Squash merge only, after the maintainer accepts the PR (and CI is green
  once CI exists).
- Do not commit secrets, credentials, `.env` files, tokens, private keys,
  or unredacted logs. Do not put secrets in versioned config (`routes.toml`,
  settings committed to git) or print them in logs.
- Do not install tools, dependencies, or services unless the issue or the
  maintainer asked for them.
- Do not weaken, skip, or delete tests just to go green.
- Never pre-allow push, pull request operations, merge, sudo, or secret
  reads. Variable arguments stay on ask. Confirm prompts interactively.

## Shared guidance

- Implementation checklist: [docs/PRINCIPLES.md](docs/PRINCIPLES.md).
- MVP contract: [docs/SPEC.md](docs/SPEC.md).
- Pinned shared skills (cstack v0.1.1): `.agents/skills/correct` and
  `.agents/skills/sharpen` (see `.opencode/cstack.lock.json`).
- A project-specific `verify-hookroute` skill is not generated yet. Do not
  vendor cstack's `verify-template`.

Checkable rules do not belong here: put them in types, lint, tests or CI.
Keep this file for context; use short skills for judgment.

`AGENTS.md` is canonical. The relative symlink `CLAUDE.md -> AGENTS.md` is
committed at the repository root.
