#!/usr/bin/env python3
"""Measure first-turn context size of a squad-dispatcher session for several launch variants (1 tiny call each).

Reproduces the numbers quoted in the README (machine-specific: depends on your plugins/skills). Spends a few
cents of Claude quota. Usage: python3 bench/measure_context.py
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import launch_squad as launcher  # noqa: E402


def main() -> int:
    scratch = tempfile.mkdtemp(prefix="squad-ctx-")
    env = os.environ.copy()
    env.update({"SQUAD_ACTIVE_PERSONA": "squad-dispatcher", "SQUAD_TELEMETRY_DIR": scratch + "/t", "HINDSIGHT_DISABLED": "true"})
    lean_mcp = launcher.build_lean_mcp_config(include_azure=False)
    base = ["claude", "-p", "reply with ok", "--output-format", "json", "--agent", "squad-dispatcher", "--model", "sonnet",
            "--effort", "medium", "--max-turns", "1"]
    if lean_mcp is not None:
        base += ["--strict-mcp-config", "--mcp-config", str(lean_mcp)]
    variants = {"default": [], "--lean (plugins + bundled skills off)": ["--settings", launcher.lean_settings_path()]}
    for name, extra in variants.items():
        p = subprocess.run(base + extra, cwd=scratch, env=env, text=True, capture_output=True, timeout=300)
        try:
            u = json.loads(p.stdout.strip().splitlines()[-1])["usage"]
            ctx = u["input_tokens"] + u["cache_creation_input_tokens"] + u["cache_read_input_tokens"]
            print(f"{name:<45} first-turn context = {ctx} tokens")
        except Exception:
            print(f"{name:<45} FAILED: {p.stdout[-200:]} {p.stderr[-200:]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
