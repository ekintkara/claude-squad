# claude-squad bench

Small, synthetic, frozen tasks that measure **tokens and quality together**, so a change to a prompt, persona, skill or
launcher setting can be judged before it reaches real work. Stdlib only. No client code lives here: every fixture is a
made-up toy project.

```
python3 bench/run_bench.py --validate                    # no model call: every task is red as shipped, green with its solution
python3 bench/run_bench.py --label base --tier 0         # Tier-0 tasks, 1 repetition (spends real quota)
python3 bench/run_bench.py --label base --tier 1,2 --reps 3 --include-workers
python3 bench/compare.py bench/results/base.json bench/results/candidate.json
```

`compare.py` exits 1 when a task that passed in the baseline fails in the candidate (quality regression) or when the
units grow by more than `--tolerance` (default 10 %). Run at least 3 repetitions for Tier-1/2: one run says little.

## Tiers

| tier | what it exercises | example task |
|------|-------------------|--------------|
| 0 | Tier-0 fast path: a few lines, the dispatcher may edit inline | `t0-calc-fix`, `t0-slugify` |
| 1 | one clear task: find a bug behind a failing test, fix one file | `t1-inventory-bugfix` |
| 2 | multi-slice work and planning: parallel slices with disjoint files, plan quality | `t2-cart-discount`, `t2-plan-rubric` |

Tier-0 alone hits a ceiling (every config passes), so it cannot show a quality regression; Tier-1/2 can.

## Task format (`bench/tasks/<id>.json`)

```json
{
  "id": "t1-inventory-bugfix",
  "tier": 1,
  "kind": "code",
  "fixture": "inventory",
  "prompt": "tests/test_inventory.py fails. Find the cause ...",
  "allowed_paths": ["inventory.py"],
  "check": ["python3", "-m", "unittest", "discover", "-q"],
  "solution": "t1-inventory-bugfix",
  "slices": 2,
  "needs_workers": false
}
```

| key | meaning |
|-----|---------|
| `id`, `tier` | name and tier (0, 1, 2); `--tier 1,2` filters on it |
| `kind` | `code` (the check runs tests) or `plan` (the check runs a rubric on a written plan) |
| `fixture` | directory under `bench/fixtures/`, copied into a fresh scratch git repo for every run |
| `prompt` | what the squad session gets (`claude -p`) |
| `allowed_paths` | the only files the run may change; anything else fails the run (scope check) |
| `check` | the oracle, run in the scratch repo; exit 0 = pass. `{bench}` expands to this directory |
| `solution` | reference solution under `bench/solutions/<name>/`, files overlaid on the fixture. Used by `--validate` only, never shown to the model |
| `slices` | optional hint: how many independent slices the task has |
| `needs_workers` | the task is meant for GLM/Gemini worker waves; skipped unless `--include-workers` or named in `--tasks` |

A run passes when the check passes, no file outside `allowed_paths` changed, and the session did not end in an error.

## Plan rubric (`bench/rubrics/plan_rubric.py`)

Deterministic, no LLM judge. A plan passes when it has Goal / Slices / Tests / Risks sections, at least `--min-slices`
slices each with an `allowed_paths:` line, no file in two slices, every path grounded in the repo (existing file, or new
file in an existing directory), a runnable test command, checkable acceptance criteria (`- [ ]`) per slice, and fewer than
200 lines.

## Adding a task

1. Add a toy fixture under `bench/fixtures/<name>/` with tests that FAIL for the right reason (keep it synthetic).
2. Add the reference solution under `bench/solutions/<task-id>/` (only files inside `allowed_paths`).
3. Add `bench/tasks/<task-id>.json`.
4. `python3 bench/run_bench.py --validate --tasks <task-id>` must print `ok`. The unit tests
   (`tests/test_evals_bench.py`) run the same validation for every task.

## Item-level outcomes in real work

The bench measures frozen tasks. Real deliveries are measured from the ledger: skills record item events with
`python3 server/metrics.py --event KIND --item ID ...` (`item_start`, `plan_verdict`, `review_verdict`, `pr_created`,
`pipeline_result --first-push`, `item_done`) and `python3 server/report.py` shows lead time, units by phase, rounds,
first-push CI pass rate and per-engine success and units per success.
