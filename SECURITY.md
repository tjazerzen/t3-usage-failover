# Security Policy

## Supported versions

Only the latest commit on the `main` branch of the canonical repository
(`https://github.com/tjazerzen/t3-usage-failover`) is supported. No versioned
release branches or backports are maintained.

## Reporting a vulnerability

Do **not** open a public GitHub issue or pull request for security vulnerabilities
or suspected credential leaks.

Report privately through GitHub's **Report a vulnerability** workflow on the
repository's **Security** tab:

- `https://github.com/tjazerzen/t3-usage-failover/security/advisories/new`

Include the affected file or code path, reproduction steps (or a minimal proof of
concept), and the expected impact. Do not paste live tokens, API keys, OAuth
credentials, or private thread/log contents into a report.

This is a small maintainer-run project; reports are reviewed on a best-effort
basis, and fixes are coordinated before public disclosure.

## Local credentials and trust model

`t3-usage-failover` runs as a local user service with access to local tokens and
account-switching tools:

- it issues and stores a scoped T3 Code bearer token at
  `~/.config/t3-usage-failover/token` (mode `0600`);
- it reads local T3 runtime/trace metadata under `~/.t3/` and usage state from
  `~/.local/state/account-toggler/state.json`;
- it invokes `~/.local/bin/t3`, `~/.local/bin/claude-account`, and
  `~/.local/bin/codex-account` to switch active provider logins.

Because the service handles local credentials and controls active provider
sessions, only run code from the canonical repository
(`tjazerzen/t3-usage-failover`), and review any local edits or third-party forks
before enabling the systemd unit.

## No secrets in this repository

No credentials, session tokens, API keys, OAuth tokens, private keys, `.env*`
files, local state files (`state.json`, `recovery.jsonl`), or raw T3 trace dumps
may ever be committed to this repository.

This repository enforces secret scanning at multiple layers:

- `.gitignore` excludes local token, state, trace, and log files;
- `.gitleaks.toml` configures project-specific and built-in Gitleaks rules;
- `.githooks/pre-commit` blocks local commits containing detected secrets;
- GitHub Actions runs Gitleaks across git history and the working tree on every
  push and pull request;
- GitHub secret scanning and push protection guard the remote repository.

If a live credential is ever accidentally committed or pushed, **revoke and
rotate it immediately** (for T3 tokens, revoke via `t3 auth session revoke`; for
provider or GitHub tokens, revoke in the provider's console) before rewriting
history. Treat any credential pushed to a public repository as compromised.
