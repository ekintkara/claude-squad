#!/usr/bin/env python3
"""Launcher session defaults: lean on by default, away summary off, Hindsight injection trimmed (capture untouched),
compaction kept on, and project profiles with on-demand (jit) skills instead of preloads."""

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))
import profiles  # noqa: E402

_spec = importlib.util.spec_from_file_location("launch_squad", ROOT / "bin" / "launch_squad.py")
launch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launch)


class LeanDefaultTests(unittest.TestCase):
    def test_lean_is_default_and_opt_out_works(self):
        self.assertTrue(launch.lean_enabled({}))
        self.assertTrue(launch.lean_enabled({"SQUAD_LEAN": "1"}))
        for off in ("0", "false", "off", "no"):
            self.assertFalse(launch.lean_enabled({"SQUAD_LEAN": off}), off)

    def test_main_flag_parsing_uses_the_default(self):
        src = (ROOT / "bin" / "launch_squad.py").read_text()
        self.assertIn("lean = lean_enabled()", src)
        self.assertIn('elif arg in ("--no-lean", "--full"):', src)

    def test_overlay_drops_plugins_but_not_hooks_or_user_skills(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SQUAD_AWAY_SUMMARY", None)
            ov = launch.session_overlay(True, keep_compaction=True, plugins={"superpowers@x": False, "postman@y": False})
        self.assertEqual(ov["enabledPlugins"], {"superpowers@x": False, "postman@y": False})
        self.assertTrue(ov["disableBundledSkills"])
        self.assertNotIn("hooks", ov)            # global hooks (memory, guardrail, telemetry) stay
        self.assertNotIn("skillOverrides", ov)   # user-level skills stay visible
        self.assertFalse(ov["awaySummaryEnabled"])
        self.assertTrue(ov["autoCompactEnabled"])
        self.assertTrue(ov["idleCompaction"])
        summary = launch.lean_summary(ov)
        self.assertIn("postman@y", summary)
        self.assertIn("superpowers@x", summary)
        self.assertIn("KEPT: hooks", summary)
        self.assertIn("SQUAD_LEAN=0", summary)

    def test_full_mode_and_no_ctx_limit(self):
        with mock.patch.dict(os.environ, {"SQUAD_AWAY_SUMMARY": "1"}):
            ov = launch.session_overlay(False, keep_compaction=False)
        self.assertEqual(ov, {})

    def test_lean_settings_reads_enabled_plugins_only(self):
        with tempfile.TemporaryDirectory() as d:
            home = pathlib.Path(d)
            (home / ".claude").mkdir()
            (home / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {"a@m": True, "b@m": False}}))
            with mock.patch.object(launch, "HOME", home):
                self.assertEqual(launch.lean_settings_dict(), {"enabledPlugins": {"a@m": False}, "disableBundledSkills": True})


class SessionEnvTests(unittest.TestCase):
    def env(self, **extra):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        cfg = pathlib.Path(d) / "coding-agent.json"
        cfg.write_text(json.dumps({"serverMode": "daemon"}))
        e = {"HINDSIGHT_CONFIG": str(cfg)}
        e.update(extra)
        return e, cfg

    def test_defaults(self):
        e, _ = self.env()
        notes = launch.apply_squad_session_env(e)
        self.assertEqual(e[launch.AWAY_SUMMARY_ENV], "0")
        self.assertEqual(e["HINDSIGHT_AUTO_INJECT"], "pages")
        self.assertEqual(e["HINDSIGHT_PAGE_SEARCH_LIMIT"], "3")
        self.assertNotIn("HINDSIGHT_DISABLE_HOOKS", e)  # memory capture must keep running
        self.assertNotIn("HINDSIGHT_DISABLED", e)
        self.assertTrue(any("away summary: off" in n for n in notes))
        self.assertTrue(any("capture unchanged" in n for n in notes))

    def test_user_values_win(self):
        e, _ = self.env(HINDSIGHT_AUTO_INJECT="reflect", CLAUDE_CODE_ENABLE_AWAY_SUMMARY="1")
        launch.apply_squad_session_env(e)
        self.assertEqual(e["HINDSIGHT_AUTO_INJECT"], "reflect")
        self.assertEqual(e[launch.AWAY_SUMMARY_ENV], "1")

    def test_opt_outs(self):
        e, _ = self.env(SQUAD_AWAY_SUMMARY="1", SQUAD_HINDSIGHT_FULL="1")
        self.assertEqual(launch.apply_squad_session_env(e), [])
        self.assertNotIn(launch.AWAY_SUMMARY_ENV, e)
        self.assertNotIn("HINDSIGHT_AUTO_INJECT", e)

    def test_user_enabled_away_summary_keeps_settings_overlay_on(self):
        e, _ = self.env(CLAUDE_CODE_ENABLE_AWAY_SUMMARY="1")
        notes = launch.apply_squad_session_env(e)
        self.assertFalse(any("away summary: off" in n for n in notes))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENABLE_AWAY_SUMMARY": "1"}):
            os.environ.pop("SQUAD_AWAY_SUMMARY", None)
            self.assertNotIn("awaySummaryEnabled", launch.session_overlay(False, keep_compaction=False))
        for off in ("0", "false"):
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENABLE_AWAY_SUMMARY": off}):
                os.environ.pop("SQUAD_AWAY_SUMMARY", None)
                self.assertFalse(launch.session_overlay(False, keep_compaction=False)["awaySummaryEnabled"], off)

    def test_legacy_auto_reflect_in_file_does_not_shadow_env_auto_inject(self):
        # hindsight resolveAutoInject(): autoInject (any layer, env included) wins; autoReflect is only a fallback.
        e, cfg = self.env()
        cfg.write_text(json.dumps({"autoReflect": True}))
        notes = launch.apply_squad_session_env(e)
        self.assertEqual(e["HINDSIGHT_AUTO_INJECT"], "pages")
        self.assertFalse(any("squad trim not applied" in n for n in notes))

    def test_config_file_shadowing_is_reported(self):
        e, cfg = self.env()
        cfg.write_text(json.dumps({"autoInject": "reflect", "harnesses": {"claude-code": {"pageSearchLimit": 9}}}))
        notes = launch.apply_squad_session_env(e)
        self.assertNotIn("HINDSIGHT_AUTO_INJECT", e)
        self.assertNotIn("HINDSIGHT_PAGE_SEARCH_LIMIT", e)
        self.assertTrue(any("squad trim not applied" in n for n in notes))


class JitSkillProfileTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.group = pathlib.Path(self.d.name) / "group"
        for n in ("sonar-a", "sonar-b", "azure-x", "other"):
            p = self.group / ".agents" / "skills" / n
            p.mkdir(parents=True)
            (p / "SKILL.md").write_text("---\nname: x\n---\n")
        self.cfg = pathlib.Path(self.d.name) / "profiles.json"
        self.cfg.write_text(json.dumps({"profiles": [{
            "name": "g", "match": [str(self.group), str(self.group) + "/*"],
            "agents": {"adversarial-reviewer": {"jit_skills": ["sonar-*"], "note": "Load Sonar only for code review."},
                       "plan-checker": {"skills": ["other"]},
                       "devops-engineer": {"skills": ["azure-x"]}},
            "hide_from_lead": ["sonar-*", "azure-*"]}]}))
        patcher = mock.patch.dict(os.environ, {"SQUAD_PROFILES": str(self.cfg)})
        patcher.start()
        self.addCleanup(patcher.stop)
        home = mock.patch.object(profiles, "HOME", pathlib.Path(self.d.name) / "nohome")
        home.start()
        self.addCleanup(home.stop)

    def test_jit_skills_are_not_preloaded_but_pointed_to(self):
        r = profiles.resolve(str(self.group / "repo"))
        rev = r["agents"]["adversarial-reviewer"]
        self.assertEqual(rev["skills"], [])
        self.assertEqual(rev["jit_skills"], ["sonar-a", "sonar-b"])
        self.assertEqual(r["skill_overrides"]["sonar-a"], "name-only")  # loadable by name, hidden from the lead
        agents = profiles.build_agents_json(r, ROOT / "claude-agents")
        a = agents["adversarial-reviewer"]
        self.assertEqual(a["skills"], ["diff-security-audit"])         # only the persona's own preload
        self.assertIn("Skills on demand (not preloaded): `sonar-a`, `sonar-b`", a["prompt"])
        self.assertIn("Load Sonar only for code review.", a["prompt"])
        self.assertIn("Edit", a["disallowedTools"])                    # restrictions survive the override

    def test_plan_checker_is_a_known_persona(self):
        r = profiles.resolve(str(self.group))
        self.assertIn("plan-checker", r["agents"])
        self.assertFalse(r["warnings"])

    def test_plain_skills_still_preload(self):
        r = profiles.resolve(str(self.group))
        agents = profiles.build_agents_json(r, ROOT / "claude-agents")
        self.assertIn("azure-x", agents["devops-engineer"]["skills"])
        self.assertNotIn("Skills on demand", agents["devops-engineer"]["prompt"])

    def test_pointer_is_bounded(self):
        line = profiles.jit_pointer([f"s{i}" for i in range(40)], "n" * 1000)
        self.assertIn("and 28 more", line)
        self.assertLess(len(line), 900)
        self.assertEqual(profiles.jit_pointer([], ""), "")

    def test_example_template_uses_jit_skills(self):
        ex = json.loads((ROOT / "templates" / "squad-profiles.example.json").read_text())
        for spec in ex["profiles"][0]["agents"].values():
            self.assertNotIn("skills", spec)
            self.assertIn("jit_skills", spec)


if __name__ == "__main__":
    unittest.main()
