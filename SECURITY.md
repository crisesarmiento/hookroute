# Security policy

## Report a vulnerability privately

Do **not** open a public issue or pull request to disclose a suspected
vulnerability.

Use this repository's private vulnerability reporting form:

**Security → Advisories → Report a vulnerability**

On GitHub, that form lives at:

`https://github.com/<owner>/<repo>/security/advisories/new`

Replace `<owner>` and `<repo>` with this repository's owner and name. A GitHub
account is required. Reports are shared privately with the repository's
security maintainers rather than posted as public issues.

If the form is unavailable, do not post sensitive details publicly. You may
open a minimal issue asking the maintainer to restore the private reporting
channel, without describing the vulnerability. There is no email contact for
security or conduct reports.

## What to include

- The affected release or commit, operating system, and relevant component.
- Expected versus observed behavior, likely impact, and affected trust boundary.
- Minimal reproduction steps using synthetic data in an environment you control.
- A suggested mitigation, if known.

Do not include tokens, credentials, credential files, private configuration,
or unredacted user data, even in a private report. If a credential has been
exposed, revoke or rotate it through the provider; do not send the credential
to the maintainer.

A report is welcome even if you are unsure whether it is a security issue.

## Testing and coordinated disclosure

Test only local instances or systems you own or are explicitly authorized to
test. This policy does not grant access to other systems and does not authorize
disruptive testing or data collection.

The maintainer will assess the report and coordinate fixes and disclosure
through the private advisory. Please keep vulnerability details private while a
fix and publication plan are discussed. There is no guaranteed response or
remediation deadline, and no bounty program is offered by this policy.

## Secrets and the PR lookup

hookroute never reads credentials from versioned configuration. Two
credential files exist, both with the same safety rules: opened read-only
without following symlinks, and required to be a regular file owned by the
current user with no group or world permission bits (normally mode `0600`),
at most 4096 bytes of printable ASCII (33–126), with one trailing newline
tolerated.

- The per-route webhook `secret_file` named in `routes.toml`. An unusable
  file fails closed with exit 2 before any HTTP request.
- The Bitbucket Cloud PR-lookup token, at the fixed path
  `$HOME/.config/hookroute/bitbucket-token`. It is never a route field and
  never comes from an environment variable. A missing or unusable file only
  degrades the lookup to unknown (`pr_open_unknown`); it never changes the
  exit code.

The PR lookup sends the token as `Authorization: Bearer <token>` over HTTPS
to `api.bitbucket.org` only, never uses Basic auth, and never follows
redirects, so the header cannot be forwarded to another host. Tokens,
headers, request URLs, git remotes (which may embed credentials), and
response bodies are never printed, logged, or stored in send history or
breaker state. Check credentials privately — for example, `stat` on the
token file shows mode, owner, and size without contents — and never paste
tokens, headers, or credentialed URLs into issues, logs, or reports.

## Versions and fixes

Include the exact version or commit in your report. Fix targets are determined
during triage. Released fixes are documented in release notes and, when
appropriate, a published security advisory.

For ordinary non-security bugs and feature proposals, use the public issue
forms described in [CONTRIBUTING.md](CONTRIBUTING.md).
