#!/usr/bin/env python3
"""Eval scaffold (audit G13c): every bench task is well-formed, red as shipped and green with its reference solution;
tier filtering; the deterministic plan rubric. No model calls."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench"
sys.path.insert(0, str(BENCH))
sys.path.insert(0, str(BENCH / "rubrics"))
import plan_rubric  # noqa: E402
import run_bench  # noqa: E402


class TaskTests(unittest.TestCase):
    def test_every_task_is_valid_red_then_green(self):
        tasks = run_bench.load_tasks(include_workers=True)
        self.assertGreaterEqual(len(tasks), 5)
        for t in tasks:
            with self.subTest(task=t["id"]):
                self.assertEqual(run_bench.validate_task(t), [])

    def test_tiers_cover_0_1_2_and_kinds(self):
        tasks = run_bench.load_tasks(include_workers=True)
        self.assertEqual({t["tier"] for t in tasks}, {0, 1, 2})
        self.assertIn("plan", {t.get("kind") for t in tasks})
        self.assertTrue(any(t.get("slices", 1) >= 2 for t in tasks))

    def test_tier_filter_and_worker_gate(self):
        self.assertEqual(run_bench.parse_tiers("1, 2"), {1, 2})
        self.assertIsNone(run_bench.parse_tiers(""))
        ids = lambda **kw: sorted(t["id"] for t in run_bench.load_tasks(**kw))
        self.assertEqual(ids(tiers={1}), ["t1-inventory-bugfix"])
        self.assertNotIn("t2-cart-discount", ids(tiers={2}))                       # needs workers: opt-in
        self.assertIn("t2-cart-discount", ids(tiers={2}, include_workers=True))
        self.assertEqual(ids(ids=["t2-cart-discount"]), ["t2-cart-discount"])     # named explicitly: runs
        self.assertTrue(all(t["tier"] == 0 for t in run_bench.load_tasks(tiers={0})))

    def test_check_placeholder_expands_to_bench_dir(self):
        t = json.loads((BENCH / "tasks" / "t2-plan-rubric.json").read_text())
        self.assertEqual(run_bench.check_cmd(t)[1], str(BENCH / "rubrics" / "plan_rubric.py"))

    def test_validate_flags_a_task_that_tests_nothing(self):
        t = {"id": "x", "tier": 1, "fixture": "calc", "prompt": "p", "allowed_paths": ["calc.py"], "check": ["python3", "-c", "pass"]}
        probs = run_bench.validate_task(t)
        self.assertTrue(any("BEFORE" in p for p in probs))
        self.assertTrue(any("no reference solution" in p for p in probs))

    def test_fixtures_are_small_synthetic_toys(self):
        import re
        for f in list((BENCH / "fixtures").rglob("*")) + list((BENCH / "solutions").rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                text = f.read_text(encoding="utf-8", errors="replace")
                self.assertLess(len(text.splitlines()), 120, f"{f}: fixtures stay toy-sized")
                self.assertIsNone(re.search(r"(?:/Users/|/home/|[A-Z]:\\Users\\)\w+|https?://", text), f"{f}: no real paths or URLs")


class RubricTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="rubric-"))
        self.addCleanup(shutil.rmtree, self.repo, True)
        shutil.copytree(BENCH / "fixtures" / "shop", self.repo, dirs_exist_ok=True)
        self.good = (BENCH / "solutions" / "t2-plan-rubric" / "PLAN.md").read_text()

    def checks(self, text, **kw):
        return {n: ok for n, ok, _ in plan_rubric.evaluate(text, self.repo, **kw)}

    def test_reference_plan_passes_every_check(self):
        self.assertTrue(all(self.checks(self.good).values()), self.checks(self.good))

    def test_overlapping_slices_fail_disjoint(self):
        self.assertFalse(self.checks(self.good.replace("allowed_paths: receipt.py", "allowed_paths: receipt.py, pricing.py"))["disjoint"])

    def test_invented_paths_fail_grounded(self):
        self.assertFalse(self.checks(self.good.replace("allowed_paths: receipt.py", "allowed_paths: src/missing/receipt.py"))["grounded"])
        self.assertFalse(self.checks(self.good.replace("allowed_paths: receipt.py", "allowed_paths: ../outside.py"))["grounded"])

    def test_missing_sections_tests_and_criteria_fail(self):
        c = self.checks(self.good.split("## Tests")[0])
        self.assertFalse(c["sections"])
        self.assertFalse(c["tests"])
        self.assertFalse(self.checks(self.good.replace("- [ ]", "-"))["criteria"])

    def test_single_slice_fails_min_slices(self):
        one = self.good.split("### Slice 2")[0] + "## Tests\n`python3 -m unittest`\n## Risks\n- none\n"
        self.assertFalse(self.checks(one)["slices"])
        self.assertTrue(self.checks(one, min_slices=1)["slices"])

    def test_overlong_plan_fails_size(self):
        self.assertFalse(self.checks(self.good + "\n" * 250)["size"])


if __name__ == "__main__":
    unittest.main()
