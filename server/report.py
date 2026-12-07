#!/usr/bin/env python3
"""
Metrics report for claude-squad: reads the content-free ledger (server/metrics.py) and turns it into numbers and
concrete improvement findings. Stdlib only, 0 LLM tokens.

  python3 server/report.py [--days 7] [--repo NAME] [--json]        (also: claude-squad --report)

Every finding carries its evidence and a suggestion; thresholds need a minimum sample so a quiet week produces no noise.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from typing import Any

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
import metrics  # noqa: E402
import usage as usage_mod  # noqa: E402

INLINE_HEAVY_TOOLS = 8
GATE_PHASE_FACTOR = 3   # a skill phase with build/test/git gates legitimately needs this many times more lead tool calls
LONG_TURN_S = 600


def _q(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    return list(con.execute(sql, args))


def _pct(a: float, b: float) -> float:
    return round(100.0 * a / b, 1) if b else 0.0


def _percentile(vals: list[float], p: float) -> float:
    """Nearest-rank percentile."""
    if not vals:
        return 0.0
    vals = sorted(vals)
    return round(vals[max(0, math.ceil(p * len(vals)) - 1)], 1)


def compute(days: int = 7, repo: str = "") -> dict[str, Any]:
    metrics.ensure_backfill()  # first use: import whatever the detail logs still hold (one-time, idempotent)
    since = time.time() - days * 86400
    con = metrics.connect()
    try:
        rflt, rargs = (" AND repo=?", (repo,)) if repo else ("", ())
        turns = _q(con, f"SELECT * FROM turns WHERE start_ts>=?{rflt}", (since, *rargs))
        runs = _q(con, f"SELECT * FROM runs WHERE start_ts>=?{rflt}", (since, *rargs))
        usage_rows = _q(con, f"SELECT * FROM usage WHERE ts>=?{rflt}", (since, *rargs))
        inc = _q(con, f"SELECT * FROM incidents WHERE ts>=?{rflt}", (since, *rargs))
        outc = _q(con, f"SELECT * FROM outcomes WHERE ts>=?{rflt}", (since, *rargs))
        dayflt = time.strftime("%Y-%m-%d", time.localtime(since))
        tools = _q(con, "SELECT tool, SUM(calls) calls, SUM(fails) fails, SUM(blocked) blocked, SUM(total_ms) ms FROM tool_daily "
                        f"WHERE day>=?{rflt} GROUP BY tool ORDER BY calls DESC", (dayflt, *rargs))  # all tools: totals must not depend on the display limit
        tool_agent = _q(con, "SELECT agent, SUM(calls) calls, SUM(fails) fails, SUM(blocked) blocked FROM tool_daily "
                             f"WHERE day>=?{rflt} GROUP BY agent", (time.strftime("%Y-%m-%d", time.localtime(since)), *rargs))
        fb = _q(con, "SELECT f.rating, f.turn_id FROM feedback f JOIN turns t ON t.id=f.turn_id WHERE t.start_ts>=?" + (" AND t.repo=?" if repo else ""),
                (since, *rargs))
    finally:
        con.close()

    now = time.time()
    done = [t for t in turns if t["end_ts"] is not None and t["status"] == "ok"]
    interrupted = [t for t in turns if t["status"] == "interrupted" or (t["end_ts"] is None and now - t["start_ts"] > 1800)]
    durs = [t["duration_s"] for t in done if t["duration_s"] is not None]
    claude_rows = [u for u in usage_rows if any(k in (u["model"] or "").lower() for k in ("opus", "sonnet", "haiku", "claude")) and u["source"] != "estimated"]
    tin = sum(u["tok_in"] + u["tok_cw"] + u["tok_cr"] for u in claude_rows)   # cache hit only makes sense for Claude transcripts
    cache_hit = round(sum(u["tok_cr"] for u in claude_rows) / tin, 3) if tin else 0.0
    total_units = round(sum(t["units"] for t in turns), 1)

    overview = {
        "days": days, "turns": len(turns), "turns_ok": len(done), "turns_interrupted": len(interrupted),
        "avg_duration_s": round(sum(durs) / len(durs), 1) if durs else 0, "p50_duration_s": _percentile(durs, 0.5), "p90_duration_s": _percentile(durs, 0.9),
        "units": total_units, "units_per_turn": round(total_units / len(turns), 1) if turns else 0, "cache_hit": cache_hit,
        "tok_out": sum(t["tok_out"] for t in turns), "delegations_per_turn": round(sum(t["delegations"] for t in turns) / len(turns), 2) if turns else 0,
        "feedback_up": sum(1 for r in fb if r["rating"] > 0), "feedback_down": sum(1 for r in fb if r["rating"] < 0),
    }

    # per agent (runs) + the lead's own work
    agents: dict[str, dict[str, Any]] = {}
    for r in runs:
        a = agents.setdefault(f"{r['agent']}", {"agent": r["agent"], "kind": r["kind"], "runs": 0, "ok": 0, "fail": 0, "interrupted": 0, "orphaned": 0, "running": 0, "dur": [], "units": 0.0, "tools": 0, "tool_fail": 0, "blocked": 0, "failover": 0})
        a["runs"] += 1
        st = r["status"] if r["status"] in ("ok", "fail", "interrupted", "orphaned") else "running"  # NULL = still open
        a[st] += 1
        if r["duration_s"]:
            a["dur"].append(r["duration_s"])
        a["units"] += r["units"] or 0
        a["tools"] += r["tools"]; a["tool_fail"] += r["tool_fail"]; a["blocked"] += r["blocked"]; a["failover"] += r["failover"]
    agent_rows = []
    for a in agents.values():
        d = a.pop("dur")
        a["avg_duration_s"] = round(sum(d) / len(d), 1) if d else 0
        a["units"] = round(a["units"], 1)
        a["success_pct"] = _pct(a["ok"], a["ok"] + a["fail"] + a["interrupted"])   # running/orphaned runs are unknown, not failures
        a["tool_fail_pct"] = _pct(a["tool_fail"], a["tools"])
        agent_rows.append(a)
    agent_rows.sort(key=lambda a: -a["units"])
    def _gate_phase(t: sqlite3.Row) -> bool:
        """The ledger is content-free (no commands), so a skill phase running dotnet/npm/vitest/git gates is recognised by
        its footprint: the turn carries a task slug, or it produced a tests outcome (a gate run) inside its time window."""
        if t["task"]:
            return True
        end = t["end_ts"] if t["end_ts"] is not None else float("inf")
        return any(o["kind"] == "tests" and o["repo"] == t["repo"] and t["start_ts"] <= o["ts"] <= end for o in outc)

    def _inline_heavy(t: sqlite3.Row) -> bool:
        limit = INLINE_HEAVY_TOOLS * (GATE_PHASE_FACTOR if _gate_phase(t) else 1)
        return t["tools_inline"] >= limit and t["delegations"] == 0

    lead = {
        "turns": len(turns), "tools_inline": sum(t["tools_inline"] for t in turns),
        "turns_with_delegation": sum(1 for t in turns if t["delegations"]),
        "turns_inline_heavy": [t for t in turns if _inline_heavy(t)],
    }
    lead["inline_heavy_count"] = len(lead["turns_inline_heavy"])
    lead["inline_heavy_units"] = round(sum(t["units"] for t in lead.pop("turns_inline_heavy")), 1)

    by_model: dict[str, dict[str, float]] = {}
    by_day: dict[str, dict[str, float]] = {}
    est = 0
    for u in usage_rows:
        m = by_model.setdefault(u["model"] or "?", {"units": 0.0, "in": 0, "cw": 0, "cr": 0, "out": 0})
        m["units"] += u["units"]; m["in"] += u["tok_in"]; m["cw"] += u["tok_cw"]; m["cr"] += u["tok_cr"]; m["out"] += u["tok_out"]
        d = by_day.setdefault(time.strftime("%Y-%m-%d", time.localtime(u["ts"])), {"units": 0.0, "turns": 0})
        d["units"] += u["units"]
        if u["source"] == "estimated":
            est += 1
    for t in turns:
        by_day.setdefault(time.strftime("%Y-%m-%d", time.localtime(t["start_ts"])), {"units": 0.0, "turns": 0})["turns"] += 1
    for m in by_model.values():
        m["units"] = round(m["units"], 1)

    kinds: dict[str, int] = {}
    for i in inc:
        kinds[i["kind"]] = kinds.get(i["kind"], 0) + 1
    blocked_top: dict[tuple, int] = {}
    for i in inc:
        if i["kind"] == "blocked":
            k = (i["agent"], i["tool"]); blocked_top[k] = blocked_top.get(k, 0) + 1
    compacts = [i["value"] for i in inc if i["kind"] == "compact" and i["value"]]
    test_runs = [o for o in outc if o["kind"] == "tests"]
    qa = [o for o in outc if o["kind"] == "qa_verdict"]
    wres = [o for o in outc if o["kind"] == "worker_result"]
    worker_runs = [r for r in runs if r["kind"] == "worker"]

    quality = {
        "tool_calls": sum(t["calls"] for t in tools), "tool_fail_pct": _pct(sum(t["fails"] for t in tools), sum(t["calls"] for t in tools)),
        "blocked": kinds.get("blocked", 0), "blocked_top": [{"agent": a, "tool": b, "n": n} for (a, b), n in sorted(blocked_top.items(), key=lambda kv: -kv[1])[:5]],
        "failovers": kinds.get("failover", 0), "worker_runs": len(worker_runs),
        "provider_down_events": kinds.get("provider_down", 0), "provider_down_seconds": round(sum(i["value"] for i in inc if i["kind"] == "provider_down")),
        "compactions": len(compacts), "avg_ctx_before_compact": round(sum(compacts) / len(compacts)) if compacts else 0,
        "test_runs": len(test_runs), "test_pass_pct": _pct(sum(1 for o in test_runs if o["ok"]), len(test_runs)),
        "qa_verdicts": len(qa), "qa_pass_pct": _pct(sum(1 for o in qa if o["ok"]), len(qa)),
        "worker_results": len(wres), "worker_result_ok_pct": _pct(sum(1 for o in wres if o["ok"]), len(wres)),
    }
    efficiency = {
        "avg_rereads_per_turn": round(sum(t["rereads"] for t in turns) / len(turns), 2) if turns else 0,
        "turns_with_repeat_fail": sum(1 for t in turns if t["repeat_fail"]),
        "long_turns": sum(1 for t in done if (t["duration_s"] or 0) > LONG_TURN_S),
        "avg_tools_per_turn": round(sum(t["tools"] for t in turns) / len(turns), 1) if turns else 0,
    }
    expensive = [{"id": t["id"], "repo": t["repo"], "duration_s": t["duration_s"], "units": round(t["units"], 1), "tools": t["tools"],
                  "delegations": t["delegations"]} for t in sorted(turns, key=lambda t: -t["units"])[:5]]

    rep = {
        "overview": overview, "agents": agent_rows, "lead": lead, "models": by_model, "days": dict(sorted(by_day.items())),
        "tools": [{"tool": t["tool"], "calls": t["calls"], "fail_pct": _pct(t["fails"], t["calls"]), "blocked": t["blocked"],
                   "avg_ms": round(t["ms"] / t["calls"]) if t["calls"] else 0} for t in tools],
        "tool_agents": [{"agent": t["agent"], "calls": t["calls"], "fail_pct": _pct(t["fails"], t["calls"]), "blocked": t["blocked"]} for t in tool_agent],
        "quality": quality, "efficiency": efficiency, "expensive_turns": expensive,
        "estimated_usage_events": est, "usage_events": len(usage_rows),
    }
    rep["items"] = item_metrics(runs, usage_rows, outc)
    rep["engines"] = engine_metrics(runs)
    rep["idle"] = idle_cost(usage_rows, sum(u["units"] for u in usage_rows), sum(u["units"] for u in usage_rows if u["agent"] in metrics.LEADS))
    rep["otel"] = {m: usage_mod.otel_attrs({"in": v["in"], "cw": v["cw"], "cr": v["cr"], "out": v["out"]}, m) for m, v in by_model.items()}
    rep["findings"] = findings(rep, turns, fb)
    return rep


def _col(row: sqlite3.Row, name: str, default: Any = "") -> Any:
    try:
        v = row[name]
    except (IndexError, KeyError):
        return default
    return default if v is None else v


def item_metrics(runs: list[sqlite3.Row], usage_rows: list[sqlite3.Row], outc: list[sqlite3.Row]) -> dict[str, Any]:
    """Per work item: lead time (item_start -> item_done), units by phase, plan/review rounds, PR, first-push CI result,
    worker runs. Plus totals: first-push CI pass rate and average lead time of finished items."""
    items: dict[str, dict[str, Any]] = {}

    def it(item: str) -> dict[str, Any]:
        return items.setdefault(item, {"item": item, "first_ts": None, "start_ts": None, "done_ts": None, "units": 0.0, "units_by_phase": {},
                                       "plan_rounds": 0, "review_rounds": 0, "plan_ok": None, "review_ok": None, "pr_created": False,
                                       "first_push_ok": None, "pipeline_runs": 0, "worker_runs": 0, "worker_ok": 0})

    def seen(d: dict[str, Any], ts: float) -> None:
        d["first_ts"] = ts if d["first_ts"] is None else min(d["first_ts"], ts)

    for u in usage_rows:
        item = _col(u, "item_id")
        if item:
            d = it(item); seen(d, u["ts"])
            d["units"] += u["units"] or 0
            ph = _col(u, "phase") or "-"
            d["units_by_phase"][ph] = round(d["units_by_phase"].get(ph, 0.0) + (u["units"] or 0), 1)
    for r in runs:
        item = _col(r, "item_id")
        if item and r["kind"] == "worker":
            d = it(item); seen(d, r["start_ts"])
            d["worker_runs"] += 1
            d["worker_ok"] += 1 if r["status"] == "ok" else 0
    for o in sorted(outc, key=lambda o: o["ts"]):
        item = _col(o, "item_id")
        if not item:
            continue
        d = it(item); seen(d, o["ts"])
        k = o["kind"]
        if k == "item_start":
            d["start_ts"] = o["ts"] if d["start_ts"] is None else min(d["start_ts"], o["ts"])
        elif k == "item_done":
            d["done_ts"] = o["ts"]
        elif k in ("plan_verdict", "review_verdict"):
            pre = k.split("_")[0]
            d[f"{pre}_rounds"] = max(d[f"{pre}_rounds"] + 1, int(o["value"] or 0))
            if o["ok"] is not None:
                d[f"{pre}_ok"] = bool(o["ok"])
        elif k == "pr_created":
            d["pr_created"] = True
        elif k == "pipeline_result":
            d["pipeline_runs"] += 1
            if _col(o, "first_push", 0) and d["first_push_ok"] is None and o["ok"] is not None:
                d["first_push_ok"] = bool(o["ok"])
    rows = []
    for d in items.values():
        start = d["start_ts"] if d["start_ts"] is not None else d["first_ts"]
        d["lead_time_h"] = round((d["done_ts"] - start) / 3600, 2) if d["done_ts"] and start else None
        d["units"] = round(d["units"], 1)
        for k in ("first_ts", "start_ts"):
            d.pop(k)
        rows.append(d)
    rows.sort(key=lambda d: -d["units"])
    fp = [d["first_push_ok"] for d in rows if d["first_push_ok"] is not None]
    lt = [d["lead_time_h"] for d in rows if d["lead_time_h"] is not None]
    return {"rows": rows, "count": len(rows), "done": sum(1 for d in rows if d["done_ts"]),
            "first_push_pass_pct": _pct(sum(1 for x in fp if x), len(fp)), "first_push_n": len(fp),
            "avg_lead_time_h": round(sum(lt) / len(lt), 2) if lt else None}


def engine_of(model: str) -> str:
    prov = usage_mod.provider_of(model or "")
    return prov if prov != "other" else (model or "?").split("/")[-1][:30]


def engine_metrics(runs: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """Worker success and cost per engine (GLM / Gemini / Codex / Claude...): closed runs only; units per successful run."""
    eng: dict[str, dict[str, Any]] = {}
    for r in runs:
        if r["kind"] != "worker" or r["end_ts"] is None:
            continue
        e = eng.setdefault(engine_of(r["model"]), {"engine": engine_of(r["model"]), "runs": 0, "ok": 0, "units": 0.0, "reasons": {}})
        e["runs"] += 1
        e["units"] += r["units"] or 0
        if r["status"] == "ok":
            e["ok"] += 1
        else:
            why = _col(r, "reason") or "failed"
            e["reasons"][why] = e["reasons"].get(why, 0) + 1
    out = []
    for e in eng.values():
        e["units"] = round(e["units"], 1)
        e["success_pct"] = _pct(e["ok"], e["runs"])
        e["units_per_success"] = round(e["units"] / e["ok"], 1) if e["ok"] else None
        out.append(e)
    return sorted(out, key=lambda e: -e["runs"])


def idle_cost(usage_rows: list[sqlite3.Row], total_units: float, lead_units: float = 0.0) -> dict[str, Any]:
    """Units spent while nobody was working: away-summary recaps (whole record) and cold-cache rebuilds (the cache write)."""
    away = [u for u in usage_rows if _col(u, "reason") == "away_summary"]
    cold = [u for u in usage_rows if _col(u, "reason") == "cold_cache"]
    a = round(sum(u["units"] or 0 for u in away), 1)
    c = round(sum((u["tok_cw"] or 0) * usage_mod.W_CW for u in cold), 1)
    return {"away_summary_units": a, "away_summary_calls": len(away), "cold_cache_units": c, "cold_cache_calls": len(cold),
            "units": round(a + c, 1), "share_pct": _pct(a + c, total_units), "lead_share_pct": _pct(a + c, lead_units)}


def findings(rep: dict[str, Any], turns: list[sqlite3.Row], fb: list[sqlite3.Row]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    ov, ld, q, ef = rep["overview"], rep["lead"], rep["quality"], rep["efficiency"]
    n = ov["turns"]

    def add(sev: str, fid: str, title: str, evidence: str, suggestion: str) -> None:
        out.append({"severity": sev, "id": fid, "title": title, "evidence": evidence, "suggestion": suggestion})

    if ld["inline_heavy_count"] >= 2 and n >= 5:
        add("high", "inline-heavy", "The dispatcher does multi-step work itself",
            f"{ld['inline_heavy_count']} of {n} turns had >= {INLINE_HEAVY_TOOLS} dispatcher tool calls and no delegation ({ld['inline_heavy_units']:.0f} units).",
            "Route investigation/diagnosis/browser/doc/infra work to the specialists so the lead's context stays small; tighten the routing table in squad-dispatcher.md.")
    if n >= 5 and ov["units"] > 50000 and ov["cache_hit"] < 0.6:
        add("high", "low-cache", "Low prompt-cache hit rate", f"cache hit {ov['cache_hit']*100:.0f}% over {n} turns.",
            "Keep the system prompt / tool list stable inside a session, avoid changing settings mid-session, check for MCP/plugin churn (see --lean).")
    if n >= 5 and ef["avg_rereads_per_turn"] >= 2:
        add("medium", "rereads", "Files are re-read within a turn", f"{ef['avg_rereads_per_turn']} repeated Read calls per turn on average.",
            "Have agents read line ranges once and keep notes (BOARD.md / .ai/notes); check whether compaction or sub-agent hand-offs force re-reads.")
    if n >= 5 and ef["turns_with_repeat_fail"] / n >= 0.1:
        add("medium", "repeat-fail", "Same tool fails repeatedly in a turn", f"{ef['turns_with_repeat_fail']} of {n} turns repeated a failing tool call.",
            "Add the failing command patterns to the agent prompts or guardrail messages so agents stop retrying the same call.")
    for a in rep["agents"]:
        if a["tools"] >= 10 and a["tool_fail_pct"] > 20:
            add("medium", f"toolfail-{a['agent']}", f"{a['agent']} has a high tool failure rate", f"{a['tool_fail_pct']}% of {a['tools']} tool calls failed.",
                "Inspect its failing tools (Operations tab) and fix prompt, permissions or environment.")
    if q["blocked"] >= 5 and q["tool_calls"] and q["blocked"] / q["tool_calls"] > 0.05:
        top = ", ".join(f"{b['agent']}/{b['tool']} x{b['n']}" for b in q["blocked_top"][:3])
        add("high", "blocked", "Guardrail blocks are frequent", f"{q['blocked']} blocks ({_pct(q['blocked'], q['tool_calls'])}% of tool calls). Top: {top}.",
            "Either the agent prompt asks for something the guardrail forbids (fix the prompt) or the rule is too strict (fix the rule); blocked retries waste tokens.")
    if q["worker_runs"] >= 3 and q["failovers"] / q["worker_runs"] > 0.3:
        add("high", "failover-rate", "Workers fall back to another provider often",
            f"{q['failovers']} failovers across {q['worker_runs']} worker runs; providers were down {q['provider_down_events']}x ({q['provider_down_seconds']//60} min of cooldown).",
            "Check GLM/Gemini quotas and auth; fallback to Claude spends Claude quota.")
    if n >= 4 and ov["turns_interrupted"] / n >= 0.25:
        add("medium", "interrupted", "Many turns end without a reply", f"{ov['turns_interrupted']} of {n} turns were interrupted or never finished.",
            "Long or stuck turns: look for tool loops or runs without SubagentStop; consider smaller tasks.")
    if ov["p90_duration_s"] > LONG_TURN_S and ov["turns_ok"] >= 10:
        add("medium", "long-turns", "Turns are long", f"p90 turn duration {ov['p90_duration_s']/60:.1f} min (avg {ov['avg_duration_s']/60:.1f} min).",
            "Delegate in parallel, split tasks, or check which phase dominates (Operations tab).")
    if q["compactions"] >= 1 and n >= 5 and q["compactions"] / n >= 0.05:
        add("medium", "compaction", "Frequent context compaction", f"{q['compactions']} compactions in {n} turns (avg context before: {q['avg_ctx_before_compact']//1000}k).",
            "Compaction costs a full summarisation and loses detail: raise SQUAD_CTX_WINDOW or move bulky work to sub-agents.")
    if n >= 8 and ov["units"] > 0:
        top3 = sum(e["units"] for e in rep["expensive_turns"][:3])
        if top3 / ov["units"] > 0.5:
            add("medium", "concentration", "A few turns dominate cost", f"top 3 turns = {top3/ov['units']*100:.0f}% of units (ids {', '.join(str(e['id']) for e in rep['expensive_turns'][:3])}).",
                "Inspect those turns first: they are where optimisation pays.")
    opus = sum(v["units"] for m, v in rep["models"].items() if "opus" in m.lower())
    claude = sum(v["units"] for m, v in rep["models"].items() if any(k in m.lower() for k in ("opus", "sonnet", "haiku")))
    if claude > 50000 and opus / claude > 0.4:
        add("medium", "opus-share", "Opus carries a large share of Claude usage", f"{opus/claude*100:.0f}% of Claude units are Opus.",
            "Check that Tier 2 / oracle / reviewer are only used where needed, and that their briefs are compact.")
    rated = ov["feedback_up"] + ov["feedback_down"]
    if rated >= 3 and ov["feedback_down"] / rated >= 0.3:
        bad = [str(r["turn_id"]) for r in fb if r["rating"] < 0][:5]
        add("high", "feedback", "Negative feedback on recent turns", f"{ov['feedback_down']} thumbs-down of {rated} ratings (turn ids {', '.join(bad)}).",
            "Open those turns (Metrics tab) and look at routing, tool failures and rework.")
    if q["test_runs"] >= 5 and q["test_pass_pct"] < 70:
        add("medium", "tests", "Test runs fail often", f"{q['test_pass_pct']}% of {q['test_runs']} detected test runs passed.",
            "Agents may be iterating blindly: encourage the debugger first, or tighten the QA gate.")
    if rep["usage_events"] and rep["estimated_usage_events"] / rep["usage_events"] > 0.5:
        add("low", "estimates", "Most worker token numbers are estimates", f"{rep['estimated_usage_events']} of {rep['usage_events']} usage records are estimated.",
            "The provider CLI did not report tokens; treat worker cost as indicative.")
    idle = rep.get("idle") or {}
    if idle.get("units", 0) > 100000 and (idle.get("share_pct", 0) >= 5 or idle.get("lead_share_pct", 0) >= 10):
        add("medium", "idle-cost", "Idle time costs tokens",
            f"{idle['share_pct']}% of all units, {idle['lead_share_pct']}% of the leads' ({usage_mod.fmt_tokens(idle['units'])}), went to {idle['away_summary_calls']} away-summary recaps "
            f"and {idle['cold_cache_calls']} cold-cache rebuilds.",
            "Turn recaps off for squad sessions and compact or /clear the lead before a long user wait or a long wave.")
    for e in rep.get("engines") or []:
        if e["runs"] >= 5 and e["success_pct"] < 60:
            top = ", ".join(f"{k} x{v}" for k, v in sorted(e["reasons"].items(), key=lambda kv: -kv[1])[:3])
            add("high", f"engine-{e['engine']}", f"{e['engine']} workers fail often", f"{e['success_pct']}% of {e['runs']} runs ok ({top}).",
                "Shrink slices for this engine (timeouts), fix auth/quota, or route its work to another engine.")
    it = rep.get("items") or {}
    if it.get("first_push_n", 0) >= 3 and it.get("first_push_pass_pct", 100) < 60:
        add("medium", "first-push", "First pushes often fail CI", f"{it['first_push_pass_pct']}% of {it['first_push_n']} first-push pipelines passed.",
            "Run the pipeline's build/test gates locally before the first push.")
    if not out and n >= 5:
        out.append({"severity": "info", "id": "none", "title": "No inefficiencies detected", "evidence": f"{n} turns analysed.", "suggestion": "Keep collecting data."})
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    out.sort(key=lambda f: order.get(f["severity"], 9))
    return out


def render(rep: dict[str, Any]) -> str:
    ov, q, ef = rep["overview"], rep["quality"], rep["efficiency"]
    f = usage_mod.fmt_tokens
    L = [f"Squad report - last {ov['days']} day(s)", ""]
    L.append(f"Turns: {ov['turns']} (ok {ov['turns_ok']}, interrupted {ov['turns_interrupted']}) | avg {ov['avg_duration_s']:.0f}s, p50 {ov['p50_duration_s']:.0f}s, p90 {ov['p90_duration_s']:.0f}s")
    L.append(f"Cost: {f(ov['units'])} units ({f(ov['units_per_turn'])}/turn) | cache hit {ov['cache_hit']*100:.0f}% | out {f(ov['tok_out'])} tokens | {ov['delegations_per_turn']} delegations/turn")
    L.append(f"Feedback: +{ov['feedback_up']} / -{ov['feedback_down']}")
    L.append(f"Efficiency: {ef['avg_tools_per_turn']} tools/turn, {ef['avg_rereads_per_turn']} re-reads/turn, {ef['turns_with_repeat_fail']} turns with repeated failures, {ef['long_turns']} long turns")
    L.append(f"Quality: tool fail {q['tool_fail_pct']}% of {q['tool_calls']}, blocked {q['blocked']}, failovers {q['failovers']}/{q['worker_runs']} worker runs, "
             f"tests pass {q['test_pass_pct']}% of {q['test_runs']}, compactions {q['compactions']}")
    if rep["models"]:
        L += ["", "Models (units):"] + [f"  {m:<30} {f(v['units']):>8}  in {f(v['in']+v['cw']):>7}  cache-read {f(v['cr']):>7}  out {f(v['out']):>7}" for m, v in sorted(rep["models"].items(), key=lambda kv: -kv[1]["units"])]
    if rep["agents"]:
        L += ["", "Agents:"] + [f"  {a['agent']:<22} {a['kind']:<8} runs {a['runs']:>3}  ok {a['success_pct']:>5}%  avg {a['avg_duration_s']:>6.0f}s  units {f(a['units']):>7}  tool-fail {a['tool_fail_pct']:>5}%  blocked {a['blocked']}" for a in rep["agents"]]
    if rep["expensive_turns"]:
        L += ["", "Most expensive turns:"] + [f"  #{e['id']} {e['repo']:<16} {f(e['units']):>8} units  {e['duration_s'] or 0:>6.0f}s  {e['tools']} tools  {e['delegations']} delegations" for e in rep["expensive_turns"]]
    if rep.get("engines"):
        L += ["", "Engines (worker runs):"] + [
            f"  {e['engine']:<22} runs {e['runs']:>3}  ok {e['success_pct']:>5}%  units {f(e['units']):>8}  units/success "
            f"{f(e['units_per_success']) if e['units_per_success'] is not None else '-':>8}  "
            + ", ".join(f"{k} {v}" for k, v in sorted(e["reasons"].items(), key=lambda kv: -kv[1])) for e in rep["engines"]]
    it = rep.get("items") or {}
    if it.get("rows"):
        L += ["", f"Work items: {it['count']} (done {it['done']}) | first-push CI pass {it['first_push_pass_pct']}% of {it['first_push_n']}"
              + (f" | avg lead time {it['avg_lead_time_h']:.1f} h" if it.get("avg_lead_time_h") is not None else "")]
        for d in it["rows"][:15]:
            phases = ", ".join(f"{k} {f(v)}" for k, v in sorted(d["units_by_phase"].items(), key=lambda kv: -kv[1])[:4])
            lead = f"{d['lead_time_h']:.1f} h" if d["lead_time_h"] is not None else "open"
            fp = {True: "pass", False: "FAIL", None: "-"}[d["first_push_ok"]]
            L.append(f"  #{d['item']:<8} {lead:>8}  units {f(d['units']):>8}  plan x{d['plan_rounds']} review x{d['review_rounds']}  "
                     f"PR {'yes' if d['pr_created'] else 'no'}  first-push {fp}  workers {d['worker_ok']}/{d['worker_runs']}  [{phases}]")
    idle = rep.get("idle") or {}
    if idle.get("units"):
        L += ["", f"Idle cost: {f(idle['units'])} units ({idle['share_pct']}% of all, {idle['lead_share_pct']}% of the leads') - away summaries {f(idle['away_summary_units'])} "
                  f"({idle['away_summary_calls']} calls), cold-cache rebuilds {f(idle['cold_cache_units'])} ({idle['cold_cache_calls']} calls)"]
    L += ["", "Findings:"]
    if not rep["findings"]:
        L.append("  (not enough data yet)")
    for x in rep["findings"]:
        L += [f"  [{x['severity'].upper()}] {x['title']}", f"      evidence:   {x['evidence']}", f"      suggestion: {x['suggestion']}"]
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="claude-squad metrics report")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--repo", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--backfill", action="store_true", help="import the existing detail logs into an empty ledger first")
    a = ap.parse_args()
    if a.backfill:
        import telemetry  # type: ignore

        print(f"backfilled {metrics.backfill(telemetry.TELEMETRY_DIR)} events")
    rep = compute(a.days, a.repo)
    print(json.dumps(rep, indent=2, default=str) if a.json else render(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
