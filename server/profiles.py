#!/usr/bin/env python3
"""
Project profiles: which MCP servers and skills each squad agent gets in which folder (stdlib only).

Why: MCP tool schemas and skill descriptions are re-read on EVERY turn. A SonarQube/Azure toolset (and 37 skills)
that only the reviewer/architect need should not sit in the lead's context, and should not exist at all outside
the projects that use it. Claude Code supports this natively:
  * subagent `mcpServers` (inline) connect only while that subagent runs, never enter the lead's context
  * subagent `skills` preload full skill text into that subagent only
  * session `skillOverrides` hide the skill descriptions from the lead (`name-only` keeps preloading working,
    `user-invocable-only` hides completely but cannot be preloaded)

Config (user level, never committed): ~/.claude/squad-profiles.json  (override path with SQUAD_PROFILES)
{
  "profiles": [
    {"name": "my-group",
     "match": ["~/work/my-group", "~/work/my-group/*"],
     "agents": {
        "adversarial-reviewer": {"mcp": ["sonarqube"], "skills": ["sonar-*"]},
        "architect-lead":       {"mcp": ["azure"],     "skills": ["azure-*", "microsoft-foundry"]}
     }}
  ]
}
MCP names resolve to server definitions in ~/.claude.json and in `.mcp.json` files AT OR ABOVE the folder named in
`match` (never from an individual repo below it: inline subagent MCP servers start without a trust prompt).
Skill patterns (fnmatch) resolve against skills folders of that same trusted root (.claude/skills, .agents/skills, ~/.claude/skills).
"""

from __future__ import annotations

import fnmatch
import json
import os
import pathlib
from typing import Any

HOME = pathlib.Path.home()
PERSONAS = ("squad-dispatcher", "architect-lead", "oracle-architect", "adversarial-reviewer",
            "researcher", "debugger", "browser-tester", "doc-writer", "devops-engineer")


def config_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("SQUAD_PROFILES") or (HOME / ".claude" / "squad-profiles.json"))


def _norm(p: str) -> str:
    return os.path.realpath(os.path.expanduser(p)).replace("\\", "/").rstrip("/")


def load_profile(cwd: str) -> dict[str, Any] | None:
    found = _load_profile_with_root(cwd)
    return found[0] if found else None


def _load_profile_with_root(cwd: str) -> tuple[dict[str, Any], str] | None:
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    here = _norm(cwd)
    for prof in data.get("profiles", []):
        for pat in prof.get("match", []):
            pat_n = os.path.expanduser(pat)
            base = pat_n.rstrip("*").rstrip("/")
            cand = _norm(base) + ("/*" if pat_n.endswith("*") else "")
            if fnmatch.fnmatch(here, cand) or (pat_n.endswith("*") and here == _norm(base)):
                return prof, _norm(base)
    return None


def _walk_up(start: pathlib.Path):
    cur = start.resolve()
    while True:
        yield cur
        if cur.parent == cur:
            return
        cur = cur.parent


def project_mcp_servers(trusted_root: str) -> dict[str, Any]:
    """Server definitions: user scope in ~/.claude.json, then .mcp.json files AT OR ABOVE the profile's own root folder
    (the folder you named in `match`). A .mcp.json inside an individual repo below that root is deliberately ignored:
    inline subagent MCP servers start without a trust prompt, so a cloned repo must not be able to define the
    command a profile name like "sonarqube" resolves to."""
    found: dict[str, Any] = {}
    try:
        user = json.loads((HOME / ".claude.json").read_text(encoding="utf-8")).get("mcpServers") or {}
        found.update(user if isinstance(user, dict) else {})
    except Exception:
        pass
    chain = list(_walk_up(pathlib.Path(trusted_root)))
    for d in reversed(chain):  # farthest first so that the nearest overrides
        f = d / ".mcp.json"
        if f.is_file():
            try:
                found.update(json.loads(f.read_text(encoding="utf-8")).get("mcpServers") or {})
            except Exception:
                pass
    return found


def project_skill_names(trusted_root: str) -> list[str]:
    """Skill names from the profile's own root folder (and above) plus ~/.claude/skills. Skill folders inside an
    individual cloned repo are not consulted: preloaded skill text is injected into an agent's prompt."""
    names: set[str] = set()
    roots = list(_walk_up(pathlib.Path(trusted_root))) + [HOME]
    for d in roots:
        for sub in (".claude/skills", ".agents/skills"):
            sd = d / sub
            if sd.is_dir():
                try:
                    names.update(p.name for p in sd.iterdir() if (p / "SKILL.md").is_file())
                except OSError:
                    pass
    return sorted(names)


def _match(names: list[str], patterns: list[str]) -> list[str]:
    out: list[str] = []
    for n in names:
        if any(fnmatch.fnmatch(n, p) for p in patterns) and n not in out:
            out.append(n)
    return out


def resolve(cwd: str) -> dict[str, Any] | None:
    """-> {"profile", "agents": {persona: {"mcpServers": [{name: cfg}], "skills": [..]}}, "skill_overrides": {..}}"""
    found = _load_profile_with_root(cwd)
    if not found:
        return None
    prof, root = found
    servers = project_mcp_servers(root)
    skills_here = project_skill_names(root)
    agents: dict[str, Any] = {}
    assigned: set[str] = set()
    warnings: list[str] = []
    for persona, spec in (prof.get("agents") or {}).items():
        if persona not in PERSONAS:
            warnings.append(f"unknown persona '{persona}' ignored")
            continue
        mcps: list[dict[str, Any]] = []
        for name in spec.get("mcp", []):
            cfg = servers.get(name)
            if cfg is None:
                warnings.append(f"MCP '{name}' for {persona} not found in .mcp.json / ~/.claude.json")
                continue
            entry = dict(cfg)
            for sect in ("env", "headers"):
                lit = [k for k, v in (entry.get(sect) or {}).items() if isinstance(v, str) and v and not v.startswith("${")]
                if lit:
                    warnings.append(f"MCP '{name}' has literal values in {sect} ({', '.join(lit)}): they appear in the process list (ps) via --agents; use ${{VAR}} references")
            entry.setdefault("type", "stdio" if "command" in entry else entry.get("type", "http"))
            mcps.append({name: entry})
        sk = _match(skills_here, list(spec.get("skills", [])))
        assigned.update(sk)
        agents[persona] = {"mcpServers": mcps, "skills": sk}
    hide = _match(skills_here, list(prof.get("hide_from_lead", []))) if "hide_from_lead" in prof else []
    overrides: dict[str, str] = {}
    for n in assigned:
        overrides[n] = "name-only"          # still preloadable by the owning agent, description gone from the lead
    for n in hide:
        overrides.setdefault(n, "user-invocable-only")
    return {"profile": prof.get("name", "?"), "agents": agents, "skill_overrides": overrides, "warnings": warnings}


# ----------------------------------------------------------------------------- persona definitions for --agents
def parse_agent_md(path: pathlib.Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    body = text
    if text.startswith("---"):
        head, _, body = text[3:].partition("\n---")
        key = None
        for raw in head.splitlines():
            if not raw.strip():
                continue
            if raw.startswith(("  - ", "- ")) and key:
                meta.setdefault(key, []).append(raw.split("- ", 1)[1].strip())
            elif ":" in raw and not raw.startswith(" "):
                key, _, val = raw.partition(":")
                key, val = key.strip(), val.strip()
                if val.startswith("[") and val.endswith("]"):  # inline YAML list
                    meta[key] = [x.strip().strip("\"'") for x in val[1:-1].split(",") if x.strip()]
                    key = None
                elif val:
                    meta[key] = val.strip("\"'")
                    key = None
                else:
                    meta[key] = []
    meta["prompt"] = body.lstrip("\n")
    return meta


def build_agents_json(resolved: dict[str, Any], agents_dir: pathlib.Path) -> dict[str, Any]:
    """Session-only agent definitions (override the installed ones) for the personas the profile touches."""
    out: dict[str, Any] = {}
    for persona, extra in resolved["agents"].items():
        if not extra["mcpServers"] and not extra["skills"]:
            continue
        f = agents_dir / f"{persona}.md"
        if not f.is_file():
            continue
        meta = parse_agent_md(f)
        d: dict[str, Any] = {"description": meta.get("description", persona), "prompt": meta["prompt"]}
        if meta.get("model"):
            d["model"] = meta["model"]
        for fld in ("disallowedTools", "tools"):  # never weaken a persona: if a restriction cannot be parsed, skip the override
            if fld in meta and not (isinstance(meta[fld], list) and all(isinstance(x, str) and x for x in meta[fld])) and not (fld == "tools" and isinstance(meta[fld], str)):
                break
        else:
            if meta.get("disallowedTools"):
                d["disallowedTools"] = list(meta["disallowedTools"])
            if meta.get("tools"):
                d["tools"] = meta["tools"]
            fld = None
        if fld is not None:
            continue
        base_skills = list(meta.get("skills") or [])
        d["skills"] = base_skills + [s for s in extra["skills"] if s not in base_skills]
        if extra["mcpServers"]:
            d["mcpServers"] = extra["mcpServers"]
        out[persona] = d
    return out


if __name__ == "__main__":  # python3 server/profiles.py [cwd]  -> show what this folder would get
    import sys

    cwd = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
    res = resolve(cwd)
    if not res:
        print(f"No squad profile matches {cwd} (config: {config_path()}). Nothing extra is loaded for any agent.")
    else:
        print(f"Profile '{res['profile']}' for {cwd}")
        for persona, a in res["agents"].items():
            print(f"  {persona}: mcp={[list(m)[0] for m in a['mcpServers']]} skills={len(a['skills'])} {a['skills'][:6]}{'...' if len(a['skills']) > 6 else ''}")
        print(f"  hidden/name-only skills for the lead: {len(res['skill_overrides'])}")
        for w in res["warnings"]:
            print(f"  WARNING: {w}")
