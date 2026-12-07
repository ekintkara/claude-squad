#!/usr/bin/env python3
"""
Deterministic PreToolUse Negative-Constraint Guardrail Hook.
Supports both Claude Code PreToolUse JSON protocol and Antigravity PreToolUse JSON protocol,
plus direct library import for post-run git diff scope auditing on OpenCode workers.
Zero external dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import fnmatch
import json
import os
import pathlib
import re
import sys
from typing import Any, Optional, Tuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import persona_rules  # noqa: E402

WRITE_TOOLS = {
    "edit", "write", "multiedit", "notebookedit",
    "edit_file", "write_file",
}
READ_TOOLS = {
    "read", "read_file", "view_file",
}
BASH_TOOLS = {
    "bash", "run_command",
}

SECRET_BASENAME_PATTERNS = [
    r"^\.env(\..+)?$",
    r"^id_(rsa|ed25519|ecdsa)$",
    r".*credentials.*\.json$",
    r"^secrets\.json$",
]
ALLOWED_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template", ".env.test.example"}

TERRAFORM_RX = r"\bterraform\s+(apply|destroy)\b"
DEFAULT_FORBIDDEN_BASH = [
    (r"\bgit\s+reset\s+--hard\b", "'git reset --hard' is blocked to prevent destructive work loss."),
    (r"\brm\s+-rf\s+(/(\s|$)|~|\$HOME|\.\.?(\s|/|$)|src\b|tests?\b)", "Destructive 'rm -rf' on critical paths is blocked."),
    (r"\b(Remove-Item|ri|del|rd|rmdir)\b.*(-Recurse|/s).*(\bsrc\b|\btests?\b|[A-Za-z]:\\$)", "Destructive Windows recursive delete on critical paths is blocked."),
    (TERRAFORM_RX, "Infrastructure mutation ('terraform apply/destroy') requires manual execution."),
]

SKIP_TEST_REGEX = re.compile(
    r"(\[(?:Fact|Theory)\s*\([^\]]*Skip\s*=|"
    r"\b(?:it|test|describe)\.skip\s*\(|"
    r"@pytest\.mark\.skip\b|"
    r"@unittest\.skip\b|"
    r"#\[ignore\b)"
)

# Claude subagents the dispatcher can delegate to (agent_type in the hook payload selects their rules)
SQUAD_SUBAGENT_PERSONAS = {
    "architect-lead", "oracle-architect", "adversarial-reviewer",
    "researcher", "debugger", "browser-tester", "doc-writer", "devops-engineer", "plan-checker",
}

BACKEND_EXTENSIONS_BLOCKED_FOR_UI = {
    ".cs", ".csproj", ".sln", ".fs", ".go", ".rs", ".java", ".kt", ".tf", ".tfvars", ".sql"
}


AZ_WRITE_VERBS = {"delete", "create", "update", "set", "purge", "set-vote",
                  # verbs that change state too: `az repos pr reviewer add`, `az pipelines release ... approve`, `az vm start`
                  "add", "remove", "run", "start", "stop", "restart", "approve", "reject", "queue", "abandon", "reactivate",
                  "deploy", "import", "assign", "complete", "redeploy", "swap", "invoke"}
_AZ_LOCAL_GROUPS = {"extension"}  # `az extension add` installs a CLI extension locally; it changes no cloud resource
AZ_READ_VERBS = {"show", "list", "get-access-token"}
_SHELL_WRAPPERS = {"bash", "sh", "zsh", "dash", "eval"}

# Delivery lane: only these personas may push feature branches, open/update PRs and re-run pipelines.
DELIVERY_PERSONAS = {"squad-dispatcher"}
FEATURE_BRANCH_RE = re.compile(r"^(?:refs/heads/)?(?:feature|feat|bugfix|fix|chore|task|squad)/[\w.\-/]+$")
_PR_UNSAFE_FLAGS = ("--auto-complete", "--bypass-policy", "--bypass-policy-reason", "--delete-source-branch", "--squash",
                    "--merge-commit-message", "--transition-work-items", "--status")
_PUSH_UNSAFE_FLAGS = {"--force", "--delete", "--all", "--mirror", "--tags", "--prune", "--no-verify", "--follow-tags",
                      "--receive-pack", "--exec", "--branches"}
_PR_SHORT_VALUE_FLAGS = {"-s": "--source-branch", "-t": "--target-branch"}

# `az` anywhere, also as the tail of `$(which az)` / `"$(command -v az)"` (closing paren / quote before the arguments)
_AZ_ANYWHERE = re.compile(r"(?<![\w./-])az(?:\.cmd|\.exe)?[\"')`]*[ \t]+([^;&|`)}\n]*)")


def _az_values(raw: list[str]) -> dict[str, str]:
    """--name value / --name=value / -s value (short PR aliases mapped to their long names); the LAST occurrence wins."""
    values: dict[str, str] = {}
    for i, r in enumerate(raw):
        if r.startswith("--") and "=" in r:
            values[r.split("=", 1)[0]] = r.split("=", 1)[1]
        elif r.startswith("-") and i + 1 < len(raw) and not raw[i + 1].startswith("-"):
            values[_PR_SHORT_VALUE_FLAGS.get(r, r)] = raw[i + 1]
    return values


def _unsafe_flag(flag: str, unsafe: tuple[str, ...]) -> bool:
    """Exact match, or an abbreviation of an unsafe long option (argparse-style prefixes such as --auto, --bypass)."""
    return flag in unsafe or (flag.startswith("--") and len(flag) >= 4 and any(u.startswith(flag) for u in unsafe))


def _az_is_write(words: list[str], raw: list[str]) -> bool:
    if words[:1] and words[0] in _AZ_LOCAL_GROUPS:
        return False
    vals = _az_values(raw)
    if words[:1] == ["rest"]:  # generic REST call: a write unless it is a GET (with --body the default method is POST)
        method = (vals.get("--method") or vals.get("-m") or "").strip("'\"").lower()
        return (bool(method) and method != "get") or (not method and any(r.split("=", 1)[0] in ("--body", "-b") for r in raw))
    if words[:2] == ["devops", "invoke"]:
        method = (vals.get("--http-method") or "GET").strip("'\"").upper()
        return method != "GET"
    if _az_triggers_pipeline(words):
        return True
    for w in words:
        if w in AZ_READ_VERBS:
            return False
        if w in AZ_WRITE_VERBS:
            return True
    return False


def _az_delivery_ok(words: list[str], raw: list[str]) -> bool:
    """`az repos pr create|update` and `az pipelines run` on a feature branch, without merge/approve/bypass switches."""
    flags = [r.split("=", 1)[0] for r in raw if r.startswith("-")]
    values = _az_values(raw)
    if words[:3] in (["repos", "pr", "create"], ["repos", "pr", "update"]):
        if any(_unsafe_flag(f, _PR_UNSAFE_FLAGS) for f in flags):
            return False
        src = values.get("--source-branch")
        return src is None or bool(FEATURE_BRANCH_RE.match(src.strip("'\"")))
    if words[:2] == ["pipelines", "run"] or words[:3] == ["pipelines", "build", "queue"]:
        br = (values.get("--branch") or "").strip("'\"")
        return bool(FEATURE_BRANCH_RE.match(br) or re.match(r"^refs/pull/\d+/(?:merge|head)$", br))  # a branch is mandatory: default = main
    return False


def _az_triggers_pipeline(words: list[str]) -> bool:
    """Starting a pipeline is a write ('run' is not in AZ_WRITE_VERBS); only the delivery lane may, and only on a feature branch."""
    return words[:2] == ["pipelines", "run"] or words[:3] == ["pipelines", "build", "queue"]


def az_write_violation(command: str, _depth: int = 0, allow_delivery: bool = False) -> bool:
    """True when some shell segment of `command` is an `az` call whose subcommand words (first non-flag tokens)
    contain a write verb before any read verb. Judged per segment so text elsewhere in the line (sed s/=x/=set/) cannot
    trigger a false positive. `allow_delivery` lets PR create/update and feature-branch pipeline runs through."""
    if _depth > 2:
        return False
    for seg in persona_rules._segments(persona_rules._tokens(command)):
        cmd, args = persona_rules._first_command(seg)
        if cmd in _SHELL_WRAPPERS:
            if any(az_write_violation(a, _depth + 1, allow_delivery) for a in args if not a.startswith("-") and "az" in a):
                return True
            continue
        if cmd != "az":
            continue
        words = persona_rules._non_flags(args)[:4]
        if allow_delivery and _az_delivery_ok(words, args):
            continue
        if _az_is_write(words, args):
            return True
    # A heredoc body is data only when its opener is a known data sink (cat > notes.md <<EOF, git commit -F -). Fed to
    # anything else (bash, ssh host, python3 -, pwsh, an unknown command) it is a script: judge it as one.
    stripped, bodies = persona_rules.split_heredocs(command)
    scripts = [body for opener, body in bodies if not _heredoc_is_data(opener)]
    for script in scripts:
        if az_write_violation(script, _depth + 1, allow_delivery):
            return True
    # Fallback: `az` anywhere (after xargs, `then`, `{ }`, backticks, $( )...): judge the words that follow it up to the next separator.
    # Not commands: quoted literals of pure text consumers (grep "az ... add" docs, git commit -m), the unquoted
    # arguments of echo/printf/grep (`echo daha az run`) unless piped to an interpreter or eval'd, and data heredoc bodies.
    scan = _quoted_text_removed("\n".join([stripped, *scripts]))
    for m in _AZ_ANYWHERE.finditer(scan):
        if _in_text_consumer_args(scan, m.start()):
            continue
        raw = [w.strip("'\"") for w in m.group(1).split()]
        words = [w for w in raw if not w.startswith("-")][:4]
        if allow_delivery and _az_delivery_ok(words, raw):
            continue
        if _az_is_write(words, raw):
            return True
    return False


def _git_global_config(args: list[str]) -> list[str]:
    """Config NAMES set by git's global options before the subcommand: `-c name=value`, `--config-env=name=ENV` and
    `--config-env name=ENV`. Options after the subcommand (`git grep -c alias.x`) are not config."""
    names: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-c", "--config-env") and i + 1 < len(args):
            names.append(args[i + 1].split("=", 1)[0])
            i += 2
        elif a.startswith("--config-env="):
            names.append(a[len("--config-env="):].split("=", 1)[0])
            i += 1
        elif a in ("-C", "--git-dir", "--work-tree", "--namespace", "--exec-path") and i + 1 < len(args):
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            break  # the subcommand
    return names


# GIT_CONFIG_COUNT / GIT_CONFIG_KEY_<n>=alias.x (and GIT_CONFIG_PARAMETERS) define config, aliases included, from the env
_GIT_ENV_ALIAS = re.compile(r"\bGIT_CONFIG_(?:KEY_\d+|PARAMETERS)\s*=\s*[\"']*[^\s;&|]*\balias\.", re.IGNORECASE)


def push_violation(command: str, allow_feature: bool) -> str:
    """'' when `command` has no git push, or only pushes that `allow_feature` permits (explicit remote + feature-branch
    refspec, no force/delete/mirror/all/tags/no-verify). Otherwise the reason."""
    if _GIT_ENV_ALIAS.search(command):
        return "Git aliases defined through GIT_CONFIG_KEY_<n>/GIT_CONFIG_PARAMETERS are blocked; run the git command directly."
    parsed = 0
    for seg in persona_rules._segments(persona_rules._tokens(command)):
        cmd, args = persona_rules._first_command(seg)
        if cmd != "git":
            continue
        inline_cfg = _git_global_config(args)
        if any(c.lower().startswith("alias.") for c in inline_cfg):
            return "Inline git aliases (git -c alias.x=... / --config-env=alias.x=...) are blocked; run the git command directly."
        args = persona_rules.git_args(args)
        pos = persona_rules._non_flags(args)
        if pos[:1] == ["config"] and any(p.lower().startswith("alias.") for p in pos[1:]) and not ({"--get", "--list", "-l", "--get-all", "--get-regexp"} & set(args)):
            return "Defining git aliases is blocked (an alias can hide a push)."
        if not pos or pos[0] != "push":
            continue
        if inline_cfg:
            return "'git -c <config> push' is blocked: inline config can turn a push into a mirror push or skip hooks."
        parsed += 1
        if not allow_feature:
            return "Only the squad-dispatcher may push, and only feature branches; implementers and reviewers never push."
        flags = [a for a in args if a.startswith("-")]
        for f in flags:
            name = f.split("=", 1)[0]
            if name in _PUSH_UNSAFE_FLAGS or (not name.startswith("--") and re.search(r"[fd]", name[1:])):
                return f"'git push {f}' is blocked (no force, delete, mirror, all, tags or hook bypass; --force-with-lease is allowed)."
        rest = pos[1:]
        if len(rest) < 2:
            return "Name the remote and the feature branch explicitly: git push -u origin feature/<name>."
        for ref in rest[1:]:
            if ref.startswith(("+", ":")):
                return f"Refspec '{ref}' forces or deletes; push a plain feature branch."
            src, _, dst = ref.partition(":")
            target = dst or src
            if not FEATURE_BRANCH_RE.match(target) or (dst and src != "HEAD" and not FEATURE_BRANCH_RE.match(src)):
                return f"'{ref}' is not a feature branch (allowed: feature/*, feat/*, bugfix/*, fix/*, chore/*, task/*, squad/*)."
    if re.search(r"\bgit\s+(?:-\S+\s+(?:\S+\s+)?)*push\b", command) and parsed == 0:
        return "git push hidden inside a wrapper or substitution is blocked; run it directly."
    return ""


# Rules judged on the command WITHOUT the quoted literals of pure text consumers: `grep -n "<pattern>" docs/x.md` only
# searches text. Quotes handed to anything else (ssh, python -c, node -e, bash -c, xargs, cmd /c, pwsh -Command ...) are
# kept, and so is any quote containing $( ) or backticks or a command that pipes into an interpreter.
_TEXT_ONLY_RULES = {TERRAFORM_RX}
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_TEXT_CONSUMERS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "echo", "printf"}
_GIT_TEXT_SUBCOMMANDS = {"commit", "log", "grep", "show", "tag"}
_PIPED_TO_INTERPRETER = re.compile(
    r"\|\s*(?:sudo\s+)?(?:bash|sh|zsh|dash|ksh|eval|source|xargs|python\d*(?:\.\d+)?|node|perl|ruby|php|pwsh|powershell|cmd|ssh)\b")


def _quoted_text_removed(command: str) -> str:
    if _PIPED_TO_INTERPRETER.search(command):
        return command
    spans = [m.span() for m in _QUOTED.finditer(command)]
    masked = list(command)
    for st, en in spans:
        masked[st:en] = "Q" * (en - st)
    flat = "".join(masked)

    def _consumer(st: int) -> bool:
        head = flat[:st]
        cut = max(head.rfind(sep) for sep in (";", "&", "|", "\n", "{", "}"))
        paren = [i for i in range(len(head)) if head[i] == "(" and (i == 0 or head[i - 1] != "$")]  # subshell, not $( )
        cut = max([cut, *paren])
        words = head[cut + 1:].split()
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=[^$`]*", words[0]):
            words.pop(0)  # VAR=value prefix (never one holding a substitution)
        if not words:
            return False
        cmd = os.path.basename(words[0])
        if cmd in _TEXT_CONSUMERS:
            return True
        if cmd == "git":
            rest = [w for w in words[1:] if not w.startswith("-")]
            return bool(rest) and rest[0] in _GIT_TEXT_SUBCOMMANDS and not any(w in ("-c", "--config-env") or w.startswith("--config-env=") for w in words[1:])
        return False

    out, last = [], 0
    for st, en in spans:
        body = command[st:en]
        keep = "$(" in body or "`" in body or not _consumer(st)
        out.append(command[last:st] + (body if keep else "''"))
        last = en
    return "".join(out) + command[last:]



def _in_text_consumer_args(command: str, pos: int) -> bool:
    """True when `pos` lies in the plain arguments of a pure text consumer (echo/printf/grep/rg...) of its own shell
    segment, outside $( ) and backticks: `echo daha az run` prints text, `echo $(az vm start ...)` still runs az.
    Not text when the output is piped to an interpreter (`echo az ... | bash`), when the enclosing $( ) / backticks are
    handed to eval/source/`.`, or when a VAR=value prefix precedes the consumer (`PATH=./x grep ...` may not be grep)."""
    head = command[:pos]
    cut = max(head.rfind(sep) for sep in (";", "&", "|", "\n", "{", "}", "(", "`"))
    words = head[cut + 1:].split()
    if not words or os.path.basename(words[0]) not in _TEXT_CONSUMERS:
        return False
    tail = re.split(r"[;\n]|&&|\|\||(?<!\|)&(?!&)", command[pos:], maxsplit=1)[0]
    if _PIPED_TO_INTERPRETER.search(tail):
        return False
    if cut >= 0 and head[cut] in "(`":
        before = head[:cut]
        if head[cut] == "(" and before.endswith("$"):
            before = before[:-1]
        before = before.rstrip().rstrip("\"'").rstrip()
        if re.search(r"(?:^|[\s;&|(`])(?:eval|source|\.)$", before):
            return False
    return True


# Commands whose heredoc input is data, never a script.
_HEREDOC_DATA_SINKS = {"cat", "tee", "read", "wc", "grep", "egrep", "fgrep", "rg", "sort", "uniq", "head", "tail",
                       "base64", "md5sum", "sha256sum", "shasum", "jq", "column", "true", ":"}
_HEREDOC_DATA_GIT = {"commit", "tag", "notes", "hash-object", "apply", "am"}
_GH_BODY_FILE_FLAGS = ("-F", "--body-file", "--input", "--notes-file")


def _heredoc_is_data(opener: str) -> bool:
    """True when every command on the heredoc's opener line is a data sink (cat/tee/git commit -F/gh --body-file, or a
    bare redirect) and nothing pipes it to an interpreter. ssh, python*, node, pwsh, perl, ruby and any unknown command
    make the body a script."""
    if _PIPED_TO_INTERPRETER.search(opener):
        return False
    for seg in persona_rules._segments(persona_rules._tokens(opener)):
        cmd, args = persona_rules._first_command(seg)
        if not cmd or re.fullmatch(r"\d*[<>]+&?\|?", cmd):
            continue  # bare redirect (> notes.md <<EOF)
        if cmd in _HEREDOC_DATA_SINKS:
            continue
        if cmd == "git":
            pos = persona_rules._non_flags(persona_rules.git_args(args))
            if pos[:1] and pos[0] in _HEREDOC_DATA_GIT:
                continue
        if cmd == "gh" and any(a in _GH_BODY_FILE_FLAGS or a.split("=", 1)[0] in _GH_BODY_FILE_FLAGS for a in args):
            continue
        return False
    return True

def find_repo_root(start_dir: str) -> pathlib.Path:
    cur = pathlib.Path(start_dir).resolve()
    for candidate in [cur, *cur.parents]:
        if (candidate / ".git").exists() or (candidate / ".ai").exists():
            return candidate
    return cur


def _planner_rel(abs_path: str, repo_root: pathlib.Path) -> str:
    """Repo-relative form of `abs_path` for the planner rules: relative to the session's repo, else to the repository
    (or sibling worktree) that contains it, else the absolute path itself (temp files, other folders)."""
    p = pathlib.Path(abs_path)
    try:
        return p.relative_to(repo_root).as_posix()
    except ValueError:
        pass
    for cand in p.parents:
        if cand.parent == cand:
            break
        if (cand / ".git").exists():
            try:
                return p.relative_to(cand).as_posix()
            except ValueError:
                break
    return p.as_posix()


def glob_matches(rel_path: str, patterns: list[str]) -> bool:
    def _n(x: str) -> str:  # drop a literal leading "./" and "/" only: lstrip("./") also ate the dot of ".ai/" and ".github/"
        x = x.replace("\\", "/")
        while x.startswith("./"):
            x = x[2:]
        return x.lstrip("/")

    norm = _n(rel_path)
    for pat in patterns:
        p = _n(pat)
        if fnmatch.fnmatch(norm, p):
            return True
        if p.endswith("/**") and (norm == p[:-3] or norm.startswith(p[:-2])):
            return True
        if "/**" in p:
            prefix = p.split("/**", 1)[0]
            suffix = p.split("/**", 1)[1]
            if norm.startswith(prefix + "/") and (not suffix or fnmatch.fnmatch(norm, "*" + suffix)):
                return True
    return False


def is_secret_file(rel_path: str) -> bool:
    name = pathlib.PurePosixPath(rel_path.replace("\\", "/")).name
    if name in ALLOWED_ENV_EXAMPLES:
        return False
    return any(re.match(rx, name, re.IGNORECASE) for rx in SECRET_BASENAME_PATTERNS)


def is_test_path(rel_path: str, tech_map: dict[str, Any]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    custom = tech_map.get("layers", {}).get("test_paths", [])
    default_test_globs = [
        "tests/**", "test/**", "__tests__/**", "e2e/**",
        "*.test.*", "*/*.test.*", "*.spec.*", "*/*.spec.*",
        "*Tests/**", "tests_*", "test_*", "*_test.py", "*_test.go",
    ]
    if glob_matches(norm, custom + default_test_globs):
        return True
    parts = norm.split("/")
    return any(
        p in ("tests", "test", "__tests__", "e2e") or p.endswith("Tests") or p.endswith(".Tests")
        for p in parts[:-1]
    ) or bool(re.search(r"(\.test\.|\.spec\.|_test\.|^test_)", parts[-1]))


def load_json_safe(path: pathlib.Path) -> dict[str, Any]:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def resolve_active_scope(repo_root: pathlib.Path) -> Tuple[Optional[str], dict[str, Any]]:
    task_slug = os.environ.get("SQUAD_TASK_SLUG", "").strip()
    if not task_slug:
        active_marker = repo_root / ".ai" / "specs" / "ACTIVE_TASK"
        if active_marker.is_file():
            task_slug = active_marker.read_text(encoding="utf-8").strip()
    if not task_slug:
        return None, {}
    scope_file = repo_root / ".ai" / "specs" / task_slug / "01-scope.json"
    return task_slug, load_json_safe(scope_file)


def extract_target_path(args: dict[str, Any]) -> Optional[str]:
    for key in ("file_path", "Path", "path", "TargetFile", "notebook_path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def extract_written_text(args: dict[str, Any]) -> str:
    chunks: list[str] = []
    for key in ("content", "Content", "new_string", "Replacement"):
        val = args.get(key)
        if isinstance(val, str):
            chunks.append(val)
    for list_key in ("edits", "Edits"):
        edits = args.get(list_key)
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict):
                    for k in ("new_string", "Replacement", "content"):
                        if isinstance(item.get(k), str):
                            chunks.append(item[k])
    return "\n".join(chunks)


def extract_command(args: dict[str, Any]) -> str:
    for key in ("command", "CommandLine", "cmd"):
        val = args.get(key)
        if isinstance(val, str):
            return val
    return ""


def evaluate_tool_call(
    tool_name: str,
    args: dict[str, Any],
    cwd: str,
    persona: str = "",
    planner_shell: bool = False,
) -> Tuple[bool, str]:
    """Returns (allowed: bool, reason_if_blocked: str). `planner_shell`: the persona is an in-process planner SUBAGENT
    (from the hook's agent_type), so its shell writes follow the plan-file rule; the --opus lead keeps its shell."""
    t_lower = tool_name.lower()
    repo_root = find_repo_root(cwd or os.getcwd())
    tech_map = load_json_safe(repo_root / ".ai" / "context" / "TECH_MAP.json")
    active_persona = (persona or os.environ.get("SQUAD_ACTIVE_PERSONA", "")).strip().lower()
    task_slug, scope = resolve_active_scope(repo_root)

    target_raw = extract_target_path(args)
    rel_path: Optional[str] = None
    target_abs = ""
    if target_raw:
        abs_target = (pathlib.Path(cwd) / target_raw).resolve() if not os.path.isabs(target_raw) else pathlib.Path(target_raw).resolve()
        target_abs = str(abs_target)
        try:
            rel_path = abs_target.relative_to(repo_root).as_posix()
        except ValueError:
            rel_path = abs_target.as_posix()

    # 1. Secret file protection (Read & Write)
    if rel_path and (t_lower in WRITE_TOOLS or t_lower in READ_TOOLS):
        if is_secret_file(rel_path):
            return False, f"GUARDRAIL BLOCKED: Access to secret/credential file '{rel_path}' is forbidden."

    # 2. Shell command guardrails
    if t_lower in BASH_TOOLS:
        cmd = extract_command(args)
        delivery = active_persona in DELIVERY_PERSONAS and not os.environ.get("SQUAD_DELIVERY_DENIED")
        if active_persona:
            why = push_violation(cmd, delivery)
            if why:
                return False, f"GUARDRAIL BLOCKED: {why}"
        if az_write_violation(cmd, allow_delivery=delivery):
            return False, ("GUARDRAIL BLOCKED: Mutating Azure CLI commands are blocked by negative constraints"
                           + (" (PR create/update without merge/approve/bypass flags and 'pipelines run --branch <feature>' are allowed)." if delivery else "."))
        for rx, msg in DEFAULT_FORBIDDEN_BASH:
            if re.search(rx, _quoted_text_removed(cmd) if rx in _TEXT_ONLY_RULES else cmd):
                return False, f"GUARDRAIL BLOCKED: {msg}"
        for custom_rx in tech_map.get("forbidden_bash_patterns", []):
            if re.search(custom_rx, cmd):
                return False, f"GUARDRAIL BLOCKED: Command violates project TECH_MAP forbidden pattern ({custom_rx})."
        if active_persona == "repo-cartographer":
            mutating_rx = r"\b(rm|mv|cp|chmod|chown|npm\s+install|pnpm\s+add|yarn\s+add|pip\s+install|dotnet\s+add|git\s+(commit|checkout|merge|rebase|clean|stash))\b"
            if re.search(mutating_rx, cmd):
                return False, f"GUARDRAIL BLOCKED: Persona '{active_persona}' is read-only and cannot run mutating command: {cmd}"
        if active_persona in persona_rules.READ_ONLY_SHELL:
            def _as_rule_path(p: str) -> str:
                ap = (pathlib.Path(cwd) / p).resolve() if not os.path.isabs(p) else pathlib.Path(p).resolve()
                try:
                    return ap.relative_to(repo_root).as_posix()
                except ValueError:
                    return ap.as_posix()

            why = persona_rules.bash_violation(active_persona, cmd, _as_rule_path)
            if why:
                return False, f"GUARDRAIL BLOCKED: Persona '{active_persona}': {why}."
        if planner_shell and active_persona in persona_rules.PLANNERS:
            def _judge(abs_path: str) -> Tuple[bool, str]:
                if persona_rules._scratch_ok(abs_path):
                    return True, ""
                real = str(pathlib.Path(abs_path).resolve())
                return persona_rules.planner_write_allowed(active_persona, _planner_rel(real, repo_root))

            why = persona_rules.planner_bash_violation(active_persona, cmd, str(pathlib.Path(cwd or os.getcwd()).resolve()), _judge)
            if why:
                return False, f"GUARDRAIL BLOCKED: Persona '{active_persona}': {why}"

    # 3. File write/edit guardrails
    if t_lower in WRITE_TOOLS and rel_path:
        # Protected paths in TECH_MAP
        protected = tech_map.get("layers", {}).get("protected_paths", [])
        if protected and glob_matches(rel_path, protected):
            return False, f"GUARDRAIL BLOCKED: '{rel_path}' is listed in TECH_MAP protected_paths."

        # Scratch dir <tmp>/squad-scratch-*/ is writable for every persona (outside the repo, never committed)
        if active_persona and persona_rules._scratch_ok(rel_path):
            return True, ""

        # Role-based separation when a Squad persona is active
        if active_persona in persona_rules.PLANNERS:
            ok, why = persona_rules.planner_write_allowed(active_persona, _planner_rel(target_abs, repo_root))
            if not ok:
                return False, f"GUARDRAIL BLOCKED: {why}"

        elif active_persona == "squad-dispatcher":
            if not glob_matches(rel_path, [".ai/**", "docs/**"]):
                disp_text = extract_written_text(args)
                line_count = len(disp_text.splitlines()) if disp_text else 0
                if line_count > 45:
                    return (
                        False,
                        f"GUARDRAIL BLOCKED: Edit on '{rel_path}' ({line_count} lines) exceeds Tier-0 fast-path limit (45 lines). "
                        "Delegate Tier-1/Tier-2 work in parallel to GLM 5.4 & Gemini 4 via mcp__squad-orchestrator__dispatch_parallel_wave!",
                    )

        elif active_persona == "adversarial-reviewer":
            if not glob_matches(rel_path, [".ai/specs/**"]):
                return False, f"GUARDRAIL BLOCKED: 'adversarial-reviewer' is strictly read-only (attempted '{rel_path}')."

        elif active_persona in persona_rules.RESTRICTED:  # researcher, debugger, browser-tester, doc-writer, devops-engineer
            ok, why = persona_rules.write_allowed(active_persona, rel_path)
            if not ok:
                return False, f"GUARDRAIL BLOCKED: {why} (attempted '{rel_path}')."

        elif active_persona == "repo-cartographer":
            extra_ctx = os.environ.get("SQUAD_CONTEXT_DIR", "").strip().strip("/")
            allowed_carto = [".ai/context/**", ".ai/specs/**"]
            if extra_ctx:
                allowed_carto.append(f"{extra_ctx}/**")
            if not glob_matches(rel_path, allowed_carto):
                return False, f"GUARDRAIL BLOCKED: 'repo-cartographer' may only write inside {allowed_carto} (attempted '{rel_path}')."

        elif active_persona == "qa-engineer":
            if not (is_test_path(rel_path, tech_map) or glob_matches(rel_path, [".ai/specs/**"])):
                return (
                    False,
                    f"GUARDRAIL BLOCKED: 'qa-engineer' is forbidden from editing production code ('{rel_path}'). "
                    "Write tests under test directories only and record code bugs in 03-qa-report.json.",
                )

        elif active_persona == "ui-specialist":
            ext = pathlib.PurePosixPath(rel_path).suffix.lower()
            if ext in BACKEND_EXTENSIONS_BLOCKED_FOR_UI:
                return (
                    False,
                    f"GUARDRAIL BLOCKED: 'ui-specialist' cannot modify backend/infra file '{rel_path}' ({ext}). "
                    "Escalate backend changes to 'core-implementer'.",
                )

        # Scope contract enforcement (01-scope.json) for implementation personas
        if active_persona in ("core-implementer", "ui-specialist") and scope:
            forbidden_paths = scope.get("forbidden_paths", [])
            allowed_paths = scope.get("allowed_paths", [])
            if forbidden_paths and glob_matches(rel_path, forbidden_paths):
                return False, f"GUARDRAIL BLOCKED: '{rel_path}' is explicitly forbidden in .ai/specs/{task_slug}/01-scope.json."
            if allowed_paths and not (
                glob_matches(rel_path, allowed_paths) or glob_matches(rel_path, [".ai/specs/**"])
            ):
                return (
                    False,
                    f"GUARDRAIL BLOCKED: '{rel_path}' is outside allowed_paths {allowed_paths} in .ai/specs/{task_slug}/01-scope.json.",
                )

        # Anti-test-skipping & project regex checks
        written_text = extract_written_text(args)
        if written_text:
            if active_persona in ("core-implementer", "ui-specialist", "squad-dispatcher") and SKIP_TEST_REGEX.search(written_text):
                return (
                    False,
                    "GUARDRAIL BLOCKED: Adding test skip/ignore annotations is forbidden by negative constraints. Fix the root cause instead.",
                )
            for rule in tech_map.get("forbidden_content_patterns", []):
                personas_for_rule = [p.lower() for p in rule.get("applies_to_personas", [])]
                if not personas_for_rule or not active_persona or active_persona in personas_for_rule:
                    pat = rule.get("pattern")
                    if pat and re.search(pat, written_text):
                        return False, f"GUARDRAIL BLOCKED: {rule.get('reason', f'Content matches forbidden pattern: {pat}')}"

    return True, ""


def _emit_tool_event(tool_name: str, args: dict[str, Any], allowed: bool, reason: str, cwd: str, agent_type: str = "", tool_use_id: str = "", session_id: str = "", agent_id: str = "") -> None:
    """Streams every guarded tool call to the live Squad dashboard (best-effort, never blocks)."""
    persona = os.environ.get("SQUAD_ACTIVE_PERSONA", "").strip()
    if not persona:
        return
    try:
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "server"))
        import telemetry  # type: ignore

        telemetry.set_session(session_id)

        target = extract_target_path(args) or extract_command(args)[:120]
        telemetry.emit_event(
            "tool_use",
            sender=agent_type or persona,
            recipient="tools",
            repo=cwd,
            task_slug=os.environ.get("SQUAD_TASK_SLUG", ""),
            status="ok" if allowed else "blocked",
            headline=f"{tool_name}: {target}" if target else tool_name,
            payload={k: v for k, v in (("reason", reason), ("tool_use_id", tool_use_id), ("agent_id", agent_id)) if v},
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- soft guard: AskUserQuestion after a failure
ASK_TOOLS = {"askuserquestion"}
ASK_GUARD_TAIL_BYTES = 512 * 1024
_DISK_CHECK_RX = re.compile(r"\bgit\s+(?:-C\s+\S+\s+|-c\s+\S+\s+)*(?:status|diff)\b")
ASK_REMINDER = (
    "SQUAD REMINDER: a worker/wave failed or timed out since you last looked at the disk. Before asking the user, check "
    "what actually landed: call mcp__squad-orchestrator__wave_result for that wave and/or run `git status --short` (and "
    "`git diff --stat`) in its worktree. Failed workers often left usable or even complete changes; infrastructure errors "
    "(timeouts, auth, quota) are yours to retry (smaller slice, other engine) - ask the user only about real product decisions, "
    "and park only the blocked item, not the whole queue."
)


def _events_file() -> pathlib.Path:
    base = os.environ.get("SQUAD_TELEMETRY_DIR") or str(pathlib.Path.home() / ".claude" / "squad-telemetry")
    return pathlib.Path(base) / "events.jsonl"


def _tail_events(path: pathlib.Path, max_bytes: int = ASK_GUARD_TAIL_BYTES) -> list[dict[str, Any]]:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = data.splitlines()
    if len(data.encode("utf-8", errors="replace")) >= max_bytes and lines:
        lines = lines[1:]  # first line is probably cut in half
    out: list[dict[str, Any]] = []
    for ln in lines:
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


def _is_failure_event(ev: dict[str, Any]) -> bool:
    typ, status = ev.get("type"), ev.get("status")
    head = str(ev.get("headline") or "")
    if typ == "worker_end" and status in ("fail", "timeout", "error"):
        return True
    if typ == "tool_done" and status == "fail" and head.startswith("mcp__squad-orchestrator__"):
        return True
    if typ == "chat":  # background MCP task notification delivered to the lead
        text = head + " " + str((ev.get("payload") or {}).get("text") or "")
        return ("<task-notification>" in text and "MCP task" in text
                and ("<status>failed</status>" in text or "<status>timeout</status>" in text))
    return False


LEAD_PERSONAS = {"squad-dispatcher", "architect-lead"}  # who runs the lead conversation (architect-lead in --opus mode)


def _is_disk_check(ev: dict[str, Any], session_id: str = "") -> bool:
    """A look at the disk BY THE LEAD in this conversation. A sibling worker's or a reviewer's `git status` does not
    count: the lead has not seen its output."""
    if ev.get("type") not in ("tool_use", "tool_done") or str(ev.get("from") or "") not in LEAD_PERSONAS:
        return False
    if not session_id or str(ev.get("session") or "") != session_id:
        return False
    head = str(ev.get("headline") or "")
    if head.startswith(("mcp__squad-orchestrator__wave_result", "mcp__squad-orchestrator__collect_review_bundle")):
        return True
    return ev.get("type") == "tool_use" and head.startswith(("Bash:", "run_command:")) and bool(_DISK_CHECK_RX.search(head))


def ask_user_reminder(session_id: str, now: Optional[float] = None, events: Optional[list[dict[str, Any]]] = None) -> str:
    """Soft guard (never a deny): the lead is about to ask the user right after a worker failure/timeout and has not
    looked at the disk (wave_result / git status / git diff) since. Returns the reminder text, or ''."""
    if os.environ.get("SQUAD_ASK_GUARD", "1") == "0":
        return ""
    import time as _time

    now = _time.time() if now is None else now
    try:
        window = float(os.environ.get("SQUAD_ASK_GUARD_WINDOW_S", "3600"))
    except ValueError:
        window = 3600.0
    evs = _tail_events(_events_file()) if events is None else events
    last_fail = last_check = 0.0
    pending: dict[str, float] = {}  # task -> ts of a worker failure the server has not retried (failover/retry restarts it)
    for ev in evs:
        sess = str(ev.get("session") or "")
        if session_id and sess and sess != session_id:
            continue  # another lead's conversation (worker failures carry no session and always count; disk checks never do)
        try:
            ts = float(ev.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        task = str(ev.get("task") or "")
        if ev.get("type") == "worker_start" or (ev.get("type") == "worker_end" and ev.get("status") == "ok"):
            pending.pop(task, None)
        elif ev.get("type") == "worker_end" and _is_failure_event(ev):
            pending[task] = ts
        elif _is_failure_event(ev):
            last_fail = max(last_fail, ts)
        elif _is_disk_check(ev, session_id):
            last_check = max(last_check, ts)
    last_fail = max([last_fail, *pending.values()])
    if last_fail and last_fail > last_check and now - last_fail <= window:
        return ASK_REMINDER
    return ""


def _is_external_session(payload: dict) -> bool:
    try:
        import session_scope  # type: ignore

        return session_scope.is_external_session(payload)
    except Exception:
        return False  # never fail open on a bug here: keep the squad rules


def main() -> int:
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except Exception:
        return 0

    cwd = payload.get("cwd") or os.getcwd()
    from_subagent = False
    if _is_external_session(payload):  # nested non-squad Claude session: no persona rules, no squad telemetry
        os.environ.pop("SQUAD_ACTIVE_PERSONA", None)
    else:
        # In-process subagents (oracle, reviewer, researcher, ...) share the lead's process and environment, so the hook
        # payload's agent_type is the only way to apply THEIR rules instead of the lead's.
        sub = str(payload.get("agent_type") or "").strip().lower()
        if sub in SQUAD_SUBAGENT_PERSONAS and os.environ.get("SQUAD_ACTIVE_PERSONA"):
            os.environ["SQUAD_ACTIVE_PERSONA"] = sub
            from_subagent = True
        elif sub and sub != "squad-dispatcher":  # e.g. general-purpose subagents inherit the lead's env but not its delivery lane
            os.environ["SQUAD_DELIVERY_DENIED"] = "1"

    # Detect Antigravity PreToolUse vs Claude Code PreToolUse
    if "toolCall" in payload and isinstance(payload["toolCall"], dict):
        tc = payload["toolCall"]
        tool_name = tc.get("name", "")
        args = tc.get("args") or {}
        allowed, reason = evaluate_tool_call(tool_name, args, cwd, planner_shell=from_subagent)
        _emit_tool_event(tool_name, args, allowed, reason, cwd)
        if allowed:
            print(json.dumps({"decision": "allow"}))
        else:
            print(json.dumps({"decision": "deny", "reason": reason}))
        return 0

    # Claude Code PreToolUse
    tool_name = payload.get("tool_name", "")
    args = payload.get("tool_input") or {}
    if str(tool_name).lower() in ASK_TOOLS:
        lead = not str(payload.get("agent_type") or "").strip() and os.environ.get("SQUAD_ACTIVE_PERSONA")
        note = ask_user_reminder(str(payload.get("session_id") or "")) if lead else ""
        if note:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}}))
        return 0
    allowed, reason = evaluate_tool_call(tool_name, args, cwd, planner_shell=from_subagent)
    # Newer Claude Code versions may include "agent_type" for sub-agent calls; absent => inherited persona.
    _emit_tool_event(tool_name, args, allowed, reason, cwd, str(payload.get("agent_type") or ""), str(payload.get("tool_use_id") or ""), str(payload.get("session_id") or ""), str(payload.get("agent_id") or ""))
    if not allowed:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
