#!/usr/bin/env python3
"""hooks/telemetry_hook.py (audit G12b, G5, G18): subagent usage from subagents/agent-<id>.jsonl attributed to its
agentType + agent_id and de-duplicated by message id, away-summary recaps tagged as idle cost, item/phase hints on
SubagentStart, and the synchronous SubagentStop reply cap (--reply-cap). Subprocesses + temp dirs only."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = str(ROOT / "hooks" / "telemetry_hook.py")
sys.path.insert(0, str(ROOT / "hooks"))


def aline(mid, model, cw, cr, out, side=False):
    return json.dumps({"type": "assistant", "isSidechain": side, "uuid": f"u-{mid}-{out}",
                       "message": {"id": mid, "role": "assistant", "model": model, "content": [{"type": "text", "text": "x"}],
                                   "usage": {"input_tokens": 1, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
                                             "output_tokens": out}}}) + "\n"


class HookBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="squad-hook-test-"))
        self.tel = self.tmp / "tel"
        self.proj = self.tmp / "proj"
        self.sid = "sess-1"
        (self.proj / self.sid / "subagents").mkdir(parents=True)
        self.main = self.proj / f"{self.sid}.jsonl"
        self.main.write_text(aline("m0", "claude-sonnet-5-5", 10, 100, 5))

    def env(self, extra=None):
        env = os.environ.copy()
        for k in ("SQUAD_TELEMETRY_DISABLED", "SQUAD_LAUNCH_PID", "SQUAD_WORKER", "SQUAD_REPLY_CAP_BYTES", "SQUAD_REPLY_CAP_AGENTS",
                  "SQUAD_ITEM", "SQUAD_PHASE", "SQUAD_TASK_SLUG"):
            env.pop(k, None)
        env.update({"SQUAD_TELEMETRY_DIR": str(self.tel), "SQUAD_ACTIVE_PERSONA": "squad-dispatcher",
                    "SQUAD_USAGE_STATE_DIR": str(self.tmp / "state")})
        env.update(extra or {})
        return env

    def run_hook(self, payload, args=(), extra=None):
        return subprocess.run([sys.executable, HOOK, *args], input=json.dumps(payload), text=True, capture_output=True,
                              env=self.env(extra), check=True)

    def events(self, typ=None):
        f = self.tel / "events.jsonl"
        evs = [json.loads(x) for x in f.read_text().splitlines()] if f.is_file() else []
        return [e for e in evs if typ is None or e["type"] == typ]

    def sub(self, aid, agent_type, lines, description="Phase 1 plan AB#4321"):
        d = self.proj / self.sid / "subagents"
        (d / f"agent-{aid}.jsonl").write_text("".join(lines))
        (d / f"agent-{aid}.meta.json").write_text(json.dumps({"agentType": agent_type, "description": description}))
        return d / f"agent-{aid}.jsonl"


class SubagentUsageTests(HookBase):
    def test_subagent_stop_books_usage_on_agent_type_and_id_without_double_counting(self):
        # one API response streamed as 3 lines with the same message id: counted once (the audit saw ~2x without this)
        t = self.sub("a1", "oracle-architect", [aline("s1", "claude-opus-5-5", 100, 0, 10, True), aline("s1", "claude-opus-5-5", 100, 0, 10, True),
                                                 aline("s1", "claude-opus-5-5", 100, 0, 40, True), aline("s2", "claude-opus-5-5", 0, 200, 5, True)])
        payload = {"hook_event_name": "SubagentStop", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
                   "agent_id": "a1", "agent_type": "oracle-architect", "agent_transcript_path": str(t), "last_assistant_message": "done"}
        self.run_hook(payload)
        self.run_hook(payload)  # a repeated hook adds nothing
        u = [e for e in self.events("usage") if e["from"] == "oracle-architect"]
        self.assertEqual(len(u), 1)
        p = u[0]["payload"]
        self.assertEqual((p["cw"], p["cr"], p["out"], p["agent_id"], p["turns"]), (100, 200, 45, "a1", 2))
        self.assertNotIn("idle", p)

    def test_unlabelled_sibling_transcripts_get_agent_type_and_id_from_meta(self):
        self.sub("bg7", "adversarial-reviewer", [aline("r1", "claude-opus-5-5", 50, 0, 3, True)])
        self.run_hook({"hook_event_name": "Stop", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
                       "last_assistant_message": "ok"})
        u = [e for e in self.events("usage") if e["from"] == "adversarial-reviewer"][0]
        self.assertEqual(u["payload"]["agent_id"], "bg7")

    def test_away_summary_recap_is_tagged_idle(self):
        # Claude Code's recap runs as a fork of the lead itself: SubagentStop with agent_type == the lead persona
        t = self.sub("rc1", "squad-dispatcher", [aline("w1", "claude-sonnet-5-5", 300, 90000, 400, True)], description="")
        self.run_hook({"hook_event_name": "SubagentStop", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
                       "agent_id": "rc1", "agent_type": "squad-dispatcher", "agent_transcript_path": str(t),
                       "last_assistant_message": "Goal: deliver the items. Next, I wait for the results."})
        tagged = [e for e in self.events("usage") if e["payload"].get("idle") == "away_summary"]
        self.assertEqual(len(tagged), 1)
        self.assertEqual(tagged[0]["payload"]["cr"], 90000)
        import sqlite3
        con = sqlite3.connect(str(self.tel / "metrics.db"))
        self.assertEqual(con.execute("SELECT COUNT(*) FROM usage WHERE reason='away_summary'").fetchone()[0], 1)
        con.close()

    def test_real_delegation_is_not_idle(self):
        t = self.sub("d1", "debugger", [aline("x1", "claude-sonnet-5-5", 10, 10, 1, True)], description="")
        self.run_hook({"hook_event_name": "SubagentStop", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
                       "agent_id": "d1", "agent_type": "debugger", "agent_transcript_path": str(t), "last_assistant_message": "fixed"})
        self.assertFalse([e for e in self.events("usage") if e["payload"].get("idle")])

    def test_subagent_start_carries_item_and_phase_from_spawn_description(self):
        self.sub("p1", "oracle-architect", [], description="Faz 2 plan AB#3752")
        self.run_hook({"hook_event_name": "SubagentStart", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
                       "agent_id": "p1", "agent_type": "oracle-architect"})
        d = self.events("delegate")[0]
        self.assertEqual((d.get("item"), d.get("phase")), ("3752", "phase2"))

    def test_env_item_wins_over_description(self):
        self.sub("p2", "oracle-architect", [], description="plan AB#3752")
        self.run_hook({"hook_event_name": "SubagentStart", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
                       "agent_id": "p2", "agent_type": "oracle-architect"}, extra={"SQUAD_ITEM": "9001", "SQUAD_PHASE": "review"})
        d = self.events("delegate")[0]
        self.assertEqual((d.get("item"), d.get("phase")), ("9001", "review"))


class ReplyCapTests(HookBase):
    def stop(self, agent="oracle-architect", text="x" * 5000, aid="c1", **kw):
        p = {"hook_event_name": "SubagentStop", "session_id": self.sid, "transcript_path": str(self.main), "cwd": "/tmp/p",
             "agent_id": aid, "agent_type": agent, "last_assistant_message": text, "stop_hook_active": False}
        p.update(kw)
        return p

    def cap(self, payload, extra=None):
        out = self.run_hook(payload, args=("--reply-cap",), extra=extra).stdout.strip()
        return json.loads(out) if out else None

    def test_long_reply_of_a_squad_subagent_is_sent_back_once(self):
        d = self.cap(self.stop())
        self.assertEqual(d["decision"], "block")
        self.assertIn("5000 bytes", d["reason"])
        self.assertIn("at most 5 lines", d["reason"])
        self.assertIsNone(self.cap(self.stop()))  # same agent id: never blocked twice
        self.assertFalse(self.events())             # cap mode emits no telemetry (the async hook does that)

    def test_short_reply_passes(self):
        self.assertIsNone(self.cap(self.stop(text="path: .ai/plan.md\nKARAR: GO\nopen: none")))

    def test_stop_hook_active_passes(self):
        self.assertIsNone(self.cap(self.stop(stop_hook_active=True)))

    def test_lead_builtin_and_foreign_agents_pass(self):
        self.assertIsNone(self.cap(self.stop(agent="squad-dispatcher", aid="l1")))   # the lead (and its away recap)
        self.assertIsNone(self.cap(self.stop(agent="architect-lead", aid="l2")))
        self.assertIsNone(self.cap(self.stop(agent="Explore", aid="l3")))            # not a squad persona
        self.assertIsNone(self.cap(self.stop(agent="", aid="l4")))

    def test_outside_squad_sessions_and_workers_pass(self):
        self.assertIsNone(self.cap(self.stop(aid="o1"), extra={"SQUAD_ACTIVE_PERSONA": ""}))
        self.assertIsNone(self.cap(self.stop(aid="o2"), extra={"SQUAD_WORKER": "1"}))

    def test_cap_is_configurable_and_can_be_disabled(self):
        self.assertIsNone(self.cap(self.stop(aid="k1"), extra={"SQUAD_REPLY_CAP_BYTES": "0"}))
        self.assertIsNone(self.cap(self.stop(aid="k2"), extra={"SQUAD_REPLY_CAP_BYTES": "10000"}))
        self.assertEqual(self.cap(self.stop(text="y" * 300, aid="k3"), extra={"SQUAD_REPLY_CAP_BYTES": "200"})["decision"], "block")
        self.assertEqual(self.cap(self.stop(agent="Explore", aid="k4"), extra={"SQUAD_REPLY_CAP_AGENTS": "Explore"})["decision"], "block")

    def test_reply_read_from_subagent_transcript_when_payload_lacks_it(self):
        t = self.proj / self.sid / "subagents" / "agent-t1.jsonl"
        t.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "z" * 6000}]}}) + "\n")
        p = self.stop(aid="t1")
        p.pop("last_assistant_message")
        p["agent_transcript_path"] = str(t)
        self.assertEqual(self.cap(p)["decision"], "block")

    def test_multibyte_text_is_measured_in_bytes(self):
        self.assertEqual(self.cap(self.stop(text="ş" * 2100, aid="mb"))["decision"], "block")  # 2100 chars = 4200 bytes

    def test_capped_agent_rules(self):
        import telemetry_hook as th
        self.assertTrue(th._capped_agent("oracle-architect", "squad-dispatcher"))
        self.assertTrue(th._capped_agent("adversarial-reviewer", "squad-dispatcher"))  # Write denied, but Bash can write the scratch dir
        self.assertFalse(th._capped_agent("squad-dispatcher", "squad-dispatcher"))
        self.assertFalse(th._capped_agent("../etc/passwd", "squad-dispatcher"))


if __name__ == "__main__":
    unittest.main()
