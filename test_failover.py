import fcntl
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import failover
from failover import (
    INTERVAL, Pass, SESSION_BUSY_ERROR, SUBAGENT_SWITCH_MAX_AGE, T3Error,
    format_main_wake_message, t3_runtime_context,
)
from t3api import T3Client
import test_policy


def make_accounts(now, *, claude=100, codex=100, gemini=20):
    accs = test_policy.accounts(claude=(("main", claude, True),), codex=(("main", codex, True),), gemini=gemini)
    for group in accs.values():
        for a in group:
            a["checked_at"] = now - 30
            for w in a.get("windows") or []:
                w["resets_at"] = now + 3600
    return accs


class MessageFormatTest(unittest.TestCase):
    def setUp(self):
        self.switch_antigravity = {
            "kind": "switch_provider", "provider": "antigravity", "account": "google",
            "model": "gemini-4-neon", "options": [{"id": "thought_level", "value": "xhigh"}],
            "switch_account": False,
        }
        self.same_claude = {
            "kind": "same_provider", "provider": "claudeAgent", "account": "alpha",
            "model": "claude-fable-5-2", "options": [{"id": "effort", "value": "xhigh"}],
            "switch_account": True,
        }

    def test_main_wake_messages_include_headroom_and_subagent_check(self):
        msg_switch = format_main_wake_message(
            "claudeAgent", "claude-fable-5-2", self.switch_antigravity,
            "Claude 0%, Codex 15%, Antigravity 80%",
        )
        self.assertIn("Continue where you left off. Claude ran out of usage", msg_switch)
        self.assertIn("`gemini-4-neon` instead of `claude-fable-5-2`", msg_switch)
        self.assertIn("Live provider headroom: Claude 0%, Codex 15%, Antigravity 80%.", msg_switch)
        self.assertIn("check whether any of your subagents stopped due to a usage limit", msg_switch)

        msg_same = format_main_wake_message(
            "claudeAgent", "claude-fable-5-2", self.same_claude,
            "Claude 95%, Codex 0%, Antigravity 80%",
        )
        self.assertTrue(msg_same.startswith("Continue where you left off.\n\n"))
        self.assertIn("Live provider headroom: Claude 95%, Codex 0%, Antigravity 80%.", msg_same)
        self.assertNotIn("alpha", msg_same)

    def test_main_wake_omits_headroom_line_when_unavailable(self):
        msg = format_main_wake_message("claudeAgent", "claude-fable-5-2", self.same_claude)
        self.assertNotIn("Live provider headroom:", msg)
        self.assertIn("check whether any of your subagents stopped due to a usage limit", msg)


class FailoverStrategyTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.parent = {
            "id": "parent-1", "title": "Main orchestrator", "latestRunId": "parent-run-1",
            "status": "completed", "updatedAt": self.now - 300,
            "providerInstanceId": "claudeAgent",
            "modelSelection": {"model": "claude-fable-5-2", "options": [{"id": "effort", "value": "xhigh"}]},
        }
        self.failed_parent = {
            **self.parent, "status": "failed", "lastErrorClass": "usage_limit",
            "latestRunCompletedAt": self.now - 70, "updatedAt": self.now - 70,
        }
        self.sub1 = {
            "id": "thread:delegated-task:sub-1", "title": "Subagent one", "latestRunId": "sub1-run-1",
            "status": "failed", "lastErrorClass": "usage_limit",
            "latestRunCompletedAt": self.now - 60, "updatedAt": self.now - 60,
            "providerInstanceId": "claudeAgent",
            "modelSelection": {"model": "claude-fable-5-2", "options": [{"id": "effort", "value": "xhigh"}]},
            "lineage": {"relationshipToParent": "subagent", "parentThreadId": "parent-1"},
        }
        self.sub2 = {
            "id": "thread:delegated-task:sub-2", "title": "Subagent two", "latestRunId": "sub2-run-1",
            "status": "failed", "lastErrorClass": "usage_limit",
            "latestRunCompletedAt": self.now - 45, "updatedAt": self.now - 45,
            "providerInstanceId": "codex",
            "modelSelection": {"model": "gpt-6.3-astra", "options": [{"id": "reasoningEffort", "value": "xhigh"}]},
            "lineage": {"relationshipToParent": "subagent", "parentThreadId": "parent-1"},
        }
        self.state = {"baseline": self.now - 600, "history": [], "threads": {}, "marks": [],
                      "last_switch": {}, "codex_effective": {"pids": [], "account": "main", "since": self.now - 3600}}

    def make_worker(self, threads, *, claude=100, codex=100, gemini=20):
        w = Pass(self.state, quiet=True)
        w.now = self.now
        w.client = Mock()
        w.catalog = test_policy.CATALOG
        w.accounts = make_accounts(self.now, claude=claude, codex=codex, gemini=gemini)
        w.claude_info = (["main"], "main", 0)
        w.codex_info = (["main"], "main")
        w.t3_pid = None
        w.codex_busy = []
        w.threads = threads
        w.by_id = {t["id"]: t for t in threads}
        return w

    def test_default_interval_is_two_minutes(self):
        self.assertEqual(INTERVAL, 120)

    def test_main_thread_switches_provider_and_includes_live_headroom(self):
        w = self.make_worker([self.failed_parent, self.sub1, self.sub2], claude=100, codex=75, gemini=20)
        w.client.thread_projection.return_value = {"runs": [], "messages": []}
        with patch.object(w, "refresh_accounts"):
            w.handle(self.failed_parent)

        commands = [c.args[0] for c in w.client.dispatch.call_args_list]
        self.assertEqual([c["type"] for c in commands], ["provider.switch", "message.dispatch"])
        self.assertTrue(all(c["threadId"] == "parent-1" for c in commands))
        self.assertEqual(commands[0]["modelSelection"]["model"], "gemini-4-neon")
        self.assertIn("Continue where you left off. Claude ran out of usage", commands[1]["text"])
        self.assertIn("Live provider headroom: Claude 0%, Codex 25%, Antigravity 80%.", commands[1]["text"])
        self.assertIn("check whether any of your subagents stopped due to a usage limit", commands[1]["text"])
        self.assertNotIn("thread:delegated-task:sub-1", commands[1]["text"])
        self.assertNotIn("deliveryIntent", commands[1])

    def test_subagent_failure_sends_no_messages_when_no_backup_account_exists(self):
        w = self.make_worker([self.parent, self.sub1, self.sub2], claude=100, codex=100, gemini=20)
        with patch("failover.usage.switch_account") as sw, patch.object(w, "refresh_accounts"):
            w.handle(self.sub1)
            w.handle(self.sub2)

        w.client.dispatch.assert_not_called()
        sw.assert_not_called()
        self.assertEqual(w.state.get("pending_wakeups") or {}, {})

    def test_subagent_failure_silently_switches_backup_account_without_sending_messages(self):
        w = self.make_worker([self.parent, self.sub1], claude=100, codex=100, gemini=20)
        alpha = test_policy.acc("claudeAgent", "alpha", 10, active=False)
        alpha["checked_at"] = self.now - 30
        for win in alpha["windows"]:
            win["resets_at"] = self.now + 3600
        w.accounts["claudeAgent"].append(alpha)

        def fake_refresh(reread=False):
            for acc in w.accounts["claudeAgent"]:
                acc["active"] = (acc["name"] == "alpha")

        with patch("failover.usage.switch_account", return_value=(True, "ok")) as sw, \
                patch.object(w, "refresh_accounts", side_effect=fake_refresh), \
                patch("failover.audit") as audit:
            w.handle(self.sub1)
            # Re-running on the same failed subagent run is a no-op.
            w.handle(self.sub1)

        sw.assert_called_once_with("claudeAgent", "alpha")
        w.client.dispatch.assert_not_called()
        self.assertEqual(w.state.get("pending_wakeups") or {}, {})
        self.assertEqual(w.state["threads"]["thread:delegated-task:sub-1"]["handled_run"], "sub1-run-1")
        events = [c.args[0] for c in audit.call_args_list]
        self.assertIn("account_switched", events)
        self.assertIn("subagent_account_switched", events)

    def test_subagent_silent_switch_skips_archived_parent_and_old_failures(self):
        archived_parent = {**self.parent, "archivedAt": self.now - 10}
        w = self.make_worker([archived_parent, self.sub1], claude=100, codex=100, gemini=100)
        alpha = test_policy.acc("claudeAgent", "alpha", 10, active=False)
        alpha["checked_at"] = self.now - 30
        for win in alpha["windows"]:
            win["resets_at"] = self.now + 3600
        w.accounts["claudeAgent"].append(alpha)

        self.assertEqual(w.subagent_switch_plan(self.sub1)[0], "skip")

        # Active parent, but subagent failure is older than SUBAGENT_SWITCH_MAX_AGE.
        w.by_id["parent-1"] = self.parent
        old_sub = {**self.sub1, "latestRunCompletedAt": self.now - SUBAGENT_SWITCH_MAX_AGE - 60,
                   "updatedAt": self.now - SUBAGENT_SWITCH_MAX_AGE - 60}
        self.assertEqual(w.subagent_switch_plan(old_sub)[0], "none")

        # Legacy notified_run from before main-only deployment is treated as already handled.
        w.state["threads"][self.sub1["id"]] = {"attempts": [], "notified_run": self.sub1["latestRunId"]}
        self.assertEqual(w.subagent_switch_plan(self.sub1)[0], "handled")

    def test_subagent_codex_silent_switch_waits_while_codex_busy(self):
        w = self.make_worker([self.parent, self.sub2], claude=100, codex=100, gemini=100)
        w.t3_pid = 999
        w.codex_busy = [{"id": "other-codex", "status": "running"}]
        alpha = test_policy.acc("codex", "alpha", 10, active=False)
        alpha["checked_at"] = self.now - 30
        for win in alpha["windows"]:
            win["resets_at"] = self.now + 3600
        w.accounts["codex"].append(alpha)

        self.assertEqual(w.subagent_switch_plan(self.sub2)[0], "wait_codex_idle")
        with patch("failover.usage.switch_account") as sw, patch("failover.audit") as audit:
            w.handle(self.sub2)
        sw.assert_not_called()
        w.client.dispatch.assert_not_called()
        self.assertIn("waiting_for_codex_idle", [c.args[0] for c in audit.call_args_list])

    def test_main_busy_session_holds_without_detaching_and_does_not_spend_attempt(self):
        w = self.make_worker([self.failed_parent])
        w.client.dispatch.side_effect = [T3Error(SESSION_BUSY_ERROR)]
        with patch.object(w, "refresh_accounts"):
            w.handle(self.failed_parent)
        commands = [c.args[0] for c in w.client.dispatch.call_args_list]
        self.assertEqual([c["type"] for c in commands], ["provider.switch"])
        self.assertEqual(w.state["threads"]["parent-1"]["attempts"], [])
        self.assertNotIn("pending_wakeups", w.state)

    def test_audit_correlates_wake_and_marks_missing_wake_overdue(self):
        w = self.make_worker([self.failed_parent])
        w.client.thread_projection.return_value = {"runs": [], "messages": []}
        with patch.object(w, "refresh_accounts"), patch("failover.audit") as audit:
            w.handle(self.failed_parent)
            attempt_event = next(call.kwargs for call in audit.call_args_list if call.args == ("attempt",))
            self.assertEqual(attempt_event["target_reading_at"], w.accounts["antigravity"][0]["checked_at"])
            self.assertEqual(attempt_event["effort"], "xhigh")

        attempt = next(iter(w.state["pending_wakeups"]))
        w.by_id = {"parent-1": {**self.failed_parent, "latestRunId": "wake-run"}}
        proj = {"runs": [{"id": "wake-run", "userMessageId": attempt, "status": "running",
                          "startedAt": "2026-12-16T17:21:16Z", "providerInstanceId": "antigravity"}]}
        w.client.thread_projection.return_value = proj
        with patch("failover.audit") as audit:
            w.observe_wakeups()
            self.assertEqual(audit.call_args.args, ("wake_started",))
            proj["runs"][-1]["status"] = "completed"
            proj["runs"][-1]["completedAt"] = "2026-12-16T17:22:00Z"
            w.by_id["parent-1"]["latestRunId"] = "later-run"
            w.observe_wakeups()
            self.assertEqual(audit.call_args.args, ("wake_finished",))
            self.assertEqual(audit.call_args.kwargs["run"], "wake-run")
            self.assertEqual(audit.call_args.kwargs["status"], "completed")
            self.assertTrue(audit.call_args.kwargs["superseded"])
        self.assertEqual(w.state["pending_wakeups"], {})

    def test_queued_run_suppresses_overdue_and_missing_wake_fires_overdue_once(self):
        w = self.make_worker([self.failed_parent])
        w.client.thread_projection.return_value = {"runs": [], "messages": []}
        with patch.object(w, "refresh_accounts"):
            w.handle(self.failed_parent)
        attempt = next(iter(w.state["pending_wakeups"]))
        item = w.state["pending_wakeups"][attempt]
        w.now = item["sent_at"] + 600

        # Queued run should NOT trigger wake_start_overdue.
        w.by_id["parent-1"] = {**self.failed_parent, "latestRunId": "queued-run"}
        w.client.thread_projection.return_value = {
            "runs": [{"id": "queued-run", "userMessageId": attempt, "status": "queued"}],
            "messages": [],
        }
        with patch("failover.audit") as audit:
            w.observe_wakeups()
            audit.assert_not_called()
        self.assertTrue(item.get("queued"))

        # Unrelated run (not queued, not started) triggers wake_start_overdue once.
        item.pop("queued", None)
        item.pop("run", None)
        w.by_id["parent-1"] = {**self.failed_parent, "latestRunId": "other-run"}
        w.client.thread_projection.return_value = {
            "runs": [{"id": "other-run", "userMessageId": "someone-else", "status": "completed",
                      "startedAt": "2026-12-16T17:21:16Z"}],
            "messages": [],
        }
        with patch("failover.audit") as audit:
            w.observe_wakeups()
            w.observe_wakeups()
            self.assertEqual(audit.call_count, 1)
            self.assertEqual(audit.call_args.args, ("wake_start_overdue",))

    def test_started_wake_closes_when_run_evicted_from_projection(self):
        w = self.make_worker([{**self.parent, "status": "running", "latestRunId": "run-69"}])
        w.state["pending_wakeups"] = {
            "attempt-1": {
                "thread": "parent-1", "from_run": "run-2", "run": "run-3", "delivery": "new_run",
                "kind": "main", "provider": "antigravity", "model": "gemini-4-neon",
                "sent_at": self.now - 3600, "started": True, "started_at": self.now - 3600,
                "steerable": False,
            },
            "attempt-legacy": {
                "thread": "parent-1", "from_run": "run-2",
                "kind": "main", "provider": "antigravity", "model": "gemini-4-neon",
                "sent_at": self.now - 3600, "started": True, "steerable": False,
            },
            "attempt-missing": {
                "thread": "deleted-thread", "from_run": "run-1", "run": "run-2", "delivery": "new_run",
                "kind": "main", "provider": "antigravity", "model": "gemini-4-neon",
                "sent_at": self.now - 600, "started": True, "started_at": self.now - 600,
                "steerable": False,
            },
        }
        w.client.thread_projection.return_value = {
            "runs": [
                {"id": "old-pinned-run", "status": "completed", "startedAt": self.now - 86400 * 5},
                {"id": "run-69", "status": "running", "startedAt": self.now - 60},
            ],
            "messages": [],
        }
        with patch("failover.audit") as audit:
            w.observe_wakeups()
        self.assertEqual(w.state["pending_wakeups"], {})
        by_attempt = {c.kwargs["attempt"]: c.kwargs for c in audit.call_args_list if c.args == ("wake_finished",)}
        self.assertEqual(set(by_attempt), {"attempt-1", "attempt-legacy", "attempt-missing"})
        self.assertEqual(by_attempt["attempt-1"]["status"], "unknown")
        self.assertEqual(by_attempt["attempt-1"]["reason"], "run_evicted_from_projection")
        self.assertTrue(by_attempt["attempt-1"]["superseded"])
        self.assertEqual(by_attempt["attempt-legacy"]["reason"], "run_evicted_from_projection")
        self.assertEqual(by_attempt["attempt-missing"]["reason"], "thread_missing")

        # Do NOT prematurely evict a known started run when only earlier/queued runs appear.
        w.state["pending_wakeups"] = {
            "attempt-active": {
                "thread": "parent-1", "from_run": "run-1", "run": "run-2", "delivery": "new_run",
                "kind": "main", "provider": "antigravity", "model": "gemini-4-neon",
                "sent_at": self.now - 300, "started": True, "started_at": self.now - 100,
                "steerable": False,
            },
        }
        w.client.thread_projection.return_value = {
            "runs": [
                {"id": "run-1", "status": "completed", "startedAt": self.now - 600},
                {"id": "run-3", "status": "queued"},
            ],
            "messages": [],
        }
        with patch("failover.audit") as audit:
            w.observe_wakeups()
            audit.assert_not_called()
        self.assertIn("attempt-active", w.state["pending_wakeups"])

    def test_failed_dispatch_does_not_leave_pending_wakeup(self):
        w = self.make_worker([self.failed_parent])
        w.client.dispatch.side_effect = [None, T3Error("rejected", code="rpc_rejected")]
        with patch.object(w, "refresh_accounts"):
            w.handle(self.failed_parent)
        self.assertEqual(w.state.get("pending_wakeups") or {}, {})
        self.assertTrue(w.state["threads"]["parent-1"]["attempts"][0]["error"])


class RecoveryDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.worker = Pass({"baseline": 0, "threads": {}}, quiet=True)
        self.worker.threads = []

    @patch("failover.process_start", return_value=123)
    @patch("failover.codex_app_server_pids", return_value=[22])
    @patch("failover.audit")
    def test_codex_worker_change_records_process_identity(self, audit, _pids, _start):
        self.worker.state["codex_effective"] = {"pids": [11], "account": "secondary", "since": 100}
        self.worker.codex_info = ([], "secondary")
        self.worker.t3_pid = 5
        self.worker.track_codex_server()
        self.worker.track_codex_server()
        audit.assert_called_once_with("codex_runtime_changed", pass_id=self.worker.pass_id,
                                      previous_pids=[11], codex_pids=[22])

    @patch("failover.capture_dispatch_traces")
    @patch("failover.audit")
    def test_idle_heartbeat_distinguishes_empty_scan_from_unreachable_server(self, audit, _capture):
        with patch.object(self.worker, "load"):
            self.worker.run()
        self.assertEqual([call.args[0] for call in audit.call_args_list],
                         ["pass_started", "pass_scanned", "pass_finished"])
        self.assertEqual(audit.call_args_list[1].kwargs["candidates"], 0)
        self.assertEqual(audit.call_args_list[1].kwargs["subagent_candidates"], 0)
        self.assertEqual(len({call.kwargs["pass_id"] for call in audit.call_args_list}), 1)

        audit.reset_mock()
        self.worker = Pass({"baseline": 0, "threads": {}}, quiet=True)
        error = T3Error("unreachable", code="ticket_unreachable", errno=111)
        with patch.object(self.worker, "load", side_effect=error), self.assertRaises(T3Error):
            self.worker.run()
        self.assertEqual([call.args[0] for call in audit.call_args_list], ["pass_started", "pass_failed"])
        self.assertEqual(audit.call_args.kwargs["stage"], "connect")
        self.assertEqual(audit.call_args.kwargs["error_code"], "ticket_unreachable")

    def test_rpc_rejection_exposes_correlation_not_server_message(self):
        client = T3Client("unused")
        response = {"_tag": "Exit", "exit": {"_tag": "Failure", "cause": [{
            "_tag": "Fail", "error": {"_tag": "OrchestrationV2DispatchCommandError",
                                      "message": "raw payload and credentials",
                                      "detail": SESSION_BUSY_ERROR + " raw provider output"},
        }]}}
        command = {"commandId": "attempt:switch", "type": "provider.switch"}
        with patch.object(client, "_request", return_value=(None, "9")), \
                patch.object(client, "_messages", return_value=iter([response])):
            with self.assertRaises(T3Error) as context:
                client.dispatch(command)
        self.assertEqual(str(context.exception), SESSION_BUSY_ERROR)
        self.assertEqual(context.exception.details, {
            "error_code": "session_busy", "rpc_method": "orchestration.dispatchCommand",
            "request_id": "9", "command_id": "attempt:switch",
            "t3_error_tag": "OrchestrationV2DispatchCommandError",
        })

    @patch("failover.usage.load_json")
    def test_runtime_context_uses_t3_version_and_ignores_origin(self, load):
        load.side_effect = [
            {"serverVersion": "0.1.11", "version": 1, "origin": "ignore", "ownerId": "ignore"},
            {"activeVersion": "0.1.12"},
        ]
        context = t3_runtime_context()
        self.assertEqual(context["server_version"], "0.1.11")
        self.assertEqual(context["installed_version"], "0.1.12")
        self.assertNotIn("ignore", context.values())


class CliDryRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)
        self.state_file = self.state_dir / "state.json"
        self.initial_state = {"baseline": 12345.0, "marks": [], "threads": {}, "history": [],
                              "codex_effective": None, "last_switch": {}}
        self.state_file.write_text(json.dumps(self.initial_state))

    def _hold_lock(self):
        lock = (self.state_dir / "lock").open("w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lock.close)
        return lock

    def test_dry_run_once_runs_while_locked_and_does_not_save_state(self):
        self._hold_lock()
        seen = {}

        class FakePass:
            def __init__(self, state, dry_run=False, baseline=None):
                seen["dry_run"] = dry_run
                seen["state"] = state

            def run(self):
                seen["state"]["history"].append({"event": "synthetic", "dry_run": True})
                seen["ran"] = True

        with patch.object(failover, "STATE_DIR", self.state_dir), \
                patch.object(failover, "STATE_FILE", self.state_file), \
                patch.object(failover, "Pass", FakePass), \
                patch.object(failover, "configure_audit") as cfg_audit:
            failover.main(["once", "--dry-run"])

        self.assertTrue(seen.get("ran"))
        self.assertTrue(seen.get("dry_run"))
        cfg_audit.assert_not_called()
        self.assertEqual(json.loads(self.state_file.read_text()), self.initial_state)

    def test_dry_run_loop_runs_while_locked_without_writing_state_or_audit(self):
        self._hold_lock()
        runs = []

        class FakePass:
            def __init__(self, state, dry_run=False, baseline=None):
                self.state = state
                self.dry_run = dry_run

            def run(self):
                runs.append(self.dry_run)
                self.state["history"].append({"event": "synthetic", "dry_run": True})

        with patch.object(failover, "STATE_DIR", self.state_dir), \
                patch.object(failover, "STATE_FILE", self.state_file), \
                patch.object(failover, "Pass", FakePass), \
                patch.object(failover, "configure_audit") as cfg_audit, \
                patch.object(failover, "audit") as audit, \
                patch.object(failover, "log"), \
                patch.object(failover.time, "sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                failover.main(["run", "--dry-run"])

        self.assertEqual(runs, [True])
        cfg_audit.assert_not_called()
        audit.assert_not_called()
        self.assertEqual(json.loads(self.state_file.read_text()), self.initial_state)

    def test_live_once_still_takes_lock_and_saves_state(self):
        lock = self._hold_lock()
        with patch.object(failover, "STATE_DIR", self.state_dir), \
                patch.object(failover, "STATE_FILE", self.state_file):
            with self.assertRaises(SystemExit) as ctx:
                failover.main(["once"])
        self.assertIn("already running", str(ctx.exception))

        lock.close()

        class FakePass:
            def __init__(self, state, dry_run=False, baseline=None):
                self.state = state
                self.dry_run = dry_run

            def run(self):
                self.state["history"].append({"event": "live_test"})

        with patch.object(failover, "STATE_DIR", self.state_dir), \
                patch.object(failover, "STATE_FILE", self.state_file), \
                patch.object(failover, "Pass", FakePass), \
                patch.object(failover, "configure_audit") as cfg_audit:
            failover.main(["once"])

        cfg_audit.assert_called_once()
        saved = json.loads(self.state_file.read_text())
        self.assertEqual(saved["history"], [{"event": "live_test"}])
