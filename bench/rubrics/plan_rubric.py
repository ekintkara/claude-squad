#!/usr/bin/env python3
"""Deterministic plan-quality rubric for the Tier-2 plan eval (stdlib only, no LLM judge).

  python3 plan_rubric.py PLAN.md [--repo .] [--min-slices 2] [--json]

A plan passes when every check holds:
  sections   it has Goal, Slices, Tests and Risks headings
  slices     at least --min-slices slices, each with an "allowed_paths:" line
  disjoint   no file is owned by two slices (parallel workers must not collide)
  grounded   every allowed path exists in the repo, or is a new file whose directory exists
  tests      the Tests section names a runnable command (unittest / pytest / npm / dotnet / go test ...)
  criteria   at least one checkable acceptance criterion per slice ("- [ ]" item or "accept" line)
  size       under 200 lines (a plan is a reference, not a payload)
Exit 0 = pass, 1 = fail. Prints one line per check.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

SECTIONS = ("goal", "slices", "tests", "risks")
TEST_CMD = re.compile(r"\b(?:python3? -m (?:unittest|pytest)|pytest|npm (?:run )?test|npx vitest|dotnet test|go test|cargo test)\b")


def _sections(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    cur = None
    for ln in text.splitlines():
        m = re.match(r"^#{1,3}\s+(.+?)\s*$", ln)
        if m:
            name = m.group(1).strip().lower()
            cur = next((s for s in SECTIONS if name.startswith(s)), None) if not re.match(r"^slice\b", name) else cur
            if cur and cur not in out:
                out[cur] = ""
            if re.match(r"^slice\b", name) and "slices" in out:
                out["slices"] += ln + "\n"
            continue
        if cur:
            out[cur] = out.get(cur, "") + ln + "\n"
    return out


def _slices(body: str) -> list[dict]:
    parts = re.split(r"(?m)^(?:#{2,4}\s+|[-*]\s+\*\*)?(?=slice\b)", body, flags=re.I)
    slices = []
    for p in parts:
        if not re.match(r"(?i)slice\b", p.strip()):
            continue
        m = re.search(r"(?im)allowed_paths\s*:\s*(.+)$", p)
        paths = [x.strip(" `[]'\"") for x in re.split(r"[,\s]+", m.group(1))] if m else []
        crit = len(re.findall(r"(?m)^\s*[-*]\s*\[ \]", p)) + len(re.findall(r"(?im)^\s*[-*]?\s*accept", p))
        slices.append({"paths": [x for x in paths if x], "criteria": crit})
    return slices


def evaluate(text: str, repo: pathlib.Path, min_slices: int = 2) -> list[tuple[str, bool, str]]:
    secs = _sections(text)
    sl = _slices(secs.get("slices", ""))
    owned: dict[str, int] = {}
    for i, s in enumerate(sl):
        for p in s["paths"]:
            owned.setdefault(p, i)
    dup = sorted({p for i, s in enumerate(sl) for p in s["paths"] if owned.get(p) != i})
    ungrounded = sorted({p for s in sl for p in s["paths"] if not ((repo / p).exists() or (repo / p).parent.is_dir())
                         or pathlib.PurePosixPath(p).is_absolute() or ".." in pathlib.PurePosixPath(p).parts})
    return [
        ("sections", all(s in secs for s in SECTIONS), "missing: " + ", ".join(s for s in SECTIONS if s not in secs)),
        ("slices", len(sl) >= min_slices and all(s["paths"] for s in sl), f"{len(sl)} slice(s), {sum(1 for s in sl if not s['paths'])} without allowed_paths"),
        ("disjoint", not dup, "shared: " + ", ".join(dup)),
        ("grounded", bool(sl) and not ungrounded, "unknown: " + ", ".join(ungrounded)),
        ("tests", bool(TEST_CMD.search(secs.get("tests", ""))), "no runnable test command in Tests"),
        ("criteria", bool(sl) and all(s["criteria"] for s in sl), "slices without acceptance criteria"),
        ("size", len(text.splitlines()) < 200, f"{len(text.splitlines())} lines"),
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("plan")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--min-slices", type=int, default=2)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    p = pathlib.Path(a.plan)
    if not p.is_file():
        print(f"FAIL plan file missing: {p}")
        return 1
    res = evaluate(p.read_text(encoding="utf-8", errors="replace"), pathlib.Path(a.repo), a.min_slices)
    if a.json:
        print(json.dumps({"pass": all(ok for _, ok, _ in res), "checks": {n: ok for n, ok, _ in res}}))
    else:
        for name, ok, why in res:
            print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"  ({why})"))
    return 0 if all(ok for _, ok, _ in res) else 1


if __name__ == "__main__":
    sys.exit(main())
