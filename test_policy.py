import time
import unittest

import policy

NOW = 1_800_000_000.0
LATER = NOW + 3600


def opt(id_, values, default=None):
    return {"id": id_, "values": values, "default": default}


CLAUDE_EFFORT = opt("effort", ["low", "medium", "high", "xhigh", "max", "ultrathink"], "medium")
CODEX_EFFORT = opt("reasoningEffort", ["low", "medium", "high", "xhigh", "max", "ultra"], "medium")
GEMINI_EFFORT = opt("thought_level", ["low", "medium", "high", "xhigh"], "high")

CATALOG = {
    "claudeAgent": {"enabled": True, "order": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"],
                    "models": {m: {"options": [CLAUDE_EFFORT]} for m in
                               ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"]}},
    "codex": {"enabled": True, "order": ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol"],
              "models": {m: {"options": [CODEX_EFFORT]} for m in
                         ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol"]}},
    "antigravity": {"enabled": True, "order": ["gemini-4-neon", "gemini-4-carbon", "gemini-pro-orchestrator-neon"],
                    "models": {m: {"options": [GEMINI_EFFORT]} for m in
                               ["gemini-4-neon", "gemini-4-carbon", "gemini-pro-orchestrator-neon"]}},
}


def acc(provider, name, used, active=False, extra=None, marks=(), usable=True):
    windows = None
    if used is not None:
        ids = {"claudeAgent": ["five_hour", "seven_day"], "codex": ["primary", "secondary"],
               "antigravity": ["gemini-5h", "gemini-weekly"]}[provider]
        windows = [{"id": i, "used": used, "resets_at": LATER} for i in ids]
        for wid, u in (extra or {}).items():
            windows.append({"id": wid, "used": u, "resets_at": LATER})
    return {"provider": provider, "name": name, "active": active, "windows": windows, "marks": list(marks),
            "usable": usable}


def accounts(claude=((("main", 50, True)),), codex=(("main", 50, True),), gemini=50):
    return {
        "claudeAgent": [acc("claudeAgent", n, u, a) for n, u, a in claude],
        "codex": [acc("codex", n, u, a) for n, u, a in codex],
        "antigravity": [acc("antigravity", "google", gemini, True)],
    }


def thread(provider, model, effort=None):
    key = {"claudeAgent": "effort", "codex": "reasoningEffort", "antigravity": "thought_level"}[provider]
    return {"provider": provider, "model": model, "options": [{"id": key, "value": effort}] if effort else []}


class Groups(unittest.TestCase):
    def test_groups(self):
        self.assertEqual(policy.group_of("claude-fable-5-2"), 0)
        self.assertEqual(policy.group_of("gemini-4-carbon"), 0)
        self.assertEqual(policy.group_of("gpt-6.3-astra"), 0)
        self.assertEqual(policy.group_of("claude-opus-5-5"), 1)
        self.assertEqual(policy.group_of("gemini-4-neon"), 1)
        self.assertEqual(policy.group_of("gpt-6.2-sol"), 1)
        self.assertEqual(policy.group_of("claude-sonnet-5-5"), 1)  # outside both groups -> default group

    def test_pick_model_newest_and_no_orchestrator(self):
        self.assertEqual(policy.pick_model(CATALOG, "codex", "astra"), "gpt-6.3-astra")
        self.assertEqual(policy.pick_model(CATALOG, "codex", "sol"), "gpt-6.2-sol")
        self.assertEqual(policy.pick_model(CATALOG, "claudeAgent", "fable"), "claude-fable-5-2")
        self.assertEqual(policy.pick_model(CATALOG, "antigravity", "neon"), "gemini-4-neon")
        self.assertEqual(policy.pick_model(CATALOG, "codex", "astra", {"codex": {"astra": "gpt-6.2-astra"}}),
                         "gpt-6.2-astra")


class Effort(unittest.TestCase):
    def test_same_level_when_available(self):
        self.assertEqual(policy.map_effort("xhigh", GEMINI_EFFORT["values"]), "xhigh")
        self.assertEqual(policy.map_effort("high", CODEX_EFFORT["values"]), "high")

    def test_caps_to_nearest_lower(self):
        self.assertEqual(policy.map_effort("max", GEMINI_EFFORT["values"]), "xhigh")
        self.assertEqual(policy.map_effort("ultrathink", GEMINI_EFFORT["values"]), "xhigh")

    def test_ultra_and_ultrathink_are_the_same_level(self):
        self.assertEqual(policy.map_effort("ultrathink", CODEX_EFFORT["values"]), "ultra")
        self.assertEqual(policy.map_effort("ultra", CLAUDE_EFFORT["values"]), "ultrathink")

    def test_default_effort_when_thread_never_set_one(self):
        self.assertEqual(policy.source_effort({"options": []}, CATALOG["antigravity"]["models"]["gemini-4-neon"]),
                         "high")


class Headroom(unittest.TestCase):
    def test_tightest_window(self):
        a = acc("claudeAgent", "x", 10)
        a["windows"][1]["used"] = 80
        self.assertEqual(policy.headroom(a, "claude-opus-5-5", NOW), 20)

    def test_fable_window_only_counts_for_fable(self):
        a = acc("claudeAgent", "x", 10, extra={"seven_day_fable": 100})
        self.assertEqual(policy.headroom(a, "claude-fable-5-2", NOW), 0)
        self.assertEqual(policy.headroom(a, "claude-opus-5-5", NOW), 90)

    def test_reset_windows_are_ignored(self):
        a = acc("codex", "x", 100)
        for w in a["windows"]:
            w["resets_at"] = NOW - 1
        self.assertEqual(policy.headroom(a, "gpt-6.2-sol", NOW), 100)

    def test_marks(self):
        a = acc("claudeAgent", "x", 0, marks=[{"scope": "fable", "until": LATER}])
        self.assertEqual(policy.headroom(a, "claude-fable-5-2", NOW), 0)
        self.assertEqual(policy.headroom(a, "claude-opus-5-5", NOW), 100)

    def test_unknown(self):
        self.assertIsNone(policy.headroom(acc("codex", "x", None), "gpt-6.2-sol", NOW))


class Decide(unittest.TestCase):
    def test_same_model_other_account_first(self):
        accs = accounts(claude=(("main", 100, True), ("alpha", 60, False)), codex=(("main", 0, True),), gemini=0)
        d = policy.decide(thread("claudeAgent", "claude-opus-5-5", "xhigh"), accs, CATALOG, NOW)
        self.assertEqual((d["kind"], d["provider"], d["account"], d["switch_account"], d["model"]),
                         ("same_provider", "claudeAgent", "alpha", True, "claude-opus-5-5"))
        self.assertEqual(d["options"], [{"id": "effort", "value": "xhigh"}])  # keeps its own selection

    def test_active_account_with_room_restarts_without_switch(self):
        accs = accounts(claude=(("main", 100, False), ("alpha", 20, True)))
        d = policy.decide(thread("claudeAgent", "claude-opus-5-5"), accs, CATALOG, NOW)
        self.assertEqual((d["kind"], d["account"], d["switch_account"]), ("same_provider", "alpha", False))

    def test_opus_goes_to_the_provider_with_most_left(self):
        accs = accounts(claude=(("main", 100, True),), codex=(("main", 70, True),), gemini=20)
        d = policy.decide(thread("claudeAgent", "claude-opus-5-5", "max"), accs, CATALOG, NOW)
        self.assertEqual((d["kind"], d["provider"], d["model"]), ("switch_provider", "antigravity", "gemini-4-neon"))
        self.assertEqual(d["options"], [{"id": "thought_level", "value": "xhigh"}])

    def test_fable_goes_to_neon_or_astra(self):
        accs = accounts(claude=(("main", 0, True),), codex=(("main", 10, True),), gemini=60)
        accs["claudeAgent"][0]["windows"].append({"id": "seven_day_fable", "used": 100, "resets_at": LATER})
        d = policy.decide(thread("claudeAgent", "claude-fable-5-2", "high"), accs, CATALOG, NOW)
        self.assertEqual((d["provider"], d["model"]), ("codex", "gpt-6.3-astra"))
        self.assertEqual(d["options"], [{"id": "reasoningEffort", "value": "high"}])

        accs = accounts(claude=(("main", 100, True),), codex=(("main", 80, True),), gemini=10)
        d = policy.decide(thread("claudeAgent", "claude-fable-5-2", "xhigh"), accs, CATALOG, NOW)
        self.assertEqual((d["provider"], d["model"]), ("antigravity", "gemini-4-neon"))
        self.assertEqual(d["options"], [{"id": "thought_level", "value": "xhigh"}])

    def test_astra_goes_to_neon_on_antigravity(self):
        accs = accounts(claude=(("main", 90, True),), codex=(("main", 100, True),), gemini=20)
        d = policy.decide(thread("codex", "gpt-6.3-astra", "xhigh"), accs, CATALOG, NOW)
        self.assertEqual((d["provider"], d["model"]), ("antigravity", "gemini-4-neon"))
        self.assertEqual(d["options"], [{"id": "thought_level", "value": "xhigh"}])

    def test_reverse_directions(self):
        accs = accounts(claude=(("main", 30, True),), codex=(("main", 100, True),), gemini=100)
        self.assertEqual(policy.decide(thread("codex", "gpt-6.3-astra"), accs, CATALOG, NOW)["model"],
                         "claude-fable-5-2")
        self.assertEqual(policy.decide(thread("codex", "gpt-6.2-sol"), accs, CATALOG, NOW)["model"],
                         "claude-opus-5-5")
        self.assertEqual(policy.decide(thread("antigravity", "gemini-4-neon"), accs, CATALOG, NOW)["model"],
                         "claude-opus-5-5")
        accs = accounts(claude=(("main", 100, True),), codex=(("main", 30, True),), gemini=100)
        self.assertEqual(policy.decide(thread("antigravity", "gemini-4-carbon"), accs, CATALOG, NOW)["model"],
                         "gpt-6.3-astra")

    def test_other_provider_needing_a_login_switch(self):
        accs = accounts(claude=(("main", 100, True),), codex=(("main", 95, True), ("alpha", 40, False)), gemini=100)
        d = policy.decide(thread("claudeAgent", "claude-opus-5-5"), accs, CATALOG, NOW)
        self.assertEqual((d["provider"], d["account"], d["switch_account"], d["model"]),
                         ("codex", "alpha", True, "gpt-6.2-sol"))

    def test_unusable_accounts_are_skipped(self):
        accs = accounts(claude=(("main", 100, True),), codex=(("main", 100, True), ("alpha", 0, False)), gemini=100)
        accs["codex"][1]["usable"] = False
        d = policy.decide(thread("codex", "gpt-6.2-sol"), accs, CATALOG, NOW)
        self.assertEqual(d["kind"], "wait")

    def test_wait_when_everything_is_out(self):
        accs = accounts(claude=(("main", 100, True),), codex=(("main", 95, True),), gemini=99)
        self.assertEqual(policy.decide(thread("claudeAgent", "claude-opus-5-5"), accs, CATALOG, NOW)["kind"], "wait")

    def test_known_room_beats_unknown(self):
        accs = accounts(claude=(("main", 100, True),), codex=(("main", None, True),), gemini=50)
        d = policy.decide(thread("claudeAgent", "claude-opus-5-5"), accs, CATALOG, NOW)
        self.assertEqual(d["provider"], "antigravity")

    def test_disabled_provider_is_skipped(self):
        cat = dict(CATALOG, antigravity=dict(CATALOG["antigravity"], enabled=False))
        accs = accounts(claude=(("main", 100, True),), codex=(("main", 50, True),), gemini=0)
        self.assertEqual(policy.decide(thread("claudeAgent", "claude-opus-5-5"), accs, cat, NOW)["provider"], "codex")


if __name__ == "__main__":
    unittest.main()
