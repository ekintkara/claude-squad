#!/usr/bin/env python3
"""
Token-usage accounting for claude-squad (stdlib only, 0 LLM tokens).

Sources
  * Claude Code transcripts (JSONL): per assistant message `usage` (input, cache_creation, cache_read, output).
    A single API response is written as several lines sharing one message id, so usage is de-duplicated by id.
  * OpenCode `--format json` JSONL (`step_finish` parts carry `tokens`).
  * Antigravity `agy --output-format json` envelope (`usage`).
  * Fallback: characters/4 estimate, always flagged source="estimated".

`units` is a *relative* cost weight (Anthropic list-price ratios: input 1, cache write 1.25, cache read 0.1,
output 5), not money. It lets us compare runs; provider quotas are separate pools (see PROVIDER_OF).
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any, Iterable

W_IN, W_CW, W_CR, W_OUT = 1.0, 1.25, 0.1, 5.0
# Approximate quota pressure of a model family relative to Sonnet (configurable via SQUAD_OPUS_FACTOR).
OPUS_FACTOR = float(os.environ.get("SQUAD_OPUS_FACTOR", "5"))
FIELDS = ("in", "cw", "cr", "out", "think")
LEADS = ("squad-dispatcher", "architect-lead")
COLD_CACHE_MIN_CW = 50000  # same rule as metrics._idle_reason


def cache_ttl_s() -> float:
    try:
        return max(60.0, float(os.environ.get("SQUAD_CACHE_TTL_S") or 300))
    except ValueError:
        return 300.0


def otel_attrs(rec: dict[str, Any], model: str = "", agent: str = "") -> dict[str, Any]:
    """OpenTelemetry GenAI semantic-convention names for a usage record (export only; internal keys stay as they are).
    gen_ai.usage.input_tokens counts ALL prompt tokens (fresh + cache write + cache read), like the convention."""
    out: dict[str, Any] = {
        "gen_ai.usage.input_tokens": int(rec.get("in", 0) or 0) + int(rec.get("cw", 0) or 0) + int(rec.get("cr", 0) or 0),
        "gen_ai.usage.output_tokens": int(rec.get("out", 0) or 0),
        "gen_ai.usage.cache_read.input_tokens": int(rec.get("cr", 0) or 0),
        "gen_ai.usage.cache_creation.input_tokens": int(rec.get("cw", 0) or 0),
    }
    if model:
        out["gen_ai.request.model"] = model
        prov = provider_of(model)
        out["gen_ai.provider.name"] = {"claude-opus": "anthropic", "claude-sonnet": "anthropic", "gemini": "gcp.gemini",
                                       "codex": "openai", "glm": "zhipu"}.get(prov, prov)
    if agent:
        out["gen_ai.agent.name"] = agent
    return out


def provider_of(model: str) -> str:
    m = (model or "").lower()
    if "opus" in m:
        return "claude-opus"
    if "sonnet" in m or "haiku" in m or "claude" in m:
        return "claude-sonnet"
    if "gemini" in m:
        return "gemini"
    if "glm" in m or "zai" in m:
        return "glm"
    if "codex" in m or "gpt" in m or "chatgpt" in m:
        return "codex"
    return "other"


def units(rec: dict[str, Any]) -> float:
    return round(
        rec.get("in", 0) * W_IN + rec.get("cw", 0) * W_CW + rec.get("cr", 0) * W_CR + rec.get("out", 0) * W_OUT, 1
    )


def quota_units(rec: dict[str, Any], model: str) -> float:
    """Claude-pool weighted units (Opus counts OPUS_FACTOR x). Non-Claude providers use their own pools -> 0."""
    prov = provider_of(model)
    if prov == "claude-opus":
        return round(units(rec) * OPUS_FACTOR, 1)
    if prov == "claude-sonnet":
        return units(rec)
    return 0.0


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


# --------------------------------------------------------------------------- Claude transcripts
def _msg_usage(u: dict[str, Any]) -> dict[str, int]:
    det = u.get("output_tokens_details") or {}
    return {
        "in": int(u.get("input_tokens") or 0),
        "cw": int(u.get("cache_creation_input_tokens") or 0),
        "cr": int(u.get("cache_read_input_tokens") or 0),
        "out": int(u.get("output_tokens") or 0),
        "think": int(det.get("thinking_tokens") or 0) if isinstance(det, dict) else 0,
    }


MAX_READ_BYTES = 8 * 1024 * 1024  # per file per call: a huge resumed transcript is consumed over several calls


def read_transcript_delta(
    path: str, offset: int, ids: dict[str, list[int]], max_bytes: int = MAX_READ_BYTES, force_sidechain: bool = False
) -> tuple[list[dict[str, Any]], int]:
    """Return usage deltas found after `offset` and the new offset.

    `ids` maps message id -> [in, cw, cr, out, think] high-water marks and is MUTATED. It is shared across
    sessions/files, so a resumed or forked session whose transcript copies earlier messages (same ids) is not
    counted twice. Each record: {model, sidechain, in, cw, cr, out, think, turns, ctx}; `ctx` is the context
    size (in+cw+cr) of the last main-thread message, 0 for sidechains.
    """
    p = pathlib.Path(path)
    if not p.is_file():
        return [], offset
    size = p.stat().st_size
    if size < offset:  # rotated / rewritten
        offset = 0
    with open(p, "rb") as fh:
        fh.seek(offset)
        data = fh.read(max_bytes)
    end = data.rfind(b"\n")
    if end < 0:  # no complete line yet (or a single line larger than max_bytes: skip it to avoid a stall)
        return [], (offset + len(data) if len(data) >= max_bytes else offset)
    consumed = data[: end + 1]
    new_offset = offset + len(consumed)
    agg: dict[tuple[str, bool], dict[str, Any]] = {}
    for raw in consumed.splitlines():
        if b'"usage"' not in raw:
            continue
        try:
            d = json.loads(raw)
        except Exception:
            continue
        m = d.get("message")
        if not (isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("usage"), dict)):
            continue
        model = str(m.get("model") or "")
        if not model or model.startswith("<"):
            continue
        mid = str(m.get("id") or d.get("uuid") or "")
        cur = _msg_usage(m["usage"])
        cur_l = [cur[k] for k in FIELDS]
        prev_l = ids.get(mid) or [0] * len(FIELDS)
        delta = {k: max(0, cur[k] - prev_l[i]) for i, k in enumerate(FIELDS)}
        ids[mid] = [max(cur_l[i], prev_l[i]) for i in range(len(FIELDS))]
        side = force_sidechain or bool(d.get("isSidechain"))
        a = agg.setdefault((model, side), {"model": model, "sidechain": side, "turns": 0, "ctx": 0, **{k: 0 for k in FIELDS}})
        for k in FIELDS:
            a[k] += delta[k]
        if not any(prev_l):
            a["turns"] += 1
        if not side:
            a["ctx"] = cur["in"] + cur["cw"] + cur["cr"]
    out = [r for r in agg.values() if any(r[k] for k in FIELDS)]
    return out, new_offset


class StateLock:
    """Cross-platform advisory lock (O_EXCL lockfile) so concurrent async hooks never double-count."""

    def __init__(self, path: pathlib.Path, wait: float = 4.0, stale: float = 30.0):
        self.path, self.wait, self.stale, self.fd = path, wait, stale, None

    def __enter__(self):
        import time

        deadline = time.time() + self.wait
        while True:
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.stale:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    return None
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                os.close(self.fd)
                self.path.unlink()
            except OSError:
                pass


def atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    os.replace(tmp, path)


def prune_ids(ids: dict[str, list[int]], keep: int = 6000) -> dict[str, list[int]]:
    return ids if len(ids) <= keep else dict(list(ids.items())[-keep:])


# --------------------------------------------------------------------------- worker CLIs
def parse_opencode_jsonl(text: str) -> dict[str, int] | None:
    """Sum `tokens` of OpenCode step_finish events. Returns None when no token data is present."""
    tot = {k: 0 for k in FIELDS}
    found = False
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            ev = json.loads(ln)
        except Exception:
            continue
        part = ev.get("part") if isinstance(ev, dict) else None
        tok = (part or {}).get("tokens") if isinstance(part, dict) else None
        if not isinstance(tok, dict):
            continue
        found = True
        cache = tok.get("cache") or {}
        tot["in"] += int(tok.get("input") or 0)
        tot["out"] += int(tok.get("output") or 0)
        tot["think"] += int(tok.get("reasoning") or 0)
        if isinstance(cache, dict):
            tot["cr"] += int(cache.get("read") or 0)
            tot["cw"] += int(cache.get("write") or 0)
    return tot if found else None


def parse_agy_envelope(text: str) -> dict[str, int] | None:
    """agy --output-format json prints one JSON envelope with `usage`; it may follow plain log lines."""
    for ln in reversed((text or "").strip().splitlines()):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        u = obj.get("usage") if isinstance(obj, dict) else None
        if isinstance(u, dict):
            return {
                "in": int(u.get("input_tokens") or 0),
                "out": int(u.get("output_tokens") or 0),
                "think": int(u.get("thinking_tokens") or 0),
                "cr": int(u.get("cache_read_tokens") or 0),
                "cw": 0,
            }
    return None


def parse_codex_jsonl(text: str) -> dict[str, int] | None:
    """Sum `turn.completed.usage` of `codex exec --json`. input_tokens already includes the cached part."""
    tot = {k: 0 for k in FIELDS}
    found = False
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            ev = json.loads(ln)
        except Exception:
            continue
        u = ev.get("usage") if isinstance(ev, dict) and ev.get("type") == "turn.completed" else None
        if not isinstance(u, dict):
            continue
        found = True
        cached = int(u.get("cached_input_tokens") or 0)
        tot["in"] += max(0, int(u.get("input_tokens") or 0) - cached)
        tot["cr"] += cached
        tot["cw"] += int(u.get("cache_write_input_tokens") or 0)
        tot["out"] += int(u.get("output_tokens") or 0)
        tot["think"] += int(u.get("reasoning_output_tokens") or 0)
    return tot if found else None


def worker_usage(stdout: str, stderr: str, prompt_text: str, kind: str) -> tuple[dict[str, int], str]:
    """Best available usage for a worker run -> (record, source). kind: 'opencode' | 'agy' | 'codex' | other."""
    rec = None
    src = ""
    if kind == "opencode":
        rec, src = parse_opencode_jsonl(stdout), "opencode"
    elif kind == "agy":
        rec, src = parse_agy_envelope(stdout), "agy"
    elif kind == "codex":
        rec, src = parse_codex_jsonl(stdout), "codex"
    if rec is None or not any(rec.values()):
        est_in = estimate_tokens(prompt_text)
        est_out = estimate_tokens(stdout)
        return {"in": est_in, "out": est_out, "think": 0, "cr": 0, "cw": 0}, "estimated"
    return rec, src


# --------------------------------------------------------------------------- aggregation (events -> report)
def _blank() -> dict[str, Any]:
    return {**{k: 0 for k in FIELDS}, "units": 0.0, "quota": 0.0, "calls": 0}


def _add(dst: dict[str, Any], p: dict[str, Any], model: str) -> None:
    for k in FIELDS:
        dst[k] += int(p.get(k, 0) or 0)
    dst["units"] = round(dst["units"] + float(p.get("units", 0) or 0), 1)
    dst["quota"] = round(dst["quota"] + quota_units(p, model), 1)
    dst["calls"] += int(p.get("turns", 1) or 1)


def summarize(events: Iterable[dict[str, Any]], session_path: str = "", task: str = "") -> dict[str, Any]:
    """Aggregate `usage`/`compact` events into totals, per model/agent/task and per-session context gauge."""
    def norm(s: str) -> str:
        return (s or "").replace("\\", "/").rstrip("/")

    sp = norm(session_path)
    total = _blank()
    by_model: dict[str, dict[str, Any]] = {}
    by_agent: dict[str, dict[str, Any]] = {}
    by_task: dict[str, dict[str, Any]] = {}
    by_provider: dict[str, dict[str, Any]] = {}
    ctx: dict[str, dict[str, Any]] = {}
    compacts: dict[str, int] = {}
    estimated = 0
    idle: dict[str, dict[str, Any]] = {"away_summary": _blank(), "cold_cache": _blank()}
    last_lead: dict[tuple[str, str, str], float] = {}  # (repo, session, lead) -> ts of its previous usage record
    ttl = cache_ttl_s()
    for ev in sorted(events, key=lambda e: float(e.get("ts") or 0)):
        rp = norm(ev.get("repo_path", ""))
        if sp and not (rp == sp or rp.startswith(sp + "/")):
            continue
        et = ev.get("task") or ""
        if task and et != task and not et.startswith(task + "--"):  # parallel-wave slices are "<slug>--<slice>"
            continue
        typ = ev.get("type")
        if typ == "compact":
            compacts[rp] = compacts.get(rp, 0) + 1
            ctx.setdefault(rp, {})["last_compact"] = ev.get("ts")
            continue
        if typ != "usage":
            continue
        p = ev.get("payload") or {}
        model = ev.get("model") or "?"
        _add(total, p, model)
        _add(by_model.setdefault(model, _blank()), p, model)
        _add(by_agent.setdefault(ev.get("from") or "?", _blank()), p, model)
        _add(by_task.setdefault(ev.get("task") or "-", _blank()), p, model)
        _add(by_provider.setdefault(provider_of(model), _blank()), p, model)
        if p.get("source") == "estimated":
            estimated += 1
        bucket = _idle_bucket(ev, p, last_lead, ttl)
        if bucket == "away_summary":
            _add(idle[bucket], p, model)
        elif bucket == "cold_cache":  # only the cache re-write is idle cost; the rest of the record is real work
            cw = int(p.get("cw", 0) or 0)
            _add(idle[bucket], {"cw": cw, "units": round(cw * W_CW, 1), "turns": 1}, model)
        if p.get("ctx"):
            c = ctx.setdefault(rp, {})
            c.update({"ctx": p["ctx"], "window": p.get("window", 0), "compact_at": p.get("compact_at", 0), "ts": ev.get("ts"), "model": model})
    for rp, n in compacts.items():
        ctx.setdefault(rp, {})["compacts"] = n
    cache_den = total["in"] + total["cw"] + total["cr"]
    return {
        "total": total,
        "cache_hit": round(total["cr"] / cache_den, 3) if cache_den else 0.0,
        "by_model": by_model,
        "by_agent": by_agent,
        "by_task": by_task,
        "by_provider": by_provider,
        "context": ctx,
        "compacts": sum(compacts.values()),
        "estimated_events": estimated,
        "idle": idle,
    }


def _idle_bucket(ev: dict[str, Any], p: dict[str, Any], last_lead: dict[tuple[str, str, str], float], ttl: float) -> str:
    """'away_summary' (recap written while the user is away, tagged by the hook), 'cold_cache' (a lead record that
    re-writes >= COLD_CACHE_MIN_CW cache tokens after an idle gap longer than the prompt-cache TTL) or ''. `last_lead` is updated in place."""
    agent = ev.get("from") or ""
    ts = float(ev.get("ts") or 0)
    key = (norm_path(ev.get("repo_path", "")), str(ev.get("session") or ""), agent)
    lead = agent in LEADS and not p.get("agent_id")  # a lead running as a subagent (dispatcher -> @architect-lead) is real work
    prev = last_lead.get(key) if lead else None
    if lead:
        last_lead[key] = ts
    if p.get("idle") == "away_summary":
        return "away_summary"
    cw = int(p.get("cw", 0) or 0)
    if prev is not None and cw >= COLD_CACHE_MIN_CW and ts - prev > ttl:
        return "cold_cache"
    return ""


def norm_path(s: str) -> str:
    return (s or "").replace("\\", "/").rstrip("/")


def load_events(events_dir: pathlib.Path) -> list[dict[str, Any]]:
    """usage/compact events from the dedicated, slowly-rotating usage log (falls back to the main log)."""
    out: list[dict[str, Any]] = []
    names = ("usage.prev.jsonl", "usage.jsonl")
    if not any((events_dir / n).is_file() for n in names):
        names = ("events.prev.jsonl", "events.jsonl")
    for name in names:
        f = events_dir / name
        if not f.is_file():
            continue
        with open(f, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"usage"' in line or '"compact"' in line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    return out


def fmt_tokens(n: float) -> str:
    n = float(n)
    if n >= 1e6:
        return f"{n/1e6:.2f}M"
    if n >= 1e3:
        return f"{n/1e3:.1f}k"
    return str(int(n))


def render_report(rep: dict[str, Any]) -> str:
    t = rep["total"]
    lines = [
        "Squad token usage",
        f"  total  in {fmt_tokens(t['in'])} | cache-write {fmt_tokens(t['cw'])} | cache-read {fmt_tokens(t['cr'])} | out {fmt_tokens(t['out'])}"
        f" | units {fmt_tokens(t['units'])} | cache-hit {rep['cache_hit']*100:.0f}% | compacts {rep['compacts']}",
    ]
    for title, key in (("provider", "by_provider"), ("model", "by_model"), ("agent", "by_agent"), ("task", "by_task")):
        rows = sorted(rep[key].items(), key=lambda kv: -kv[1]["units"])
        if rows:
            lines.append(f"  by {title}:")
            for name, r in rows[:12]:
                lines.append(f"    {name:<34} units {fmt_tokens(r['units']):>8}  in {fmt_tokens(r['in']):>7}  cr {fmt_tokens(r['cr']):>7}  out {fmt_tokens(r['out']):>7}")
    for rp, c in rep["context"].items():
        if c.get("ctx"):
            lines.append(f"  context {rp}: {fmt_tokens(c['ctx'])} / compact at {fmt_tokens(c.get('compact_at', 0))} (window {fmt_tokens(c.get('window', 0))}), compacts {c.get('compacts', 0)}")
    idle = rep.get("idle") or {}
    idle_units = sum(b["units"] for b in idle.values())
    if idle_units:
        share = idle_units / t["units"] * 100 if t["units"] else 0
        a, c = idle.get("away_summary") or _blank(), idle.get("cold_cache") or _blank()
        lines.append(f"  idle cost: {fmt_tokens(idle_units)} units ({share:.0f}% of total) - away summaries {fmt_tokens(a['units'])} "
                     f"({a['calls']} calls), cold-cache rebuilds {fmt_tokens(c['units'])} ({c['calls']} calls)")
    if rep["estimated_events"]:
        lines.append(f"  note: {rep['estimated_events']} worker event(s) are estimates (provider did not report tokens)")
    return "\n".join(lines)


if __name__ == "__main__":  # python3 server/usage.py -> report from the live telemetry dir
    import sys

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import telemetry

    print(render_report(summarize(load_events(telemetry.TELEMETRY_DIR))))
