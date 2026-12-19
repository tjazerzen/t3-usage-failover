import unittest

import failover
import policy
import usage

NOW = 1_800_000_000.0

TOGGLER = {
    "usage": {
        "main": {"fetched_at": NOW - 9000, "windows": {
            "seven_day": {"u": 100.0, "resets_at": "2027-01-20T13:00:00+00:00"},
            "seven_day_fable": {"u": 45.0, "resets_at": "2027-01-20T13:00:00+00:00"}}},
        "alpha": {"fetched_at": NOW - 600, "windows": {
            "five_hour": {"u": 52.0, "resets_at": "2027-01-16T18:00:00+00:00"},
            "seven_day": {"u": 11.0, "resets_at": "2027-01-23T08:00:00+00:00"}}},
    },
    "codex_usage": {
        "main": {"fetched_at": NOW - 60, "limit_reached": False, "windows": {
            "primary": {"u": 0.0, "resets_at": "2027-01-16T18:39:15+00:00"}}},
        "alpha": {"fetched_at": NOW - 60, "limit_reached": True, "windows": {
            "primary": {"u": 79.0, "resets_at": "2027-01-21T23:22:55+00:00"}}},
    },
    "antigravity": {"checked_at": NOW - 120, "windows": {
        "gemini-5h": {"u": 3.0, "resets_at": "2027-01-16T16:46:01Z"},
        "gemini-weekly": {"u": 94.0, "resets_at": "2027-01-18T12:36:40Z"}}},
}

T3_USAGE = {
    "claudeAgent": {"checkedAt": "2027-01-15T08:00:00Z",  # newer than the toggler's alpha reading
                    "windows": [{"id": "five_hour", "usedPercent": 90, "resetsAt": "2027-01-16T18:00:00Z"},
                                {"id": "seven_day", "usedPercent": 12, "resetsAt": "2027-01-23T08:00:00Z"}]},
}


class BuildAccounts(unittest.TestCase):
    def build(self, **kw):
        return usage.build_accounts(T3_USAGE, toggler=TOGGLER, claude=(["main", "alpha"], "alpha", 0),
                                    codex=(["main", "alpha"], "main"), **kw)

    def test_claude_live_account_uses_fresher_t3_reading(self):
        accs = self.build()
        alpha = next(a for a in accs["claudeAgent"] if a["name"] == "alpha")
        self.assertTrue(alpha["active"])
        self.assertEqual(policy.headroom(alpha, "claude-opus-5-5", NOW), 10)
        main = next(a for a in accs["claudeAgent"] if a["name"] == "main")
        self.assertEqual(policy.headroom(main, "claude-opus-5-5", NOW), 0)

    def test_codex_limit_reached_means_full(self):
        accs = self.build()
        alpha = next(a for a in accs["codex"] if a["name"] == "alpha")
        self.assertEqual(policy.headroom(alpha, "gpt-6.2-sol", NOW), 0)

    def test_antigravity_single_account(self):
        accs = self.build()
        self.assertEqual(len(accs["antigravity"]), 1)
        self.assertEqual(round(policy.headroom(accs["antigravity"][0], "gemini-4-neon", NOW)), 6)

    def test_marks_attach_to_their_account(self):
        accs = self.build(marks=[{"provider": "codex", "account": "main", "scope": "all", "until": NOW + 60}])
        main = next(a for a in accs["codex"] if a["name"] == "main")
        self.assertEqual(policy.headroom(main, "gpt-6.2-sol", NOW), 0)


class Eligible(unittest.TestCase):
    def thread(self, **kw):
        t = {"id": "t", "status": "failed", "lastErrorClass": "usage_limit", "providerInstanceId": "claudeAgent",
             "archivedAt": None, "deletedAt": None, "settledOverride": None, "pendingRuntimeRequest": None,
             "latestRunCompletedAt": "2027-01-15T08:00:00Z", "usageLimitResetAt": "2027-01-15T12:00:00Z"}
        t.update(kw)
        return t

    def test_fresh_limit_failure(self):
        base = usage.parse_time("2027-01-15T07:00:00Z")
        self.assertTrue(failover.eligible(self.thread(), base, base + 7200))

    def test_excluded(self):
        base = usage.parse_time("2027-01-15T07:00:00Z")
        now = base + 7200
        for kw in ({"status": "completed"}, {"lastErrorClass": "provider_error"}, {"providerInstanceId": "pi"},
                   {"settledOverride": "settled"}, {"archivedAt": "2027-01-15T09:00:00Z"},
                   {"pendingRuntimeRequest": {"id": "x"}}, {"latestRunCompletedAt": "2027-01-15T06:00:00Z"}):
            self.assertFalse(failover.eligible(self.thread(**kw), base, now), kw)
        self.assertFalse(failover.eligible(self.thread(), base, usage.parse_time("2027-01-17T12:00:00Z")))


class FailureScope(unittest.TestCase):
    def test_fable_only(self):
        a = {"windows": [{"id": "five_hour", "used": 40}, {"id": "seven_day", "used": 30},
                         {"id": "seven_day_fable", "used": 100}]}
        self.assertEqual(failover.failure_scope(a, "claude-fable-5-2"), ("fable", True))
        self.assertEqual(failover.failure_scope(a, "claude-opus-5-5"), ("all", True))

    def test_whole_account(self):
        a = {"windows": [{"id": "five_hour", "used": 100}, {"id": "seven_day_fable", "used": 100}]}
        self.assertEqual(failover.failure_scope(a, "claude-fable-5-2"), ("all", True))

    def test_guess_when_readings_show_nothing_spent(self):
        a = {"windows": [{"id": "five_hour", "used": 40}, {"id": "seven_day_fable", "used": 60}]}
        self.assertEqual(failover.failure_scope(a, "claude-fable-5-2"), ("all", False))


class CodexReadingAttribution(unittest.TestCase):
    T3 = {"codex": {"checkedAt": NOW, "windows": [{"id": "primary", "usedPercent": 70, "resetsAt": None}]}}

    def build(self, **kw):
        return usage.build_accounts(self.T3, toggler=TOGGLER, claude=([], None, 0),
                                    codex=(["main", "alpha"], "main"), **kw)

    def main(self, accs):
        return next(a for a in accs["codex"] if a["name"] == "main")

    def test_reading_after_server_start_counts(self):
        accs = self.build(codex_effective="main", codex_since=NOW - 600)
        self.assertEqual(policy.headroom(self.main(accs), "gpt-6.2-sol", NOW), 30)

    def test_reading_older_than_server_is_ignored(self):
        accs = self.build(codex_effective="main", codex_since=NOW + 60)
        self.assertEqual(policy.headroom(self.main(accs), "gpt-6.2-sol", NOW), 100)  # toggler's reading

    def test_unknown_server_account_gets_no_t3_reading(self):
        accs = self.build(codex_effective=None, codex_since=NOW - 600)
        self.assertEqual(policy.headroom(self.main(accs), "gpt-6.2-sol", NOW), 100)


class LoginErrors(unittest.TestCase):
    def test_login_phrases(self):
        for text in ("API Error: 401 Unauthorized", "OAuth token has expired. Please run /login",
                     "Not logged in"):
            self.assertTrue(failover.is_login_error(text), text)

    def test_not_login(self):
        for text in ("prompt is too long: 210000 tokens > 200000 maximum context", "max_tokens exceeded",
                     "rate limit reached", "Codex usage limit; try again at 5pm", None):
            self.assertFalse(failover.is_login_error(text), text)


class Eligibility(unittest.TestCase):
    base = usage.parse_time("2027-01-15T07:00:00Z")

    def thread(self, **kw):
        return Eligible.thread(None, **kw)

    def test_auto_settled_scheduled_thread_counts(self):
        t = self.thread(settledOverride="settled", settledAt="2027-01-15T08:00:01Z")
        self.assertTrue(failover.eligible(t, self.base, self.base + 7200))

    def test_snoozed_by_a_person(self):
        t = self.thread(snoozedUntil="2027-01-15T20:00:00Z")
        self.assertFalse(failover.eligible(t, self.base, self.base + 7200))
        t = self.thread(snoozedUntil="2027-01-15T20:00:00Z", limitRecovery={"snooze": True})
        self.assertTrue(failover.eligible(t, self.base, self.base + 7200))


def make_pass(threads, state=None):
    state = state or {"marks": [], "threads": {}, "history": [], "codex_effective": None, "last_switch": {},
                      "baseline": 0}
    p = failover.Pass(state, dry_run=True, quiet=True)
    p.threads, p.by_id = threads, {t["id"]: t for t in threads}
    return p


class SubagentHold(unittest.TestCase):
    FAILED = usage.parse_time("2027-01-15T08:00:00Z")

    def threads(self, parent=None, sibling=None, grandparent=False):
        parent_t = {"id": "p", "status": "idle", "latestRunStartedAt": "2027-01-15T07:00:00Z", **(parent or {})}
        if grandparent:
            parent_t["lineage"] = {"parentThreadId": "gp", "relationshipToParent": "subagent"}
        child = {"id": "c", "lineage": {"parentThreadId": "p", "relationshipToParent": "subagent"}}
        out = [parent_t, child]
        if grandparent:
            out.insert(0, {"id": "gp", "status": "idle"})
        if sibling:
            out.append({"id": "s", "title": "retry", "lineage": {"parentThreadId": "p"}, "createdAt": sibling})
        return out

    def hold(self, now_offset=60, **kw):
        p = make_pass(self.threads(**kw))
        p.now = self.FAILED + now_offset
        return p.subagent_hold(p.by_id["c"], self.FAILED)

    def test_escalate_when_parent_is_idle_or_running(self):
        self.assertIsNone(self.hold())
        self.assertIsNone(self.hold(parent={"status": "running", "latestRunStartedAt": "2027-01-15T08:00:10Z"}))
        self.assertIsNone(self.hold(sibling="2027-01-15T08:00:30Z"))

    def test_skip_when_parent_ineligible_or_nested(self):
        for kw in (
            {"parent": {"archivedAt": "2027-01-15T08:01:00Z"}},
            {"parent": {"settledOverride": "settled"}},
            {"parent": {"pendingRuntimeRequest": {"id": "req"}}},
            {"parent": {"snoozedUntil": "2027-01-15T12:00:00Z"}},
            {"parent": {"status": "failed"}},
            {"parent": {"status": "cancelled"}},
            {"grandparent": True},
        ):
            self.assertEqual(self.hold(**kw)[0], "skip", kw)


class CodexBusy(unittest.TestCase):
    def test_running_and_recent_provider_subagents(self):
        now = usage.parse_time("2027-01-15T08:00:00Z")
        threads = [
            {"id": "a", "providerInstanceId": "codex", "status": "running"},
            {"id": "b", "providerInstanceId": "codex", "status": "idle", "creationSource": "provider",
             "updatedAt": "2027-01-15T07:59:00Z"},
            {"id": "c", "providerInstanceId": "codex", "status": "idle", "creationSource": "provider",
             "updatedAt": "2027-01-15T07:00:00Z"},
            {"id": "d", "providerInstanceId": "claudeAgent", "status": "running"},
            {"id": "e", "providerInstanceId": "codex", "status": "idle"},
        ]
        self.assertEqual([t["id"] for t in failover.codex_threads_busy(threads, now)], ["a", "b"])


class SwitchCooldown(unittest.TestCase):
    def test_no_second_switch_soon(self):
        p = make_pass([])
        p.now = NOW
        p.t3_pid = None  # no Codex restart possible either
        p.codex_busy = []
        p.claude_info = (["main", "alpha"], "alpha", NOW - 300)  # switched 5 minutes ago
        p.state["codex_effective"] = {"pids": [], "account": "main", "since": NOW - 3600}
        p.accounts = usage.build_accounts({}, toggler=TOGGLER, claude=p.claude_info,
                                          codex=(["main", "alpha"], "main"))
        accs = p.accounts_for_decision()
        usable = {(a["provider"], a["name"]): a["usable"] for prov in accs.values() for a in prov}
        self.assertFalse(usable[("claudeAgent", "main")])
        self.assertTrue(usable[("claudeAgent", "alpha")])
        self.assertTrue(usable[("codex", "main")])
        self.assertFalse(usable[("codex", "alpha")])


if __name__ == "__main__":
    unittest.main()
