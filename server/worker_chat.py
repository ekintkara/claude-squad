#!/usr/bin/env python3
"""
Worker chat transcripts: turns the raw engine logs of worker slices
(<repo>/.ai/specs/<slug>/<slice_id>.log, written by squad_mcp._SliceLog) into a normalized chat.

Log line formats (see squad_mcp._run_worker_subprocess_impl / _run_opencode_with_gemini_failover_impl):
  --- worker start HH:MM:SS persona=<p> timeout=<n>s            marker (gemini / claude / codex lanes)
  --- opencode worker start HH:MM:SS persona=<p> timeout=<n>s   marker (opencode lane)
  --- [opencode ]worker timed out after <n>s                    end marker
  [stderr] <text>                                               engine stderr
  <raw engine stdout line>                                      per engine:
     opencode --format json : {"type":"text|reasoning|tool_use|step_start|step_finish|error","part":{...}}
     codex exec --json      : {"type":"thread.started|turn.started|item.started|item.completed|turn.completed|turn.failed|error","item":{...}}
     claude -p json         : one {"type":"result","result":"...","num_turns":N,"is_error":bool} envelope
                              (stream-json "assistant"/"user"/"system" messages are understood too)
     gemini/agy json        : one JSON object (possibly pretty-printed over many lines) with "response"/"result"/"error"

Stdlib only. Never raises on malformed input; unknown lines become kind "system".
"""

from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import telemetry  # noqa: E402

TASK_RE = re.compile(r"^[\w.\-]{1,120}$")
MAX_FILE_BYTES = 8 * 1024 * 1024
TAIL_BYTES = 2 * 1024 * 1024
ITEM_CAP = 4000
SYSTEM_CAP = 600
RUNNING_WINDOW_SEC = 300
START_ONLY_WINDOW_SEC = 900   # claude/gemini lanes write only the start marker until the run finishes
MAX_ITEMS = 5000
MAX_BUF_CHARS = 512 * 1024
MAX_RUNS = 40
MAX_BUF_LINES = 2000


MIN_PREFIX = 6
PERSONA_RE = re.compile(r"\bpersona=([\w.\-]{1,60})")


def _slug_matches(d: str, task: str) -> bool:
    """Exact slug, or '<slug>--<slice>' / '<slug>-<suffix>' (either direction) where the suffix is at least
    MIN_PREFIX chars of base slug long and does not start with '.', so 'add-login-form.bak' is not 'add-login-form'."""
    if d == task:
        return True
    short, long_ = (d, task) if len(d) <= len(task) else (task, d)
    if len(short) < MIN_PREFIX or not long_.startswith(short + "-"):
        return False
    suffix = long_[len(short) + 1:]
    return bool(suffix) and not suffix.startswith(".")


def _is_end_marker(line: str) -> bool:
    return line.startswith("---") and "timed out" in line


# --------------------------------------------------------------------------- path resolution

def _git(args: list[str], cwd: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=5)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _checkout_roots(repo_path: str) -> list[str]:
    roots = [repo_path]
    common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], repo_path).strip()
    if common and os.path.isabs(common) and os.path.basename(common.rstrip("/\\")) == ".git":
        roots.append(os.path.dirname(common.rstrip("/\\")))
    for ln in _git(["worktree", "list", "--porcelain"], repo_path).splitlines():
        if ln.startswith("worktree "):
            roots.append(ln[len("worktree "):].strip())
    seen: set[str] = set()
    out: list[str] = []
    for r in roots:
        try:
            rp = os.path.realpath(r)
        except OSError:
            continue
        if rp not in seen and os.path.isdir(rp):
            seen.add(rp)
            out.append(rp)
    return out


def _inside(path: str, base: str) -> bool:
    try:
        return os.path.commonpath([path, base]) == base
    except ValueError:
        return False


def _find_logs(repo_path: str, task: str) -> list[tuple[str, str, str]]:
    """-> [(abs_path, rel_path, slug_dir)] of regular, non-symlink *.log files inside a .ai/specs dir."""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for root in _checkout_roots(repo_path):
        specs = os.path.join(root, ".ai", "specs")
        if os.path.islink(os.path.join(root, ".ai")) or os.path.islink(specs) or not os.path.isdir(specs):
            continue
        specs_real = os.path.realpath(specs)
        try:
            names = sorted(os.listdir(specs_real))
        except OSError:
            continue
        for d in names:
            if not TASK_RE.match(d) or not _slug_matches(d, task):
                continue
            dpath = os.path.join(specs_real, d)
            if os.path.islink(dpath) or not os.path.isdir(dpath):
                continue
            try:
                files = sorted(os.listdir(dpath))
            except OSError:
                continue
            for fn in files:
                if not fn.endswith(".log") or not TASK_RE.match(fn):
                    continue
                fpath = os.path.join(dpath, fn)
                if os.path.islink(fpath) or not os.path.isfile(fpath):
                    continue
                real = os.path.realpath(fpath)
                if real in seen or not _inside(real, specs_real):
                    continue
                seen.add(real)
                found.append((real, os.path.relpath(real, root).replace(os.sep, "/"), d))
    return found


def _read_text(path: str) -> tuple[str, int, float] | None:
    try:
        st = os.stat(path)
        with open(path, "rb") as fh:
            if st.st_size > MAX_FILE_BYTES:
                fh.seek(st.st_size - TAIL_BYTES)
                data = fh.read(TAIL_BYTES)
                nl = data.find(b"\n")
                data = data[nl + 1:] if nl >= 0 else data
            else:
                data = fh.read()
        return data.decode("utf-8", errors="replace"), st.st_size, st.st_mtime
    except OSError:
        return None


# --------------------------------------------------------------------------- parsing

def _s(v) -> str:
    if isinstance(v, str):
        return v
    if v is None:
        return ""
    try:
        return json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(v)


def _brief_input(tool: str, inp) -> str:
    if isinstance(inp, dict):
        for k in ("command", "cmd", "filePath", "file_path", "path", "pattern", "query", "url", "description"):
            if isinstance(inp.get(k), str) and inp[k]:
                return inp[k]
    return _s(inp)


class _Parser:
    def __init__(self) -> None:
        self.items: collections.deque = collections.deque(maxlen=MAX_ITEMS)
        self.total = 0          # items ever added (the deque keeps only the last MAX_ITEMS)
        self.engine = "unknown"
        self.ended = False
        self.started = False
        self.persona = ""
        self.pending: dict[str, int] = {}  # codex item id -> started

    def add(self, kind: str, text: str, tool: str | None = None, status: str | None = None, delta: bool = False) -> None:
        text = _s(text)
        if kind == "assistant" and self.items and self.items[-1]["kind"] == "assistant":
            prev = self.items[-1]
            prev["text"] = prev["text"] + ("" if delta else "\n") + text
            return
        self.items.append({"kind": kind, "text": text, "tool": tool, "status": status})
        self.total += 1

    def _engine(self, name: str) -> None:
        if self.engine == "unknown":
            self.engine = name

    # --- per-engine event handlers
    def event(self, ev: dict) -> None:
        t = str(ev.get("type") or "")
        part = ev.get("part")
        item = ev.get("item")
        if isinstance(part, dict):
            self._engine("opencode")
            self._opencode(t, ev, part)
        elif t in ("thread.started", "turn.started", "turn.completed", "turn.failed") or t.startswith("item."):
            self._engine("codex")
            self._codex(t, ev, item if isinstance(item, dict) else {})
        elif t == "result" and ("num_turns" in ev or "session_id" in ev or "subtype" in ev):
            self._engine("claude")
            self.ended = True
            res = _s(ev.get("result"))
            if ev.get("is_error") or str(ev.get("subtype") or "").startswith("error"):
                self.add("error", res or _s(ev.get("subtype")) or "claude worker failed")
            elif res:
                self.add("assistant", res)
        elif t in ("assistant", "user") and isinstance(ev.get("message"), dict):
            self._engine("claude")
            self._claude_msg(t, ev["message"])
        elif t == "system" and ("session_id" in ev or "subtype" in ev):
            self._engine("claude")
            self.add("system", f"system {ev.get('subtype') or ''}".strip())
        elif t == "error" or isinstance(ev.get("error"), (dict, str)) and not ev.get("response"):
            self.add("error", self._err(ev))
        elif isinstance(ev.get("response"), str) or isinstance(ev.get("result"), str):
            self._engine("gemini")
            self.ended = True
            self.add("assistant", ev.get("response") if isinstance(ev.get("response"), str) else ev["result"])
        else:
            self.add("system", json.dumps(ev, ensure_ascii=False)[:SYSTEM_CAP])

    @staticmethod
    def _err(ev: dict) -> str:
        e = ev.get("error", ev)
        if isinstance(e, dict):
            data = e.get("data") if isinstance(e.get("data"), dict) else {}
            return _s(data.get("message") or e.get("message") or e.get("name") or e)
        return _s(e or ev.get("message") or "error")

    def _opencode(self, t: str, ev: dict, part: dict) -> None:
        pt = str(part.get("type") or t)
        if t in ("step_start", "step-start") or pt in ("step-start", "step_start"):
            return
        if t in ("step_finish", "step-finish") or pt in ("step-finish", "step_finish"):
            if str(part.get("reason") or "") in ("stop", "end_turn", "length", "error"):
                self.ended = True
            return
        if pt == "text":
            self.add("assistant", _s(part.get("text")))
        elif pt == "reasoning":
            self.add("reasoning", _s(part.get("text")))
        elif pt == "tool" or t == "tool_use":
            tool = _s(part.get("tool")) or "tool"
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            st = str(state.get("status") or "")
            self.add("tool", _brief_input(tool, state.get("input")), tool=tool)
            if st in ("completed", "error") or "output" in state or "error" in state:
                meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
                exit_code = meta.get("exit")
                bad = st == "error" or (isinstance(exit_code, int) and exit_code != 0)
                out = _s(state.get("error") if st == "error" else state.get("output"))
                self.add("tool_result", out, tool=tool, status="fail" if bad else "ok")
        else:
            self.add("system", json.dumps(ev, ensure_ascii=False)[:SYSTEM_CAP])

    def _codex(self, t: str, ev: dict, item: dict) -> None:
        if t in ("thread.started", "turn.started"):
            return
        if t == "turn.completed":
            self.ended = True
            return
        if t == "turn.failed":
            self.ended = True
            self.add("error", self._err(ev))
            return
        it = str(item.get("type") or "")
        iid = _s(item.get("id"))
        if it == "agent_message":
            if t == "item.completed":
                self.add("assistant", _s(item.get("text")))
        elif it == "reasoning":
            if t == "item.completed":
                self.add("reasoning", _s(item.get("text")))
        elif it in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
            tool = {"command_execution": "shell", "file_change": "patch", "web_search": "web_search"}.get(it) or _s(item.get("tool") or "mcp")
            desc = _s(item.get("command") or item.get("query") or item.get("tool") or item.get("changes") or "")
            if t == "item.started":
                self.pending[iid] = 1
                self.add("tool", desc, tool=tool)
                return
            if iid not in self.pending:
                self.add("tool", desc, tool=tool)
            self.pending.pop(iid, None)
            code = item.get("exit_code")
            bad = str(item.get("status") or "") == "failed" or (isinstance(code, int) and code != 0)
            self.add("tool_result", _s(item.get("aggregated_output") or item.get("output") or item.get("result") or ""),
                     tool=tool, status="fail" if bad else "ok")
        elif it == "error":
            self.add("error", _s(item.get("message")))
        elif t == "error":
            self.add("error", self._err(ev))
        else:
            self.add("system", json.dumps(ev, ensure_ascii=False)[:SYSTEM_CAP])

    def _claude_msg(self, role: str, msg: dict) -> None:
        content = msg.get("content")
        if isinstance(content, str):
            if role == "assistant":
                self.add("assistant", content)
            return
        for blk in content if isinstance(content, list) else []:
            if not isinstance(blk, dict):
                continue
            bt = blk.get("type")
            if bt == "text" and role == "assistant":
                self.add("assistant", _s(blk.get("text")))
            elif bt == "thinking":
                self.add("reasoning", _s(blk.get("thinking")))
            elif bt == "tool_use":
                self.add("tool", _brief_input(_s(blk.get("name")), blk.get("input")), tool=_s(blk.get("name")) or "tool")
            elif bt == "tool_result":
                c = blk.get("content")
                if isinstance(c, list):
                    c = "\n".join(_s(x.get("text") if isinstance(x, dict) else x) for x in c)
                self.add("tool_result", _s(c), status="fail" if blk.get("is_error") else "ok")

    # --- line level
    def line(self, ln: str) -> None:
        if ln.startswith("---"):
            if "worker start" in ln:   # a retry / failover attempt appends to the same log: new attempt is live again
                self.ended = False
                self.started = True
                m = PERSONA_RE.search(ln)
                if m:
                    self.persona = m.group(1)
                self.pending.clear()
                if "opencode worker start" in ln:
                    self.engine = "opencode"
                else:
                    self.engine = "unknown"
            if _is_end_marker(ln):
                self.ended = True
            self.add("marker", ln)
            return
        if ln.startswith("[stderr] "):
            body = ln[len("[stderr] "):]
            if body.strip():
                self.add("stderr", body)
            return
        if not ln.strip():
            return
        s = ln.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                ev = json.loads(s)
            except ValueError:
                ev = None
            if isinstance(ev, dict):
                self.event(ev)
                return
        self.add("system", ln[:SYSTEM_CAP])


def _parse(text: str) -> _Parser:
    p = _Parser()
    buf: list[str] = []
    depth = [0]
    chars = [0]

    def flush_buf() -> None:
        for b in buf:
            p.add("system", b[:SYSTEM_CAP])
        buf.clear()
        depth[0] = 0
        chars[0] = 0

    def track(ln: str) -> None:   # approximate brace depth, ignoring braces inside JSON strings
        in_str = esc = False
        for ch in ln:
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch in "{[":
                depth[0] += 1
            elif ch in "}]":
                depth[0] -= 1

    for ln in text.splitlines():
        if buf or (ln.strip() in ("{", "[") ):
            if ln.startswith("---") or ln.startswith("[stderr] ") or len(buf) >= MAX_BUF_LINES or chars[0] > MAX_BUF_CHARS:
                flush_buf()
            else:
                buf.append(ln)
                chars[0] += len(ln)
                track(ln)
                if depth[0] <= 0 and ln.strip() in ("}", "]"):   # only a balanced close attempts json.loads; failure flushes
                    try:
                        obj = json.loads("\n".join(buf))
                    except ValueError:
                        flush_buf()   # balanced but not JSON: give up instead of retrying on every closing brace
                        continue
                    buf.clear()
                    depth[0] = 0
                    chars[0] = 0
                    if isinstance(obj, dict):
                        p.event(obj)
                    else:
                        p.add("system", json.dumps(obj, ensure_ascii=False)[:SYSTEM_CAP])
                continue
        p.line(ln)
    flush_buf()
    return p


def _clean(items: list[dict], offset: int = 0) -> list[dict]:
    """Redact + cap only the items handed in (callers pass the requested tail slice)."""
    out: list[dict] = []
    for n, it in enumerate(items, offset):
        txt = telemetry.redact_text(it["text"])
        cap = SYSTEM_CAP if it["kind"] == "system" else ITEM_CAP
        if len(txt) > cap:
            txt = txt[:cap] + "..."
        out.append({"i": n, "kind": it["kind"], "text": txt, "tool": it.get("tool"), "status": it.get("status")})
    return out


# --------------------------------------------------------------------------- public API

_CACHE: dict[str, tuple[tuple[float, int], dict]] = {}
_CACHE_MAX = 128


def _parsed(path: str, mtime: float, size: int, text_loader) -> dict | None:
    """Parse a log (raw, un-redacted tail items), cached by (path, mtime, size) so polling an unchanged log costs nothing."""
    key = (mtime, size)
    hit = _CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    got = text_loader(path)
    if got is None:
        return None
    p = _parse(got[0])
    res = {"engine": p.engine, "items": list(p.items), "offset": p.total - len(p.items), "ended": p.ended,
           "started": p.started, "persona": p.persona}
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[path] = (key, res)
    return res


def read_runs(repo_path: str, task: str, tail: int = 400) -> dict:
    empty = {"found": False, "runs": []}
    try:
        if not isinstance(task, str) or not TASK_RE.match(task) or task in (".", ".."):
            return empty
        if not isinstance(repo_path, str) or not os.path.isabs(repo_path) or "\x00" in repo_path:
            return empty
        repo_real = os.path.realpath(repo_path)
        if not os.path.isdir(repo_real):
            return empty
        try:
            tail = max(1, min(int(tail), 1000))
        except (TypeError, ValueError):
            tail = 400
        now = time.time()
        runs: list[dict] = []
        for real, rel, slug in _find_logs(repo_real, task):
            try:
                st = os.stat(real)
            except OSError:
                continue
            size, mtime = st.st_size, st.st_mtime
            res = _parsed(real, mtime, size, _read_text)
            if res is None:
                continue
            engine, ended = res["engine"], res["ended"]
            raw = res["items"]
            items = _clean(raw[-tail:], res["offset"] + len(raw) - len(raw[-tail:]))
            start_only = res["started"] and engine == "unknown"
            window = START_ONLY_WINDOW_SEC if start_only else RUNNING_WINDOW_SEC
            runs.append({
                "slice": os.path.basename(real)[:-4], "slug": slug, "file": rel, "mtime": mtime, "size": size,
                "engine": engine, "persona": res["persona"],
                "running": (now - mtime) < window and not ended,
                "ended": ended, "items": items,
            })
        runs.sort(key=lambda r: r["mtime"])
        runs = runs[-MAX_RUNS:]
        return {"found": bool(runs), "runs": runs}
    except Exception:
        return empty
