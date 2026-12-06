#!/usr/bin/env python3
"""Compare two benchmark result files: quality must not drop, tokens should. Exit 1 on regression.

  python3 bench/compare.py bench/results/baseline.json bench/results/candidate.json [--tolerance 0.10]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys


def load(p: str) -> dict:
    return json.loads(pathlib.Path(p).read_text(encoding="utf-8"))


def by_task(s: dict) -> dict:
    out: dict = {}
    for r in s["runs"]:
        out.setdefault(r["task"], []).append(r)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("cand")
    ap.add_argument("--tolerance", type=float, default=0.10, help="allowed token increase before flagging (fraction)")
    a = ap.parse_args()
    base, cand = load(a.base), load(a.cand)
    bt, ct = by_task(base), by_task(cand)
    bad = False
    for key in ("model", "effort"):
        if base.get(key) != cand.get(key):
            print(f"WARNING: {key} differs ({base.get(key)} vs {cand.get(key)}): results are not comparable")
            bad = True
    for task in sorted(set(bt) - set(ct)):
        print(f"MISSING in candidate: {task}")
        bad = True
    for task, runs in ct.items():
        for r in runs:
            if r.get("is_error") or not r.get("units"):
                print(f"INVALID run in candidate: {task} (error or zero tokens: result not parsed)")
                bad = True
    print(f"{'task':<18}{'pass b->c':<12}{'units base':>12}{'units cand':>12}{'delta':>9}")
    for task in sorted(set(bt) & set(ct)):
        bp = all(r["pass"] for r in bt[task]); cp = all(r["pass"] for r in ct[task])
        bu = sum(r["units"] for r in bt[task]) / len(bt[task]); cu = sum(r["units"] for r in ct[task]) / len(ct[task])
        d = (cu - bu) / bu if bu else 0.0
        flag = ""
        if bp and not cp:
            flag, bad = "  QUALITY REGRESSION", True
        elif d > a.tolerance:
            flag, bad = "  TOKEN REGRESSION", True
        print(f"{task:<18}{str(bp)+'->'+str(cp):<12}{bu:>12.0f}{cu:>12.0f}{d*100:>8.1f}%{flag}")
    tb, tc = base["units"], cand["units"]
    print(f"{'TOTAL':<18}{base['pass_rate']}->{cand['pass_rate']}".ljust(30) + f"{tb:>12.0f}{tc:>12.0f}{((tc-tb)/tb*100 if tb else 0):>8.1f}%")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
