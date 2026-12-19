# t3-usage-failover

A `systemd` user service that keeps [T3 Code](https://github.com/pingdotgg/t3code) threads
running when a subscription hits its usage limit. T3 Code is a local server and web UI for
running Claude, Codex, and Antigravity coding agents.

I run autonomous agents overnight on a Linux VM. When a thread hit a 5-hour or weekly cap
at 3 a.m., it sat dead until morning even while another account or provider still had quota
left.

Every 2 minutes, this job checks T3 for usage-limited threads. For a failed top-level
thread, it switches to another account of the same provider or to the matching model on
another provider (keeping the same reasoning effort) and tells the thread to continue. For
a failed direct delegated subagent, it sends a batched notice to the parent thread with the
subagent ID and a suggested replacement model.

It runs as a single Linux `systemd` user unit using only the Python standard library, with
no external notifications. It is meant for setups running unattended T3 Code threads across
multiple providers or accounts.

## How failover works

T3 marks a thread whose last run hit a usage limit as `failed` with
`lastErrorClass = usage_limit`. For each eligible top-level thread, the job takes the first
option that has room:

1. Move to another account of the same provider with the same model. The job switches the
   machine's login with `claude-account use <name>` or `codex-account use <name>`, the same
   switch used by the Subscriptions page in T3's web UI. Only the failed thread restarts on
   the new login; other threads keep running until they hit a limit themselves.

   Claude threads each have their own `claude` process, which keeps the login it started
   with. Detaching the failed thread's provider session makes its next turn launch a fresh
   process on the new login while carrying the conversation over.

   Codex threads share one `codex app-server` that holds its login in memory. To move a
   Codex thread onto another account, the job stops that server, but only when Codex is
   idle. It checks twice (before switching the login and again right before stopping) that
   no Codex thread is running, no Codex subagent was active in the last 3 minutes, and no
   command or tool is running under the server. T3 starts a new server on the next Codex
   turn. While Codex is busy, the thread waits up to 10 minutes and then falls back to
   option 2.

2. Switch to the matching model on another provider, picking whichever provider and account
   has the most usage left. T3 hands the thread's conversation context over to the new
   provider. Threads move only within their model group (matched by family name in T3's
   catalog, newest first):

   | Group | Claude | Antigravity | Codex |
   |---|---|---|---|
   | 1 | Fable (newest available) | Gemini 4 Neon (Carbon also maps here) | GPT Astra (newest: 6.3) |
   | 2 | Opus 5.5 | Gemini 4 Neon | GPT Sol (newest: 6.2) |

   Models outside both groups (Sonnet, Haiku, Hydrogen, Terra, Luna) fall into group 2.
   Reasoning effort stays at the same level across `low`, `medium`, `high`, `xhigh`, `max`,
   and `ultra` (Codex `ultra` maps to Claude `ultrathink`). When the target provider lacks
   that level, the job picks the nearest lower one; Gemini Neon tops out at `xhigh`.

3. Wait if nothing has at least 10% left, and check again on the next 2-minute pass.

For a failed main thread, the wake message says `Continue where you left off.` (plus one
sentence naming the new model when the provider changed). It also tells the thread to check
for usage-limited subagents, or lists any direct subagents that failed during the same
2-minute window along with their recommended replacements. Once the main thread resumes, it
is no longer `failed`, so T3's own auto-resume does not fire for it.

### Usage readings

"Usage left" for an account is the remaining percentage in the tightest window that applies
to the model: the 5-hour and weekly windows, plus any model-specific weekly cap such as
Claude's Fable cap. Readings come from two places, and the fresher one wins:
`account-toggler`'s state file (which polls every saved account) and T3's own reading of
each provider's live login.

To avoid acting on stale quota after a switch, T3's Codex reading counts only for the
account the running Codex server started with, and only if taken after that server started.
T3's Claude reading counts only if taken after the last login switch. Before restarting a
thread on the login it already uses, the job waits up to 4 minutes for a reading taken
after the failure.

### Loop guards

- If a resumed thread hits a usage limit again within 30 minutes, that account counts as
  spent until the reset time T3 reports, whatever the readings say. When readings do not
  show whether the whole account or only a model's weekly cap ran out, that mark lasts at
  most an hour.
- If a resumed thread fails with a login error (`401`, expired OAuth token, "not logged in";
  context-length and token-count errors do not count), the account is skipped for 6 hours.
- After 8 attempts on one thread in 24 hours, the job stops intervening and leaves the
  thread to T3's own auto-resume. A provider switch blocked by background work does not
  count as an attempt.
- A provider's login is switched at most once every 20 minutes, counting switches made on
  T3's Subscriptions page, so two threads cannot flip logins back and forth.
- Each pass dispatches at most 4 main-thread actions, bundling any failed direct subagents
  under each parent. Main-thread recoveries run before subagent-only notices, and an error
  in one group does not stop the others.
- When T3 is about to auto-resume a thread itself (auto-resume enabled, reset within
  3 minutes), the job stays out of the way.

### Subagents

When a direct (1-layer-deep) subagent created with T3's `delegate_task` hits a usage limit,
the job notifies its parent main thread and leaves the subagent thread alone. Failed direct
subagents are grouped by parent within each 2-minute pass so multiple failures arrive in a
single message.

If the parent main thread also failed with `usage_limit` in the same pass, the parent is
recovered first and the failed subagent list goes into that wake message. If the parent is
healthy (idle, completed, or running), the job sends one batched notice using
`deliveryIntent: "auto"`. That wakes an idle parent or steers an active turn without
aborting it, and tells the parent not to drop its current step. Once that wake starts or
the steered message lands on the active run, each `(subagent_id, failed_run_id)` pair is
marked notified so it is not repeated while the old subagent stays `failed`.

Subagents deeper than 1 layer (`depth >= 2`) are skipped, as are subagents whose parent is
archived, manually settled, snoozed, awaiting input, cancelled, interrupted, or failed for
a non-usage reason.

### What it leaves alone

- Threads you settled, archived, or snoozed (T3's scheduled-task threads, which T3 settles
  itself the moment a run ends, still count).
- Threads waiting for your answer.
- Other T3 providers such as Pi.
- Failures from before the service first started (minus a 30-minute grace window), and
  failures older than 24 hours.
- Antigravity's Claude models.
- In-process subagents (Claude's `Agent` tool, Codex's `spawn_agent`), which run inside
  their parent's process and carry on once the parent resumes.

### Known gaps

If an orchestrator replaces a failed subagent before the next 2-minute pass, the job may
still send one idempotent notice telling the parent to act only if it has not already
handled it. Also, if T3's Codex server was already running when the job first observed it,
the job assumes that server holds the current live Codex login.

## Install

```sh
git clone https://github.com/tjazerzen/t3-usage-failover.git ~/code/t3-usage-failover
cd ~/code/t3-usage-failover
python3 -m unittest
python3 failover.py status        # issues its T3 token on first use, then shows accounts and plans
cp t3-usage-failover.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now t3-usage-failover
journalctl --user -u t3-usage-failover -f
```

If you clone to a path other than `~/code/t3-usage-failover`, update `WorkingDirectory` and
`ExecStart` in `t3-usage-failover.service`.

### Prerequisites

- Linux with `systemd` user services and Python 3 (stdlib only).
- A running T3 Code server (port read from `~/.t3/userdata/server-runtime.json`).
- The `t3` CLI in `~/.local/bin`.
- Optional, for multi-account failover: `claude-account` and `codex-account` in
  `~/.local/bin` and the `account-toggler` service, which polls every saved account's usage
  into `~/.local/state/account-toggler/state.json`. These are small personal tools that are
  not published anywhere. Without them, the job still does cross-provider failover using
  only T3's own usage readings for the logged-in accounts. There is no official PyPI or npm
  package with any of these names; treat anything you find under them as third-party and
  unvetted.

Run `t3-usage-failover` as a `systemd` **user** service, never under `/etc/systemd/system/`;
the script also refuses to run as root. On a headless machine,
`loginctl enable-linger $USER` keeps user services running without an active login session.

### Token and permissions

On first use, the job runs
`t3 auth session issue --scope orchestration:read --scope orchestration:operate --ttl 30d`
and saves the bearer token in `~/.config/t3-usage-failover/token` (mode `0600`). When T3
refuses the token, it reissues a new one automatically (at most once every 6 hours) and
revokes its older tokens.

Those scopes allow reading thread state and dispatching messages to resume threads. Treat
the token like an SSH key: anything that can read it can steer your coding agents, and
through them run commands on this machine. Never paste `status` output, journal logs, or
`state.json` contents into public issues without redacting account names and thread titles
first. See [SECURITY.md](SECURITY.md) for the trust model and private vulnerability
reporting.

## Commands

```sh
python3 failover.py status                       # accounts, usage left per group model, planned actions, recent history
python3 failover.py once --dry-run               # one pass that logs what it would do without acting
python3 failover.py audit --hours 25             # recovery events from the last 25 hours (default: 13)
python3 failover.py run [--dry-run]              # polling loop (what systemd runs)
python3 failover.py status --baseline-hours 24   # include failures from the last 24 hours
```

State (`marks`, per-thread attempts, last 300 actions) lives in
`~/.local/state/t3-usage-failover/state.json`. Runtime settings come from environment
variables:

| Variable | Default | Meaning |
|---|---|---|
| `INTERVAL_SECONDS` | 120 | Seconds between passes |
| `MIN_HEADROOM` | 10 | Minimum percent left before an account gets work |
| `MAX_ACTIONS_PER_TICK` | 4 | Main-thread dispatches per pass |

To stop the service: `systemctl --user disable --now t3-usage-failover`.

## Troubleshooting and audit trail

The job writes a rotating JSONL audit log at
`~/.local/state/t3-usage-failover/recovery.jsonl` (up to 7 rotated 2 MB backups). Each pass
writes a `pass_started` and `pass_finished` pair joined by `pass_id`; an idle healthy scan
reports zero candidates, and a `pass_failed` entry names the stage with a safe error code.

```sh
python3 failover.py audit --hours 25
journalctl --user -u t3-usage-failover --since '25 hours ago' --no-pager
```

Each recovery records the failed thread and run ID, the target account and model, the usage
readings behind the decision (`target_reading_at`, headroom, reading age), and any switch
guards (`waiting_for_capacity`, `waiting_for_codex_idle`). `subagent_notified` links a
failed subagent to the parent dispatch that reported it, and `wake_started` /
`wake_finished` confirm what followed. If something looks wrong,
`python3 failover.py once --dry-run` shows what the next pass would do without acting.

When sharing output anywhere public (issues, discussions, screenshots), redact account
names and thread titles first. The audit trail deliberately excludes credentials and
conversation contents; keep it that way in anything you paste.

## How it talks to T3

`t3api.py` is a small stdlib WebSocket client for T3's Effect RPC API at `/ws` over
loopback (ignoring `http_proxy` and `https_proxy`):

- `orchestration.subscribeShell` (first snapshot only) lists every thread.
- `server.getConfig` returns the model catalog and T3's usage readings.
- `orchestration.dispatchCommand` sends `provider.switch`, `provider-session.detach`, and
  `message.dispatch` (the same commands behind T3's `t3_thread_configure` and
  `t3_thread_send` tools).

It avoids `usageLimitContinuationOfRunId` because T3 silently drops such a message unless
the limit has already reset and the provider is unchanged.

### Prior art

T3 PR #28595 (closed, unmerged) and PR #53742 (open) cover parts of this inside T3. Issue
#36807 describes the same outside watchdog.

## License

MIT. See [LICENSE](LICENSE).
