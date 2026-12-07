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

RESTRICTED = {"researcher", "debugger", "browser-tester", "doc-writer", "devops-engineer", "plan-checker"}
READ_ONLY_SHELL = RESTRICTED | {"adversarial-reviewer"}

# Opus-class thinking agents: they write their own plans/specs/ADRs (returning a whole plan as text bloats the lead),
# never code or tests. Judged by planner_write_allowed() for the Write tool and planner_bash_violation() for the shell.
PLAN_DOCS = [".ai/**", "docs/specs/**", "docs/adr/**", "thoughts/plans/**", "thoughts/shared/**"]
PLANNER_WRITES = {"architect-lead": PLAN_DOCS, "oracle-architect": PLAN_DOCS}
PLANNERS = set(PLANNER_WRITES)
PLAN_CHECKER_WRITES = ["thoughts/plans/**"]

# Never writable by the specialists (guardrail configuration, agent/skill definitions, VCS internals, dependencies)
SENSITIVE_DENY = [
    ".git/**", ".claude/**", ".agents/**", "**/node_modules/**", "node_modules/**",
    ".ai/context/**", ".ai/schedule.json", ".ai/specs/**/01-scope.json", ".ai/specs/ACTIVE_TASK", ".ai/specs/**/state.json",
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
    if persona == "plan-checker":
        ok = glob_any(rel, PLAN_CHECKER_WRITES)
        return ok, "" if ok else "'plan-checker' may only edit plan files under thoughts/plans/**"
    return True, ""


def planner_write_allowed(persona: str, rel_path: str) -> tuple[bool, str]:
    """architect-lead / oracle-architect: plans, specs, ADRs and handoff notes (PLAN_DOCS) plus temp files outside any
    repository. `rel_path` is repo-relative, or absolute when it is not inside a repository."""
    globs = PLANNER_WRITES.get(persona)
    if globs is None:
        return True, ""
    rel = rel_path.replace("\\", "/")
    if not _inside_repo(rel):
        p = os.path.normpath(rel).replace("\\", "/")
        if any(p.startswith(r + "/") for r in _temp_roots()) and "squad-wt-" not in p:
            return True, ""
    elif glob_any(rel, globs):
        return True, ""
    return False, (f"'{persona}' (Opus) may only write plans, specs and ADRs under {', '.join(globs)} or temp files "
                   f"(attempted '{rel}'). Write your plan file there and return only its path, the KARAR line and open "
                   "questions; code and tests go to implementers.")


# --------------------------------------------------------------------------- shell
FS_MUTATORS = {"rm", "mv", "cp", "chmod", "chown", "ln", "truncate", "dd", "install", "rsync", "patch", "unzip", "wget", "shred"}
PKG_MANAGERS = {"npm", "pnpm", "yarn", "pip", "pip3", "pipx", "dotnet", "brew", "apt", "apt-get", "cargo", "gem", "composer", "poetry", "uv"}
PKG_MUTATING = {"install", "i", "add", "ci", "remove", "rm", "uninstall", "update", "upgrade", "publish", "sync"}
GIT_MUTATING = {"commit", "push", "checkout", "switch", "reset", "restore", "apply", "am", "revert", "cherry-pick", "pull", "merge",
                "rebase", "clean", "stash", "bisect", "rm", "mv", "add", "gc", "prune"}
GIT_WORKTREE_MUTATING = {"add", "remove", "prune", "move", "lock", "unlock", "repair"}  # `git worktree list` is read-only
_SHELLS = {"bash", "sh", "zsh", "dash"}
WRAPPERS = {"sudo", "env", "nohup", "time", "command", "exec", "nice", "xargs", "timeout"}
KUBE_MUT = {"delete", "apply", "replace", "patch", "scale", "rollout", "drain", "cordon", "uncordon", "taint", "label", "annotate", "edit", "create", "set", "cp", "exec"}
DOCKER_MUT = {"rm", "rmi", "stop", "kill", "prune", "push", "run", "system", "volume", "network", "exec", "restart"}
GH_MUT = {"create", "delete", "merge", "close", "edit", "run", "rerun", "cancel", "set", "remove", "transfer", "archive", "comment", "review", "ready"}
AZ_MUT = {"create", "delete", "update", "set", "purge", "restart", "start", "stop", "deploy", "swap", "add", "remove", "assign", "up", "down",
          "scale", "import", "export", "move", "regenerate", "reset", "approve", "redeploy", "cancel", "run"}


_HEREDOC_OP = re.compile(r"<<(-?)[ \t]*(?:'([^'\n]*)'|\"([^\"\n]*)\"|\\?([A-Za-z0-9_.\-]+))")


def _unquoted_mask(text: str, state: str = "") -> tuple[list[bool], str]:
    """Per character: True when it is outside '...' / "..." quotes. `state` carries an open quote across lines."""
    mask, q, esc = [], state, False
    for ch in text:
        if esc:
            mask.append(False)
            esc = False
            continue
        if q == "'":
            mask.append(False)
            if ch == "'":
                q = ""
        elif q == '"':
            mask.append(False)
            if ch == "\\":
                esc = True
            elif ch == '"':
                q = ""
        else:
            if ch == "\\":
                esc = True
                mask.append(False)
            elif ch in "'\"":
                q = ch
                mask.append(False)
            else:
                mask.append(True)
    return mask, q


def split_heredocs(command: str) -> tuple[str, list[tuple[str, str]]]:
    """(command without heredoc BODIES, [(line_that_opened_it, body), ...]). The `<<WORD` operator is dropped but the rest
    of its line is kept (`cat <<EOF > src/a.cs` still shows the redirect) and so are the lines after the terminator.
    `<<<word` (here-string) is a single token and stays; `<<` inside quotes is text."""
    lines = command.split("\n")
    out: list[str] = []
    bodies: list[tuple[str, str]] = []
    quote = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        mask, next_quote = _unquoted_mask(line, quote)
        terms: list[str] = []
        pieces, last = [], 0
        for m in _HEREDOC_OP.finditer(line):
            st = m.start()
            if not mask[st] or (st > 0 and line[st - 1] == "<"):
                continue  # quoted text, or the tail of a here-string <<<
            terms.append(next(g for g in (m.group(2), m.group(3), m.group(4)) if g is not None))
            pieces.append(line[last:st] + " ")
            last = m.end()
        kept = "".join(pieces) + line[last:]
        quote = next_quote
        out.append(kept)
        i += 1
        for word in terms:
            body: list[str] = []
            while i < len(lines) and lines[i].strip() != word:
                body.append(lines[i])
                i += 1
            i += 1  # the terminator line itself
            bodies.append((kept, "\n".join(body)))
    return "\n".join(out), bodies


def shell_heredoc_scripts(command: str) -> list[str]:
    """Heredoc bodies fed to a shell as its script (`bash <<EOF ... EOF`, `sh -s <<'X'`): those are commands."""
    out = []
    for opener, body in split_heredocs(command)[1]:
        for seg in _segments(_tokens(opener)):
            cmd, args = _first_command(seg)
            if (cmd in ("bash", "sh", "zsh", "dash") and "-c" not in args) or cmd in ("eval", "source", "."):
                out.append(body)
                break
    return out


def _tokens(command: str) -> list[str]:
    cmd = split_heredocs(command)[0]  # heredoc bodies are data (or a shell script: see shell_heredoc_scripts)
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
    return [x for x in out if not is_null_device(x) and x not in ("&1", "&2") and not re.fullmatch(r"&?\d+", x) and x not in (">", ">>")]


def is_null_device(p: str) -> bool:
    """/dev/null and friends, plus the Windows devices (NUL, CON) Git Bash / cmd users redirect to."""
    return (p in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "-") or p.startswith("/dev/fd/")
            or p.rstrip(":").upper() in ("NUL", "CON"))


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
        if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env") and i + 1 < len(args):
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


def _read_only_git(sub: str, pos: list[str], flags: list[str]) -> bool:
    """Read-only forms of otherwise mutating git subcommands (`git stash list`, `git apply --check`)."""
    if sub == "stash":
        return (pos[1:2] or [""])[0] in ("list", "show")
    if sub == "apply":
        return bool({"--check", "--stat", "--numstat", "--summary"} & set(flags)) and "--apply" not in flags and "--index" not in flags
    return False


def bash_violation(persona: str, command: str, resolve: Optional[Callable[[str], str]] = None, _depth: int = 0) -> str:
    """'' when the command is acceptable for the persona, else a short reason. `resolve` maps a path as written in the
    command (relative to cwd or absolute) to the repo-relative / absolute form write_allowed() expects."""
    if persona not in READ_ONLY_SHELL or _depth > 2:
        return ""
    resolve = resolve or (lambda p: p)
    tokens = _tokens(command)
    for script in shell_heredoc_scripts(command):  # bash <<EOF ... EOF runs its body
        why = bash_violation(persona, script, resolve, _depth + 1)
        if why:
            return why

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
        if cmd in _SHELLS or cmd == "eval":  # bash -c '<script>' / eval '<script>': judge the script too
            for a in args:
                if not a.startswith("-"):
                    why = bash_violation(persona, a, resolve, _depth + 1)
                    if why:
                        return why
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
        if cmd == "git" and sub in GIT_MUTATING and not _read_only_git(sub, pos, flags):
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


# --------------------------------------------------------------------------- planner shell
# The planners keep a working shell (probe data in /tmp, run tests, read git) but its WRITES must land where their Write
# tool may write: otherwise `cat > src/x.cs <<EOF` walks around the path rule. Every write target is resolved against
# the directory the command is in at that point (`cd` is followed) and judged by `judge(abs_path) -> (ok, reason)`.
PLANNER_GIT_DENY = {"commit", "push", "checkout", "switch", "reset", "restore", "apply", "am", "revert", "cherry-pick", "pull",
                    "merge", "rebase", "clean", "stash", "rm", "mv"}
_PLANNER_ALL_ARGS = {"tee", "touch", "mkdir", "truncate", "shred", "rm", "rmdir"}
_PLANNER_LAST_ARG = {"cp", "mv", "ln", "install", "rsync"}


def _value_after(args: list[str], names: tuple[str, ...]) -> Optional[str]:
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                return args[i + 1]
            if n.startswith("--") and a.startswith(n + "="):
                return a.split("=", 1)[1]
            if not n.startswith("--") and a.startswith(n) and len(a) > len(n):  # -ofile / -C dir glued
                return a[len(n):]
    return None


def _strip_redirects(args: list[str]) -> list[str]:
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if re.fullmatch(r"\d*>>?|&>>?|>\||<|<<<|\d*<", a):
            skip = True
            continue
        if re.fullmatch(r"\d*>&|&?\d+", a):
            continue
        out.append(a)
    return out


def planner_bash_violation(persona: str, command: str, cwd: str, judge: Callable[[str], tuple[bool, str]], _depth: int = 0) -> str:
    """'' when every file the command writes is allowed for the planner, else a short reason. Paths that still contain a
    shell variable after expansion are not judged (documented limit, like interpreter one-liners)."""
    if persona not in PLANNERS or _depth > 2:
        return ""
    base = cwd
    prev_base: Optional[str] = None
    for script in shell_heredoc_scripts(command):  # bash <<EOF ... EOF runs its body
        why = planner_bash_violation(persona, script, cwd, judge, _depth + 1)
        if why:
            return why

    def _abs(p: str) -> Optional[str]:
        q = os.path.expandvars(os.path.expanduser(p))
        if "$" in q or "`" in q:
            return None
        return os.path.normpath(q if os.path.isabs(q) else os.path.join(base, q))

    def _check(cmd: str, p: str) -> str:
        if is_null_device(p):
            return ""
        ap = _abs(p)
        if ap is None:
            return ""
        ok, msg = judge(ap)
        return "" if ok else f"'{cmd}' writes '{p}': {msg}"

    for seg in _segments(_tokens(command)):
        cmd, raw_args = _first_command(seg)
        if not cmd:
            continue
        for t in _redirect_targets(seg):
            why = _check(cmd or "redirect", t)
            if why:
                return why
        args = _strip_redirects(raw_args)
        pos = _non_flags(args)
        if cmd in ("cd", "pushd"):
            if "-" in args:  # back to the previous directory: known only if this command changed it before
                if prev_base is not None:
                    base, prev_base = prev_base, base
                continue
            target = _abs(pos[0]) if pos else os.path.expanduser("~")
            if target:
                base, prev_base = target, base
            continue
        if cmd in _SHELLS or cmd == "eval":
            for a in args:
                if not a.startswith("-"):
                    why = planner_bash_violation(persona, a, base, judge, _depth + 1)
                    if why:
                        return why
            continue
        targets: list[str] = []
        if cmd == "mkdir":  # a directory is fine when files inside it would be (mkdir -p thoughts/plans)
            targets = [os.path.join(p, "_") for p in pos]
        elif cmd in _PLANNER_ALL_ARGS:
            targets = pos
        elif cmd in _PLANNER_LAST_ARG:
            t = _value_after(args, ("-t", "--target-directory"))
            if t:  # a target directory: judge a file inside it (cp a thoughts/plans/)
                targets = [os.path.join(t, "_")]
            elif len(pos) >= 2:
                last = pos[-1]
                ap = _abs(last)
                into_dir = last.endswith(("/", "\\")) or (ap is not None and os.path.isdir(ap))
                targets = [os.path.join(last, "_") if into_dir else last]
        elif cmd in ("sed", "perl", "awk", "gawk", "ruby") and any(re.match(r"^-[A-Za-z]*i", f) or f.startswith("--in-place") for f in args if f.startswith("-")):
            files, skip, has_script_flag = [], False, False
            for a in args:
                if skip:
                    skip = False
                elif a in ("-e", "-f", "--expression", "--file") or re.fullmatch(r"-[A-Za-z]*[ef]", a):
                    skip = has_script_flag = True
                elif a.startswith(("--expression=", "--file=")):
                    has_script_flag = True
                elif not a.startswith("-"):
                    files.append(a)
            targets = files if has_script_flag else files[1:]
        elif cmd == "curl":
            t = _value_after(args, ("-o", "--output"))
            if t:
                targets = [t]
            elif any(f in ("-O", "--remote-name", "--remote-name-all") or re.fullmatch(r"-[a-zA-Z]*O[a-zA-Z]*", f) for f in args):
                targets = [os.path.join(base, "_download")]
        elif cmd == "wget":
            t = _value_after(args, ("-O", "--output-document")) or _value_after(args, ("-P", "--directory-prefix"))
            targets = [t] if t else [os.path.join(base, "_download")]
        elif cmd == "unzip" and "-l" not in args and "-Z" not in args:
            d = _value_after(args, ("-d",))
            targets = [os.path.join(d, "_x") if d else os.path.join(base, "_x")]
        elif cmd in ("tar", "bsdtar", "gtar") and (any(re.match(r"^-?[A-Za-z]*x", a) for a in args[:1]) or "--extract" in args):
            d = _value_after(args, ("-C", "--directory"))
            targets = [os.path.join(d, "_x") if d else os.path.join(base, "_x")]
        elif cmd == "patch":
            targets = [os.path.join(base, "_patched")]
        elif cmd == "git":
            gargs = git_args(args)
            gpos = _non_flags(gargs)
            sub = gpos[0] if gpos else ""
            if sub in PLANNER_GIT_DENY and not _read_only_git(sub, gpos, [a for a in gargs if a.startswith("-")]):
                return f"'git {sub}' changes the working tree or history; implementers and the dispatcher do that"
            continue
        elif cmd in PKG_MANAGERS and pos and pos[0] in PKG_MUTATING:
            targets = [os.path.join(base, "_deps")]
        for t in targets:
            why = _check(cmd, t)
            if why:
                return why
    return ""
