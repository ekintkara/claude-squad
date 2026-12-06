#!/usr/bin/env python3
"""
Codex account pool: the "codex" worker fallback tier (stdlib only, 0 LLM tokens).

Chain:   GLM -> Gemini -> Codex (ChatGPT accounts, rotated) -> Claude

Codex is ONLY a fallback: a worker reaches it when its primary provider (GLM / Gemini) is down, and Claude is used
only when no Codex account can take the job.

Accounts come from the saved ChatGPT logins of the "Codex Switcher" app (`~/.codex/accounts/<id>.auth.json`, override
with SQUAD_CODEX_ACCOUNTS). Each account gets its OWN `CODEX_HOME` under <telemetry dir>/codex-homes/<id>/ holding a
private copy of its auth.json, so workers run in parallel on different accounts without switching the global login
and without touching ~/.codex or the Switcher's files (the CLI refreshes tokens in its own copy only).

Per-account health reuses provider cooldowns (`provider-state.json`, key "codex:<id>"): a quota / rate-limit / auth
failure puts just that account to sleep and the next one is tried. Usage hints (`used_percent`) are read from the
Switcher's registry.json when it is fresh; stale data is ignored. Nothing here ever prints or logs tokens or e-mails.

  python3 server/codex_pool.py            status
  python3 server/codex_pool.py resync     re-copy auth.json from the Switcher store into every pool home
  python3 server/codex_pool.py reset      clear all codex cooldowns

SQUAD_CODEX=0 disables the tier. SQUAD_CODEX_BIN / SQUAD_CODEX_MODEL override the binary / model.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import shutil
import tempfile
import threading
import time
from typing import Any

import telemetry  # noqa: E402
import providers  # noqa: E402

REGISTRY_FRESH_S = 12 * 3600       # a usage reading older than this says nothing about the quota now
AUTH_COOLDOWN_S = 6 * 3600         # an expired / revoked login does not heal by itself
_BIN_CANDIDATES = [
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "~/.local/bin/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
    "~/AppData/Roaming/npm/codex.cmd",
]
_LOCK = threading.Lock()
_INFLIGHT: dict[str, int] = {}     # in-process spread of parallel workers over accounts
_LAST_USED: dict[str, float] = {}  # in-process rotation tie-break (no shared-state writes per run)
_HOME_LOCKS: dict[str, threading.Lock] = {}


def _accounts_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("SQUAD_CODEX_ACCOUNTS") or "~/.codex/accounts").expanduser()


def _homes_dir() -> pathlib.Path:
    return telemetry.TELEMETRY_DIR / "codex-homes"


def codex_bin() -> str:
    env = os.environ.get("SQUAD_CODEX_BIN")
    if env:
        return env
    found = shutil.which("codex")
    if found:
        return found
    for cand in _BIN_CANDIDATES:
        p = os.path.expanduser(cand)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "codex"


def codex_model() -> str:
    return (os.environ.get("SQUAD_CODEX_MODEL") or "").strip()


def _sources() -> list[pathlib.Path]:
    d = _accounts_dir()
    try:
        return sorted(p for p in d.iterdir() if p.name.endswith(".auth.json") and p.is_file())
    except OSError:
        return []


def enabled() -> bool:
    if os.environ.get("SQUAD_CODEX", "").strip() in ("0", "false", "off", "no"):
        return False
    b = codex_bin()
    return bool(_sources()) and (os.path.isfile(b) or shutil.which(b) is not None)


def _acct_id(src: pathlib.Path) -> str:
    return hashlib.sha1(src.name.encode("utf-8")).hexdigest()[:6]


def _registry() -> dict[str, dict[str, Any]]:
    """Switcher registry keyed by auth.json file stem (base64url of the account key)."""
    try:
        data = json.loads((_accounts_dir() / "registry.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for a in data.get("accounts", []) if isinstance(data, dict) else []:
        try:
            stem = base64.urlsafe_b64encode(str(a["account_key"]).encode()).decode().rstrip("=")
        except Exception:
            continue
        out[stem] = a
    return out


def _usage_hint(reg: dict[str, Any] | None, now: float) -> tuple[float | None, str]:
    """(used_percent or None when unknown/stale, plan)."""
    if not reg:
        return None, ""
    plan = str(reg.get("plan") or "")
    u = reg.get("last_usage") or {}
    at = float(reg.get("last_usage_at") or 0)
    if not u or now - at > REGISTRY_FRESH_S:
        return None, plan
    pct = None
    for k in ("primary", "secondary"):
        w = u.get(k) or {}
        if isinstance(w, dict) and w.get("used_percent") is not None:
            v = float(w["used_percent"])
            if w.get("resets_at") and float(w["resets_at"]) < now:
                continue  # that window has already reset
            pct = v if pct is None else max(pct, v)
    return pct, plan


def accounts() -> list[dict[str, Any]]:
    now = time.time()
    reg = _registry()
    out = []
    for i, src in enumerate(_sources(), 1):
        aid = _acct_id(src)
        pct, plan = _usage_hint(reg.get(src.name[: -len(".auth.json")]), now)
        out.append({"id": aid, "label": f"codex#{i}", "src": src, "home": _homes_dir() / aid, "used_pct": pct, "plan": plan})
    return out


def _key(acct: dict[str, Any]) -> str:
    return f"codex:{acct['id']}"


def _home_lock(aid: str) -> threading.Lock:
    with _LOCK:
        return _HOME_LOCKS.setdefault(aid, threading.Lock())


def prepare_home(acct: dict[str, Any], force: bool = False) -> pathlib.Path:
    home: pathlib.Path = acct["home"]
    with _home_lock(acct["id"]):  # parallel workers may pick the same account: one writer, unique temp file
        home.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(home, 0o700)
        except OSError:
            pass
        dst = home / "auth.json"
        if force or not dst.is_file():  # never overwrite otherwise: the CLI may have refreshed this copy
            fd, tmp = tempfile.mkstemp(prefix=".auth.", suffix=".tmp", dir=str(home))  # mkstemp files are 0600
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(acct["src"].read_bytes())
                os.replace(tmp, dst)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    return home


def refresh_if_newer(acct: dict[str, Any]) -> bool:
    """After an auth failure: if the Switcher store holds a NEWER login than our private copy (the user re-logged in
    or the app refreshed it), take it and let the caller retry the account once. False = nothing newer."""
    try:
        if acct["src"].stat().st_mtime <= (acct["home"] / "auth.json").stat().st_mtime:
            return False
        prepare_home(acct, force=True)
        return True
    except OSError:
        return False


def candidates() -> list[dict[str, Any]]:
    """Accounts that may take a job now, best first: not cooling down, lowest known usage, least busy, least recent."""
    if not enabled():
        return []
    st = providers._load()
    now = time.time()
    ready = []
    for a in accounts():
        rec = st.get(_key(a)) or {}
        if float(rec.get("until", 0)) > now:
            continue
        if a["used_pct"] is not None and a["used_pct"] >= 100:
            continue
        ready.append(a)
    with _LOCK:
        busy = dict(_INFLIGHT)
    ready.sort(key=lambda a: (busy.get(a["id"], 0), a["used_pct"] if a["used_pct"] is not None else 50.0,
                              _LAST_USED.get(a["id"], 0.0)))
    return ready


def env_for(acct: dict[str, Any]) -> dict[str, str]:
    prepare_home(acct)
    return {"CODEX_HOME": str(acct["home"])}


def begin(acct: dict[str, Any]) -> None:
    with _LOCK:
        _INFLIGHT[acct["id"]] = _INFLIGHT.get(acct["id"], 0) + 1


def end(acct: dict[str, Any]) -> None:
    with _LOCK:
        _INFLIGHT[acct["id"]] = max(0, _INFLIGHT.get(acct["id"], 0) - 1)
        _LAST_USED[acct["id"]] = time.time()


def mark_down(acct: dict[str, Any], reason: str, seconds: int, detail: str = "") -> None:
    if reason == "auth":
        seconds = max(seconds, AUTH_COOLDOWN_S)
    providers.mark_down(_key(acct), reason, seconds, detail)


def mark_ok(acct: dict[str, Any]) -> None:
    providers.mark_ok(_key(acct))


def status() -> dict[str, Any] | None:
    """Aggregate view for /api/providers and the CLI; None when the tier is off."""
    if not enabled():
        return None
    st = providers._load()
    now = time.time()
    accts = accounts()
    items = []
    for a in accts:
        rec = st.get(_key(a)) or {}
        down = float(rec.get("until", 0)) > now
        items.append({"label": a["label"], "plan": a["plan"], "used_pct": a["used_pct"], "state": "down" if down else "ok",
                      "reason": rec.get("reason") if down else None, "remaining_s": int(rec["until"] - now) if down else 0})
    avail = sum(1 for i in items if i["state"] == "ok")
    out: dict[str, Any] = {"state": "ok" if avail else "down", "accounts": len(items), "available": avail, "items": items}
    if not avail:
        downs = [i for i in items if i["state"] == "down"]
        out["reason"] = (downs[0]["reason"] if downs else "quota") or "quota"
        out["remaining_s"] = min((i["remaining_s"] for i in downs), default=0)
        out["detail"] = ""
    return out


def resync() -> int:
    n = 0
    for a in accounts():
        prepare_home(a, force=True)
        n += 1
    return n


def reset() -> None:
    st = providers._load()
    for k in [k for k in st if k.startswith("codex:")]:
        st.pop(k)
    providers._save(st)


def fmt_status(s: dict[str, Any] | None) -> str:
    if s is None:
        return "codex tier off (no codex binary / no saved accounts / SQUAD_CODEX=0)"
    lines = [f"codex pool: {s['available']}/{s['accounts']} accounts available (fallback tier between Gemini and Claude)"]
    for i in s["items"]:
        use = f" ~{i['used_pct']:.0f}% used" if i["used_pct"] is not None else ""
        if i["state"] == "ok":
            lines.append(f"  {i['label']:<8} ok  {i['plan']}{use}")
        else:
            m, sec = divmod(i["remaining_s"], 60)
            h, m = divmod(m, 60)
            lines.append(f"  {i['label']:<8} DOWN ({i['reason']}) {h}h{m:02d}m  {i['plan']}{use}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "resync":
        print(f"re-copied {resync()} account(s)")
    elif cmd == "reset":
        reset()
        print("codex cooldowns cleared")
    print(fmt_status(status()))
