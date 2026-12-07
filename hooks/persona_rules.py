#!/usr/bin/env python3
"""
Write / shell rules for the general-purpose specialist subagents (stdlib only).

Used by guardrail.py. Two layers, because a path rule for the Write tool is worthless if the shell can write anywhere:
  * write_allowed(persona, rel_path)   - which paths a persona may write (Write/Edit tools AND shell redirections / tee)
  * bash_violation(persona, command, resolve) - shell commands a persona may not run

Honest limit: interpreter one-liners (`python -c`, `node -e`, heredoc scripts) can write files and cannot be policed by
parsing; the specialists' prompts forbid it and their tools list excludes Edit/Write where read-only, but this is
defence in depth, not a sandbox.
"""

from __future__ import annotations

import os
import re
import shlex
import tempfile
from typing import Callable, Optional

RESTRICTED = {"researcher", "debugger", "browser-tester", "doc-writer", "devops-engineer"}
READ_ONLY_SHELL = RESTRICTED | {"adversarial-reviewer"}

# Never writable by the specialists (guardrail configuration, agent/skill definitions, VCS internals, dependencies)
SENSITIVE_DENY = [
    ".git/**", ".claude/**", ".agents/**", "**/node_modules/**", "node_modules/**",
    ".ai/context/**", ".ai/specs/**/01-scope.json", ".ai/specs/ACTIVE_TASK", ".ai/specs/**/state.json",
    "CLAUDE.md", "AGENTS.md", "GEMINI.md", "**/CLAUDE.md", "**/AGENTS.md", "**/GEMINI.md", "**/SKILL.md",
    ".pre-commit-config.yaml", "lefthook.yml", "lefthook.yaml", ".husky/**",
]
NOTES = [".ai/notes/**"]


def _glob_re(pattern: str) -> "re.Pattern[str]":
    out, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif c == "*":
            out += "[^/]*"
            i += 1
        elif c == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(c)
            i += 1
    return re.compile("^" + out + "$")


def glob_any(rel: str, patterns: list[str]) -> bool:
    rel = rel.replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    return any(_glob_re(p).match(rel) for p in patterns)


def _inside_repo(rel: str) -> bool:
    return not (rel.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", rel))


def _temp_roots() -> list[str]:
    roots = {"/tmp", "/private/tmp", os.path.realpath(tempfile.gettempdir()).replace("\\", "/")}
    return sorted(r.rstrip("/") for r in roots)


def _own_temp_artifact(path: str) -> bool:
    """<tmp>/playwright*/... or <tmp>/pw-*/... only (never other apps' folders, never squad worktrees)."""
    p = path.replace("\\", "/")
    for root in _temp_roots():
        if p.startswith(root + "/"):
            first = p[len(root) + 1:].split("/", 1)[0]
            return first.startswith(("playwright", "pw-")) and "squad-wt-" not in p
    return False


def _scratch_ok(path: str) -> bool:
    """<tmp>/squad-scratch-*/... : a throwaway dir any persona (even read-only reviewers) may write to."""
    if not path or _inside_repo(path.replace("\\", "/")):
        return False
    p = os.path.realpath(path).replace("\\", "/")
    roots = {r.replace("\\", "/").rstrip("/") for r in (os.path.realpath(tempfile.gettempdir()), os.path.realpath("/tmp"))}
    for root in roots:
        if p.startswith(root + "/"):
            parts = p[len(root) + 1:].split("/")
            return parts[0].startswith("squad-scratch-") and "squad-wt-" not in p
    return False


INFRA_ALLOW = [
    ".github/**", "pipelines/**", "infra/**", "terraform/**", "k8s/**", "helm/**", "deploy/**",
    "docs/infrastructure*", "docs/**/infrastructure*", "**/Dockerfile", "**/Dockerfile.*", "**/*.dockerfile",
    "**/docker-compose*.yml", "**/docker-compose*.yaml", "**/compose.yml", "**/compose.yaml",
    "azure-pipelines*.yml", "azure-pipelines*.yaml", "**/azure-pipelines*.yml", ".gitlab-ci.yml",
    "**/*.tf", "**/*.tfvars", "**/*.bicep",
]


def write_allowed(persona: str, rel_path: str) -> tuple[bool, str]:
    """May `persona` write `rel_path` (repo-relative POSIX, or absolute when outside the repo)?"""
    rel = rel_path.replace("\\", "/")
    inside = _inside_repo(rel)
    if persona == "researcher":
        return False, "'researcher' is strictly read-only"
    if not inside:
        if persona == "browser-tester" and _own_temp_artifact(rel):
            return True, ""
        return False, f"'{persona}' may not write outside the repository ('{rel}')"
    if glob_any(rel, SENSITIVE_DENY):
        return False, f"'{rel}' is protected (guardrail config, agent/skill definitions, VCS internals or dependencies)"
    if persona == "debugger":
        ok = glob_any(rel, NOTES)
        return ok, "" if ok else "'debugger' may only write notes under .ai/notes/** - propose the fix instead"
    if persona == "browser-tester":
        ok = glob_any(rel, NOTES + [".playwright-cli/**", ".playwright-mcp/**"])
        return ok, "" if ok else "'browser-tester' may only write artifacts to .ai/notes/**, .playwright-cli/** or <tmp>/playwright*/"
    if persona == "doc-writer":
        ok = glob_any(rel, NOTES + ["docs/**", "thoughts/**", "**/*.md", "**/*.mdx", "**/*.rst"])
        return ok, "" if ok else "'doc-writer' may only write documentation (docs/**, thoughts/**, .ai/notes/**, *.md/*.mdx/*.rst)"
    if persona == "devops-engineer":
        ok = glob_any(rel, NOTES + INFRA_ALLOW)
        return ok, "" if ok else "'devops-engineer' may only change infrastructure/pipeline files; application code goes to an implementer"
    return True, ""


# --------------------------------------------------------------------------- shell
FS_MUTATORS = {"rm", "mv", "cp", "chmod", "chown", "ln", "truncate", "dd", "install", "rsync", "patch", "unzip", "wget", "shred"}
PKG_MANAGERS = {"npm", "pnpm", "yarn", "pip", "pip3", "pipx", "dotnet", "brew", "apt", "apt-get", "cargo", "gem", "composer", "poetry", "uv"}
PKG_MUTATING = {"install", "i", "add", "ci", "remove", "rm", "uninstall", "update", "upgrade", "publish", "sync"}
GIT_MUTATING = {"commit", "push", "checkout", "switch", "reset", "restore", "apply", "am", "revert", "cherry-pick", "pull", "merge",
                "rebase", "clean", "stash", "bisect", "rm", "mv", "add", "gc", "prune"}
GIT_WORKTREE_MUTATING = {"add", "remove", "prune", "move", "lock", "unlock", "repair"}  # `git worktree list` is read-only
WRAPPERS = {"sudo", "env", "nohup", "time", "command", "exec", "nice", "xargs", "timeout"}
KUBE_MUT = {"delete", "apply", "replace", "patch", "scale", "rollout", "drain", "cordon", "uncordon", "taint", "label", "annotate", "edit", "create", "set", "cp", "exec"}
DOCKER_MUT = {"rm", "rmi", "stop", "kill", "prune", "push", "run", "system", "volume", "network", "exec", "restart"}
GH_MUT = {"create", "delete", "merge", "close", "edit", "run", "rerun", "cancel", "set", "remove", "transfer", "archive", "comment", "review", "ready"}
AZ_MUT = {"create", "delete", "update", "set", "purge", "restart", "start", "stop", "deploy", "swap", "add", "remove", "assign", "up", "down",
          "scale", "import", "export", "move", "regenerate", "reset", "approve", "redeploy", "cancel", "run"}


def _tokens(command: str) -> list[str]:
    cmd = command.split("<<", 1)[0]  # heredoc bodies are scripts, not commands (documented limit)
    cmd = cmd.replace("\n", " ; ")
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = False
        lex.wordchars += ":+@%,^"  # refspecs (HEAD:feature/x, +feature/x) and user@host must stay one token
        return list(lex)
    except ValueError:
        return cmd.split()


def _segments(tokens: list[str]) -> list[list[str]]:
    segs: list[list[str]] = [[]]
    for t in tokens:
        if t in (";", "&&", "||", "|", "&", "|&", "(", ")"):
            segs.append([])
        else:
            segs[-1].append(t)
    return [s for s in segs if s]


def _redirect_targets(tokens: list[str]) -> list[str]:
    out: list[str] = []
    for i, t in enumerate(tokens):
        if re.fullmatch(r"\d*>>?|&>>?|>\|", t) and i + 1 < len(tokens):
            out.append(tokens[i + 1])
        elif re.fullmatch(r"\d*>&", t):  # fd duplication (2>&1): not a file
            continue
    return [x for x in out if x not in ("/dev/null", "&1", "&2") and not re.fullmatch(r"&?\d+", x) and x not in (">", ">>")]


def _first_command(seg: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(seg):
        t = seg[i]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", t):
            i += 1
        elif os.path.basename(t) in WRAPPERS:
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
        else:
            break
    if i >= len(seg):
        return "", []
    return os.path.basename(seg[i]), seg[i + 1:]


def git_args(args: list[str]) -> list[str]:
    """`args` of a git call without git's global options (-C <dir>, -c k=v, --git-dir ...), so the subcommand comes first."""
    out: list[str] = []
    i = 0
    while i < len(args):
        if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(args):
            i += 2
            continue
        if args[i].startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            i += 1
            continue
        out.append(args[i])
        i += 1
    return out


def _non_flags(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-")]


def bash_violation(persona: str, command: str, resolve: Optional[Callable[[str], str]] = None) -> str:
    """'' when the command is acceptable for the persona, else a short reason. `resolve` maps a path as written in the
    command (relative to cwd or absolute) to the repo-relative / absolute form write_allowed() expects."""
    if persona not in READ_ONLY_SHELL:
        return ""
    resolve = resolve or (lambda p: p)
    tokens = _tokens(command)

    for target in _redirect_targets(tokens):
        if _scratch_ok(resolve(target)):
            continue
        ok, msg = write_allowed(persona, resolve(target)) if persona in RESTRICTED else (False, f"'{persona}' is read-only")
        if not ok:
            return f"shell redirection to '{target}': {msg}"

    for seg in _segments(tokens):
        cmd, args = _first_command(seg)
        if not cmd:
            continue
        if cmd == "git":  # skip git's global options so `git -C . commit` is judged like `git commit`
            args = git_args(args)
        flags = [a for a in args if a.startswith("-")]
        pos = _non_flags(args)
        sub = pos[0] if pos else ""
        if cmd in FS_MUTATORS:
            return f"'{cmd}' modifies the filesystem (use the Write/Edit tools within your allowed paths)"
        if cmd in ("touch", "mkdir", "tee"):
            for p in pos:
                if _scratch_ok(resolve(p)):
                    continue
                ok, msg = write_allowed(persona, resolve(p)) if persona in RESTRICTED else (False, f"'{persona}' is read-only")
                if not ok:
                    return f"'{cmd} {p}': {msg}"
        if cmd in ("sed", "perl", "awk", "gawk", "ruby") and any(re.match(r"^-[A-Za-z]*i", f) or f.startswith("--in-place") for f in flags):
            return f"'{cmd} -i' edits files in place"
        if cmd == "find" and any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf") for a in args):
            return "'find' with -delete/-exec can modify files"
        if cmd == "curl" and any(f in ("-o", "-O", "--output", "--remote-name", "-J") or (f.startswith("-") and not f.startswith("--") and "o" in f[1:] and len(f) <= 4 and f[1:2] in "oO") for f in flags):
            return "'curl -o/-O' writes a file"
        if cmd == "git" and sub == "worktree" and (pos[1:2] or [""])[0] in GIT_WORKTREE_MUTATING:
            return f"'git worktree {pos[1]}' changes repository state"
        if cmd == "git" and sub == "branch" and (pos[1:] or any(f in ("-d", "-D", "-m", "-M", "-c", "-C", "--delete", "--move", "--copy", "-f", "--force", "--set-upstream-to", "-u", "--unset-upstream") for f in flags)):
            return "'git branch' with a name or write flag changes repository state"
        if cmd == "git" and sub in GIT_MUTATING:
            return f"'git {sub}' changes repository state"
        if cmd in PKG_MANAGERS and sub in PKG_MUTATING:
            return f"'{cmd} {sub}' installs or changes dependencies"
        if persona == "devops-engineer":
            v = _devops_violation(cmd, args, pos)
            if v:
                return v
    return ""


def _devops_violation(cmd: str, args: list[str], pos: list[str]) -> str:
    verbs = set(pos[:4])
    if cmd == "terraform" or cmd == "tofu":
        if verbs & {"apply", "destroy", "import", "taint", "untaint", "force-unlock"} or ("state" in verbs and verbs & {"rm", "mv", "push", "replace-provider"}):
            return f"'{cmd} {' '.join(pos[:2])}' changes real infrastructure/state - the user must run it"
    if cmd == "kubectl" and (verbs & KUBE_MUT):
        return "mutating kubectl command - the user must run it"
    if cmd == "helm" and (verbs & {"install", "upgrade", "uninstall", "rollback", "delete"}):
        return "mutating helm command - the user must run it"
    if cmd == "docker" and (verbs & DOCKER_MUT):
        return "mutating docker command - the user must run it"
    if cmd == "gh" and len(pos) > 1 and pos[1] in GH_MUT:  # gh <area> <verb>: `gh run list` is fine, `gh workflow run` is not
        return "mutating gh command - the user must run it"
    if cmd == "az" and (verbs & AZ_MUT):
        return "mutating az command - the user must run it"
    return ""
