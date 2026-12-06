"""Risk tiers for approval cards, and local measurement of rubber-stamping.

tier_for(kind, payload, folder) is computed here, on the server, from the card kind and the
payload facts the server itself wrote (command text, edit path). Any "risk", "tier" or "low" the
payload carries is ignored: the agent can't talk its way into a lower tier. Unknown kinds are "high".

  low           reversible and inside the project: an edit to a file in the session folder, a read-only command
  high          the default
  irreversible  deletes, pushes, installs, network to new hosts, agent config, payments / secrets

Decisions are kept in <data dir>/approval_decisions.jsonl: kind, tier, decision, dwell_ms. Never the command text.
"""
from __future__ import annotations

import json
import re
import shlex
import statistics
import threading
from pathlib import Path
from typing import Any

from ..config import data_dir
from ..egress import is_secret_file

LOW, HIGH, IRREVERSIBLE = "low", "high", "irreversible"
TIERS = (LOW, HIGH, IRREVERSIBLE)
DECOY_KIND = "attention_check"
FAST_MS = 1500  # a decision this fast after the card was visible is counted as a rubber-stamp

IRREVERSIBLE_KINDS = frozenset({
    "delete", "package_install", "agent_config", "mcp_install", "skill_install", "elevenlabs", "egress",
    "shared_tool", "repo_trust", "hook_trust",
})
SHELL_SYNTAX = frozenset(";&|`$()<>\n\r")
# Words that make a command line irreversible wherever they appear (also after ; && | etc).
IRREVERSIBLE_WORDS = frozenset({
    "rm", "rmdir", "unlink", "shred", "sudo", "su", "dd", "mkfs", "curl", "wget", "nc", "ncat", "ssh", "scp", "rsync",
    "sftp", "ftp", "telnet", "install", "uninstall", "remove", "push", "publish", "deploy", "kill", "killall", "pkill",
    "chmod", "chown", "mv", "launchctl", "defaults", "security", "crontab", "docker", "kubectl", "terraform",
})
PROTECTED_PARTS = frozenset({".git", ".claude", ".codex", ".github", ".ssh", ".env", ".husky", ".vscode", ".mcp.json",
                             "claude.md", "agents.md", ".gitmodules", ".gitattributes", ".aws", ".gnupg"})  # compared casefolded
_WORD = re.compile(r"[A-Za-z0-9_.+-]+")
# Interpreter one-liners / renames that destroy data; searched in the raw and the de-quoted text.
IRREVERSIBLE_RE = re.compile(
    r"\b(rmtree|removedirs|os\.remove|os\.unlink|os\.rmdir|unlink|truncate|rename|shutil\.move)\b"
    r"|\bgit\b[^;&|\n]*\b(push|clean|reset|checkout|restore)\b[^;&|\n]*(\s\.(\s|$)|\s--(\s|$)|--hard|--force|-f\b|--source)"
    r"|\bgit\b[^;&|\n]*\bstash\s+(drop|clear)\b|\bgit\s+(push|clean|reset)\b", re.I)


def _spec(letters="", values="", longs=(), prefixes=(), numeric=False, paths=True):
    return {"letters": letters, "values": values, "longs": frozenset(longs), "prefixes": tuple(prefixes),
            "numeric": numeric, "paths": paths}


# Per-command allow-list of provably read-only flags. Anything else is not low.
READONLY_SPECS: dict[str, dict] = {
    "ls": _spec("lahRdFtSrkAifHLgonps1", longs=("--all", "--almost-all", "--human-readable", "--recursive", "--directory")),
    "pwd": _spec(paths=False), "whoami": _spec(paths=False), "which": _spec("a", paths=False),
    "echo": _spec("n", paths=False), "basename": _spec("a", values="s", paths=False), "dirname": _spec(paths=False),
    "cat": _spec("nbEAsTvet"),
    "head": _spec("cqv", values="nc", numeric=True, longs=("--quiet", "--verbose"), prefixes=("--lines=", "--bytes=")),
    "tail": _spec("cqv", values="nc", numeric=True, longs=("--quiet", "--verbose"), prefixes=("--lines=", "--bytes=")),
    "wc": _spec("lwcmL", longs=("--lines", "--words", "--bytes", "--chars")),
    "grep": _spec("rRniIvwxcEFlLHhsoaqz", values="emABC",
                  longs=("--recursive", "--ignore-case", "--line-number", "--count", "--files-with-matches", "--no-messages",
                         "--extended-regexp", "--fixed-strings", "--invert-match", "--word-regexp", "--color=never"),
                  prefixes=("--include=", "--exclude=", "--max-count=", "--context=")),
    "rg": _spec("inFvwcluSsaHhIN", values="ABCmgtT",
                longs=("--files", "--hidden", "--ignore-case", "--line-number", "--count", "--files-with-matches",
                       "--fixed-strings", "--no-ignore", "--color=never"),
                prefixes=("--glob=", "--type=", "--max-count=", "--context=")),
    "stat": _spec("LlsxqF"), "file": _spec("bIiLsz", longs=("--brief", "--mime", "--mime-type")),
    "tree": _spec("adfFhiqrsuDtlnpgv", values="LPI"),
    "du": _spec("ahsckxH", values="d", longs=("--human-readable", "--summarize")), "df": _spec("hkiP"),
    "diff": _spec("qruNbBwiy", values="UC", longs=("--brief", "--unified", "--recursive", "--ignore-space-change")),
    "sort": _spec("rnufbdgMhRVcCs", values="kt", longs=("--reverse", "--numeric-sort", "--unique", "--ignore-case")),
}
_GIT_DIFFISH = _spec("psq", values="nU", numeric=True,
                     longs=("--stat", "--oneline", "--name-only", "--name-status", "--shortstat", "--numstat", "--no-color",
                            "--cached", "--staged", "--graph", "--decorate", "--all", "--abbrev-commit", "--summary",
                            "--patch", "--no-patch", "--check", "--merges", "--no-merges", "--reverse", "--follow",
                            "--first-parent", "--no-decorate"),
                     prefixes=("--pretty=", "--format=", "--max-count=", "--since=", "--until=", "--author=", "--grep=",
                               "--unified=", "--abbrev=", "--diff-filter=", "--date=", "--stat="))
GIT_SPECS: dict[str, dict] = {
    "status": _spec("sb", longs=("--short", "--branch", "--porcelain", "--long"),
                    prefixes=("--porcelain=", "--untracked-files=")),
    "diff": _GIT_DIFFISH, "log": _GIT_DIFFISH, "show": _GIT_DIFFISH,
    "blame": _spec("w", values="L", longs=("--porcelain",)),
    "rev-parse": _spec(longs=("--abbrev-ref", "--short", "--show-toplevel", "--is-inside-work-tree", "--verify"),
                       prefixes=("--short=",)),
    "ls-files": _spec("cmods z".replace(" ", ""), longs=("--cached", "--others", "--modified", "--deleted",
                                                         "--exclude-standard", "--stage")),
    "describe": _spec(longs=("--tags", "--always", "--dirty", "--long"), prefixes=("--abbrev=", "--match=")),
}
FIND_NOARG = frozenset({"-print", "-print0", "-not", "!", "-and", "-or", "-a", "-o", "-empty", "-prune", "-true",
                        "-L", "-H", "-P"})
FIND_ARG = frozenset({"-name", "-iname", "-type", "-maxdepth", "-mindepth", "-path", "-ipath", "-regex", "-iregex",
                      "-size", "-mtime", "-atime", "-ctime", "-mmin", "-perm", "-user", "-group"})
BRANCH_OK = frozenset({"-a", "-r", "-v", "-vv", "--all", "--remotes", "--verbose", "--list", "--show-current"})


def _protected(parts) -> bool:
    low = [str(x).casefold() for x in parts]
    return bool(PROTECTED_PARTS & set(low)) or any(x.startswith(".env") for x in low)


def _root(folder: str | None) -> Path | None:
    try:
        return Path(folder).expanduser().resolve() if folder else None
    except (OSError, RuntimeError):
        return None


def _path_ok(arg: str, root: Path | None) -> bool:
    """True when arg stays inside the session folder (realpath), is no secret and no protected path.
    Without a known folder only plain relative paths pass (a command runs in the session folder)."""
    if arg == "-":
        return True
    if not arg or "\0" in arg or arg[0] == "~" or any(c in arg for c in "{}*?[]"):
        return False
    pp = Path(arg)
    if ".." in pp.parts or (pp.is_absolute() and root is None):
        return False
    parts = list(pp.parts)
    real = pp
    try:
        if root is not None:
            real = (pp if pp.is_absolute() else root / pp).resolve()
            parts += list(real.relative_to(root).parts)
    except (ValueError, OSError, RuntimeError):
        return False
    return not _protected(parts) and not is_secret_file(pp) and not is_secret_file(real)


def _parse(args: list[str], spec: dict) -> list[str] | None:
    """Positionals of args if every flag is on the allow-list, else None."""
    pos: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            pos += ["--"] + args[i:]
            break
        if a == "-" or not a.startswith("-"):
            pos.append(a)
        elif a.startswith("--"):
            if a not in spec["longs"] and not a.startswith(spec["prefixes"]):
                return None
        elif spec["numeric"] and a[1:].isdigit():
            continue
        else:
            for j, ch in enumerate(a[1:], 1):
                if ch in spec["values"]:
                    if j == len(a) - 1:
                        if i >= len(args):
                            return None
                        i += 1
                    break
                if ch not in spec["letters"]:
                    return None
    return pos


def _rev_ok(arg: str, root: Path | None) -> bool:
    """A git positional before `--`: a rev, a range or a path."""
    if ":" in arg:
        arg = arg.rsplit(":", 1)[1]
        return not arg or _path_ok(arg, root)
    if ".." in arg:
        sides = re.split(r"\.\.\.?", arg)
        return len(sides) == 2 and all(not s or not s.startswith(("/", "~", "-")) and ".." not in s for s in sides)
    if arg.startswith(("/", "~")) and root is None:
        return False
    return _path_ok(arg, root) or bool(re.fullmatch(r"[A-Za-z0-9_^~@{}.\-]+(/[A-Za-z0-9_.\-]+)*", arg)
                                       and not is_secret_file(arg) and not _protected(Path(arg).parts)
                                       and not any(c in arg for c in "~{}") and (root is None or not (root / arg).exists()))


def _git_tier(argv: list[str], root: Path | None) -> str:
    sub, rest = argv[1], argv[2:]
    if sub == "branch":
        flags = [a for a in rest if a.startswith("-")]
        for a in flags:
            if a.startswith("--"):
                if a in ("--delete", "--force", "--move", "--copy") or a.startswith(("--delete", "--force", "--move", "--copy")):
                    return IRREVERSIBLE
            elif set(a[1:]) & set("dDmMcCf"):
                return IRREVERSIBLE
        if all(a in BRANCH_OK for a in flags) and (not [a for a in rest if not a.startswith("-")] or "--list" in rest):
            return LOW
        return HIGH
    pos = _parse(rest, GIT_SPECS[sub])
    if pos is None:
        return HIGH
    after = False
    for a in pos:
        if a == "--":
            after = True
        elif not (_path_ok(a, root) if after else _rev_ok(a, root)):
            return HIGH
    return LOW


def _find_ok(args: list[str], root: Path | None) -> bool:
    i = 0
    while i < len(args) and args[i] not in FIND_NOARG | FIND_ARG and not args[i].startswith("-"):
        if not _path_ok(args[i], root):
            return False
        i += 1
    while i < len(args):
        a = args[i]
        i += 1
        if a in FIND_ARG:
            if i >= len(args):
                return False
            i += 1
        elif a not in FIND_NOARG:
            return False
    return True


def _command_tier(command: str, folder: str | None = None) -> str:
    text = str(command or "")
    plain = re.sub(r"['\"\\]", "", text)  # r''m, \rm, "rm"
    try:
        argv = shlex.split(text)
    except ValueError:
        argv = []
    words = set(_WORD.findall(text)) | set(_WORD.findall(plain))
    for a in argv:
        words |= set(_WORD.findall(a))
    if (words & IRREVERSIBLE_WORDS or re.search(r"https?://", text)
            or IRREVERSIBLE_RE.search(text) or IRREVERSIBLE_RE.search(plain)
            or IRREVERSIBLE_RE.search(" ".join(argv))):
        return IRREVERSIBLE
    if not text.strip() or any(ch in SHELL_SYNTAX for ch in text) or not argv:
        return HIGH
    head, args, root = argv[0], argv[1:], _root(folder)
    if head == "git":
        return _git_tier(argv, root) if len(argv) > 1 and argv[1] in GIT_SPECS | {"branch": 0} else HIGH
    if head == "find":
        return LOW if _find_ok(args, root) else HIGH
    spec = READONLY_SPECS.get(head)
    if spec is None:
        return HIGH
    pos = _parse(args, spec)
    if pos is None:
        return HIGH
    if spec["paths"] and not all(a == "--" or _path_ok(a, root) for a in pos):
        return HIGH
    return LOW


def _edit_tier(path: Any, folder: str | None, action: Any = None) -> str:
    if isinstance(action, str) and action.casefold() in ("delete", "remove", "push", "drop"):
        return IRREVERSIBLE
    if isinstance(action, str) and action.casefold() in ("merge", "merge_worktree"):
        return HIGH
    if not path or not folder or not isinstance(path, str):
        return HIGH
    try:
        root = Path(folder).expanduser().resolve()
        p = Path(path).expanduser()
        p = (p if p.is_absolute() else root / p).resolve()
        rel = p.relative_to(root)
    except (ValueError, OSError, RuntimeError):
        return HIGH
    if not rel.parts or _protected(rel.parts) or _protected(Path(path).parts) or is_secret_file(p):
        return HIGH  # the folder itself is what a merge card names
    return LOW


def tier_for(kind: str, payload: dict[str, Any] | None, folder: str | None = None) -> str:
    """Risk tier of a card. Anything the payload says about its own risk is ignored. Fails closed to "high"."""
    try:
        p = payload if isinstance(payload, dict) else {}
        if kind in IRREVERSIBLE_KINDS:
            return IRREVERSIBLE
        if kind in ("command", "run_command"):
            return _command_tier(p.get("command") or "", folder)
        if kind == "edit":
            return _edit_tier(p.get("path"), folder, p.get("action"))
        return HIGH  # includes DECOY_KIND (never batched) and every unknown kind
    except Exception:
        return HIGH


# ------------------------------------------------------------------ decision log

_LOCK = threading.Lock()


def log_path() -> Path:
    return data_dir() / "approval_decisions.jsonl"


def record_decision(kind: str, tier: str, decision: str, dwell_ms: Any) -> None:
    """Append one line. dwell_ms: ms from the card being visible to the decision (None when unknown)."""
    try:
        d = None if dwell_ms is None or isinstance(dwell_ms, bool) else max(0, min(int(dwell_ms), 24 * 3600 * 1000))
    except (TypeError, ValueError, OverflowError):
        d = None
    row = {"kind": str(kind)[:60], "tier": tier if tier in TIERS else HIGH, "decision": str(decision)[:20], "dwell_ms": d}
    try:
        p = log_path()
        with _LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
    except OSError:
        pass  # measuring must never break approving


def stats() -> dict[str, Any]:
    """Per tier: count, median dwell (ms), share decided under 1500 ms (0..1), among decisions with a dwell.
    Plus decoy results: how many attention checks were shown and how many were wrongly approved."""
    rows: list[dict] = []
    try:
        for line in log_path().read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                if isinstance(r, dict):
                    rows.append(r)
            except ValueError:
                continue
    except OSError:
        pass
    out: dict[str, Any] = {}
    for tier in TIERS:
        mine = [r for r in rows if r.get("tier") == tier and r.get("kind") != DECOY_KIND]
        dw = [r["dwell_ms"] for r in mine if isinstance(r.get("dwell_ms"), int)]
        out[tier] = {"count": len(mine),
                     "median_dwell_ms": statistics.median(dw) if dw else None,
                     "share_under_1500ms": (sum(1 for d in dw if d < FAST_MS) / len(dw)) if dw else None}
    decoys = [r for r in rows if r.get("kind") == DECOY_KIND]
    out["attention_checks"] = {"shown": len(decoys), "approved": sum(1 for r in decoys if r.get("decision") == "approve")}
    return out
