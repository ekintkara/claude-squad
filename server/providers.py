#!/usr/bin/env python3
"""
Provider health + failure classification for squad workers (stdlib only, 0 LLM tokens).

Workers run on four subscriptions: GLM (OpenCode / Z.ai), Gemini (agy), a pool of ChatGPT accounts via Codex (fallback only, see
codex_pool.py) and Claude (last resort). When a provider is
out of quota / unauthenticated / rate-limited we remember it for a cooldown so the next workers skip it immediately
(no wasted call, no waiting) and fall back down the chain:   GLM -> Gemini -> Codex -> Claude   |   Gemini -> Codex -> Claude.

State file: <telemetry dir>/provider-state.json   {"gemini": {"until": ts, "reason": "quota", "detail": "..."}}
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import threading
import time
from typing import Any

import telemetry  # noqa: E402

COOLDOWN = {"auth": 1800, "quota": 3600, "rate_limit": 300}
COOLDOWN_CAP = {"auth": 7200, "quota": 18000, "rate_limit": 1800}  # backoff ceiling when a provider keeps failing
_TRY_AT_RE = re.compile(r"try again at\s+([A-Za-z]{3})[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?,\s*(\d{4})\s+(\d{1,2}):(\d{2})\s*([AP]M)", re.I)  # Codex: "try again at Dec 29th, 2026 10:29 AM."
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_RESET_RE = re.compile(r"resets?\s+in\s+(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", re.I)


def _state_file() -> pathlib.Path:
    return telemetry.TELEMETRY_DIR / "provider-state.json"


def _load() -> dict[str, Any]:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


_LOCK = threading.Lock()


def _save(state: dict[str, Any]) -> None:
    try:
        telemetry.TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        f = _state_file()
        tmp = f.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, f)
    except Exception:
        pass


def _provider_error_text(kind: str, returncode: int, stdout: str, stderr: str) -> str:
    """Only text that the PROVIDER/CLI produced counts: the agy JSON envelope's status/error fields, OpenCode
    {"type":"error"} events and stderr. Never the model's own output (code, test logs, summaries mention words like
    "authentication" or "429" all the time)."""
    parts: list[str] = [stderr[-3000:]]
    if kind == "agy":
        for ln in reversed(stdout.strip().splitlines()):
            ln = ln.strip()
            if ln.startswith("{"):
                try:
                    obj = json.loads(ln)
                except Exception:
                    continue
                if isinstance(obj, dict) and ("conversation_id" in obj or "status" in obj):
                    if str(obj.get("status", "")).upper() not in ("OK", "COMPLETED", "SUCCESS", "") or obj.get("finished_reason") == "error":
                        parts.append(str(obj.get("error") or obj.get("status") or ""))
                    break
    elif kind == "codex":  # `codex exec --json`: only provider-side error events count, never agent_message text
        for ln in stdout.splitlines():
            ln = ln.strip()
            if ln.startswith("{") and ('"error"' in ln or "turn.failed" in ln):
                try:
                    ev = json.loads(ln)
                except Exception:
                    continue
                if isinstance(ev, dict) and ev.get("type") in ("error", "turn.failed"):
                    err = ev.get("error") or ev.get("message") or ""
                    parts.append(json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err))
    elif kind == "claude":  # `claude -p --output-format json`: only an is_error envelope counts, never the answer text
        for ln in reversed(stdout.strip().splitlines()):
            ln = ln.strip()
            if ln.startswith("{"):
                try:
                    obj = json.loads(ln)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("is_error"):
                    parts.append(str(obj.get("result") or obj.get("subtype") or ""))
                break
    elif kind == "opencode":
        for ln in stdout.splitlines():
            ln = ln.strip()
            if ln.startswith("{") and '"error"' in ln:
                try:
                    ev = json.loads(ln)
                except Exception:
                    continue
                if isinstance(ev, dict) and ev.get("type") == "error":
                    err = ev.get("error") or {}
                    parts.append(json.dumps(err, ensure_ascii=False) if isinstance(err, dict) else str(err))
    return "\n".join(x for x in parts if x)


def classify(kind: str, returncode: int, stdout: str, stderr: str) -> tuple[str, int, str]:
    """Return (reason, cooldown_seconds, detail) for a failed worker run, or ("", 0, "") when it is not a provider
    availability failure. reason: quota | auth | rate_limit. kind: opencode | agy | codex | claude. A timeout (rc 124) is never a
    provider verdict."""
    if returncode == 124:
        return "", 0, ""
    blob = _provider_error_text(kind, returncode, stdout, stderr)
    if not blob.strip():
        return "", 0, ""
    if returncode == 0 and kind in ("opencode", "codex", "claude"):  # a run that finished is never an availability failure (stderr may carry unrelated warnings)
        return "", 0, ""
    low = blob.lower()
    if "resource_exhausted" in low or "quota reached" in low or "quota exceeded" in low or "exceeded your current quota" in low or "usage limit" in low or "usage_limit" in low or ("insufficient" in low and "balance" in low) or (kind == "claude" and "limit reached" in low):
        m = _RESET_RE.search(blob)
        ep = re.search(r"limit reached\|(\d{10})", blob)  # Claude CLI: "Claude AI usage limit reached|<reset epoch>"
        if ep:
            left = int(int(ep.group(1)) - time.time()) + 60
            if 0 < left <= 40 * 86400:
                return "quota", left, "reset:" + _first_line(blob, ("limit reached",))
        secs = COOLDOWN["quota"]
        tin = re.search(r"try again in\s+((?:\d+\s*(?:days?|hours?|hrs?|minutes?|mins?|d|h|m)\s*(?:and\s*)?,?\s*)+)", blob, re.I)
        if tin:  # relative form: "try again in 3 days 2 hours"
            sec = 0
            for n, u in re.findall(r"(\d+)\s*(days?|hours?|hrs?|minutes?|mins?|d|h|m)", tin.group(1), re.I):
                sec += int(n) * (86400 if u[0].lower() == "d" else 3600 if u[0].lower() == "h" else 60)
            if sec > 0:
                return "quota", min(sec + 60, 40 * 86400), "reset:" + _first_line(blob, ("usage limit", "quota"))
        ta = _TRY_AT_RE.search(blob)
        if ta and ta.group(1).lower() in _MONTHS:  # absolute reset time (local clock): sleep exactly until then
            try:
                hh = int(ta.group(4)) % 12 + (12 if ta.group(6).upper() == "PM" else 0)
                when = time.mktime((int(ta.group(3)), _MONTHS[ta.group(1).lower()], int(ta.group(2)), hh, int(ta.group(5)), 0, 0, 0, -1))
                left = int(when - time.time()) + 60
                if left > 0:
                    return "quota", min(left, 40 * 86400), "reset:" + _first_line(blob, ("usage limit", "quota"))
            except (ValueError, OverflowError):
                pass
        if m and any(m.groups()):
            h, mi, s = (int(x or 0) for x in m.groups())
            secs = max(60, h * 3600 + mi * 60 + s + 30)
            return "quota", secs, "reset:" + _first_line(blob, ("quota", "resource_exhausted", "balance"))
        return "quota", secs, _first_line(blob, ("quota", "resource_exhausted", "balance"))
    compact = low.replace(" ", "")
    if '"status":401' in compact or "provider.auth" in low or "unauthorized" in low or "authentication fail" in low or "invalid api key" in low or "身份验证" in blob or "refresh token" in low or "token_expired" in low or "token expired" in low or "log in again" in low or "not logged in" in low:
        return "auth", COOLDOWN["auth"], _first_line(blob, ("auth", "401", "身份验证", "api key"))
    if "rate limit" in low or '"status":429' in compact or "too many requests" in low or "http 429" in low or "code 429" in low or "error 429" in low:
        return "rate_limit", COOLDOWN["rate_limit"], _first_line(blob, ("rate limit", "429", "too many"))
    return "", 0, ""


def _first_line(blob: str, needles: tuple[str, ...]) -> str:
    m = re.search(r'"error"\s*:\s*"([^"]{5,300})"', blob)  # agy / API JSON envelope: prefer the human message
    if m:
        return m.group(1)
    for ln in blob.splitlines():
        if any(n in ln.lower() for n in needles):
            return ln.strip()[:200]
    return ""


def mark_down(provider: str, reason: str, seconds: int, detail: str = "", exact: bool | None = None) -> None:
    """Put a provider on cooldown. When it keeps failing right after a cooldown ended, the next cooldown doubles
    (up to COOLDOWN_CAP) so a still-dead provider costs one cheap failing call per interval instead of one per task.
    `exact` = the provider told us when it resets ("Resets in 1h46m"): use that, no backoff."""
    if exact is None:
        exact = detail.startswith("reset:")
    detail = detail[6:] if detail.startswith("reset:") else detail
    with _LOCK:
        st = _load()
        old = st.get(provider) or {}
        fails = int(old.get("fails", 0)) + 1
        if not exact and fails > 1:
            seconds = min(seconds * (2 ** (fails - 1)), COOLDOWN_CAP.get(reason, seconds))
        until = round(time.time() + seconds, 1)
        if float(old.get("until", 0)) > until:  # never shorten an existing (e.g. quota) cooldown
            return
        st[provider] = {"until": until, "reason": reason, "detail": detail, "since": round(time.time(), 1), "fails": fails}
        _save(st)
    telemetry.emit_event("provider", "squad-mcp", "", status="warn", headline=f"{provider} {reason}: cooldown {int(seconds)}s",
                         payload={"provider": provider, "reason": reason, "seconds": int(seconds), "fails": fails})


def mark_ok(provider: str) -> None:
    """A real worker run succeeded on this provider: forget past failures (recovery is automatic and complete)."""
    with _LOCK:
        st = _load()
        had = st.pop(provider, None)
        if had is not None:
            _save(st)
    if had is not None:
        telemetry.emit_event("provider", "squad-mcp", "", status="ok", headline=f"{provider} available again", payload={"provider": provider})


def is_down(provider: str) -> dict[str, Any] | None:
    rec = _load().get(provider)
    if rec and float(rec.get("until", 0)) > time.time():
        return rec
    return None


def clear(provider: str | None = None) -> None:
    with _LOCK:
        st = _load()
        if provider is None:
            st = {}
        else:
            st.pop(provider, None)
        _save(st)


# ---------------------------------------------------------------------------
# Per-provider concurrency slots (G7). One server process runs several waves at once; without a cap a 4-lane run
# starts 8+ workers on two subscriptions and the provider answers with rate-limit / quota errors that cascade into
# failovers. A worker waits for a free slot of its engine instead (bounded by its tool-call deadline).
#   SQUAD_SLOTS_<ENGINE>=n   (GLM, GEMINI, CODEX, CLAUDE; default 0 = unlimited, as before the slots existed)
# The default stays unlimited until the limits are tuned on real data. With a limit set, slices beyond it queue
# inside their wave; a queued worker starts only with at least _MIN_WORKER_SEC of its deadline left, otherwise it
# returns slot_busy (an infrastructure failure for the retry ladder).
# ---------------------------------------------------------------------------
SLOT_ENGINES = ("glm", "gemini", "codex", "claude")
DEFAULT_SLOTS = 0
_SLOT_COND = threading.Condition()
_SLOT_BUSY: dict[str, int] = {}
_SLOT_WAITING: dict[str, int] = {}


def slot_limit(engine: str) -> int:
    """Concurrent workers allowed on one engine (0 = unlimited)."""
    raw = (os.environ.get(f"SQUAD_SLOTS_{engine.upper()}") or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_SLOTS
    except ValueError:
        return DEFAULT_SLOTS


def acquire_slot(engine: str, timeout: float | None = None, cancelled=None) -> bool:
    """Take one slot of `engine`, waiting up to `timeout` seconds (None = forever). False = no slot within the time.
    `cancelled`: optional callable; True stops the wait early."""
    if not engine:
        return True
    end = None if timeout is None else time.time() + max(0.0, timeout)
    with _SLOT_COND:
        _SLOT_WAITING[engine] = _SLOT_WAITING.get(engine, 0) + 1
        try:
            while True:
                limit = slot_limit(engine)
                if limit == 0 or _SLOT_BUSY.get(engine, 0) < limit:
                    _SLOT_BUSY[engine] = _SLOT_BUSY.get(engine, 0) + 1
                    return True
                if cancelled is not None and cancelled():
                    return False
                left = None if end is None else end - time.time()
                if left is not None and left <= 0:
                    return False
                _SLOT_COND.wait(timeout=1.0 if left is None else min(1.0, left))
        finally:
            _SLOT_WAITING[engine] = max(0, _SLOT_WAITING.get(engine, 0) - 1)


def release_slot(engine: str) -> None:
    if not engine:
        return
    with _SLOT_COND:
        _SLOT_BUSY[engine] = max(0, _SLOT_BUSY.get(engine, 0) - 1)
        _SLOT_COND.notify_all()


def slots() -> dict[str, dict[str, int]]:
    """{engine: {limit, busy, waiting, free}} of this server process (free = -1 when unlimited)."""
    with _SLOT_COND:
        out = {}
        for e in SLOT_ENGINES:
            lim = slot_limit(e)
            busy = _SLOT_BUSY.get(e, 0)
            out[e] = {"limit": lim, "busy": busy, "waiting": _SLOT_WAITING.get(e, 0),
                      "free": -1 if lim == 0 else max(0, lim - busy)}
        return out


def status() -> dict[str, Any]:
    now = time.time()
    out: dict[str, Any] = {}
    for prov in ("glm", "gemini", "claude"):  # Claude is the last resort: tracked so a dead Claude is skipped, never retried per slice
        rec = _load().get(prov)
        if rec and float(rec.get("until", 0)) > now:
            out[prov] = {"state": "down", "reason": rec.get("reason"), "detail": rec.get("detail", ""),
                         "until": rec["until"], "remaining_s": int(rec["until"] - now)}
        else:
            out[prov] = {"state": "ok"}
    try:  # Codex pool tier (only when the codex binary + saved accounts exist and SQUAD_CODEX != 0)
        import codex_pool  # noqa: E402

        cx = codex_pool.status()
        if cx is not None:
            out["codex"] = cx
    except Exception:
        pass
    return out


def fmt_status(st: dict[str, Any]) -> str:
    lines = ["Squad worker providers"]
    for prov, v in st.items():
        if prov == "codex":
            lines.append(f"  codex   {'ok' if v['state'] == 'ok' else 'DOWN (' + str(v.get('reason')) + ')'}  {v['available']}/{v['accounts']} accounts available")
        elif v["state"] == "ok":
            lines.append(f"  {prov:<7} ok")
        else:
            m, s = divmod(v["remaining_s"], 60)
            h, m = divmod(m, 60)
            lines.append(f"  {prov:<7} DOWN ({v['reason']}) for {h}h{m:02d}m  {v.get('detail','')}")
    lines.append("  claude: last-resort fallback (fallback spends Claude quota)")
    lines.append("  chain: glm -> gemini -> codex -> claude | gemini -> codex -> claude   (codex = fallback only; see server/codex_pool.py)")
    return "\n".join(lines)


if __name__ == "__main__":  # python3 server/providers.py [reset [provider]]
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "reset":
        clear(sys.argv[2] if len(sys.argv) > 2 else None)
    print(fmt_status(status()))
