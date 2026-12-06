#!/usr/bin/env python3
"""Log housekeeping for claude-squad (stdlib only):  claude-squad --logs [status|prune [--metrics-days N]]

status  sizes of the detail logs / usage log / metrics ledger and the active logging policy
prune   apply the retention policy now (detail-log archives older than SQUAD_LOG_RETENTION_DAYS, ledger rows older than N days)
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metrics  # noqa: E402
import telemetry  # noqa: E402


def _size(p) -> str:
    try:
        n = p.stat().st_size
    except OSError:
        return "-"
    return f"{n/1048576:.1f} MB" if n >= 1048576 else f"{n/1024:.0f} KB"


def status() -> str:
    d = telemetry.TELEMETRY_DIR
    L = [f"Squad logs in {d}", ""]
    L.append(f"  policy: content {'ON' if telemetry.content_enabled() else 'OFF (SQUAD_LOG_CONTENT=0)'}, secrets masked, "
             f"detail-log retention {telemetry.retention_days()} day(s), ledger kept until pruned")
    L.append("  detail log:")
    for f in sorted(d.glob("events*.jsonl")):
        age = (time.time() - f.stat().st_mtime) / 86400
        L.append(f"    {f.name:<34} {_size(f):>9}  {age:4.1f} d old")
    for name in ("usage.jsonl", "usage.prev.jsonl"):
        if (d / name).is_file():
            L.append(f"    {name:<34} {_size(d / name):>9}")
    db = metrics.db_path()
    L.append(f"  metrics ledger: {db.name} {_size(db)}  (ingest errors: {metrics.ingest_errors()})")
    if db.is_file():
        con = metrics.connect()
        try:
            for table in ("turns", "runs", "usage", "incidents", "outcomes", "feedback"):
                L.append(f"    {table:<10} {con.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:>7} rows")
        finally:
            con.close()
    return "\n".join(L)


def prune(metrics_days: int) -> str:
    d = telemetry.TELEMETRY_DIR
    cutoff = time.time() - telemetry.retention_days() * 86400
    removed = 0
    for f in list(d.glob("events-*.jsonl")) + [d / "events.prev.jsonl"]:
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            pass
    rows = metrics.prune(metrics_days) if metrics.db_path().is_file() else 0
    return f"removed {removed} old detail-log file(s) and {rows} ledger row(s) older than {metrics_days} day(s)"


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "prune":
        days = 365
        if "--metrics-days" in argv:
            try:
                days = int(argv[argv.index("--metrics-days") + 1])
            except (ValueError, IndexError):
                print("--metrics-days needs a number")
                return 2
            if days < 1:
                print("--metrics-days must be >= 1 (0 or negative would delete the whole ledger)")
                return 2
        print(prune(days))
        return 0
    print(status())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
