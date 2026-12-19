# Contributing

`t3-usage-failover` uses the Python standard library only. Do not add third-party
`pip` dependencies or require Python-based hook frameworks.

## Running tests

```sh
python3 -m unittest
git diff --check
```

Add or update `unittest` coverage in `test_*.py` for any behavior change or bug
fix.

## No secrets in commits

Never commit tokens, API keys, OAuth credentials, private keys, `.env*` files,
`state.json`, `recovery.jsonl`, or raw T3 trace/log captures.

- Keep test fixtures clearly synthetic (no real emails, thread transcripts,
  tokens, or host-specific secrets).
- Do not loosen `.gitleaks.toml` to suppress real findings. Only narrow,
  commented allowlist entries for clearly synthetic test fixtures are accepted.
- To scan the full repository locally:

```sh
gitleaks detect --source . --no-banner --redact
```

## Pre-commit hook setup (no pip)

This repository includes a plain POSIX shell pre-commit hook at
`.githooks/pre-commit` (no `pre-commit` Python package required).

1. Install the `gitleaks` binary (for example, download a release tarball from
   `https://github.com/gitleaks/gitleaks/releases` into `~/.local/bin/gitleaks`,
   or install via your OS package manager).
2. Enable the hook in your clone by copying it into `.git/hooks/pre-commit`:

```sh
cp .githooks/pre-commit .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit
```

Alternatively, point git directly at the tracked directory:

```sh
git config core.hooksPath .githooks
```

On every commit, the hook runs
`gitleaks protect --staged --no-banner --redact --verbose` with `.gitleaks.toml`
(falling back to `gitleaks git --staged` or `gitleaks detect` if `protect` is
unavailable) and aborts the commit if a potential secret is found.

## Pull requests

- Keep pull requests small, focused, and easy to review.
- Make sure `python3 -m unittest`, `git diff --check`, and the `gitleaks` check
  all pass.
- Both CI checks (`gitleaks` and `tests`) are required before merging to `main`.
- For security issues or suspected credential exposure, follow
  [SECURITY.md](SECURITY.md) instead of opening a public PR or issue.
