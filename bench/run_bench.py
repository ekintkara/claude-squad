#!/usr/bin/env python3
"""
Token + quality benchmark for claude-squad (stdlib only).

For each task in bench/tasks/*.json: copy its fixture into a scratch git repo, run a squad session headless
(`claude -p`) with the SAME environment the launcher builds (persona, compaction limits), then record

  * tokens / units (from the `claude -p` JSON result, per model) and turns / duration
  * quality gates: check command passes, changed files stay inside allowed_paths, tests untouched

Results go to bench/results/<label>.json. Compare two runs with bench/compare.py.
Real runs spend real quota - keep the task set small. Telemetry is redirected to the scratch dir so the live
dashboard and memory hooks are not polluted.

  python3 bench/run_bench.py --label baseline            # all non-worker tasks, 1 repetition
  python3 bench/run_bench.py --label ctx200 --ctx-window 200k --tasks t0-calc-fix
  python3 bench/run_bench.py --label t12 --tier 1,2 --reps 3 --include-workers
  python3 bench/run_bench.py --validate [--tier 1,2]      # no model call: every task is red before, green with its solution

Task format and tiers: bench/README.md.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

BENCH = pathlib.Path(__file__).resolve().parent
ROOT = BENCH.parent
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "server"))
import usage as usage_mod  # noqa: E402


def sh(cmd, cwd, env=None, timeout=900):
    return subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True, timeout=timeout)


def check_cmd(task: dict) -> list[str]:
    """The task's check command; "{bench}" expands to this directory (rubrics live outside the scratch repo). A leading
    python3/python runs on this interpreter: on Windows "python3" is often missing or the Store stub."""
    cmd = [str(c).replace("{bench}", str(BENCH)) for c in task["check"]]
    if cmd and cmd[0] in ("python3", "python"):
        cmd[0] = sys.executable
    return cmd


def load_tasks(ids=None, tiers=None, include_workers: bool = False) -> list[dict]:
    tasks = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((BENCH / "tasks").glob("*.json"))]
    return [t for t in tasks if (not ids or t["id"] in ids) and (tiers is None or int(t.get("tier", 0)) in tiers)
            and (include_workers or ids or not t.get("needs_workers"))]


def parse_tiers(spec):
    if not spec:
        return None
    return {int(x) for x in str(spec).replace(" ", "").split(",") if x}


def validate_task(task: dict) -> list[str]:
    """Eval hygiene without a model call: the fixture's check FAILS as shipped and PASSES once the reference solution
    (bench/solutions/<solution>/, files overlaid on the fixture) is applied, and the solution stays inside allowed_paths."""
    problems = []
    for key in ("id", "tier", "fixture", "prompt", "allowed_paths", "check"):
        if key not in task:
            problems.append(f"missing key {key!r}")
    if problems:
        return problems
    if not (BENCH / "fixtures" / task["fixture"]).is_dir():
        return [f"fixture {task['fixture']!r} not found"]
    repo = prepare_repo(task["fixture"])
    try:
        if sh(check_cmd(task), repo, timeout=120).returncode == 0:
            problems.append("check passes BEFORE any change (the task tests nothing)")
        sol = task.get("solution")
        if not sol:
            problems.append("no reference solution (bench/solutions/<id>/)")
            return problems
        sdir = BENCH / "solutions" / sol
        if not sdir.is_dir():
            return problems + [f"solution dir {sol!r} not found"]
        files = [f for f in sdir.rglob("*") if f.is_file() and "__pycache__" not in f.parts]
        outside = [str(f.relative_to(sdir)) for f in files if str(f.relative_to(sdir)).replace("\\", "/") not in task["allowed_paths"]]
        if outside:
            problems.append(f"solution touches files outside allowed_paths: {outside}")
        for f in files:
            dst = repo / f.relative_to(sdir)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst)
        res = sh(check_cmd(task), repo, timeout=120)
        if res.returncode != 0:
            problems.append(f"check fails WITH the reference solution: {(res.stdout + res.stderr)[-300:]}")
    finally:
        shutil.rmtree(repo.parent, ignore_errors=True)
    return problems


def prepare_repo(fixture: str) -> pathlib.Path:
    dst = pathlib.Path(tempfile.mkdtemp(prefix="squad-bench-")) / fixture
    shutil.copytree(BENCH / "fixtures" / fixture, dst)
    sh(["git", "init", "-q"], dst)
    sh(["git", "-c", "user.name=b", "-c", "user.email=b@b", "add", "-A"], dst)
    sh(["git", "-c", "user.name=b", "-c", "user.email=b@b", "commit", "-qm", "fixture"], dst)
    return dst


def squad_env(args, scratch: pathlib.Path) -> dict:
    import launch_squad as launcher  # type: ignore

    env = os.environ.copy()
    env["SQUAD_ACTIVE_PERSONA"] = "squad-dispatcher"
    env["SQUAD_TELEMETRY_DIR"] = str(scratch / "telemetry")
    env["HINDSIGHT_DISABLED"] = "true"
    saved = dict(os.environ)
    try:
        os.environ.update(env)
        launcher.apply_context_limits(args.ctx_window, args.no_ctx_limit)
        env.update({k: os.environ[k] for k in ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "SQUAD_CTX_WINDOW", "SQUAD_COMPACT_AT") if k in os.environ})
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return env


def run_task(task: dict, args) -> dict:
    repo = prepare_repo(task["fixture"])
    env = squad_env(args, repo.parent)
    cmd = ["claude", "-p", task["prompt"], "--output-format", "json", "--agent", "squad-dispatcher", "--model", args.model,
           "--effort", args.effort, "--max-turns", str(args.max_turns), "--permission-mode", "acceptEdits",
           "--allowedTools", "Read", "Edit", "Write", "Bash(python3 *)", "Bash(python *)", "Bash(git *)", "Bash(ls *)"]
    import launch_squad as launcher  # type: ignore

    if args.lean:
        cmd += ["--settings", launcher.lean_settings_path()]
    lean = launcher.build_lean_mcp_config(include_azure=False)  # same lean MCP set as `claude-squad`
    if lean is not None:
        cmd += ["--strict-mcp-config", "--mcp-config", str(lean)]
    t0 = time.time()
    proc = sh(cmd, repo, env=env, timeout=args.timeout)
    wall = round(time.time() - t0, 1)
    result: dict = {}
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    changed = sh(["git", "status", "--porcelain"], repo).stdout.splitlines()
    changed_files = sorted({ln[3:].strip() for ln in changed})
    allowed = set(task.get("allowed_paths", []))
    out_of_scope = [f for f in changed_files if f not in allowed and not f.endswith("__pycache__/") and "__pycache__" not in f]
    check = sh(check_cmd(task), repo)
    models = {}
    for model, u in (result.get("modelUsage") or {}).items():
        rec = {"in": int(u.get("inputTokens", 0)), "cw": int(u.get("cacheCreationInputTokens", 0)),
               "cr": int(u.get("cacheReadInputTokens", 0)), "out": int(u.get("outputTokens", 0)), "think": 0}
        rec["units"] = usage_mod.units(rec)
        rec["quota"] = usage_mod.quota_units(rec, model)
        models[model] = rec
    if not models and isinstance(result.get("usage"), dict):
        rec = usage_mod._msg_usage(result["usage"])
        rec["units"] = usage_mod.units(rec)
        rec["quota"] = usage_mod.quota_units(rec, args.model)
        models[args.model] = rec
    total_units = round(sum(m["units"] for m in models.values()), 1)
    total_quota = round(sum(m["quota"] for m in models.values()), 1)
    passed = check.returncode == 0 and not out_of_scope and not result.get("is_error")
    return {
        "task": task["id"], "tier": task.get("tier"), "kind": task.get("kind", "code"), "pass": passed, "check_ok": check.returncode == 0,
        "out_of_scope": out_of_scope, "changed": changed_files, "turns": result.get("num_turns"),
        "duration_s": wall, "units": total_units, "quota_units": total_quota, "models": models,
        "cost_usd": result.get("total_cost_usd"), "is_error": result.get("is_error"),
        "result_tail": str(result.get("result", ""))[-400:], "stderr_tail": proc.stderr[-300:] if proc.returncode else "",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", help="result name (bench/results/<label>.json); required unless --validate")
    ap.add_argument("--tasks", nargs="*", help="task ids (default: all without needs_workers)")
    ap.add_argument("--tier", help="only these tiers, e.g. 1 or 1,2")
    ap.add_argument("--validate", action="store_true", help="no model call: check every selected task is red, and green with its solution")
    ap.add_argument("--include-workers", action="store_true", help="also run tasks that need GLM/Gemini workers")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--max-turns", type=int, default=25)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--ctx-window", default=None)
    ap.add_argument("--no-ctx-limit", action="store_true")
    ap.add_argument("--lean", action="store_true", help="run with the claude-squad --lean settings overlay")
    args = ap.parse_args()

    tiers = parse_tiers(args.tier)
    if args.validate:
        bad = 0
        for t in load_tasks(args.tasks, tiers, include_workers=True):
            probs = validate_task(t)
            bad += bool(probs)
            print(f"{t['id']:<22} tier {t.get('tier')}  {'ok' if not probs else 'INVALID: ' + '; '.join(probs)}")
        return 1 if bad else 0
    if not args.label:
        ap.error("--label is required")
    tasks = load_tasks(args.tasks, tiers, args.include_workers)
    runs = []
    for t in tasks:
        for _ in range(args.reps):
            r = run_task(t, args)
            runs.append(r)
            print(f"{r['task']:<16} pass={r['pass']} units={r['units']} turns={r['turns']} {r['duration_s']}s")
    by_tier: dict = {}
    for r in runs:
        b = by_tier.setdefault(str(r.get("tier")), {"runs": 0, "pass": 0, "units": 0.0})
        b["runs"] += 1; b["pass"] += 1 if r["pass"] else 0; b["units"] = round(b["units"] + r["units"], 1)
    summary = {
        "label": args.label, "model": args.model, "effort": args.effort, "tiers": sorted(tiers) if tiers else "all", "by_tier": by_tier,
        "ctx_window": args.ctx_window or os.environ.get("SQUAD_CTX_WINDOW") or "default", "lean": args.lean,
        "runs": runs,
        "pass_rate": round(sum(1 for r in runs if r["pass"]) / max(1, len(runs)), 3),
        "units": round(sum(r["units"] for r in runs), 1),
        "quota_units": round(sum(r["quota_units"] for r in runs), 1),
    }
    out = BENCH / "results" / f"{args.label}.json"
    out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"-> {out}  pass_rate={summary['pass_rate']} units={summary['units']}")
    return 0 if runs and all(r["pass"] for r in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
