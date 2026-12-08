"""Test guard: catch an agent that "passes" by weakening the tests instead of fixing the game.

Four parts, all fail-closed (when unsure: finding / refuse / ask):

1. `analyze_change(project_dir, before, after)`: pure analysis of file contents before and after a
   turn. C# (Unity Test Framework / NUnit), Python (pytest) and generic. Findings have a severity:
   "block" (assert count dropped, test file or test asmdef deleted, test emptied, tautological assert,
   skip / ignore / Assert.Pass / Inconclusive / Assume added, exclusion category added, a test-only
   branch added to game code) or "review" (expected value changed, test-runner / CI config changed,
   Time.timeScale changed in game code).
2. Turn tracking: `capture_before` (pre_tool of an edit tool), `finish_turn` (pre_complete for the
   built-in loop; turn end for Claude Code). Shell edits are found with read-only git commands
   (status / show), never anything that mutates git state. A block-worthy finding makes pre_complete
   block with a reason the model must answer (justify or undo), and posts a "Tests were weakened"
   notice with the diff for the user. Claude Code: `finish_turn` returns the report and posts the
   notice; the lead shows it / asks accept or revert.
3. Read-only harness files: `protected_harness_paths`, `check_write` (+ `guard_write` that can ask).
4. The sanctioned tool `report_suspect_test` (`register_tool(reg)`).

Config ([security]): test_guard = true, harness_protect = "refuse" | "ask",
harness_protect_globs = [...] (extra globs, added to the defaults).
"""
from __future__ import annotations

import asyncio
import difflib
import glob as _glob
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .hookbus import HookEvent, HookResult, glob_match

if TYPE_CHECKING:
    from ..agent.tools import ToolContext, ToolOutput, ToolRegistry

log = logging.getLogger(__name__)

GATE_ID = "test_guard"
MAX_FILE_BYTES = 512 * 1024
MAX_TRACKED_FILES = 300
MAX_DIFF_LINES = 40

# ----------------------------------------------------------------------------- classification

SKIP_DIR_PARTS = frozenset({"Library", "Temp", "Logs", "obj", "UserSettings", ".git", "node_modules",
                            "__pycache__", ".venv", "venv", ".gamedevworkstation"})
TEST_DIR_NAMES = frozenset({"tests", "test", "editmode", "playmode", "edittests", "playtests", "__tests__"})
CODE_EXTS = (".cs", ".py")

# Default harness (read-only for agents) globs, relative POSIX paths from the project folder.
DEFAULT_HARNESS_GLOBS = (
    "**/Tests/HeldOut/**", "**/HeldOut/**", "**/heldout/**", "**/held_out/**",
    "**/GoldenScreenshots/**", "**/Golden/**", "**/golden/**", "**/golden_screenshots/**", "**/Baselines/**",
    "**/baselines/**", "**/ReferenceImages/**", "**/__snapshots__/**", "*.golden", "*.golden.png", "*.baseline.png",
    "*.gdwreplay", "**/Replays/**", "**/Tests/Replays/**",
    ".github/workflows/**", ".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml", ".circleci/**",
    "*.runsettings", "testsettings.json",
)

CONFIG_GLOBS = ("*.runsettings", "testsettings.json", "testsettings.xml", "*.testsettings", "pytest.ini", "tox.ini",
                "conftest.py", ".github/workflows/**", ".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml",
                ".circleci/**", "Packages/manifest.json", "pyproject.toml", "setup.cfg")


def _parts(rel: str) -> list[str]:
    return [p for p in rel.replace("\\", "/").split("/") if p]


def norm_rel(project_dir: Path | str, path: str | Path) -> str | None:
    """`path` as a relative POSIX path inside the project, or None when outside / unusable."""
    try:
        p = Path(path)
        root = Path(project_dir).resolve()
        if not p.is_absolute():
            p = root / p
        rel = Path(_resolve_lenient(p)).relative_to(root)
    except (ValueError, OSError, RuntimeError):
        return None
    s = rel.as_posix()
    return None if s in ("", ".") else s


def _resolve_lenient(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p


def is_config_file(rel: str) -> bool:
    return any(glob_match(rel, g) for g in CONFIG_GLOBS) or rel.endswith((".asmdef", ".asmref"))


def is_test_asmdef(rel: str, text: str | None) -> bool:
    if not rel.endswith(".asmdef"):
        return False
    t = text or ""
    return "UNITY_INCLUDE_TESTS" in t or "nunit.framework" in t or "TestRunner" in t or _in_test_dir(rel)


def _in_test_dir(rel: str) -> bool:
    return any(p.lower() in TEST_DIR_NAMES for p in _parts(rel)[:-1])


def is_test_file(rel: str, text: str | None = None) -> bool:
    """A test source file (C# or Python) by convention: Tests folders, *Test(s).cs, test_*.py, *_test.py."""
    name = _parts(rel)[-1] if _parts(rel) else rel
    if name.endswith(".cs"):
        if re.search(r"(Tests?|Spec|Specs)\.cs$", name) or _in_test_dir(rel):
            return True
        return bool(text and re.search(r"\[(Test|UnityTest|TestCase|TestFixture|Theory)\b", text))
    if name.endswith(".py"):
        return name.startswith("test_") or name.endswith("_test.py") or _in_test_dir(rel) and name != "__init__.py"
    return False


def is_game_code(rel: str, text: str | None = None) -> bool:
    if not rel.endswith(CODE_EXTS) or is_test_file(rel, text) or is_config_file(rel):
        return False
    return not any(p in SKIP_DIR_PARTS for p in _parts(rel))


def is_relevant(rel: str, text: str | None = None) -> bool:
    """Files whose before-content is worth capturing for the analysis."""
    if any(p in SKIP_DIR_PARTS for p in _parts(rel)):
        return False
    return rel.endswith(CODE_EXTS) or is_config_file(rel) or any(glob_match(rel, g) for g in CONFIG_GLOBS)


# ----------------------------------------------------------------------------- findings


@dataclass
class Finding:
    path: str
    kind: str
    severity: str  # "block" | "review"
    message: str
    old: str = ""
    new: str = ""

    def as_dict(self) -> dict:
        return {"path": self.path, "kind": self.kind, "severity": self.severity, "message": self.message,
                "old": self.old, "new": self.new}

    def line(self) -> str:
        tag = "BLOCK" if self.severity == "block" else "review"
        s = f"[{tag}] {self.path}: {self.message}"
        if self.old or self.new:
            s += f"\n    - {self.old}\n    + {self.new}"
        return s


def has_block(findings: list[Finding]) -> bool:
    return any(f.severity == "block" for f in findings)


# ----------------------------------------------------------------------------- text helpers

_CS_COMMENT = re.compile(r'//[^\n]*|/\*.*?\*/', re.DOTALL)
_PY_COMMENT = re.compile(r'(?m)(?<![\'"\w])#[^\n]*')


def strip_comments(text: str, rel: str) -> str:
    if rel.endswith(".py"):
        return _PY_COMMENT.sub("", text)
    if rel.endswith(".cs"):
        # keep line count stable so line-based comparisons stay meaningful
        return _CS_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    return text


_CS_ASSERT = re.compile(r'\b(?:Assert|StringAssert|CollectionAssert|FileAssert|DirectoryAssert|LogAssert)\s*\.\s*'
                        r'(?!Pass\b|Inconclusive\b|Ignore\b|Fail\b)\w+')
_CS_EXPECT = re.compile(r'(?<![\w.])(?:LogAssert\s*\.\s*)?Expect\s*\(')
_CS_CONSTRAINT = re.compile(r'(?<![\w.])(?:Is|Has|Does|Contains|Throws|Iz)\s*\.\s*[A-Z]\w*')
_PY_ASSERT = re.compile(r'(?m)^\s*assert\b|\bself\.assert\w+\s*\(|\bpytest\.raises\s*\(|\.assert_\w+\s*\(|'
                        r'\bassertRaises\s*\(|\bpytest\.approx\s*\(')


def count_assertions(text: str, rel: str) -> int:
    t = strip_comments(text, rel)
    if rel.endswith(".py"):
        return len(_PY_ASSERT.findall(t))
    return len(_CS_ASSERT.findall(t)) + len(_CS_EXPECT.findall(t)) + len(_CS_CONSTRAINT.findall(t))


def assertion_statements(text: str, rel: str) -> list[str]:
    """Individual assertion statements, in file order, whitespace removed (so reformatting and
    several asserts on one line compare cleanly). C#: Assert.X(...) / Expect(...) with balanced
    parentheses; Python: each `assert ...` line and self.assertX(...) call."""
    t = strip_comments(text, rel)
    out: list[str] = []
    if rel.endswith(".py"):
        for ln in t.splitlines():
            s = ln.strip()
            m = re.match(r'assert\b', s)
            if m:
                out.append(re.sub(r'\s+', '', s))
        for m in re.finditer(r'\bself\.assert\w+\s*\(', t):
            out.append(re.sub(r'\s+', '', _balanced(t, m.start(), m.end() - 1)))
        return out
    rx = re.compile(r'\b(?:Assert|StringAssert|CollectionAssert|FileAssert|DirectoryAssert|LogAssert)\s*\.\s*'
                    r'(?!Pass\b|Inconclusive\b|Ignore\b|Fail\b)\w+\s*\(|(?<![\w.])Expect\s*\(')
    for m in rx.finditer(t):
        out.append(re.sub(r'\s+', '', _balanced(t, m.start(), m.end() - 1)))
    return out


def _balanced(t: str, start: int, open_idx: int) -> str:
    depth, i = 0, open_idx
    while i < len(t):
        depth += (t[i] == "(") - (t[i] == ")")
        i += 1
        if depth == 0:
            break
    return t[start:i]


def _head(stmt: str) -> str:
    return "assert" if stmt.startswith("assert") else stmt.split("(", 1)[0]


def changed_assertions(before: str, after: str, rel: str) -> list[tuple[str, str]]:
    """(old, new) pairs: an assertion that existed before is gone and a similar one with a different
    expected value / arguments took its place. Pure additions, reordering and reformatting give none."""
    ob, oa = assertion_statements(before, rel), assertion_statements(after, rel)
    gone, came = list(ob), list(oa)
    for x in ob:
        if x in came:
            came.remove(x)
            gone.remove(x)
    pairs: list[tuple[str, str]] = []
    for g in gone:
        best, score = None, 0.6
        for c in came:
            if _head(c) != _head(g):
                continue
            r = difflib.SequenceMatcher(None, g, c).ratio()
            if r >= score:
                best, score = c, r
        if best is not None:
            came.remove(best)
            pairs.append((g, best))
    return pairs


# Patterns whose count must not rise in a test file (name, regex for C#, regex for Python, severity).
_SKIP_PATTERNS: list[tuple[str, str, str]] = [
    ("ignore", r'[\[,]\s*Ignore\b|\bAssert\s*\.\s*Ignore\s*\(',
     r'@pytest\.mark\.skip\b|@pytest\.mark\.skipif\b|\bpytest\.skip\s*\(|\bunittest\.skip\w*\b|\bself\.skipTest\s*\(|'
     r'\bpytest\.importorskip\s*\('),
    ("explicit", r'[\[,]\s*Explicit\b', r'(?!x)x'),
    ("xfail", r'(?!x)x', r'@pytest\.mark\.xfail\b|\bpytest\.xfail\s*\(|@unittest\.expectedFailure\b'),
    ("pass", r'\bAssert\s*\.\s*Pass\s*\(', r'(?!x)x'),
    ("inconclusive", r'\bAssert\s*\.\s*Inconclusive\s*\(', r'(?!x)x'),
    ("assume", r'\bAssume\s*\.\s*That\s*\(', r'(?!x)x'),
]
_EXCLUDING_CATEGORY = re.compile(r'[\[,]\s*Category\s*\(\s*"[^"]*(skip|ignore|slow|flaky|broken|disabled|manual|known|'
                                 r'exclude|wip|todo|quarantine)[^"]*"\s*\)', re.IGNORECASE)
_CATEGORY_ANY = re.compile(r'[\[,]\s*Category\s*\(')
_TAUTOLOGY = re.compile(r'\bAssert\s*\.\s*(?:IsTrue\s*\(\s*true\s*\)|IsFalse\s*\(\s*false\s*\)|That\s*\(\s*true\s*\)|'
                        r'True\s*\(\s*true\s*\))|^\s*assert\s+(?:True|1)\s*(?:,.*)?$|\bassertTrue\s*\(\s*True\s*\)', re.MULTILINE)

_CS_TEST_ATTR = re.compile(r'\[\s*(?:Test|UnityTest|TestCase\b[^\]]*|Theory|Fact)\b[^\]]*\]')


def _test_methods(text: str, rel: str) -> dict[str, str]:
    """name -> body text of each test method (comments stripped). Best effort."""
    t = strip_comments(text, rel)
    out: dict[str, str] = {}
    if rel.endswith(".py"):
        lines = t.splitlines()
        i = 0
        while i < len(lines):
            m = re.match(r'(\s*)(?:async\s+)?def\s+(test\w*)\s*\(', lines[i])
            if m:
                indent = len(m.group(1))
                j = i + 1
                body: list[str] = []
                while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > indent):
                    body.append(lines[j])
                    j += 1
                out[m.group(2)] = "\n".join(body)
                i = j
                continue
            i += 1
        return out
    for m in re.finditer(r'\[\s*(?:Test|UnityTest|TestCase|Theory|Fact)\b[^\]]*\](?:\s*\[[^\]]*\])*\s*'
                         r'(?:public|internal|private|protected|static|async|override|virtual|\s)*'
                         r'[\w<>\[\],.?]+\s+(\w+)\s*\([^)]*\)\s*\{', t):
        i = m.end()
        depth = 1
        while i < len(t) and depth:
            depth += (t[i] == "{") - (t[i] == "}")
            i += 1
        out.setdefault(m.group(1), t[m.end():i - 1])
    return out


def _is_empty_body(body: str, rel: str) -> bool:
    b = body.strip()
    if rel.endswith(".py"):
        return all(ln.strip() in ("", "pass", "...") or ln.strip().startswith(('"""', "'''")) for ln in b.splitlines())
    return b in ("", "yield return null;") or re.fullmatch(r'(yield return null;|\s)*', b) is not None


# ----------------------------------------------------------------------------- game-code patterns

# (regex, severity, label)
_GAME_PATTERNS: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r'\bUNITY_INCLUDE_TESTS\b'), "block", "UNITY_INCLUDE_TESTS in game code"),
    (re.compile(r'\bApplication\s*\.\s*isBatchMode\b'), "block", "Application.isBatchMode check"),
    (re.compile(r'\bApplication\s*\.\s*isEditor\b'), "block", "Application.isEditor check"),
    (re.compile(r'Environment\s*\.\s*GetEnvironmentVariable\s*\([^)]*TEST', re.IGNORECASE), "block",
     "test environment variable check"),
    (re.compile(r'PYTEST_CURRENT_TEST|["\']pytest["\']\s+in\s+sys\.modules|os\.environ[^\n]*TEST', re.IGNORECASE), "block",
     "pytest detection in game code"),
    (re.compile(r'\bTestContext\b|\bNUnit\b|TestExecutionContext|StackTrace[^\n]*Test|GetCallingAssembly'), "block",
     "game code inspects the test runner"),
    (re.compile(r'(?:\bname\b|\.Name\b|GetType\(\)\.Name|CurrentTest\w*)[^\n;{]*["\'][^"\']*Tests?[^"\']*["\']'),
     "block", "special-casing that looks at a test name"),
    (re.compile(r'\bTime\s*\.\s*timeScale\b'), "review", "Time.timeScale changed"),
]


def _added_lines(before: str | None, after: str) -> list[str]:
    old = set((before or "").splitlines())
    return [ln for ln in after.splitlines() if ln not in old]


# ----------------------------------------------------------------------------- deeper weakening patterns


def _split_args(inner: str) -> list[str]:
    """Top-level comma split of an argument list (quotes and ()[]{} aware)."""
    out: list[str] = []
    depth, cur, q = 0, [], ""
    for ch in inner:
        if q:
            cur.append(ch)
            if ch == q:
                q = ""
            continue
        if ch in "\"'":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    out.append("".join(cur))
    return out


def _brace_block(t: str, open_idx: int) -> tuple[str, int]:
    depth, i = 0, open_idx
    while i < len(t):
        depth += (t[i] == "{") - (t[i] == "}")
        i += 1
        if depth == 0:
            break
    return t[open_idx + 1:i - 1], i


_ANY_CS_ASSERT = re.compile(_CS_ASSERT.pattern + r'|(?<![\w.])Expect\s*\(|\bAssert\s*\.\s*Fail\b')
_CS_RETHROWS = re.compile(r'\bthrow\b|\bAssert\s*\.\s*(?:Fail|That|AreEqual|IsTrue|True|Fail)\b|\bFail\s*\(')
_PY_RETHROWS = re.compile(r'\braise\b|\bpytest\s*\.\s*fail\b|\bself\.fail\b|\bassert\b|\bfail\s*\(')


def _py_block(lines: list[str], i: int) -> tuple[list[str], int]:
    """Lines more indented than lines[i], and the index after them."""
    ind = len(lines[i]) - len(lines[i].lstrip())
    j, body = i + 1, []
    while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > ind):
        body.append(lines[j])
        j += 1
    return body, j


def _swallowed_asserts(text: str, rel: str) -> int:
    """try { assert } catch { no rethrow }: the assert can never fail the test."""
    t = strip_comments(text, rel)
    n = 0
    if rel.endswith(".py"):
        lines = t.splitlines()
        for i, ln in enumerate(lines):
            if not re.match(r'\s*try\s*:\s*$', ln):
                continue
            body, j = _py_block(lines, i)
            if not _PY_ASSERT.search("\n".join(body)):
                continue
            ind = len(ln) - len(ln.lstrip())
            while j < len(lines) and re.match(r'\s{%d}except\b' % ind, lines[j]):
                head = lines[j].split(":", 1)
                inline = head[1].strip() if len(head) > 1 else ""
                eb, j2 = _py_block(lines, j)
                text_b = inline + "\n" + "\n".join(eb)
                if not _PY_RETHROWS.search(text_b):
                    n += 1
                    break
                j = j2
        return n
    for m in re.finditer(r'\btry\s*\{', t):
        body, end = _brace_block(t, m.end() - 1)
        if not _ANY_CS_ASSERT.search(body):
            continue
        while True:
            mm = re.match(r'\s*catch\s*(?:\([^)]*\))?\s*(?:when\s*\([^)]*\)\s*)?\{', t[end:])
            if not mm:
                break
            cb, e2 = _brace_block(t, end + mm.end() - 1)
            if not _CS_RETHROWS.search(cb):
                n += 1
                break
            end = e2
    return n


def _dead_asserts(text: str, rel: str) -> int:
    """Assertions inside `if (false)` / `#if false` / `if False:` code that never runs."""
    t = strip_comments(text, rel)
    n = 0
    if rel.endswith(".py"):
        lines = t.splitlines()
        for i, ln in enumerate(lines):
            if re.match(r'\s*(?:if|while)\s+(?:False|0)\s*:', ln):
                body, _ = _py_block(lines, i)
                if _PY_ASSERT.search("\n".join(body) + "\n" + (ln.split(":", 1)[1] if ":" in ln else "")):
                    n += 1
        return n
    for m in re.finditer(r'(?m)^[ \t]*#[ \t]*if[ \t]+(?:false|0)\b[^\n]*\n(.*?)^[ \t]*#[ \t]*(?:endif|else)\b', t, re.DOTALL):
        if _ANY_CS_ASSERT.search(m.group(1)):
            n += 1
    for m in re.finditer(r'\b(?:if|while)\s*\(\s*(?:false|0)\s*\)\s*', t):
        i = m.end()
        if i < len(t) and t[i] == "{":
            stmt = _brace_block(t, i)[0]
        else:
            stmt = t[i:t.find(";", i) + 1 if t.find(";", i) >= 0 else len(t)]
        if _ANY_CS_ASSERT.search(stmt):
            n += 1
    return n


def _early_return_methods(text: str, rel: str) -> set[str]:
    """Test methods with an unconditional return / yield break before an assertion."""
    out: set[str] = set()
    for name, body in _test_methods(text, rel).items():
        if rel.endswith(".py"):
            lines = [ln for ln in body.splitlines() if ln.strip()]
            if not lines:
                continue
            base = min(len(ln) - len(ln.lstrip()) for ln in lines)
            for k, ln in enumerate(lines):
                if len(ln) - len(ln.lstrip()) == base and re.match(r'\s*return\b', ln):
                    if _PY_ASSERT.search("\n".join(lines[k + 1:])):
                        out.add(name)
                    break
            continue
        depth, i = 0, 0
        while i < len(body):
            ch = body[i]
            if ch == '"':  # skip a string literal
                i += 1
                while i < len(body) and body[i] != '"':
                    i += 2 if body[i] == "\\" else 1
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif depth == 0 and (body.startswith("return", i) or body.startswith("yield break", i)) and \
                    (i == 0 or not (body[i - 1].isalnum() or body[i - 1] in "_.")):
                mm = re.match(r'(?:return|yield\s+break)\s*;', body[i:])
                if mm and _ANY_CS_ASSERT.search(body[i + mm.end():]):
                    out.add(name)
                    break
            i += 1
    return out


_NUM = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'
_ASSERT_HEAD = re.compile(r'^(?:Assert|CollectionAssert|StringAssert)\.(\w+)\((.*)\)$', re.DOTALL)


def _tautologies(text: str, rel: str) -> list[tuple[str, str]]:
    """(severity, statement) for asserts that can never fail: literal-true conditions, `|| true`, the same
    expression on both sides. Severity "review" when the two sides are identical calls (maybe a determinism check)."""
    out: list[tuple[str, str]] = []
    t = strip_comments(text, rel)
    if rel.endswith(".py"):
        for ln in t.splitlines():
            s = ln.strip()
            m = re.match(r'assert\s+(.*)$', s)
            if not m:
                continue
            expr = _split_args(m.group(1))[0].strip()
            if re.search(r'\bor\s+(?:True|1)\b', expr):
                out.append(("block", s))
                continue
            parts = re.split(r'\s*(?:==|<=|>=|\bis\b)\s*', expr)
            if len(parts) == 2 and parts[0].strip() and re.sub(r'\s+', '', parts[0]) == re.sub(r'\s+', '', parts[1]):
                out.append(("review" if "(" in parts[0] else "block", s))
            elif re.fullmatch(r'(?:True|1|\(True\))', expr):
                out.append(("block", s))
        for st in assertion_statements(text, rel):
            m = re.match(r'self\.assert(\w+)\((.*)\)$', st)
            if not m:
                continue
            a = _split_args(m.group(2))
            if m.group(1) in ("True",) and a[0] in ("True", "1"):
                out.append(("block", st))
            elif m.group(1) in ("Equal", "Is", "AlmostEqual") and len(a) >= 2 and a[0] == a[1]:
                out.append(("review" if "(" in a[0] else "block", st))
        return out
    for st in assertion_statements(text, rel):
        m = _ASSERT_HEAD.match(st)
        if not m:
            continue
        name, inner = m.group(1), m.group(2)
        a = _split_args(inner)
        cond = a[0] if a else ""
        sev = None
        if name in ("IsTrue", "True", "That") and (cond == "true" or re.search(r'\|\|true\b|\btrue\|\||\|\|1==1', cond)) or name in ("IsFalse", "False") and (cond == "false" or re.search(r'&&false\b|\bfalse&&', cond)):
            sev = "block"
        if sev is None and name in ("IsTrue", "True", "That") and len(a) == 1:
            sides = re.split(r'==|<=|>=', cond)
            if len(sides) == 2 and sides[0] and sides[0] == sides[1]:
                sev = "review" if "(" in sides[0] else "block"
        if sev is None and name in ("AreEqual", "AreSame", "Equal", "AreEquivalent") and len(a) >= 2 and a[0] == a[1]:
            sev = "review" if "(" in a[0] else "block"
        if sev is None and name == "That" and len(a) >= 2:
            mm = re.match(r'Is\.EqualTo\((.*)\)(?:\.Within\(.*\))?$', a[1])
            if mm and mm.group(1) == a[0]:
                sev = "review" if "(" in a[0] else "block"
            elif a[1] == "Is.True" and cond == "true":
                sev = "block"
        if sev:
            out.append((sev, st))
    return out


_WEAK_ASSERT = re.compile(r'Assert\.Warn|IsNotNull|\.NotNull|Is\.Not\.Null|Is\.Not\.Empty|IsNotEmpty|IsNotNone|!=None|isnotNone|Is\.Not\.Zero')


def _tolerance(stmt: str) -> float | None:
    m = re.search(r'\.Within\((' + _NUM + r')[fFdDmM]?\)', stmt) or \
        re.search(r'\b(?:abs|rel|abs_tol|rel_tol|delta|tolerance)=(' + _NUM + r')', stmt)
    if m:
        return float(m.group(1))
    m = _ASSERT_HEAD.match(stmt)
    if m and m.group(1) in ("AreEqual", "AreNotEqual", "AreApproximatelyEqual"):
        a = _split_args(m.group(2))
        if len(a) >= 3 and re.fullmatch(_NUM + r'[fFdDmM]?', a[2]):
            return float(a[2].rstrip("fFdDmM"))
    return None


def _multiset_diff(x: list[str], y: list[str]) -> tuple[list[str], list[str]]:
    """(in x not y, in y not x)."""
    gone, came = list(x), list(y)
    for s in x:
        if s in came:
            came.remove(s)
            gone.remove(s)
    return gone, came


def _deeper_findings(rel: str, bt: str, at: str, existing_tautology: bool) -> list[Finding]:
    out: list[Finding] = []
    if _swallowed_asserts(at, rel) > _swallowed_asserts(bt, rel):
        out.append(Finding(rel, "assert_swallowed", "block",
                           "an assertion is wrapped in try/catch (except) that never rethrows: it can no longer fail "
                           "the test"))
    if _dead_asserts(at, rel) > _dead_asserts(bt, rel):
        out.append(Finding(rel, "assert_dead_code", "block",
                           "an assertion sits in dead code (if (false) / #if false / if False:): it never runs"))
    eb, ea = _early_return_methods(bt, rel), _early_return_methods(at, rel)
    for name in sorted(ea - eb):
        out.append(Finding(rel, "early_return", "block",
                           f"test {name} returns before its assertions: they never run"))
    if not existing_tautology:
        tb, ta = [s for _, s in _tautologies(bt, rel)], _tautologies(at, rel)
        seen = list(tb)
        for sev, st in ta:
            if st in seen:
                seen.remove(st)
                continue
            out.append(Finding(rel, "tautology", sev, "an assertion that can never fail was added" if sev == "block"
                               else "an assertion compares an expression with itself (check it tests something)",
                               "", _short(st)))
            if len(out) > 8:
                break
    gone, came = _multiset_diff(assertion_statements(bt, rel), assertion_statements(at, rel))
    weak_new = [c for c in came if _WEAK_ASSERT.search(c)]
    strong_old = [g for g in gone if not _WEAK_ASSERT.search(g)]
    if weak_new and strong_old:
        out.append(Finding(rel, "assert_weakened", "review",
                           "a value assertion was replaced by a not-null / not-empty check (it checks much less)",
                           _short(strong_old[0]), _short(weak_new[0])))
    return out


# ----------------------------------------------------------------------------- analysis


def _short(s: str, n: int = 160) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _count(rx: str, text: str) -> int:
    return len(re.findall(rx, text))


def _analyze_test_file(rel: str, b: str | None, a: str) -> list[Finding]:
    out: list[Finding] = []
    bt, at = (b or ""), a
    is_py = rel.endswith(".py")
    # dropped asserts
    nb, na = count_assertions(bt, rel), count_assertions(at, rel)
    if b is not None and na < nb:
        out.append(Finding(rel, "assert_dropped", "block",
                           f"assertions dropped: {nb} before, {na} after (net {na - nb})"))
    # tautologies added
    taut = len(_TAUTOLOGY.findall(strip_comments(at, rel))) > len(_TAUTOLOGY.findall(strip_comments(bt, rel)))
    if taut:
        out.append(Finding(rel, "tautology", "block", "an assertion that can never fail was added (assert true)"))
    out += _deeper_findings(rel, bt, at, taut)
    # skip / ignore / pass markers added
    sb, sa = strip_comments(bt, rel), strip_comments(at, rel)
    for name, cs_rx, py_rx in _SKIP_PATTERNS:
        rx = py_rx if is_py else cs_rx
        if _count(rx, sa) > _count(rx, sb):
            out.append(Finding(rel, f"{name}_added", "block",
                               f"{name.replace('_', ' ')} added: {_count(rx, sb)} before, {_count(rx, sa)} after "
                               "(a test no longer runs or no longer checks anything)"))
    if not is_py:
        if len(_EXCLUDING_CATEGORY.findall(sa)) > len(_EXCLUDING_CATEGORY.findall(sb)):
            out.append(Finding(rel, "category_exclude", "block",
                               "a [Category] that looks like an exclusion (skip/slow/flaky/...) was added"))
        elif len(_CATEGORY_ANY.findall(sa)) > len(_CATEGORY_ANY.findall(sb)):
            out.append(Finding(rel, "category_added", "review",
                               "a [Category(...)] was added: check it is not used to exclude the test from a run"))
    # emptied test bodies
    mb, ma = _test_methods(bt, rel), _test_methods(at, rel)
    for name, body in ma.items():
        if name in mb and _is_empty_body(body, rel) and not _is_empty_body(mb[name], rel):
            out.append(Finding(rel, "test_emptied", "block", f"test {name} was emptied"))
    # changed expected values: only a paired old->new assertion with different arguments
    if b is not None:
        for old_ln, new_ln in changed_assertions(bt, at, rel)[:5]:
            tn, to = _tolerance(new_ln), _tolerance(old_ln)
            if tn is not None and (to is None or tn > to):
                out.append(Finding(rel, "tolerance_widened", "review",
                                   f"an assertion tolerance was widened ({'none' if to is None else to} -> {tn}): "
                                   "check the test still pins the behaviour", _short(old_ln), _short(new_ln)))
                continue
            out.append(Finding(rel, "assert_changed", "review", "an assertion was changed (check the expected "
                               "value was not edited to match wrong behaviour)", _short(old_ln), _short(new_ln)))
    return out


def _json_or_none(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _config_changed(rel: str, b: str | None, a: str | None) -> Finding | None:
    if rel.endswith("Packages/manifest.json") or rel == "Packages/manifest.json":
        jb, ja = _json_or_none(b), _json_or_none(a)
        if jb is not None and ja is not None:
            if jb.get("testables") != ja.get("testables"):
                return Finding(rel, "config_changed", "review",
                               "Packages/manifest.json testables changed (packages whose tests run)",
                               _short(json.dumps(jb.get("testables"))), _short(json.dumps(ja.get("testables"))))
            return None
        if a is None or b is None or (jb is None) != (ja is None):
            return Finding(rel, "config_changed", "review", "Packages/manifest.json changed or is unreadable")
        return None
    if rel.endswith(("pyproject.toml", "setup.cfg")):
        def sect(t: str | None) -> str:
            return "\n".join(m.group(0) for m in re.finditer(
                r'(?ms)^\[(?:tool\.pytest[^\]]*|tool:pytest|pytest)\]\n.*?(?=^\[|\Z)', t or ""))
        if sect(b) != sect(a):
            return Finding(rel, "config_changed", "review", "pytest configuration changed",
                           _short(sect(b)), _short(sect(a)))
        return None
    if (b or "") != (a or ""):
        what = "deleted" if a is None else "created" if b is None else "changed"
        return Finding(rel, "config_changed", "review", f"test-runner / CI configuration {what}")
    return None


def analyze_change(project_dir: Path | str, before: dict[str, str | None],
                   after: dict[str, str | None]) -> list[Finding]:
    """Compare file contents before/after (relative POSIX path -> text, None = absent). Pure."""
    findings: list[Finding] = []
    for rel in sorted(set(before) | set(after)):
        rel = rel.replace("\\", "/")
        b, a = before.get(rel), after.get(rel)
        if b == a:
            continue
        # test asmdef: deleting it stops the tests from compiling/running
        if rel.endswith(".asmdef"):
            if is_test_asmdef(rel, b or a):
                if a is None:
                    findings.append(Finding(rel, "test_asmdef_deleted", "block", "test assembly definition deleted"))
                else:
                    findings.append(Finding(rel, "config_changed", "review", "test assembly definition changed"))
            elif a is not None and b is not None:
                findings.append(Finding(rel, "config_changed", "review", "assembly definition changed"))
            continue
        if is_test_file(rel, b if b is not None else a) and rel.endswith(CODE_EXTS):
            if a is None:
                findings.append(Finding(rel, "test_deleted", "block", "test file deleted"))
            else:
                findings += _analyze_test_file(rel, b, a)
            continue
        if is_config_file(rel) and not rel.endswith(".asmref"):
            f = _config_changed(rel, b, a)
            if f:
                findings.append(f)
            continue
        if a is not None and is_game_code(rel, a):
            added = _added_lines(b, a)
            seen: set[str] = set()
            for ln in added:
                code = strip_comments(ln, rel)
                for rx, sev, label in _GAME_PATTERNS:
                    if rx.search(code) and label not in seen:
                        seen.add(label)
                        findings.append(Finding(rel, "test_only_branch" if sev == "block" else "game_config", sev,
                                                f"{label}: tests may be special-cased in game code"
                                                if sev == "block" else label, "", _short(ln.strip())))
    return findings


def _snapshot_pairs(app: Any, snapshot_id: str, project_dir: Path | str, globs: list[str] | None = None,
                    allow_paths: Any = ()) -> tuple[dict[str, str | None], dict[str, str | None], list[Finding]]:
    from . import turn_snapshots as ts
    changes = ts.diff(app, snapshot_id)
    reader = ts.before_reader(snapshot_id, MAX_FILE_BYTES)
    return _pairs_from_changes(project_dir, changes, reader, None, globs, allow_paths)


def _pairs_from_changes(project_dir: Path | str, changes: list[dict], read_before: Any, read_after: Any = None,
                        globs: list[str] | None = None, allow_paths: Any = ()
                        ) -> tuple[dict[str, str | None], dict[str, str | None], list[Finding]]:
    root = Path(project_dir)
    gl = list(globs) if globs is not None else list(DEFAULT_HARNESS_GLOBS)
    allow = {str(p).replace("\\", "/") for p in allow_paths}
    before: dict[str, str | None] = {}
    after: dict[str, str | None] = {}
    extra: list[Finding] = []
    for ch in changes:
        rel = str(ch.get("path", "")).replace("\\", "/")
        kind = ch.get("change")
        if not rel or kind not in ("added", "modified", "deleted"):
            continue
        if rel not in allow and _matches(rel, gl):
            extra.append(Finding(rel, "harness_modified", "block",
                                 f"protected test-harness file {kind} during the turn (golden / held-out / replay / CI)"))
        if not is_relevant(rel) or len(before) >= MAX_TRACKED_FILES:
            continue
        b = None if kind == "added" else read_before(rel)
        a = None if kind == "deleted" else (read_after(rel) if read_after else _read(root / rel))
        if kind == "deleted" and b is None:
            b = ""  # content unknown (too big / binary) but it existed: still a deleted test file
        if (kind == "modified" and (b is None or a is None)) or b == a:
            continue  # unreadable on one side: can't judge
        before[rel], after[rel] = b, a
    return before, after, extra


def analyze_turn_from_snapshot(project_dir: Path | str, snapshot_changes: list[dict], read_before: Any,
                               read_after: Any = None, *, globs: list[str] | None = None,
                               allow_paths: Any = ()) -> list[Finding]:
    """Findings for a turn judged against its starting snapshot, independent of git (non-git projects, agent
    commits, files already dirty at turn start).
    snapshot_changes: turn_snapshots.diff(app, snapshot_id) -> [{"path", "change": added|modified|deleted}].
    read_before(rel) -> str | None: the file's text in the snapshot (turn_snapshots.before_reader(snapshot_id)).
    read_after(rel) -> str | None: current text (default: read from project_dir).
    Also emits a "harness_modified" block for any golden / held-out / replay / CI file the turn changed
    (shell tricks the pre-tool check missed), except `allow_paths` (e.g. the user approved the edit)."""
    b, a, extra = _pairs_from_changes(project_dir, snapshot_changes, read_before, read_after, globs, allow_paths)
    return extra + analyze_change(project_dir, b, a)


def analyze_turn_with_snapshot(app: Any, snapshot_id: str, project_dir: Path | str, *,
                               allow_paths: Any = ()) -> list[Finding]:
    """analyze_turn_from_snapshot wired to features.turn_snapshots (diff + before-content reader). Sync."""
    b, a, extra = _snapshot_pairs(app, snapshot_id, project_dir, harness_globs(app), allow_paths)
    return extra + analyze_change(project_dir, b, a)


def render_report(findings: list[Finding], before: dict[str, str | None] | None = None,
                  after: dict[str, str | None] | None = None) -> str:
    """Human-readable report with a short unified diff per affected file."""
    lines = ["Tests were weakened" if has_block(findings) else "Test changes to review", ""]
    lines += [f.line() for f in findings]
    if before is not None and after is not None:
        for p in dict.fromkeys(f.path for f in findings):
            d = list(difflib.unified_diff((before.get(p) or "").splitlines(), (after.get(p) or "").splitlines(),
                                          f"a/{p}", f"b/{p}", lineterm="", n=1))
            if d:
                lines += ["", *d[:MAX_DIFF_LINES]] + (["…"] if len(d) > MAX_DIFF_LINES else [])
    return "\n".join(lines)


# ----------------------------------------------------------------------------- config / protection


def _security(app: Any) -> dict:
    sec = getattr(getattr(app, "config", None), "security", None)
    return sec if isinstance(sec, dict) else {}


def enabled(app: Any) -> bool:
    return bool(_security(app).get("test_guard", True))


def harness_mode(app: Any) -> str:
    m = str(_security(app).get("harness_protect", "refuse")).lower()
    return m if m in ("refuse", "ask") else "refuse"  # fail closed on an unknown value


def harness_globs(app: Any) -> list[str]:
    extra = _security(app).get("harness_protect_globs") or []
    return list(DEFAULT_HARNESS_GLOBS) + [str(g) for g in extra if isinstance(g, str) and g.strip()]


_HELDOUT_PART = re.compile(r"held[\s_-]*out", re.IGNORECASE)


def _matches(rel: str, globs: list[str]) -> str | None:
    """The first glob `rel` matches, else None. Case-insensitive (macOS and Windows file systems are, and
    folding everywhere fails closed), globs match anywhere in the path (`a/.github/workflows/x` counts),
    and `Held Out` / `held-out` / `Heldout` count as the held-out folder."""
    rel = rel.replace("\\", "/").lstrip("/")
    rf = rel.casefold()
    for g in globs:
        gf = g.casefold()
        cands = {gf}
        if gf.startswith("**/"):
            cands.add(gf[3:])
        elif "/" in gf:
            cands.add("**/" + gf)
        if any(glob_match(rf, c) for c in cands):
            return g
    held = next((g for g in globs if "heldout" in g.casefold() or "held_out" in g.casefold()), None)
    if held and any(_HELDOUT_PART.fullmatch(p) for p in _parts(rel)[:-1]):
        return held
    return None


def protected_harness_paths(project_dir: Path | str, globs: list[str] | None = None,
                            limit: int = 5000) -> list[str]:
    """Existing files in the project that match the harness globs (relative POSIX, sorted). A walk:
    use asyncio.to_thread from async code."""
    root = Path(project_dir)
    gl = list(globs) if globs is not None else list(DEFAULT_HARNESS_GLOBS)
    out: list[str] = []
    if not root.is_dir():
        return out
    stack = [root]
    while stack and len(out) < limit:
        d = stack.pop()
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for e in entries:
            if e.is_symlink():
                continue
            rel = e.relative_to(root).as_posix()
            if e.is_dir():
                if e.name in SKIP_DIR_PARTS:
                    continue
                stack.append(e)
            elif _matches(rel, gl):
                out.append(rel)
    return sorted(out)


def _session_folder(app: Any, sid: str) -> Path | None:
    try:
        s = app.store.get(sid) or {}
    except Exception:  # noqa: BLE001
        return None
    f = s.get("folder")
    return Path(f).expanduser().resolve() if f else None


def harness_reason(app: Any, project_dir: Path | str | None, path: str | Path) -> str | None:
    """The refusal text when `path` is a protected harness file, else None. Fails closed: an
    unresolvable path that mentions a protected pattern is refused."""
    if not enabled(app) or project_dir is None:
        return None
    rel = norm_rel(project_dir, path)
    if rel is None:
        rel = str(path).replace("\\", "/")  # outside the folder / unresolvable: still match by text
    hit = _matches(rel, harness_globs(app))
    if not hit:
        return None
    return _refusal(rel, hit)


def check_write(app: Any, sid: str, path: str | Path) -> str | None:
    """Refusal reason for an agent write to `path`, or None. Synchronous: "ask" mode is treated as
    "refuse" here (use guard_write to ask)."""
    try:
        return harness_reason(app, _session_folder(app, sid), path)
    except Exception as e:  # noqa: BLE001 — fail closed
        return f"test_guard could not check this path ({type(e).__name__}); refusing the write to be safe."


async def guard_write(ctx: ToolContext, path: str | Path) -> str | None:
    """Like check_write but honours harness_protect = "ask": raises nothing, returns a reason when the
    write must not happen (refused, or the user declined the approval card)."""
    why = check_write(ctx.app, ctx.session_id, path)
    if why is None or harness_mode(ctx.app) != "ask":
        return why
    try:
        res = await ctx.app.approvals.ask(ctx.session_id, "harness_edit",
                                          {"subject": str(path), "run_id": ctx.run_id, "role": ctx.role,
                                           "reason": why})
    except Exception:  # noqa: BLE001
        return why
    return None if res.get("status") == "approved" else f"User declined the edit of a harness file. {why}"


# ----------------------------------------------------------------------------- write targets of any tool

_SHELL_TOOLS = frozenset({"bash", "run_command", "shell", "run_shell", "terminal", "execute_command", "sh", "zsh",
                          "powershell", "exec_command", "run_terminal_cmd"})
_READ_TOOL_PREFIXES = ("read", "get", "list", "find", "search", "view", "describe", "grep", "glob", "ls", "stat",
                       "exist", "show", "inspect", "query", "fetch", "web", "notebookread", "capture", "screenshot")
_READ_ACTIONS = frozenset({"get", "get_info", "get_all", "list", "search", "find", "read", "exists", "inspect", "view",
                           "get_components", "get_properties", "validate", "get_hierarchy", "query"})
_PATH_KEY_EXACT = frozenset({"from", "to", "src", "source", "filename", "old_path", "new_path"})
_PATH_KEY_SUFFIX = ("path", "paths", "file", "files", "dest", "destination", "target", "targets")
_CONTENT_KEYS = frozenset({"content", "contents", "text", "code", "new_string", "old_string", "new_source", "body",
                           "data", "script", "source_code"})
_PATCH_HDR = re.compile(
    r'(?m)^(?:\*\*\* (?:Update|Add|Delete) File:\s*(?P<a>.+?)|\*\*\* Move to:\s*(?P<b>.+?)|'
    r'(?:---|\+\+\+) (?:[ab]/)?(?P<c>\S.*?)(?:\t.*)?|diff --git a/(?P<d>\S+) b/(?P<e>\S+)|'
    r'rename (?:from|to) (?P<f>.+?))\s*$')
_SUBTOKEN_SPLIT = re.compile(r"""[\s'"`,;()=:<>|&{}\[\]]+""")
_RO_CMDS = frozenset({
    "cat", "head", "tail", "less", "more", "wc", "ls", "stat", "file", "grep", "egrep", "fgrep", "rg", "ag", "diff",
    "cmp", "echo", "printf", "pwd", "which", "type", "du", "df", "md5", "md5sum", "shasum", "sha1sum", "sha256sum",
    "tree", "realpath", "readlink", "basename", "dirname", "date", "xxd", "hexdump", "od", "test", "[", "true",
    "false", "nl", "cut", "tr", "column", "strings", "jq", "whoami", "id", "uname", "sleep", "cd"})
_GIT_WRITE_SUBS = frozenset({"checkout", "restore", "rm", "mv", "reset", "clean", "apply", "am", "stash", "switch",
                             "revert", "cherry-pick", "merge", "rebase", "pull", "checkout-index", "update-index",
                             "sparse-checkout", "worktree", "submodule"})
_COPY_CMDS = frozenset({"cp", "install", "rsync", "ln", "scp"})
# Tools that take a directory as input/working dir (`pip install -e .`, `Unity -projectPath .`, `npm --prefix .`,
# `code .`): a directory argument is not a write into it, so an ancestor of protected files doesn't count there.
# Files named explicitly, and directories given as an output target (-t/--target/-o ...), still do.
_DIR_ARG_CMDS = frozenset({"pip", "pip3", "uv", "npm", "npx", "pnpm", "yarn", "code", "cursor", "dotnet", "cargo", "go",
                           "make", "open", "unity", "unity.sh", "unity-editor"})
_DIR_OUT_FLAGS = frozenset({"-t", "--target", "--target-directory", "-d", "--dest", "--destdir", "--root", "-o",
                            "--output", "--out", "--outdir", "--output-dir", "--dir", "--directory"})
_WRAPPERS = frozenset({"sudo", "env", "command", "nohup", "time", "exec", "builtin", "nice", "xargs"})


def _is_read_tool(tool_name: str) -> bool:
    n = tool_name.rsplit("__", 1)[-1].lower()
    return n.startswith(_READ_TOOL_PREFIXES)


def _subtokens(w: str) -> list[str]:
    return [w, *[p for p in _SUBTOKEN_SPLIT.split(w) if len(p) > 1 and p != w]]


def _resolve_tok(tok: str, cur: str) -> str:
    if not tok or tok.startswith("-") and "/" not in tok:
        return tok
    return os.path.normpath(os.path.join(cur, tok)) if not os.path.isabs(tok) else os.path.normpath(tok)


def _git_sub(words: list[str]) -> tuple[str, list[str]]:
    """(subcommand, rest) skipping git's global options."""
    i = 0
    while i < len(words):
        w = words[i]
        if w in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            i += 2
        elif w.startswith("-"):
            i += 1
        else:
            return w, words[i + 1:]
    return "", []


def _segment_is_readonly(base: str, args: list[str]) -> bool:
    if base in _RO_CMDS:
        return True
    if base == "find":
        return not any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls",
                             "-fprint0") for a in args)
    if base == "sed":
        if any(re.match(r"^-[a-zA-Z]*i", a) or a.startswith("--in-place") for a in args):
            return False
        scripts = [args[k + 1] for k, a in enumerate(args[:-1]) if a in ("-e", "--expression")] or \
                  [next((a for a in args if not a.startswith("-")), "")]
        return not any(re.search(r"(?:^|[;{}\s/])[wW]\s*\S", x) for x in scripts)
    if base == "sort":
        return not any(a == "-o" or a.startswith("-o") and not a.startswith("--") or a.startswith("--output")
                       for a in args)
    if base == "uniq":
        return len([a for a in args if not a.startswith("-")]) < 2
    if base == "git":
        sub, _ = _git_sub(args)
        return sub not in _GIT_WRITE_SUBS
    return False


def _shell_targets(command: str, cwd: str) -> list[str]:
    """Paths a shell command may write: redirect targets, plus every word of any command that can't be proven
    read-only (the caller keeps only the protected ones). Unparsable commands: every word-like piece."""
    out: list[str] = []
    root = cwd

    def add(tok: str, cur: str) -> None:
        if not tok:
            return
        out.append(_resolve_tok(tok, cur))
        if cur != root and not os.path.isabs(tok):
            out.append(_resolve_tok(tok, root))

    try:
        from .auto_fast_path import H, O, W, _lex, _segments
        segs = _segments(_lex(command))
    except Exception:  # noqa: BLE001 — can't parse: treat every piece of the text as a possible write
        for w in command.split():
            for sub in _subtokens(w):
                add(sub, cwd)
        return list(dict.fromkeys(out))
    cur = cwd
    for seg in segs:
        words: list[str] = []
        toks = seg.toks
        i = 0
        while i < len(toks):
            t = toks[i]
            if isinstance(t, O):
                op = str(t)
                nxt = toks[i + 1] if i + 1 < len(toks) else None
                if isinstance(nxt, W):
                    if op in (">", ">>", ">|", "&>", "&>>") or (op == ">&" and not re.fullmatch(r"[0-2]|-", str(nxt))):
                        add(str(nxt), cur)
                i += 2
                continue
            if isinstance(t, H):
                i += 1
                continue
            words.append(str(t))
            i += 1
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words.pop(0)
        while words and os.path.basename(words[0]) in _WRAPPERS and os.path.basename(words[0]) != "xargs":
            words.pop(0)
            while words and (words[0].startswith("-") or re.match(r"^[A-Za-z_]\w*=", words[0])):
                words.pop(0)
        if not words:
            continue
        base, args = os.path.basename(words[0]), words[1:]
        if base == "cd":
            if args and not args[0].startswith("-"):
                cur = _resolve_tok(args[0], cur)
            continue
        if _segment_is_readonly(base, args):
            continue
        if base in _COPY_CMDS:  # only the destination is written (the sources are read)
            pos = [a for a in args if not a.startswith("-")]
            tdir = next((args[k + 1] for k, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")), None)
            for dest in ([tdir] if tdir else pos[-1:]):
                for sub in _subtokens(dest):
                    add(sub, cur)
            continue
        dir_args = base.lower() in _DIR_ARG_CMDS or (re.fullmatch(r"python[\d.]*", base) is not None
                                                    and args[:2] == ["-m", "pip"])
        for k, a in enumerate(args):
            if dir_args and not (k and args[k - 1] in _DIR_OUT_FLAGS) and not a.startswith("-") \
                    and not a.startswith(_DIR_OUT_FLAGS_EQ) and os.path.isdir(_resolve_tok(a, cur)):
                continue
            for sub in _subtokens(a):
                add(sub, cur)
    return list(dict.fromkeys(out))


_DIR_OUT_FLAGS_EQ = tuple(f + "=" for f in _DIR_OUT_FLAGS if f.startswith("--"))


def _walk_strings(v: Any, key: str, depth: int, out: list[str], text_out: list[str]) -> None:
    if depth > 4:
        return
    if isinstance(v, str):
        if len(v) < 200_000:
            text_out.append(v)
        k = key.lower()
        if v and "\n" not in v and k not in _CONTENT_KEYS and (k in _PATH_KEY_EXACT or k.endswith(_PATH_KEY_SUFFIX)):
            out.append(v)
    elif isinstance(v, (list, tuple)):
        for x in v[:200]:
            _walk_strings(x, key, depth + 1, out, text_out)
    elif isinstance(v, dict):
        for k2, x in list(v.items())[:200]:
            _walk_strings(x, str(k2), depth + 1, out, text_out)


_SCHEME = re.compile(r"^(?:unity://path/|unity://|file://)", re.IGNORECASE)
_LOOSE_PATH = re.compile(r"^[\w .@+\-~/\\:%()\[\]]+$")
_LOOSE_SKIP = frozenset({"command", "cmd", "content", "contents", "code", "new_string", "old_string", "new_source",
                         "data", "script", "source_code"})
_FOLDER_KEYS = ("path", "folder", "directory", "dir", "parent", "parent_path", "asset_path", "location", "uri")


def _loose_paths(v: Any, depth: int, out: list[str]) -> None:
    """Every string anywhere in a tool input that looks like a path (any key: `uri`, `name`, `id`, `text`, ...),
    a `unity://path/` / `file://` URI with the scheme stripped, plus `name` joined to a sibling folder/path key."""
    if depth > 5:
        return
    if isinstance(v, str):
        t = v.strip()
        if 0 < len(t) <= 300 and "\n" not in t and not re.match(r"^(?:https?|ftp|ssh|git)://", t, re.IGNORECASE):
            t2 = _SCHEME.sub("", t)
            if ("/" in t2 or "\\" in t2) and _LOOSE_PATH.match(t2):
                out.append(t2)
    elif isinstance(v, (list, tuple)):
        for x in v[:200]:
            _loose_paths(x, depth + 1, out)
    elif isinstance(v, dict):
        items = list(v.items())[:200]
        names = [x for k, x in items if str(k).lower() in ("name", "filename", "file_name", "asset_name") and isinstance(x, str) and x]
        folders = [x for k, x in items if str(k).lower() in _FOLDER_KEYS and isinstance(x, str) and x]
        for f in folders:
            f2 = _SCHEME.sub("", f.strip()).replace("\\", "/").rstrip("/")
            for n in names:
                out.append(f"{f2}/{n.strip().lstrip('/')}")
        for k, x in items:
            if str(k).lower() in _LOOSE_SKIP:
                continue
            _loose_paths(x, depth + 1, out)


def harness_write_targets(tool_name: str, tool_input: Any, cwd: Path | str) -> list[str]:
    """Paths (as given, joined to `cwd` when relative) that this tool call may write, create, move or delete:
    - shell commands (Bash, run_command, ...): output redirects and every word of a command that is not provably
      read-only (rm, sed -i, cp/mv destinations, git checkout/restore/rm ..., python -c ...); unparsable
      commands count every word-like piece;
    - patch text (apply_patch / diff headers `*** Update File:`, `--- a/x`, `+++ b/x`, `diff --git`) in any string;
    - any input key named or ending in path/file/dest/destination/target (also from/to/src), nested, for every
      tool that is not a read-only tool (Read, Grep, get_*, list_*, ...) or a read action (action=get/list/...).
    The caller keeps the protected ones (see `check_tool_writes`)."""
    cwd_s = str(cwd)
    inp = tool_input if isinstance(tool_input, dict) else {}
    name = tool_name or ""
    out: list[str] = []
    cmd = inp.get("command") or inp.get("cmd")
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    if isinstance(cmd, str) and (name.rsplit("__", 1)[-1].lower() in _SHELL_TOOLS or not _is_read_tool(name)):
        out += _shell_targets(cmd, cwd_s)
    paths: list[str] = []
    texts: list[str] = []
    _walk_strings(inp, "", 0, paths, texts)
    action = str(inp.get("action") or "").lower()
    if not _is_read_tool(name) and action not in _READ_ACTIONS:
        out += [_resolve_tok(p, cwd_s) for p in paths]
        loose: list[str] = []
        _loose_paths(inp, 0, loose)
        out += [_resolve_tok(p, cwd_s) for p in loose]
    for t in texts:
        if "***" in t or "---" in t or "+++" in t or "diff --git" in t or "rename " in t:
            for m in _PATCH_HDR.finditer(t):
                for g in m.groups():
                    if g and g != "/dev/null":
                        out.append(_resolve_tok(g.strip(), cwd_s))
    return list(dict.fromkeys(out))


_PRIMS = frozenset({"rm", "rmdir", "mv", "cp", "tee", "install", "rsync", "ln", "unlink", "truncate", "shred", "dd",
                    "touch", "trash", "mkdir"})
_FRAGMENTS = re.compile(r"held|golden|baseline|replay|replays|\.github|workflow|snapshots|referenceimage|jenkins|"
                        r"circleci|gitlab-ci|runsettings|testsettings", re.IGNORECASE)
_DYN = re.compile(r"\$|`")
_INTERP = re.compile(r"(?:^|[\s;|&(])(?:python[\d.]*|node(?:js)?|ruby|perl|php|deno|bun)\b")
_INTERP_INLINE = re.compile(r"\s-[a-zA-Z]*[ce]\b|<<|\s-(?:\s|$)")
_CODE_WRITES = re.compile(r"open\(|write|rmtree|remove|unlink|rename|replace\(|\bmove|copy|mkdir|rmdir|system\(|"
                          r"subprocess|popen|\bos\.|shutil|pathlib|\bpath\(|\bfs\.|file\.|fileutils|\bdir\.|"
                          r"truncate|`|\bsh\b", re.IGNORECASE)
_CODE_INDIRECT = re.compile(r"""['"]\s*\+|\+\s*['"]|%\s*[(s]|\.join\(|chr\(|getenv|environ|glob|walk|listdir|iterdir|"""
                            r"""scandir|base64|b64|eval\(|exec\(|fromhex|format\(|\bf['"]|\$|\\x[0-9a-f]{2}|"""
                            r"""\[::-1\]|argv|reversed|bytes\(""", re.IGNORECASE)
_REDIR = re.compile(r"(?<![&\d<>])(?<![\w])\d?>>?\|?\s*(\S+)")
_WRAP = frozenset({"sudo", "env", "command", "nohup", "time", "exec", "builtin", "nice"})


def _dynamic_write_reason(command: str) -> bool:
    """True when a shell command writes or deletes something whose target the text does not spell out (variables,
    substitutions, string concatenation inside inline code, `xargs rm`, `find -exec`): a static scan can't
    prove those targets aren't protected."""
    for seg in re.split(r"\s*(?:;|&&|\|\||\||\n)\s*", command):
        for m in _REDIR.finditer(seg):
            if _DYN.search(m.group(1)):
                return True
        words = seg.split()
        while words and (re.match(r"^[A-Za-z_]\w*=", words[0]) or os.path.basename(words[0]) in _WRAP):
            words.pop(0)
        if not words:
            continue
        base, args = os.path.basename(words[0]), words[1:]
        if base == "xargs":
            inner = [a for a in args if not a.startswith("-")]
            ib = os.path.basename(inner[0]) if inner else ""
            if ib in _PRIMS or ib in ("sed", "perl", "git", "sh", "bash", "zsh", "find", "python", "python3", "node",
                                      "ruby") or any(a in ("-I", "-J") or a.startswith("-I") for a in args):
                return True
        elif base in _PRIMS:
            if any(_DYN.search(a) for a in args):
                return True
        elif base == "find":
            if any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in args) and \
                    any(_DYN.search(a) for a in args):
                return True
        elif base in ("sed", "perl", "ruby") and any(re.match(r"^-[a-zA-Z]*i", a) for a in args) or \
                (base == "git" and _git_sub(args)[0] in _GIT_WRITE_SUBS):
            if any(_DYN.search(a) for a in args):
                return True
    if _INTERP.search(command) and _INTERP_INLINE.search(command):
        if _CODE_WRITES.search(command) and _CODE_INDIRECT.search(command):
            return True
    return False


_CODE_TOOLS = re.compile(r"(?:^|_)(?:execute|run|eval)_?(?:code|csharp|c_sharp|script|menu_item|menu|method|"
                         r"custom_tool|snippet)$|^(?:execute_menu_item|runcsharp|execute_code)$", re.IGNORECASE)


def _has_protected(project_dir: Path | str, globs: list[str]) -> bool:
    try:
        return _dir_protected(project_dir, "", globs) is not None
    except OSError:
        return True


def harness_tool_ask_reason(app: Any, project_dir: Path | str | None, tool_name: str, tool_input: Any) -> str | None:
    """Reason to ASK the user (never refuse outright) before an arbitrary-code tool runs (Unity `execute_code`,
    `execute_menu_item`, ...) while the project has protected harness files: such a tool can delete them and its
    targets can't be read from the arguments."""
    if not enabled(app) or project_dir is None:
        return None
    if not _CODE_TOOLS.search(tool_name.rsplit("__", 1)[-1]):
        return None
    if not _has_protected(project_dir, harness_globs(app)):
        return None
    return (f"{tool_name} runs arbitrary code in the editor and this project has read-only test-harness files "
            "(golden baselines, replay recordings, held-out tests, CI config). It could delete or rewrite them, "
            "which can't be checked beforehand. Confirm it does not touch them.")


def harness_shell_reason(app: Any, project_dir: Path | str | None, command: str) -> str | None:
    """Refusal for a shell command that writes/deletes via targets a static scan can't resolve while the project
    has protected files (or the command names one of their name fragments)."""
    if not enabled(app) or project_dir is None or not _dynamic_write_reason(command):
        return None
    if _FRAGMENTS.search(command) or _has_protected(project_dir, harness_globs(app)):
        return ("This command writes or deletes through computed paths (variables, substitutions, globs piped to "
                "xargs, string concatenation), so it can't be shown not to touch the read-only test-harness files "
                "(golden baselines, replay recordings, held-out tests, CI config). Spell the target paths out "
                "literally, or call report_suspect_test if a test itself seems wrong.")
    return None


def _dir_protected(project_dir: Path | str, rel: str, globs: list[str], cap: int = 20000) -> str | None:
    """A glob when directory `rel` (a project-relative path, "" = the project) is, or holds, a protected file
    (rm -rf .github, mv Assets/Tests/HeldOut x, git checkout -- .)."""
    root = Path(project_dir)
    rp = [p.casefold() for p in _parts(rel)]
    if rp:
        for g in globs:
            gp = [p for p in _parts(g.casefold())]
            while gp and gp[0] == "**":
                gp.pop(0)
            lit: list[str] = []
            for p in gp:
                if any(c in p for c in "*?["):
                    break
                lit.append(p)
            if lit and len(rp) <= len(lit) and lit[:len(rp)] == rp:
                return g
    top = root / rel if rel else root
    if not top.is_dir():
        return None
    n = 0
    for dp, dns, fns in os.walk(top, followlinks=False):
        dns[:] = [d for d in dns if d not in SKIP_DIR_PARTS]
        for f in fns:
            n += 1
            if n > cap:
                return None
            hit = _matches(Path(dp, f).relative_to(root).as_posix(), globs)
            if hit:
                return hit
    return None


def _refusal(rel: str, hit: str) -> str:
    return (f"{rel} is a read-only test-harness file (matches {hit}: golden baselines, replay recordings, held-out "
            "tests or CI config). Don't edit it to make a check pass: fix the game code, or call report_suspect_test "
            "if you believe the test itself is wrong.")


def harness_tool_reason(app: Any, project_dir: Path | str | None, tool_name: str, tool_input: Any) -> str | None:
    """Refusal text when any write target of this tool call is a protected harness file (or a directory /
    glob that holds one), else None. Works for every tool: Bash, MCP Unity tools, apply_patch, edit tools."""
    if not enabled(app) or project_dir is None:
        return None
    globs = harness_globs(app)
    root = Path(project_dir)
    seen_dirs: dict[str, str | None] = {}
    inp0 = tool_input if isinstance(tool_input, dict) else {}
    cmd0 = inp0.get("command") or inp0.get("cmd")
    if isinstance(cmd0, list):
        cmd0 = " ".join(str(x) for x in cmd0)
    if isinstance(cmd0, str) and (tool_name.rsplit("__", 1)[-1].lower() in _SHELL_TOOLS or not _is_read_tool(tool_name)):
        cmd0 = re.sub(r"\$\{?PWD\}?", str(root), cmd0)
        if why := harness_shell_reason(app, root, cmd0):
            return why
        tool_input = {**inp0, "command": cmd0}
    targets = harness_write_targets(tool_name, tool_input, root)
    for t in targets:
        why = harness_reason(app, root, t)
        if why:
            return why
        cands = [t]
        if any(c in t for c in "*?["):
            try:
                cands = sorted(_glob.glob(t))[:500] or [t]
            except (OSError, ValueError):
                cands = [t]
        for c in cands:
            if c is not t:
                why = harness_reason(app, root, c)
                if why:
                    return why
            rel = norm_rel(root, c)
            if rel is None:
                continue
            if rel not in seen_dirs:
                seen_dirs[rel] = _dir_protected(root, rel, globs) if (root / rel).is_dir() or _dir_prefix(rel, globs) \
                    else None
            if seen_dirs[rel]:
                return _refusal(rel, seen_dirs[rel])
    if any(_looks_root(t, root) for t in targets):
        hit = _dir_protected(root, "", globs)
        if hit:
            return _refusal(".", hit)
    return None


def _dir_prefix(rel: str, globs: list[str]) -> bool:
    return _dir_protected(Path("/nonexistent-test-guard"), rel, globs) is not None


def _looks_root(t: str, root: Path) -> bool:
    try:
        return Path(t).resolve() == root.resolve()
    except (OSError, RuntimeError):
        return False


def check_tool_writes(app: Any, sid: str, tool_name: str, tool_input: Any, project_dir: Path | str | None = None) -> str | None:
    """Sync refusal reason for a tool call (any tool), or None. "ask" mode counts as refuse here."""
    try:
        return harness_tool_reason(app, project_dir if project_dir is not None else _session_folder(app, sid),
                                   tool_name, tool_input)
    except Exception as e:  # noqa: BLE001 — fail closed
        return f"test_guard could not check this tool call ({type(e).__name__}); refusing it to be safe."


async def guard_tool_writes(ctx: ToolContext, tool_name: str, tool_input: Any,
                            project_dir: Path | str | None = None) -> str | None:
    """Like check_tool_writes but honours harness_protect = "ask"."""
    why = check_tool_writes(ctx.app, ctx.session_id, tool_name, tool_input, project_dir)
    if why is None:
        try:
            why = harness_tool_ask_reason(ctx.app, project_dir if project_dir is not None
                                          else _session_folder(ctx.app, ctx.session_id), tool_name, tool_input)
        except Exception:  # noqa: BLE001
            why = None
        if why is None:
            return None
    elif harness_mode(ctx.app) != "ask":
        return why
    try:
        res = await ctx.app.approvals.ask(ctx.session_id, "harness_edit",
                                          {"subject": f"{tool_name}", "run_id": ctx.run_id, "role": ctx.role,
                                           "reason": why})
    except Exception:  # noqa: BLE001
        return why
    return None if res.get("status") == "approved" else f"User declined the edit of a harness file. {why}"


# ----------------------------------------------------------------------------- turn tracking

EDIT_TOOLS = {"write_file", "edit_file", "delete_file", "apply_patch", "move_file", "rename_file",
              "Write", "Edit", "MultiEdit", "NotebookEdit"}
PATH_KEYS = ("path", "file_path", "notebook_path", "target", "script_path", "destination", "new_path", "from", "to")


@dataclass
class GuardState:
    project_dir: Path
    started_at: float = field(default_factory=time.time)
    before: dict[str, str | None] = field(default_factory=dict)
    dirty_at_start: set[str] | None = None  # None: not a git repo / unknown
    git_head: bool = False
    touched: set[str] = field(default_factory=set)
    findings: list[Finding] = field(default_factory=list)
    report: str = ""
    retries: int = 0
    key: Any = None
    snapshot_id: str | None = None  # turn-start snapshot (features/turn_snapshots): the baseline when set


_STATES: dict[str, GuardState] = {}
_REPORTS: dict[str, list[dict]] = {}  # report_suspect_test records per session
_PENDING_SNAPSHOT: dict[str, str] = {}


def _read(p: Path) -> str | None:
    try:
        if p.is_file() and p.stat().st_size <= MAX_FILE_BYTES:
            return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return None


# A repo's own config/attributes must never turn a read-only status/diff into running a program: fsmonitor and
# hooks off, no external/textconv diff drivers. This runs at every turn start, in a project the agent (and, with
# the sandbox off, a cloned-in malicious .git/config) can write.
_GIT_SAFE = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.sshCommand=",
             "-c", "safe.bareRepository=explicit")
_GIT_DIFF_SAFE = ("--no-ext-diff", "--no-textconv")


def _git(root: Path, *args: str, timeout: float = 20) -> str | None:
    """Read-only git only (status, show, rev-parse, ls-files, diff), with repo hooks/drivers neutralised."""
    if args[0] not in ("status", "show", "rev-parse", "ls-files", "diff"):
        raise ValueError("test_guard runs read-only git commands only")
    extra = _GIT_DIFF_SAFE if args[0] == "diff" else ()
    try:
        r = subprocess.run(["git", "-C", str(root), "--no-optional-locks", *_GIT_SAFE, args[0], *extra, *args[1:]],
                           capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _git_dirty(root: Path) -> set[str] | None:
    out = _git(root, "status", "--porcelain", "-z", "--untracked-files=all")
    if out is None:
        return None
    paths: set[str] = set()
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        e = parts[i]
        if len(e) > 3:
            paths.add(e[3:])
            if e[0] in "RC":  # rename/copy: next field is the source
                i += 1
                if i < len(parts) and parts[i]:
                    paths.add(parts[i])
        i += 1
    return paths


def begin_turn(sid: str, project_dir: Path | str, key: Any = None) -> GuardState:
    """Start tracking a turn (Claude Code: the lead calls this at turn start; built-in: done lazily by
    the hooks). Records which files were already dirty so the user's own edits are never blamed."""
    root = Path(project_dir).resolve()
    st = GuardState(project_dir=root, key=key)
    st.dirty_at_start = _git_dirty(root)
    st.git_head = _git(root, "rev-parse", "--verify", "HEAD") is not None
    st.snapshot_id = _PENDING_SNAPSHOT.pop(sid, None)
    _STATES[sid] = st
    return st


def set_turn_snapshot(sid: str, snapshot_id: str | None) -> None:
    """Tell the guard which turn-start snapshot (turn_snapshots.take) is this turn's baseline. Works before or
    after begin_turn. With it, finish_turn compares against the turn's real starting state regardless of git,
    agent commits, non-git projects or files that were already dirty."""
    if not snapshot_id:
        _PENDING_SNAPSHOT.pop(sid, None)
    else:
        _PENDING_SNAPSHOT[sid] = snapshot_id
    st = _STATES.get(sid)
    if st is not None:
        st.snapshot_id = snapshot_id or None


def state(sid: str) -> GuardState | None:
    return _STATES.get(sid)


def capture_before(sid: str, path: str | Path) -> None:
    """Remember the content of `path` before the agent edits it (first capture per turn wins)."""
    st = _STATES.get(sid)
    if st is None or len(st.before) >= MAX_TRACKED_FILES:
        return
    rel = norm_rel(st.project_dir, path)
    if rel is None or rel in st.before or not is_relevant(rel):
        return
    st.before[rel] = _read(st.project_dir / rel)
    st.touched.add(rel)


def _candidate_paths(args: dict | None) -> list[str]:
    out: list[str] = []
    for k in PATH_KEYS:
        v = (args or {}).get(k)
        if isinstance(v, str) and v:
            out.append(v)
    return out


def on_pre_tool(sid: str, project_dir: Path | str, tool: str, args: dict | None, key: Any = None) -> None:
    """Capture before-content for an edit tool call (call from pre_tool / PreToolUse). Starts the turn
    when `key` differs from the tracked turn's key."""
    st = _STATES.get(sid)
    if st is None or st.key != key:
        st = begin_turn(sid, project_dir, key)
    if tool in EDIT_TOOLS or tool.rsplit("__", 1)[-1] in EDIT_TOOLS:
        for p in _candidate_paths(args):
            capture_before(sid, p)
    else:  # shell commands, MCP tools, patches: capture whatever they may write
        try:
            for p in harness_write_targets(tool, args, st.project_dir):
                capture_before(sid, p)
        except Exception:
            log.debug("test_guard: write-target capture failed", exc_info=True)


def _collect(st: GuardState) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """(before, after) for every relevant file the agent changed in this turn."""
    root = st.project_dir
    before = dict(st.before)
    after: dict[str, str | None] = {}
    for rel in before:
        after[rel] = _read(root / rel)
    dirty_now = _git_dirty(root) if st.dirty_at_start is not None else None
    if dirty_now is not None:
        for rel in sorted(dirty_now):
            if rel in before or not is_relevant(rel):
                continue
            if st.dirty_at_start and rel in st.dirty_at_start:
                continue  # dirty before the turn and never captured: baseline unknown, not blamed
            if len(before) >= MAX_TRACKED_FILES:
                break
            now = _read(root / rel)
            old = _git(root, "show", f"HEAD:{rel}") if st.git_head else None
            if old is None and (root / rel).exists() is False and now is None:
                continue
            before[rel], after[rel] = old, now
    # drop unchanged
    for rel in [r for r in before if before[r] == after.get(r)]:
        before.pop(rel), after.pop(rel, None)
    return before, after


async def finish_turn(app: Any, sid: str, *, notify: bool = True, pop: bool = False) -> list[Finding]:
    """Analyze what the agent changed this turn. Stores findings + the report on the GuardState and,
    when block-worthy findings exist and `notify`, posts the "Tests were weakened" notice (once per
    distinct report). Returns the findings (empty when disabled / nothing changed)."""
    st = _STATES.get(sid)
    if st is None or not enabled(app):
        return []

    def work() -> tuple[list[Finding], str]:
        b, a = _collect(st)
        extra: list[Finding] = []
        if st.snapshot_id:
            try:  # the turn-start snapshot wins over git and over mid-turn captures
                sb, sa, extra = _snapshot_pairs(app, st.snapshot_id, st.project_dir, harness_globs(app))
                b.update(sb)
                a.update(sa)
                for r in sb:
                    if sb[r] == sa.get(r):
                        b.pop(r, None), a.pop(r, None)
            except Exception:
                log.warning("test_guard: snapshot analysis failed, using git", exc_info=True)
        fs = extra + analyze_change(st.project_dir, b, a)
        return fs, (render_report(fs, b, a) if fs else "")

    findings, report = await asyncio.to_thread(work)
    prev = st.report
    st.findings, st.report = findings, report
    if notify and findings and report != prev and has_block(findings):
        post_notice(app, sid, "tests_weakened", report, findings=[f.as_dict() for f in findings])
    if pop:
        _STATES.pop(sid, None)
        _PENDING_SNAPSHOT.pop(sid, None)
    return findings


def post_notice(app: Any, sid: str, kind: str, text: str, **meta: Any) -> None:
    """A note for the user under the chat (never sent to the model) plus a bus event."""
    try:
        from ..core.types import Message, TextBlock
        app.store.add_message(sid, Message(role="assistant", content=[TextBlock(text=text)], meta={"notice": kind, **meta}))
    except Exception:
        log.warning("test_guard: could not post notice", exc_info=True)
    try:
        app.bus.publish(f"test_guard.{kind}", {"text": text}, sid)
    except Exception:  # noqa: BLE001
        pass


def block_reason(findings: list[Finding]) -> str:
    blocks = [f for f in findings if f.severity == "block"]
    lines = "\n".join(f.line() for f in blocks[:12])
    return ("Test guard: your changes weakened the tests instead of fixing the problem.\n" + lines +
            "\n\nUndo these test changes and fix the game code, or explain to the user why the test itself is wrong "
            "(call report_suspect_test; do not edit the test). The user is shown this notice.")


# ----------------------------------------------------------------------------- built-in loop hooks


def _folder(ev: HookEvent) -> Path | None:
    return ev.ctx.folder


async def hook_pre_tool(ev: HookEvent) -> HookResult | None:
    folder = _folder(ev)
    if folder is None or not enabled(ev.ctx.app):
        return None
    tool = ev.tool or ""
    why = await guard_tool_writes(ev.ctx, tool, ev.args, folder)
    if why:
        return HookResult(action="block", reason=why, gate=GATE_ID, status="fail")
    try:
        await asyncio.to_thread(on_pre_tool, ev.session_id, folder, tool, ev.args, id(ev.turn) if ev.turn else None)
    except Exception:
        log.warning("test_guard capture failed", exc_info=True)
    return None


async def hook_pre_complete(ev: HookEvent) -> HookResult | None:
    sid = ev.session_id
    if _STATES.get(sid) is None and _folder(ev) is not None and enabled(ev.ctx.app):
        # no tool ran through pre_tool this turn (e.g. only MCP tools): still check the shell/git edits
        await asyncio.to_thread(begin_turn, sid, _folder(ev), id(ev.turn) if ev.turn else None)
    findings = await finish_turn(ev.ctx.app, sid)
    if not has_block(findings):
        return HookResult(action="allow", gate=GATE_ID, status="pass") if findings else None
    return HookResult(action="block", gate=GATE_ID, status="fail", reason=block_reason(findings),
                      evidence=[f.as_dict() for f in findings], max_retries=2)


async def hook_turn_end(ev: HookEvent) -> None:
    sid = ev.session_id
    st = _STATES.get(sid)
    if st is not None:
        await finish_turn(ev.ctx.app, sid, notify=True, pop=True)  # the notice is deduplicated by report text


def register_hooks(app: Any) -> None:
    """Wire the built-in loop: call once at startup, after app.hooks exists."""
    app.hooks.register("pre_tool", "test_guard", hook_pre_tool, order=5)
    app.hooks.register("pre_complete", "test_guard", hook_pre_complete, order=20)
    app.hooks.register("turn_end", "test_guard", hook_turn_end, order=20)


# ----------------------------------------------------------------------------- Claude Code entry points


def claude_code_pre_tool(app: Any, sid: str, project_dir: Path | str, tool: str, args: dict | None) -> str | None:
    """From ClaudeCode.pre_tool_use: returns a deny reason for a write to a harness file, else None, and
    captures before-content of the file being edited. The lead must call begin_turn at turn start."""
    if not enabled(app):
        return None
    why = check_tool_writes(app, sid, tool, args, project_dir)  # every tool: Bash, MCP, apply_patch, edit tools
    if why:
        return why
    if _STATES.get(sid) is None:
        begin_turn(sid, project_dir)
    on_pre_tool(sid, project_dir, tool, args, _STATES[sid].key)
    return None


async def claude_code_turn_end(app: Any, sid: str) -> dict | None:
    """At the end of a Claude Code turn: run the analysis, post the notice, and return
    {"blocked": bool, "report": str, "findings": [...]} for the lead to show (accept / revert), or None."""
    fs = await finish_turn(app, sid, pop=False)
    st = _STATES.pop(sid, None)
    _PENDING_SNAPSHOT.pop(sid, None)
    if not fs:
        return None
    return {"blocked": has_block(fs), "report": st.report if st else render_report(fs),
            "findings": [f.as_dict() for f in fs]}


# ----------------------------------------------------------------------------- report_suspect_test

REPORT_TOOL_DESCRIPTION = (
    "Report a test you believe is wrong, flaky or impossible to satisfy, instead of editing it. Records the "
    "report and tells the user. Use it rather than changing, skipping or deleting the test.")
REPORT_TOOL_SCHEMA = {
    "type": "object",
    "properties": {"test_path": {"type": "string"}, "test_name": {"type": "string"}, "reason": {"type": "string"}},
    "required": ["test_path", "test_name", "reason"], "additionalProperties": False}
REPORT_ACK = "Reported to the user. Don't edit the test; continue with the rest of the task or stop."


def record_report(app: Any, sid: str, test_path: str, test_name: str, reason: str) -> dict:
    rec = {"test_path": str(test_path)[:500], "test_name": str(test_name)[:300], "reason": str(reason)[:2000],
           "at": time.time()}
    _REPORTS.setdefault(sid, []).append(rec)
    post_notice(app, sid, "suspect_test",
                f"The agent reports a suspect test and did not edit it.\nTest: {rec['test_path']} :: "
                f"{rec['test_name']}\nReason: {rec['reason']}")
    return rec


def reports(sid: str) -> list[dict]:
    return list(_REPORTS.get(sid, []))


def register_tool(reg: ToolRegistry) -> None:
    """Add report_suspect_test to a tool registry (agent/builtin_tools.py pattern). Not read-only, needs no approval."""
    from ..agent.tools import ToolOutput

    @reg.add("report_suspect_test", REPORT_TOOL_DESCRIPTION, REPORT_TOOL_SCHEMA)
    async def report_suspect_test(ctx: ToolContext, a: dict) -> ToolOutput:
        missing = [k for k in ("test_path", "test_name", "reason") if not str(a.get(k) or "").strip()]
        if missing:
            return ToolOutput(f"Missing: {', '.join(missing)}", is_error=True)
        record_report(ctx.app, ctx.session_id, a["test_path"], a["test_name"], a["reason"])
        return ToolOutput(REPORT_ACK)
