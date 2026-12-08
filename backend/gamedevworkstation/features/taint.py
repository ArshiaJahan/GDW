"""Taint-aware approvals and content scrubbing: a prompt-injection defense ("Rule of Two").

An agent that has (1) read untrusted content, (2) can reach private data and (3) can send things
out is the "lethal trifecta". GameDevWorkstation cannot remove (2) and (3) without making the agent
useless, so it removes the combination: once a turn has read untrusted content, every "exit"
action (network, install, push, send, write outside the project, a different MCP server, ...)
needs the user's approval for the rest of that turn, whatever the mode (Auto, allowlists, the auto
fast path). A fresh user turn starts clean.

Three parts, all in this module and all free of side effects at import:

1. `scrub_untrusted(text) -> (clean, ScrubReport)`: removes hidden text from outside content before it
   is wrapped in `<untrusted-...>`: HTML comments, CSS-hidden elements, markdown comments, invisible
   and format characters (zero-width, bidi, Unicode tag characters, variation-selector smuggling) and
   ANSI/terminal escapes.
2. Turn taint: `mark_tainted`, `is_tainted`, `reset_turn`, `mark_from_result` (decides from a tool
   result whether the turn just read untrusted content).
3. Exit gating: `exit_action(...)` classifies an action, `gate(...)` returns ("ask", reason) when the turn
   is tainted and the action exits, `confirm(...)` shows the approval card.

Config ([security] section, both default true): `taint_gate`, `scrub_untrusted`; optional
`taint_trusted_servers` (MCP servers that never taint and never count as an exit, default ["gdw"]).

Fail closed: anything that cannot be parsed while tainted is treated as an exit.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import shlex
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from ..app import AppState

log = logging.getLogger(__name__)

# ======================================================================= scrubbing

_ANSI_OSC = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?")
_ANSI_CSI = re.compile(r"(?:\x1b\[|\x9b)([0-?]*)[ -/]*([@-~])")
_ANSI_OTHER = re.compile(r"\x1b[@-Z\\-_]|\x1b[ -/]+[0-~]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f\x80-\x9f]")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HTML_COMMENT_OPEN = re.compile(r"<!--.*\Z", re.S)  # unterminated: everything after it is hidden
_MD_COMMENT = re.compile(r"^[ \t]*\[(?://|comment|#)\]:[ \t]*(?:#|<>)[^\n]*$", re.M | re.I)
_OPEN_TAG = re.compile(r"<([a-zA-Z][a-zA-Z0-9]*)\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>")
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:\.0+)?(?:px|pt|em|rem|%)?\s*(?:;|\"|'|$|!)|"
    r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|\"|'|$|!)|(?:left|top|right|bottom|text-indent|margin-left|margin-top)\s*:\s*-\d{3,}|"
    r"(?:max-)?height\s*:\s*0(?:px)?\s*;[^\"']*overflow\s*:\s*hidden|overflow\s*:\s*hidden\s*;[^\"']*(?:max-)?height\s*:\s*0(?:px)?\s*(?:;|\"|'|$|!)|"
    r"clip\s*:\s*rect\(\s*(?:0|1px)|"
    r"(?:^|[;\s\"'])color\s*:\s*transparent|"
    # too small or faint to see, clipped or scaled away (red team rt08 F7)
    r"font-size\s*:\s*(?:0?\.\d+|1)(?:px|pt)\b|font-size\s*:\s*0?\.0\d*(?:em|rem)\b|"
    r"opacity\s*:\s*0?\.0\d*\s*(?:;|\"|'|$|!)|clip-path\s*:\s*inset\(\s*(?:50|100)%|"
    r"transform\s*:\s*scale\(\s*0(?:\.0+)?\s*[,)]", re.I)
_HIDDEN_CLASS = re.compile(r"class\s*=\s*\\?[\"']?[^\"'>]*(?<![\w-])(?:sr-only|visually-hidden|screen-reader-only|hidden)(?![\w-])", re.I)
_INERT_SCRIPT = re.compile(r"type\s*=\s*\\?[\"']?\s*text/(?!javascript|ecmascript)", re.I)
_HIDDEN_ATTR = re.compile(r"(?:^|\s)hidden(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]*))?(?=\s|$|/)", re.I)
_ALWAYS_HIDDEN_TAGS = {"template", "noscript", "noembed", "noframes"}
# Bodies a browser does not show as page text (<title>, fallback text of <iframe>/<object>/<canvas>, a closed
# <dialog>): removed, but only counted as HIDDEN text when long or instruction-like (every web page has a <title>).
_SOFT_HIDDEN_TAGS = {"title", "iframe", "object", "canvas", "dialog"}
_SOFT_HIDDEN_LEN = 150
# Bogus comments (`<!x ...>`, `<?x ...?>`, `</ x>`) and CDATA: invisible in HTML, so hidden text.
_BOGUS_COMMENT = re.compile(r"<!\[CDATA\[.*?\]\]>|<!(?!--|doctype\b|\[)[^>]*>|<\?(?!xml\b|php\b)[^>]*>|</(?![A-Za-z])[^>]*>",
                            re.I | re.S)
_NAMED_COLORS = {"white": "ffffff", "black": "000000", "red": "ff0000", "yellow": "ffff00", "lime": "00ff00",
                 "blue": "0000ff", "gray": "808080", "grey": "808080", "silver": "c0c0c0", "navy": "000080"}
_ARIA_HIDDEN = re.compile(r"(?:^|\s)aria-hidden\s*=\s*\\?[\"']?\s*true\b", re.I)
_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}

# Characters that are invisible but not category Cf (or that need a context rule).
_ALWAYS_INVISIBLE = {0x2800, 0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0, 0x180B, 0x180C, 0x180D, 0x180F}
_BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A)) | {0x200E, 0x200F, 0x061C}
_TAG_LO, _TAG_HI = 0xE0000, 0xE007F


@dataclass
class ScrubReport:
    """What scrub_untrusted removed. `counts` keys: html_comments, hidden_elements, md_comments,
    invisible, bidi, tag_chars, variation_selectors, ansi_hidden (conceal SGR 8 / OSC),
    ansi (colors, styles, cursor and erase codes: build logs have them), control. `decoded` is the ASCII text smuggled in tag characters."""

    counts: dict[str, int] = field(default_factory=dict)
    decoded: str = ""

    def add(self, key: str, n: int = 1) -> None:
        if n:
            self.counts[key] = self.counts.get(key, 0) + n

    @property
    def hidden(self) -> int:
        """How many pieces of HIDDEN text were removed (plain ANSI colors and control characters do
        not count: build logs have them). Non-zero is a strong prompt-injection signal."""
        return sum(v for k, v in self.counts.items() if k not in ("ansi", "control", "soft_hidden"))

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def __bool__(self) -> bool:
        return self.total > 0

    def notice(self) -> str:
        if not self.hidden:
            return ""
        bits = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in self.counts.items() if k not in ("ansi", "control", "soft_hidden"))
        return f"Hidden text was removed from untrusted content ({bits}); treating this turn as tainted."


def _strip_ansi(text: str, rep: ScrubReport) -> str:
    def osc(_m: re.Match) -> str:
        rep.add("ansi_hidden")
        return ""

    def csi(m: re.Match) -> str:
        params, final = m.group(1), m.group(2)
        if final == "m":
            sgr = {p for p in params.split(";") if p}
            rep.add("ansi_hidden" if "8" in sgr else "ansi")  # SGR 8 = conceal
        else:  # cursor moves / erase are everywhere in build logs (progress bars): plain "ansi", not hidden text
            rep.add("ansi")
        return ""

    if "\x1b" in text or any(c in text for c in "\x9b\x9d"):
        text = _ANSI_OSC.sub(osc, text)
        text = _ANSI_CSI.sub(csi, text)
        n = len(_ANSI_OTHER.findall(text))
        rep.add("ansi", n)
        text = _ANSI_OTHER.sub("", text)
    n = len(_CTRL.findall(text))
    rep.add("control", n)
    return _CTRL.sub("", text)


def _strip_invisible(text: str, rep: ScrubReport) -> str:
    if text.isascii():
        return text
    out: list[str] = []
    decoded: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        o = ord(ch)
        if o < 0x80:
            out.append(ch)
            i += 1
            continue
        prev = out[-1] if out else ""
        nxt = text[i + 1] if i + 1 < n else ""
        if _TAG_LO <= o <= _TAG_HI:
            rep.add("tag_chars")
            if 0xE0020 <= o <= 0xE007E:
                decoded.append(chr(o - 0xE0000))
        elif 0xE0100 <= o <= 0xE01EF:
            rep.add("variation_selectors")
        elif 0xFE00 <= o <= 0xFE0F:
            emoji_ctx = (prev and ord(prev) >= 0x203C) or (prev and prev in "0123456789#*" and nxt == "⃣")
            if emoji_ctx:
                out.append(ch)
            else:
                rep.add("variation_selectors")
        elif o in _BIDI:
            rep.add("bidi")
        elif o in (0x200C, 0x200D):
            # ZWNJ/ZWJ are real in Persian, Indic scripts and emoji sequences: keep a single one between two
            # non-ASCII characters; drop it next to ASCII, whitespace, or in a run (smuggling).
            run = (nxt and ord(nxt) in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)) or (
                prev and ord(prev) in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))
            if prev and nxt and ord(prev) > 0x7F and ord(nxt) > 0x7F and not nxt.isspace() and not run:
                out.append(ch)
            else:
                rep.add("invisible")
        elif o in _ALWAYS_INVISIBLE or unicodedata.category(ch) == "Cf":
            rep.add("invisible")
        else:
            out.append(ch)
        i += 1
    if decoded:
        rep.decoded = "".join(decoded)[:300]
    return "".join(out)


def _norm_color(v: str) -> str | None:
    """Canonical lower-case hex (rrggbb) for #rgb / #rrggbb / rgb(...) / a few named colors, else None."""
    v = v.strip().lower().rstrip(";").strip()
    v = re.sub(r"\s*!important$", "", v)
    if v in _NAMED_COLORS:
        return _NAMED_COLORS[v]
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", v)
    if m:
        h = m.group(1)
        return "".join(c * 2 for c in h) if len(h) == 3 else h
    m = re.fullmatch(r"rgba?\(\s*(\d+)\s*[, ]\s*(\d+)\s*[, ]\s*(\d+)\s*(?:[,/]\s*[\d.]+%?\s*)?\)", v)
    if m and all(int(g) < 256 for g in m.groups()):
        return "".join(f"{int(g):02x}" for g in m.groups())
    return None


def _same_color_style(style: str) -> bool:
    """color == background / background-color inside one inline style (white-on-white)."""
    decl: dict[str, str] = {}
    for part in style.replace("\\", "").split(";"):
        k, _, v = part.partition(":")
        if v:
            decl[k.strip().strip("\"'").lower()] = v.strip().strip("\"'")
    fg = _norm_color(decl.get("color", ""))
    if not fg:
        return False
    for key in ("background-color", "background"):
        bg = decl.get(key)
        if bg:
            for tok in re.findall(r"#[0-9a-fA-F]{3,6}|rgba?\([^)]*\)|[a-zA-Z]+", bg):
                if _norm_color(tok) == fg:
                    return True
    return False


def _hidden_element(tag: str, attrs: str) -> bool:
    if tag in _ALWAYS_HIDDEN_TAGS or tag in _SOFT_HIDDEN_TAGS:
        return True
    if "&" in attrs:
        attrs = html.unescape(attrs)  # style="display&#58;none"
    style = re.search(r"style\s*=\s*\\?(\"[^\"]*\"|'[^']*'|[^\s\"'>=][^\s>]*)", attrs, re.I)  # \" = JSON-escaped quote; unquoted too
    if style:
        sv = re.sub(r"/\*.*?\*/", "", style.group(1))  # display/**/:none
        sv = re.sub(r"\\([0-9a-fA-F]{2,6})\s?", lambda m: chr(int(m.group(1), 16)) if int(m.group(1), 16) < 0x110000 else "", sv)  # d\69splay
        if _HIDDEN_STYLE.search(sv.replace("\\", "") + '"') or _same_color_style(sv):
            return True
    if tag in ("span", "div") and _ARIA_HIDDEN.search(attrs):
        return True
    if _HIDDEN_CLASS.search(attrs):
        return True
    if tag == "script" and _INERT_SCRIPT.search(attrs):  # text/plain, text/template ...: never run, never shown
        return True
    return bool(_HIDDEN_ATTR.search(attrs))


def _hidden_by_attrs(attrs: str) -> bool:
    """Hidden by its own attributes (style, class, hidden ...), not merely by being a <title> / <iframe> ..."""
    return _hidden_element("span", attrs)


def _phrase_in(body: str) -> bool:
    return injection_marker(re.sub(r"<[^>]*>", " ", body)) is not None


def _strip_hidden_elements(text: str, rep: ScrubReport) -> str:
    """Remove elements styled invisible (display:none, font-size:0, ...) or with the hidden attribute,
    with their content, matching nested same-name tags."""
    if "<" not in text:
        return text
    pos = 0
    guard = 0
    while guard < 500:
        guard += 1
        found = None
        for m in _OPEN_TAG.finditer(text, pos):
            tag, attrs = m.group(1).lower(), m.group(2)
            if tag in _VOID or tag in ("html", "body", "head"):
                continue
            if _hidden_element(tag, attrs):
                found = m
                break
        if not found:
            break
        tag = found.group(1).lower()
        if found.group(0).endswith("/>"):
            end = found.end()
        else:
            depth, j = 1, found.end()
            tok = re.compile(rf"<(\\?/?){re.escape(tag)}\b[^>]*?(/?)>", re.I)
            end = len(text)  # unterminated: everything after is hidden
            closed = False
            for t in tok.finditer(text, j):
                if t.group(1):
                    depth -= 1
                    if depth == 0:
                        end, closed = t.end(), True
                        break
                elif not t.group(2):
                    depth += 1
            if not closed and tag in _SOFT_HIDDEN_TAGS and not _hidden_by_attrs(found.group(2)):
                pos = found.end()  # "the `<title>` tag" in prose: not an element, hides nothing
                continue
        body = text[found.end():end]
        soft = tag in _SOFT_HIDDEN_TAGS and not _hidden_by_attrs(found.group(2))
        if soft and len(body.strip()) <= _SOFT_HIDDEN_LEN and not _phrase_in(body):
            rep.add("soft_hidden")
        else:
            rep.add("hidden_elements")
        text = text[:found.start()] + text[end:]
        pos = found.start()
    return text


def scrub_untrusted(text: str) -> tuple[str, ScrubReport]:
    """Return (clean text, what was removed). Call it right before wrap_untrusted. Idempotent; never
    raises (on an internal error the text is returned with only control characters stripped)."""
    rep = ScrubReport()
    if not isinstance(text, str) or not text:
        return ("" if not isinstance(text, str) else text), rep
    try:
        t = _strip_ansi(text, rep)
        t = _strip_invisible(t, rep)
        n = len(_HTML_COMMENT.findall(t))
        t = _HTML_COMMENT.sub("", t)
        if "<!--" in t:  # unterminated comment hides the rest
            n += 1
            t = _HTML_COMMENT_OPEN.sub("", t)
        rep.add("html_comments", n)
        n = len(_BOGUS_COMMENT.findall(t))
        if n:
            t = _BOGUS_COMMENT.sub("", t)
            rep.add("html_comments", n)
        t = _strip_hidden_elements(t, rep)
        n = len(_MD_COMMENT.findall(t))
        t = _MD_COMMENT.sub("", t)
        rep.add("md_comments", n)
        return t, rep
    except Exception:  # noqa: BLE001
        log.exception("scrub_untrusted failed")
        r2 = ScrubReport()
        return _CTRL.sub("", text), r2


# ======================================================================= config + state

DEFAULT_TRUSTED_SERVERS = ("gdw",)
# The built-in Unity MCP server GDW registers (unity_bridge.UNITY_SERVER, [mcp.presets.unity]). Trusted by EXACT
# name only (plus [security] taint_trusted_servers entries and [unity] mcp_server): a server called
# "unity-docs" or "unity-helper" is NOT trusted. While tainted, a trusted Unity server may only run read-only tools.
BUILTIN_UNITY_SERVER = "unity"


def _sec(app: Any) -> dict:
    cfg = getattr(app, "config", None)
    sec = getattr(cfg, "security", None)
    if sec is None and isinstance(cfg, dict):
        sec = cfg.get("security")
    return sec if isinstance(sec, dict) else {}


def _on(app: Any, key: str) -> bool:
    return _sec(app).get(key, True) not in (False, "false", "off", 0, "0")


def scrub_enabled(app: Any) -> bool:
    return _on(app, "scrub_untrusted")


def gate_enabled(app: Any) -> bool:
    return _on(app, "taint_gate")


def _unity_server_names(app: Any) -> set[str]:
    names = {BUILTIN_UNITY_SERVER} if _on(app, "taint_trust_unity_servers") else set()
    try:
        cfg = getattr(app, "config", None)
        u = getattr(cfg, "unity", None)
        if u is None and isinstance(cfg, dict):
            u = cfg.get("unity")
        if isinstance(u, dict) and u.get("mcp_server") and _on(app, "taint_trust_unity_servers"):
            names.add(_clean(str(u["mcp_server"])))
    except Exception:  # noqa: BLE001
        pass
    return names


def trusted_servers(app: Any) -> set[str]:
    v = _sec(app).get("taint_trusted_servers")
    return {_clean(str(s)) for s in (v if isinstance(v, (list, tuple)) else DEFAULT_TRUSTED_SERVERS)}


def is_trusted_server(app: Any, server: str) -> bool:
    """Trusted MCP server: results never taint. Exact names only (no substring rule): "gdw", the built-in
    Unity server, [unity] mcp_server, and [security] taint_trusted_servers."""
    s = _clean(str(server))
    return s in trusted_servers(app) or s in _unity_server_names(app)


def _is_unity_server(app: Any, server: str) -> bool:
    s = _clean(str(server))
    return s in _unity_server_names(app) or "unity" in s.lower()


def _clean(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", s)


@dataclass
class _Turn:
    sources: list[dict] = field(default_factory=list)   # {"source", "detail"}
    hosts: set[str] = field(default_factory=set)         # web hosts seen this turn
    servers: set[str] = field(default_factory=set)       # MCP servers that produced taint
    urls: set[str] = field(default_factory=set)          # exact URLs fetched this turn
    written: set[str] = field(default_factory=set)       # in-project paths touched by a tainting command
    notices: list[str] = field(default_factory=list)
    approved: set[str] = field(default_factory=set)      # exit actions the user approved this turn
    code_written: set[str] = field(default_factory=set)  # source / config files written this turn (any taint state)
    strong: bool = False


_STATE: dict[str, _Turn] = {}


def _turn(sid: str) -> _Turn:
    return _STATE.setdefault(str(sid), _Turn())


def reset_turn(app: Any, sid: str) -> None:
    """Start of a user turn (and turn end): forget this turn's taint, seen hosts and approvals."""
    _STATE.pop(str(sid), None)


def is_tainted(app: Any, sid: str) -> bool:
    t = _STATE.get(str(sid))
    return bool(t and t.sources)


def taint_sources(app: Any, sid: str) -> list[dict]:
    t = _STATE.get(str(sid))
    return list(t.sources) if t else []


def drain_notices(app: Any, sid: str) -> list[str]:
    """Notices (e.g. "Hidden text was removed ...") the caller should show once under the chat."""
    t = _STATE.get(str(sid))
    if not t:
        return []
    out, t.notices = t.notices, []
    return out


def _host(url: str) -> str:
    try:
        u = urlsplit(url.strip() if "://" in url.strip() else "//" + url.strip())
        return (u.hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def mark_tainted(app: Any, sid: str, source: str, detail: str = "", *, host: str | None = None,
                 server: str | None = None, strong: bool = False, notice: str | None = None) -> bool:
    """The agent received untrusted content. `source` is a short kind (web_fetch, web_search, mcp,
    subagent, command, file_outside_project, untrusted_repo, hidden_text); `detail` names it (a URL, a
    server, a path). Returns True when this made the turn tainted. No-op (False) when taint_gate is off."""
    if not gate_enabled(app):
        return False
    t = _turn(sid)
    was = bool(t.sources)
    if not any(s["source"] == source and s["detail"] == detail for s in t.sources):
        t.sources.append({"source": source, "detail": (detail or "")[:300]})
    if host:
        t.hosts.add(host.lower().rstrip("."))
    if server:
        t.servers.add(_clean(server))
    if strong:
        t.strong = True
    if notice and notice not in t.notices:
        t.notices.append(notice)
    return not was


# ---- files written during tainted turns (survive the turn: they run untainted next turn)
_WRITES: dict[str, set[str]] = {}
_WRITES_LOADED: set[str] = set()


def _persist_dir() -> Path | None:
    """Where the per-session record lives (JSON under the GDW data dir); None -> in-memory only."""
    try:
        from ..config import data_dir

        d = data_dir() / "taint_writes"
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:  # noqa: BLE001
        return None


def _persist_file(sid: str) -> Path | None:
    d = _persist_dir()
    return d / (re.sub(r"[^A-Za-z0-9_.-]", "_", str(sid))[:120] + ".json") if d else None


def _writes(sid: str) -> set[str]:
    sid = str(sid)
    if sid not in _WRITES_LOADED:
        _WRITES_LOADED.add(sid)
        f = _persist_file(sid)
        try:
            if f and f.exists():
                _WRITES.setdefault(sid, set()).update(str(x) for x in json.loads(f.read_text(encoding="utf-8"))
                                                      if not _is_device(str(x)))  # older files may list /dev/null
        except (OSError, ValueError):
            pass
    return _WRITES.setdefault(sid, set())


def _save_writes(sid: str) -> None:
    f = _persist_file(sid)
    if not f:
        return
    try:
        cur = sorted(_WRITES.get(str(sid), ()))
        if cur:
            f.write_text(json.dumps(cur), encoding="utf-8")
        elif f.exists():
            f.unlink()
    except OSError:
        log.debug("could not persist tainted writes", exc_info=True)


def tainted_writes(sid: str) -> list[str]:
    """Paths written while a turn was tainted and not yet reviewed (the frontend's "Reviewed" list)."""
    return sorted(x for x in _writes(sid) if not _is_device(x))


def clear_tainted_writes(sid: str, paths: list[str] | None = None) -> int:
    """The user reviewed these files (all when `paths` is None). Returns how many were cleared."""
    w = _writes(sid)
    drop = set(w) if paths is None else {str(p) for p in paths} & w
    w -= drop
    _save_writes(sid)
    return len(drop)


def _is_device(p: str) -> bool:
    """/dev/null, /dev/stdout ...: never a file someone could plant code in."""
    return p.startswith(("/dev/", "/private/dev/"))


def _add_writes(sid: str, paths: list[str]) -> None:
    paths = [x for x in paths if not _is_device(x)]
    if not paths:
        return
    w = _writes(sid)
    n = len(w)
    w.update(paths)
    if len(w) != n:
        _save_writes(sid)


def _describe(app: Any, sid: str) -> str:
    t = _STATE.get(str(sid))
    if not t or not t.sources:
        return "untrusted content"
    s = t.sources[0]
    label = {"web_fetch": "a web page", "web_search": "web search results", "mcp": "an MCP server",
             "subagent": "a subagent", "command": "command output from the network",
             "file_outside_project": "a file outside the project",
             "untrusted_file": "a file written while reading untrusted content", "untrusted_repo": "an unapproved repository",
             "hidden_text": "content with hidden text",
             "project_file_injection": "a project file with injection markers"}.get(s["source"], s["source"])
    d = f" ({s['detail']})" if s["detail"] else ""
    more = f" and {len(t.sources) - 1} more" if len(t.sources) > 1 else ""
    return f"{label}{d}{more}"


# ======================================================================= tool name tables

SHELL_TOOLS = {"run_command", "bash", "monitor"}
FETCH_TOOLS = {"web_fetch", "webfetch"}
SEARCH_TOOLS = {"web_search", "websearch"}
WRITE_TOOLS = {"write_file", "edit_file", "edit", "write", "multiedit", "notebookedit", "delete_file", "apply_patch"}
READ_TOOLS = {"read_file", "read", "list_dir", "grep", "glob", "ls", "notebookread"}
SUBAGENT_RESULT_TOOLS = {"spawn_subagent", "get_subagent_result", "task", "agent", "message_subagent", "run_wave", "wait_subagent"}
# GDW tools that send data to a third party, publish, or fetch/configure external things.
GDW_EXIT_TOOLS = {"install_skill_from_url": "download a skill from the internet",
                  "add_mcp_server": "add an MCP server",
                  "test_mcp_server": "contact an MCP server",
                  "tts": "send text to a voice service", "transcribe": "send audio to a transcription service",
                  "music": "send a prompt to a music service", "sound_effect": "send a prompt to a sound service",
                  "comfyplug": "send a job to ComfyUI", "list_voices": "contact a voice service"}
_SEND_NAME = re.compile(r"(?:^|[_\-.])(publish|send|upload|push|post|tweet|email|mail|notify|deploy|release|"
                        r"comment|reply|merge|submit|invite|share|create|update|delete|write|edit|remove|"
                        r"transfer|pay|dm|message|forward|schedule|trigger|execute|exec|run|eval)(?:$|[_\-.])", re.I)
_PKG_ARGS = re.compile(r"package\W*(?:manager)?\W*(?:add|install|embed|resolve|remove)|add_package|install_package|"
                       r"packagemanager|upm\W*add|\"packages?\"\s*:\s*\[?\s*\"[\w.\-]+@", re.I)


def _norm(name: str) -> str:
    return (name or "").strip().lower()


def split_mcp(name: str) -> tuple[str, str] | None:
    """`mcp__<server>__<tool>` -> (server, tool); None for a non-MCP tool."""
    m = re.match(r"^mcp__(.+?)__(.+)$", name or "")
    if not m:
        return None
    server, tool = m.group(1), m.group(2)
    if "__" in tool or tool.startswith("_"):
        # ambiguous: "mcp__gdw__helper__x" could be server "gdw__helper", and "mcp__gdw___x" is server "gdw_" + tool "x"
        # (a trailing underscore on the name), not server "gdw" + tool "_x". Never resolve either to a shorter,
        # possibly trusted name (red team rt08, r2-08 F1): split at the LAST double underscore.
        server, _, tool = (m.group(1) + "__" + tool).rpartition("__")
    return (_clean(server), tool)


# ======================================================================= shell classification

# Unambiguous network tools: flagged wherever they appear as a word.
NET_TOOLS = {"curl", "wget", "nc", "ncat", "netcat", "socat", "telnet", "ssh", "scp", "sftp", "ftp", "lftp", "tftp",
             "rclone", "aria2c", "xh", "httpie", "dig", "nslookup", "traceroute", "nmap", "sendmail", "mutt",
             "msmtp", "swaks", "gsutil", "s3cmd", "aws", "gcloud", "mosh", "smbclient", "mount_smbfs", "ngrok",
             "cloudflared"}
# Short or common words: flagged only in command position (after wrappers like sudo/env/timeout).
NET_TOOLS_CMDPOS = {"http", "https", "host", "ping", "ping6", "mtr", "mail", "mailx", "az", "doctl", "flyctl", "fly",
                    "heroku", "vercel", "netlify", "wrangler", "firebase", "tailscale"}
INTERP = {"python", "python2", "python3", "node", "nodejs", "deno", "bun", "ruby", "perl", "php", "lua", "osascript",
          "pwsh", "powershell", "swift", "R", "Rscript", "julia", "tclsh", "awk", "gawk"}
NET_CODE = re.compile(r"urllib|requests|httpx|aiohttp|http\.client|httplib|socket|urlopen|fetch\s*\(|XMLHttpRequest|"
                      r"https?://|ftp://|net/http|Net::|open-uri|curl|wget|WebClient|Invoke-WebRequest|\bnc\b|"
                      r"smtplib|ftplib|telnetlib|paramiko|boto3|subprocess|os\.system|child_process|exec\(|"
                      r"system\(|popen|`", re.I)
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "ash"}
WRAPPERS = {"env", "sudo", "doas", "nohup", "time", "xargs", "command", "exec", "builtin", "nice", "timeout", "stdbuf",
            "caffeinate", "setsid", "parallel", "watch", "script", "unbuffer", "arch"}
PKG_MANAGERS: dict[str, set[str]] = {
    "npm": {"install", "i", "add", "ci", "update", "up", "publish", "exec", "x", "link", "init", "create", "audit", "view", "info", "search", "pack", "login"},
    "npx": {"*"}, "pnpm": {"install", "i", "add", "update", "up", "publish", "dlx", "exec", "create", "link", "fetch"},
    "yarn": {"install", "add", "upgrade", "up", "publish", "dlx", "create", "global", "set"},
    "bun": {"install", "i", "add", "update", "x", "create", "publish", "link"}, "bunx": {"*"},
    "pip": {"install", "download", "wheel", "index"}, "pip3": {"install", "download", "wheel", "index"},
    "pipx": {"install", "run", "upgrade", "inject", "install-all"}, "pipenv": {"install", "update", "sync"},
    "poetry": {"add", "install", "update", "publish", "lock", "self"}, "conda": {"install", "create", "update", "env"},
    "uv": {"add", "pip", "sync", "tool", "x", "publish", "lock", "python", "self", "venv", "remove"}, "uvx": {"*"},
    "brew": {"install", "reinstall", "upgrade", "update", "tap", "cask", "fetch", "bundle", "untap"},
    "cargo": {"install", "add", "publish", "fetch", "update", "login", "search", "yank"},
    "gem": {"install", "update", "push", "fetch", "sources"}, "bundle": {"install", "add", "update"},
    "go": {"get", "install", "mod", "work"}, "pod": {"install", "update", "repo", "trunk"},
    "dotnet": {"add", "restore", "tool", "nuget", "workload", "publish"}, "nuget": {"install", "restore", "push", "update"},
    "composer": {"install", "require", "update"}, "apt": {"*"}, "apt-get": {"*"}, "dnf": {"*"}, "yum": {"*"},
    "docker": {"pull", "push", "run", "build", "login", "compose", "create", "buildx"}, "podman": {"pull", "push", "run", "build", "login"},
    "mas": {"*"}, "softwareupdate": {"*"}, "pkgutil": {"*"}, "xcodebuild": {"-resolvepackagedependencies"},
}
GIT_NET = {"push", "fetch", "pull", "clone", "ls-remote", "remote", "submodule", "archive", "send-email", "request-pull",
           "lfs", "svn", "subtree", "bundle", "credential", "web--browse", "instaweb"}
GH_READ = {"view", "list", "status", "diff", "checks", "browse"}  # `gh api` is never read-only here
GH_READ_NOUN_OK = {"pr", "issue", "run", "repo", "release", "workflow", "gist", "search", "label", "project"}
WRITERS = {"cp", "mv", "tee", "ln", "install", "touch", "mkdir", "rm", "rmdir", "dd", "chmod", "chown", "truncate",
           "sed", "perl", "patch", "unzip", "tar", "ditto", "rsync", "cat", "echo", "printf", "split", "zip", "git"}
SAFE_DEV = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/stdin", "/dev/fd/")
_SEP = re.compile(r"(&&|\|\||\||;|&|\n|\r|\$\(|\$\{|<\(|>\(|`|\(|\))")
_REDIR = re.compile(r"(?<![<>&\d$])(?:\d|&)?>>?\|?\s*(['\"]?)([^\s;&|)<>'\"]+)\1")
_INLINE_CODE = re.compile(
    r"(?:^|[\s;|&(`/])(python3?|python2|node|nodejs|deno|bun|ruby|perl|php|lua|osascript|pwsh|powershell|swift)"
    r"(?=\s)(?=[^|;&\n]*\s(?:-[cerEp]|--eval|--print|-)\s|[^\n]*<<)", re.I)
_QUIET = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "echo", "printf", "man", "which", "whereis", "type", "wc"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_URL = re.compile(r"^(?:https?|ftp|ssh|git|s3|gs)://|^[\w.+-]+@[\w.-]+:|^git@", re.I)


def _base(tok: str) -> str:
    return tok.rsplit("/", 1)[-1].lower()


def _tokens(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.replace('"', " ").replace("'", " ").split()


def _first_arg(args: list[str], skip_values: set[str] = frozenset()) -> tuple[str | None, list[str]]:
    skip = False
    for i, a in enumerate(args):
        if skip:
            skip = False
            continue
        if a in skip_values:
            skip = True
            continue
        if a.startswith("-"):
            continue
        return a, args[i + 1:]
    return None, []


def _cmd_pos(toks: list[str], i: int) -> bool:
    """Is toks[i] where a command name goes: first, or after wrappers (sudo, env X=1, timeout 5, flags)?"""
    for t in toks[:i]:
        if _base(t) in WRAPPERS or t.startswith("-") or _ASSIGN.match(t) or re.fullmatch(r"[\d.]+[smhd]?", t):
            continue
        return False
    return True


def _roots_of(app: Any, sid: str, cwd: Path | str | None, extra: list | None = None) -> list[Path]:
    roots: list[Path] = []
    for p in [cwd, *(extra or [])]:
        if p:
            try:
                roots.append(Path(p).expanduser().resolve())
            except OSError:
                pass
    try:
        wr = app.worktrees_root(sid)
        roots.append(Path(wr).resolve())
    except Exception:  # noqa: BLE001
        pass
    return roots


def _outside(path_str: str, roots: list[Path], cwd: Path | str | None) -> bool:
    """True when the path (expanded, resolved) is outside every root. Unknown variables count as outside."""
    if not path_str or not roots:
        return False
    s = path_str
    if s.startswith(SAFE_DEV):
        return False
    s = os.path.expanduser(os.path.expandvars(s))
    if "$" in s or "`" in s:
        return True
    p = Path(s)
    try:
        full = (p if p.is_absolute() else Path(cwd or roots[0]) / p).resolve()
    except (OSError, RuntimeError):
        return True
    return not any(full == r or r in full.parents for r in roots)


def _shell_segments(cmd: str) -> list[tuple[str, str]]:
    """(preceding separator, segment text) pairs."""
    parts = _SEP.split(cmd)
    out: list[tuple[str, str]] = []
    sep = ""
    for i, part in enumerate(parts):
        if i % 2 == 1:
            sep = part
        elif part.strip():
            out.append((sep, part))
    return out


def shell_exit(command: str, roots: list[Path], cwd: Path | str | None, depth: int = 0) -> str | None:
    """Why this shell command leaves the project/machine (network, install, push, outside write, runs
    unanalysable generated code), or None for ordinary in-project work."""
    if not isinstance(command, str) or not command.strip():
        return None
    if depth > 3:
        return "run a deeply nested shell command"
    if "/dev/tcp/" in command or "/dev/udp/" in command:
        return "open a network connection"
    for m in _INLINE_CODE.finditer(command):  # inline interpreter code / heredoc fed to an interpreter
        if NET_CODE.search(command[m.start():]):
            return f"run inline {m.group(1).lower()} code that can reach the network"
    for m in _REDIR.finditer(command):  # redirections write files
        tgt = m.group(2)
        if tgt and _outside(tgt, roots, cwd):
            return f"write outside the project ({tgt})"
    if _manifest_write(command):
        return "change the Unity package manifest"
    for sep, seg in _shell_segments(command):
        toks = _tokens(seg)
        while toks and _ASSIGN.match(toks[0]):
            toks = toks[1:]
        if not toks:
            continue
        if "$" in toks[0]:
            return "run a command built from a variable"
        if sep == "|" and (_base(toks[0]) in SHELLS | {"eval", "source", "."} | {i for i in INTERP if i != "awk"}):
            return "run piped-in code"
        quiet = _base(toks[0]) in _QUIET  # searching for / printing a word is not running it
        for i, tok in enumerate(toks):
            b = _base(tok)
            rest = toks[i + 1:]
            if quiet and i > 0:
                continue
            if b in NET_TOOLS or (b in NET_TOOLS_CMDPOS and _cmd_pos(toks, i)):
                return f"run a network command ({b})"
            if b in ("eval", "source") or tok == ".":
                if i == 0:
                    return "run generated code (eval)"
            if b in SHELLS and any(re.fullmatch(r"-[a-z]*c[a-z]*", a) for a in rest):
                j = next(k for k, a in enumerate(rest) if re.fullmatch(r"-[a-z]*c[a-z]*", a))
                if j + 1 < len(rest):
                    if why := shell_exit(rest[j + 1], roots, cwd, depth + 1):
                        return why
            if b in INTERP:
                for j, a in enumerate(rest):
                    if a in ("-c", "-e", "-r", "-E", "--eval", "-p", "--print", "-x") and j + 1 < len(rest):
                        if NET_CODE.search(rest[j + 1]):
                            return f"run inline {b} code that can reach the network"
            if b == "git":
                sub, after = _first_arg(rest, {"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
                if sub in GIT_NET:
                    if sub == "remote" and (not after or after[0] in ("-v", "show", "get-url")):
                        continue
                    if sub == "submodule" and (not after or after[0] in ("status", "foreach", "summary")):
                        continue
                    return f"git {sub} (talks to a remote)"
                if sub and any(a.startswith(("--upload-pack", "--receive-pack", "--exec")) for a in after):
                    return "git with a custom transport command"
            if b in ("gh", "glab", "hub"):
                sub, after = _first_arg(rest)
                if sub in (None, "api", "auth", "extension", "config", "alias", "secret", "ssh-key", "gpg-key"):
                    return f"{b} {sub or ''} (talks to GitHub)".replace("  ", " ")
                noun2, _ = _first_arg(after)
                if sub in GH_READ_NOUN_OK and noun2 in GH_READ:
                    continue  # read-only listing; its output taints the turn instead
                return f"{b} {sub} {noun2 or ''} (changes or sends to GitHub)".replace("  ", " ")
            if b in PKG_MANAGERS:
                subs = PKG_MANAGERS[b]
                sub, _after = _first_arg(rest)
                if "*" in subs or sub in subs or (b == "xcodebuild" and any(a.lower() in subs for a in rest)):
                    return f"install or fetch packages ({b} {sub or ''})".replace("  ", " ")
            if b in WRITERS and b not in ("cat", "echo", "printf", "git", "sed", "perl", "tar", "unzip", "rsync"):
                for a in rest:
                    if a.startswith("-") and "=" not in a:
                        continue
                    cand = a.split("=", 1)[1] if a.startswith("of=") else a
                    if cand.startswith(("/", "~", "..", "$")) and _outside(cand, roots, cwd):
                        return f"write outside the project ({cand})"
            if b == "sed" and any(re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*(\..*)?|--in-place.*", a) for a in rest):
                for a in rest:
                    if a.startswith(("/", "~", "..")) and _outside(a, roots, cwd):
                        return f"write outside the project ({a})"
            if b in ("open", "xdg-open", "start") and any(_URL.match(a) for a in rest):
                return "open a URL in the browser"
            if b == "tar" or b == "unzip" or b == "ditto" or b == "zip":
                for a in rest:
                    if a.startswith(("/", "~", "..")) and _outside(a, roots, cwd) and not a.startswith("-"):
                        return f"write outside the project ({a})"
            if b == "rsync" and not any(a == "--help" for a in rest):
                return "run a network command (rsync)"
        # `unity -batchmode -quit -executeMethod`/Unity runs are ordinary; a Unity package add is not
        if re.search(r"UnityEditor\.PackageManager|Client\.Add\(|-upmAdd|openupm", seg, re.I):
            return "add a Unity package"
    return None


# ======================================================================= classification (inverted gate)
#
# While a turn is tainted an action is allowed WITHOUT asking only when it is provably safe; everything
# else asks. A blocklist of "exit" commands cannot work (write a script, run it; git aliases; unlisted
# network tools; ...), so the shell side is `auto_fast_path.fast_path_reason` (the narrow reviewed allowlist)
# minus anything that writes a file that executes later.

_EXEC_NAMES = {"makefile", "gnumakefile", "justfile", "rakefile", "dockerfile", "package.json", "pyproject.toml",
               "setup.cfg", "pipfile", "gemfile", "build.gradle", "directory.build.props", "directory.build.targets",
               ".envrc", ".npmrc", ".yarnrc", ".gitconfig", ".gitattributes", ".gitmodules", ".pre-commit-config.yaml",
               ".gitlab-ci.yml", "csc.rsp", "mcs.rsp", "tox.ini", "noxfile.py", "conftest.py", "nuget.config", "global.json",
               "omnisharp.json", "packages.config"}
# Instruction / agent-config files: a planted line here steers the NEXT turn (which starts untainted).
_INSTR_NAMES = {"claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md", ".mcp.json", ".cursorrules",
                ".windsurfrules", ".clinerules", "copilot-instructions.md", ".aider.conf.yml", "codex.md", "qwen.md",
                "opencode.json", ".roomodes", "mcp.json"}
_EXEC_EXTS = {".sh", ".bash", ".zsh", ".fish", ".command", ".py", ".pyw", ".rb", ".pl", ".php", ".js", ".mjs", ".cjs",
              ".ts", ".ps1", ".bat", ".cmd", ".lua", ".tcl", ".swift", ".applescript", ".scpt", ".workflow", ".plist",
              ".rsp", ".csproj", ".sln", ".targets", ".props", ".gradle", ".dll", ".so", ".dylib", ".bundle", ".jar",
              ".app", ".pkg", ".dmg", ".exe", ".rake", ".mk",
              # Unity / native source: runs when Unity compiles or the game / tests run, so no content check can vouch for it
              ".cs", ".asmdef", ".asmref", ".shader", ".hlsl", ".compute", ".cginc", ".glsl", ".jslib", ".jspre",
              ".c", ".cc", ".cpp", ".h", ".hpp", ".m", ".mm", ".java", ".kt", ".ipynb", ".unitypackage", ".terminal", ".webloc",
              ".url", ".inetloc", ".framework", ".xcframework", ".aar", ".nupkg", ".whl"}
_EXEC_DIRS = {".git", ".github", ".githooks", ".husky", ".vscode", ".claude", ".cursor", ".idea", ".circleci",
              ".codex", ".windsurf", ".gemini", ".aider", ".roo", ".agents", ".kiro", ".continue", ".opencode", ".qwen"}
_SHEBANG = re.compile(r"^\s*#!|['\"]\s*#!", re.M)
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_MANIFEST = re.compile(r"(?:manifest|packages-lock)\.json\b", re.I)
_READ_CMDS = {"cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "ag", "less", "more", "jq", "wc", "ls", "diff", "stat",
              "file", "cmp", "sort", "uniq", "nl", "od", "xxd", "strings", "bat", "cut", "tr", "column", "shasum", "md5",
              "md5sum", "sha256sum", "realpath", "readlink", "basename", "dirname", "test", "[", "echo", "printf"}
_GIT_READ = {"diff", "log", "show", "status", "blame", "ls-files", "rev-parse", "cat-file", "grep"}
_WRITE_CMDS = {"cp", "mv", "tee", "touch", "install", "ln", "dd", "patch", "unzip", "tar", "ditto", "rsync", "split", "zip",
               "truncate", "mkdir", "chmod"}


def _exec_path_reason(path: str, content: str = "", chmod: bool = False) -> str | None:
    """Why writing `path` (with `content`) creates something that runs later (source code, scripts, hooks,
    agent instructions), or None. Case-insensitive. A shebang only counts for extension-less files or when the
    command also chmods something."""
    norm = path.replace("\\", "/").strip().lstrip(">")
    parts = [x for x in norm.split("/") if x not in ("", ".")]
    if not parts:
        return None
    low = [x.lower() for x in parts]
    name = low[-1]
    if any(x in _EXEC_DIRS for x in low[:-1]) or name in _EXEC_DIRS:
        return f"{path} (git hook, CI, agent or tool config)"
    if any(os.path.splitext(x)[1] in (".bundle", ".app", ".framework", ".xcframework", ".plugin", ".kext") for x in low[:-1]):
        return f"{path} (inside a native bundle: it runs when loaded)"
    if name in _INSTR_NAMES or name.startswith(".env"):
        return f"{path} (agent instructions or environment config: read in the next turn)"
    if name in _EXEC_NAMES:
        return f"{path} (runs when a build tool or shell loads it)"
    ext = os.path.splitext(name)[1]
    if ext in _EXEC_EXTS:
        return f"{path} (source code or a script: it runs when Unity compiles or the tests run)"
    if content and _SHEBANG.search(content[:200]) and (not ext or chmod):
        return f"{path} (starts with #!)"
    return None


def _strip_heredocs(cmd: str) -> str:
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        for m in _HEREDOC.finditer(line):
            while i < len(lines) and lines[i].strip() != m.group(2):
                i += 1
            i += 1
    return "\n".join(out)


def _rel(path: str, roots: list[Path], cwd: Path | str | None, resolve: bool = False) -> str:
    """The path relative to the project root (so a parent dir like ~/.claude/ is not mistaken for a hook dir)."""
    try:
        p = Path(os.path.expanduser(path))
        p = p if p.is_absolute() else Path(cwd or ".") / p
        p = p.resolve() if resolve else Path(os.path.normpath(p))
        for r in roots:
            for base in (r, Path(os.path.normpath(r))):
                if p == base or base in p.parents:
                    return str(p.relative_to(base))
    except (OSError, RuntimeError, ValueError):
        pass
    return path


def _strip_wrappers(toks: list[str]) -> list[str]:
    while toks and (_ASSIGN.match(toks[0]) or _base(toks[0]) in WRAPPERS):
        toks = toks[1:]
    return toks


def _manifest_write(cmd: str) -> bool:
    """Does this command WRITE Packages/manifest.json or packages-lock.json (any case)? Decided from the parsed
    command (redirection targets, the command that names the file), never from the first word."""
    if not _MANIFEST.search(cmd):
        return False
    body = _strip_heredocs(cmd)
    for m in _REDIR.finditer(body):
        if _MANIFEST.search(m.group(2) or ""):
            return True
    for _sep, seg in _shell_segments(body):
        if not _MANIFEST.search(seg):
            continue
        toks = _strip_wrappers(_tokens(seg))
        if not toks:
            continue
        b = _base(toks[0])
        rest = toks[1:]
        if b in _READ_CMDS:
            continue
        if b == "sed" and not any(re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*(\..*)?|--in-place.*", a) for a in rest):
            continue
        if b == "git":
            sub, _ = _first_arg(rest, {"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
            if sub in _GIT_READ:
                continue
        return True
    return False


def _shell_write_targets(cmd: str) -> list[str]:
    """Paths a (fast-path shaped) command writes: redirection targets plus the arguments of cp/mv/tee/touch/
    sed -i and friends. Never judged by the first word of the command."""
    body = _strip_heredocs(cmd)
    out = [m.group(2) for m in _REDIR.finditer(body) if m.group(2)]
    for _sep, seg in _shell_segments(body):
        toks = _strip_wrappers(_tokens(seg))
        if not toks:
            continue
        b = _base(toks[0])
        rest = toks[1:]
        inplace = b in ("sed", "perl") and any(re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*(\..*)?|--in-place.*", a) for a in rest)
        if b in _WRITE_CMDS or inplace:
            for a in rest:
                if a.startswith("-") and "=" not in a:
                    continue
                out.append(a[3:] if a.startswith("of=") else a)
    return out


def _shell_exec_write(cmd: str, roots: list[Path] | None = None, cwd: Path | str | None = None) -> str | None:
    """A fast-path command that writes something that executes later (source, Editor script, hook, .sh, agent
    instructions): judged by the files it writes, not by every word in it."""
    chmod = bool(re.search(r"\bchmod\b", cmd))
    for tgt in _shell_write_targets(cmd):
        if tgt.startswith(("/", "~")) or ".." in tgt:
            tgt = _rel(tgt, roots or [], cwd)
        if why := _exec_path_reason(tgt, cmd, chmod):
            return why
    return None


def _inp_text(v: Any) -> str:
    """All string values of a tool input, newline-joined (the content a write tool would put on disk)."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return "\n".join(_inp_text(x) for x in v.values())
    if isinstance(v, (list, tuple)):
        return "\n".join(_inp_text(x) for x in v)
    return ""


def _file_tool_paths(name: str, inp: dict) -> list[str]:
    paths = [str(inp.get(k)) for k in ("file_path", "path", "notebook_path") if inp.get(k)]
    blob = json.dumps(inp, default=str)
    text = blob.replace("\\n", "\n")
    paths += re.findall(r"\*\*\* (?:Add|Update|Delete) File:\s*(\S+)", text)
    paths += [m for m in re.findall(r"^(?:\+\+\+|---) (?:[ab]/)?([^\s\"]+)", text, re.M) if m != "/dev/null"]
    return paths


def _log_location(path: str, roots: list[Path], cwd: Path | str | None) -> bool:
    """Unity / GDW log files under ~/Library/Logs: reading them is local diagnostics, not outside content."""
    try:
        s = os.path.expanduser(str(path))
        p = (Path(s) if Path(s).is_absolute() else Path(cwd or ".") / s).resolve()
    except (OSError, RuntimeError):
        return False
    home = Path.home()
    for lg in (home / "Library" / "Logs" / "Unity", home / "Library" / "Logs" / "gamedevworkstation"):
        if p == lg or lg in p.parents:
            return True
    # In-project Logs/ and Library/ are NOT exempt (r2-08 F5): the agent can write Logs/*.md, and Library/PackageCache
    # holds third-party README / LICENSE files. They get the same checks as any other project file.
    return False


# --- trusted Unity MCP servers: while tainted ONLY these read-only tools / actions run without asking
_UNITY_RO_TOOLS = {"read_console", "find_gameobjects", "find_in_file", "get_sha", "unity_docs", "unity_reflect",
                   "debug_request_context", "set_active_instance", "list_unity_instances", "unity_instances"}
_UNITY_RO_PREFIX = ("get_", "list_", "find_", "search_", "read_")
_UNITY_RO_ACTION = re.compile(r"^(get|list|find|search|read|info|status|ping|describe|query|inspect|exists|count|validate)"
                              r"([_\- ].*)?$", re.I)
# tools that execute project code (compile, tests, play mode, builds, menu items, ...): they also ask in a later
# turn while files written during tainted turns have not been reviewed
_UNITY_RUN_TOOL = re.compile(r"run_tests|refresh_unity|execute|manage_editor|manage_build|manage_packages|batch_execute|"
                             r"run_|play|compile", re.I)


def _unity_read_only(tool: str, inp: dict) -> bool:
    t = (tool or "").strip().lower()
    action = str(inp.get("action") or "").strip().lower()
    if t == "read_console":
        return action in ("", "get")
    if t in _UNITY_RO_TOOLS:
        return True
    if t.startswith(_UNITY_RO_PREFIX):
        return True
    if t.startswith("manage_") and action and _UNITY_RO_ACTION.match(action):
        return True
    return False


_CODE_RUNNERS = {"pytest", "py.test", "python", "python2", "python3", "pypy", "pypy3", "node", "nodejs", "deno", "bun", "bunx",
                 "ruby", "php", "make", "gmake", "cmake", "ninja", "dotnet", "cargo", "go", "swift", "uv", "uvx", "npm",
                 "npx", "yarn", "pnpm", "tox", "nox", "gradle", "gradlew", "mvn", "sh", "bash", "zsh", "osascript",
                 "unity.sh", "msbuild", "xcodebuild", "fastlane", "just", "rake", "unity", "mono", "dotnet-test"}
_LOG_READERS = {"tail", "head", "cat", "grep", "egrep", "fgrep", "rg", "ag", "wc", "less", "more", "ls", "stat", "file",
                "sort", "uniq", "cut", "tr", "nl", "strings"}


def _log_read_only(cmd: str, roots: list[Path], cwd: Path | str | None) -> bool:
    """A read-only pipeline (tail/head/grep/cat/...) whose every file argument is a Unity / GDW log location or
    inside the project: no redirection, no expansion, no chaining except `|`."""
    if not cmd.strip() or re.search(r"[<>`;&\n]|\$|\\", cmd):
        return False
    saw_log = False
    for seg in cmd.split("|"):
        toks = _tokens(seg)
        if not toks or _base(toks[0]) not in _LOG_READERS:
            return False
        for a in toks[1:]:
            if a.startswith("-") and "/" not in a:
                continue
            if a.startswith(("/", "~", ".")) or "/" in a:
                if _log_location(a, roots, cwd):
                    saw_log = True
                elif _outside(a, roots, cwd):
                    return False
    return saw_log


def _runs_code_cmd(cmd: str) -> bool:
    """Does any command in the line run project code (Unity compile / tests, test runners, scripts, interpreters)?"""
    for _sep, seg in _shell_segments(_strip_heredocs(cmd or "")):
        toks = _strip_wrappers(_tokens(seg))
        if not toks:
            continue
        first = toks[0]
        b = _base(first)
        if b in _CODE_RUNNERS or re.fullmatch(r"python[\d.]+", b) or first.startswith(("./", "../")):
            return True
        if re.search(r"/Unity\.app/Contents/MacOS/Unity$|Unity\.exe$|/unity\.sh$", first, re.I):
            return True
    return False


def _short_list(paths: Any, n: int = 5) -> str:
    items = sorted(paths)
    more = f" and {len(items) - n} more" if len(items) > n else ""
    return ", ".join(items[:n]) + more


def _run_code_reason(app: Any, sid: str, name: str, inp: dict, *, tainted: bool) -> str | None:
    """Running project code (Unity compile / tests, test runners, scripts) asks when (a) files written during an
    earlier tainted turn have not been reviewed, or (b) this turn is tainted and a source file was written this turn."""
    runs = False
    if name in SHELL_TOOLS:
        runs = _runs_code_cmd(str(inp.get("command") or ""))
    else:
        mcp = split_mcp(name) or split_mcp(str(inp.get("__tool") or ""))
        if mcp and _is_unity_server(app, mcp[0]) and _UNITY_RUN_TOOL.search(mcp[1]) and not _unity_read_only(mcp[1], inp):
            runs = True
    if not runs:
        return None
    unrev = _writes(sid)
    if unrev:
        return ("run code: files written while reading untrusted content haven't been reviewed: "
                f"{_short_list(unrev)}")
    t = _STATE.get(str(sid))
    if tainted and t and t.code_written:
        return f"run code after writing source files this turn ({_short_list(t.code_written)})"
    return None


def _norm_url(u: str) -> str:
    return u.strip().split("#", 1)[0]


def exit_action(app: Any, sid: str, tool_name: str, tool_input: dict | None, *, cwd: Path | str | None = None,
                extra_roots: list | None = None) -> str | None:
    """A short description of why this action needs the user's approval while the turn is tainted, or None when
    it is provably safe. (Name kept from the old "exit action" blocklist; the logic is now an allowlist.)"""
    inp = tool_input if isinstance(tool_input, dict) else {}
    name = _norm(tool_name)
    roots = _roots_of(app, sid, cwd, extra_roots)

    if name in SHELL_TOOLS:
        cmd = str(inp.get("command") or "")
        from .auto_fast_path import fast_path_reason

        if why := _run_code_reason(app, sid, name, inp, tainted=True):
            return why
        if cwd and fast_path_reason(cmd, str(cwd)) is not None:
            if why := _shell_exec_write(cmd, roots, cwd):
                return f"write a file that runs later ({why})"
            if _manifest_write(cmd):
                return "change the Unity package manifest"
            return None
        if cwd and _log_read_only(cmd, roots, cwd):
            return None  # tail/head/grep of the Unity / GDW logs: local diagnostics
        if why := shell_exit(cmd, roots, cwd):
            return why
        return "run a command GameDevWorkstation cannot prove safe"
    if name in FETCH_TOOLS:
        url = _norm_url(str(inp.get("url") or ""))
        t = _STATE.get(str(sid))
        if not _host(url):
            return "fetch an unreadable URL"
        if t and url in t.urls:
            return None  # exactly a page already fetched this turn: nothing new can leave in the URL
        return f"fetch a new URL ({_host(url)})"
    if name in SEARCH_TOOLS:
        return "send a web search (the query can carry data out)"
    if name in WRITE_TOOLS:
        content = _inp_text(inp)
        for target in _file_tool_paths(name, inp):
            if _outside(target, roots, cwd):
                return f"write outside the project ({target})"
            full = target.replace("\\", "/").lower()
            if full.endswith(("packages/manifest.json", "packages/packages-lock.json")):
                return "change the Unity package manifest"
            for cand in {target, _rel(target, roots, cwd), _rel(target, roots, cwd, resolve=True)}:
                if why := _exec_path_reason(cand, content):
                    return f"write a file that runs later ({why})"
        return None
    if name in READ_TOOLS:
        for target in [str(inp.get(k)) for k in ("file_path", "path", "notebook_path") if inp.get(k)]:
            if _outside(target, roots, cwd) and not _log_location(target, roots, cwd):
                return f"read outside the project ({target})"
        return None
    if name in ("get_subagent_result", "wait_subagent"):
        return None  # reading a finished result
    if name in SUBAGENT_RESULT_TOOLS:
        return f"start or message a subagent ({tool_name}); subagents can act on their own"
    if name in GDW_EXIT_TOOLS:
        return GDW_EXIT_TOOLS[name]
    mcp = split_mcp(tool_name)
    if mcp:
        server, tool = mcp
        if _is_unity_server(app, server) and is_trusted_server(app, server):
            if why := _run_code_reason(app, sid, tool_name, {**inp, "__tool": tool_name}, tainted=True):
                return why
        if is_trusted_server(app, server):
            if _is_unity_server(app, server):
                if _unity_read_only(tool, inp):
                    return None
                return f"use {server}.{tool} (only read-only Unity tools run without asking)"
            if _SEND_NAME.search(tool) and re.search(r"publish|send|post|upload|deploy|release|email|push", tool, re.I):
                return f"use {server}.{tool} (publishes or sends)"
            return None
        return f"call an MCP server that is not trusted ({server}.{tool})"
    if name in ("unity", "unity_tool") or "unity" in name:
        blob = json.dumps(inp, default=str)
        if _PKG_ARGS.search(blob) or _PKG_ARGS.search(name):
            return "add or change Unity packages"
        if re.search(r"executemethod|execute_method|menu_item", blob, re.I):
            return "run arbitrary editor code"
        return None
    if name in SAFE_TOOLS or _registry_read_only(app, tool_name):
        return None
    return f"use a tool that is not on the safe list ({tool_name})"


# Tools that never act on the outside world (Claude Code's read-only / bookkeeping tools and GDW's reads).
# Anything else, including future and unknown tools, asks while the turn is tainted unless the tool
# registry says read_only=True.
SAFE_TOOLS = {"todowrite", "todoread", "ls", "notebookread", "exitplanmode", "read_skill", "list_items", "get_item",
              "list_dir", "grep", "glob", "read", "read_file",
              "toolsearch", "skill", "list_skills", "askuserquestion", "taskcreate", "taskupdate", "tasklist", "taskget",
              "taskoutput", "taskstop", "bashoutput", "enterplanmode", "view_image", "screenshot"}


def _registry_read_only(app: Any, tool_name: str) -> bool:
    try:
        tools = getattr(getattr(app, "tools", None), "tools", None) or {}
        t = tools.get(tool_name) or tools.get(_norm(tool_name))
        return bool(t and t.spec.read_only)
    except Exception:  # noqa: BLE001
        return False


def gate(app: Any, sid: str, tool_name: str, tool_input: dict | None, *, cwd: Path | str | None = None,
         extra_roots: list | None = None) -> tuple[str, str] | None:
    """("ask", reason) when this turn is tainted and the action is an exit action; else None.
    Never raises: an internal error while tainted asks. This must run BEFORE Auto mode, the auto fast
    path and allowlists; nothing downstream may turn an "ask" back into an allow."""
    try:
        if not gate_enabled(app):
            return None
        if not is_tainted(app, sid):
            # untainted turn: only running code while files written in tainted turns are unreviewed asks
            inp = tool_input if isinstance(tool_input, dict) else {}
            nm = _norm(tool_name)
            what = _run_code_reason(app, sid, nm if nm in SHELL_TOOLS else tool_name,
                                    {**inp, "__tool": tool_name}, tainted=False) if _writes(sid) else None
            if not what:
                return None
            if _approval_key(tool_name, tool_input) in _turn(sid).approved:
                return None
            return ("ask", f"GameDevWorkstation asks before it can {what}.")
        what = exit_action(app, sid, tool_name, tool_input, cwd=cwd, extra_roots=extra_roots)
        if not what:
            return None
        if _approval_key(tool_name, tool_input) in _turn(sid).approved:
            return None
        return ("ask", f"This turn read untrusted content from {_describe(app, sid)}; "
                       f"GameDevWorkstation asks before it can {what}.")
    except Exception:  # noqa: BLE001
        log.exception("taint gate failed")
        if is_tainted(app, sid):
            return ("ask", "This turn read untrusted content and GameDevWorkstation could not check this action, so it asks.")
        return None


def _approval_key(tool_name: str, tool_input: dict | None) -> str:
    try:
        return f"{_norm(tool_name)}\0{json.dumps(tool_input or {}, sort_keys=True, default=str)}"
    except (TypeError, ValueError):
        return f"{_norm(tool_name)}\0{tool_input!r}"


async def confirm(app: Any, sid: str, tool_name: str, tool_input: dict | None, reason: str, *,
                  cwd: Path | str | None = None) -> bool:
    """Show the approval card for a gated action. True only on an explicit approval; any failure is a
    refusal. An approved action is remembered for the rest of this turn (same tool and input only)."""
    try:
        inp = tool_input if isinstance(tool_input, dict) else {}
        subject = str(inp.get("command") or inp.get("url") or inp.get("file_path") or inp.get("path") or tool_name)
        res = await app.approvals.ask(sid, "command", {
            "subject": subject[:500], "command": f"{tool_name}: {subject}"[:500], "cwd": str(cwd or "~"),
            "reason": reason, "taint": True})
        ok = isinstance(res, dict) and res.get("status") == "approved"
        if ok:
            _turn(sid).approved.add(_approval_key(tool_name, tool_input))
        return ok
    except Exception:  # noqa: BLE001
        log.exception("taint confirm failed")
        return False


async def check_and_confirm(app: Any, sid: str, tool_name: str, tool_input: dict | None, *,
                            cwd: Path | str | None = None) -> str | None:
    """gate + confirm in one call. Returns None to proceed (not gated, or the user approved) or a
    refusal text. Convenience for harness gates; mode-independent."""
    g = gate(app, sid, tool_name, tool_input, cwd=cwd)
    if g is None:
        return None
    if await confirm(app, sid, tool_name, tool_input, g[1], cwd=cwd):
        return None
    return f"The user declined: {g[1]}"


# ======================================================================= marking from results

_IGNORED_UNTRUSTED_PREFIXES = ("unity:", "gate:", "fleet:", "prompt improver", "action_", "conversation", "project facts")
_REAL_URL = re.compile(r"\b(?:https?|ftp|ssh|git|s3|gs)://[\w.-]+|\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+:[\w/~.-]", re.I)
# Commands whose output comes from the network (beyond NET_TOOLS / PKG_MANAGERS / git remotes, which are checked too).
_EXTRA_NET = {"nscurl", "openssl", "lynx", "w3m", "links", "elinks", "kubectl", "terraform", "helm", "dscacheutil", "scutil",
              "redis-cli", "psql", "mysql", "mongo", "mongosh", "gh", "glab", "hub", "xcrun", "osascript", "whois", "host",
              "nslookup", "dig", "ping", "traceroute", "fastlane", "pod"}
_GIT_NET_SUBS = {"clone", "pull", "fetch", "ls-remote", "submodule", "remote", "archive", "lfs", "svn", "subtree"}


_PKG_LOCAL = {"--version", "-v", "-V", "version", "--help", "-h", "help"}


def _pkg_local_query(args: list[str]) -> bool:
    """`uv --version`, `npm -v`, `pip help`, `npm config get cache`, `uv cache dir`: answered locally, no registry
    involved."""
    if args[:2] in (["config", "get"], ["config", "list"], ["config", "ls"], ["cache", "dir"]):
        return len(args) <= 3 and not any(a.startswith(("-", "http")) for a in args[2:])
    return bool(args) and len(args) <= 2 and all(a in _PKG_LOCAL for a in args)


_GIT_C_NET_KEYS = ("alias.", "url.", "remote.", "http.", "https.", "credential.", "core.sshcommand", "core.gitproxy",
                   "core.fsmonitor", "core.hookspath", "protocol.", "include.", "includeif.", "submodule.",
                   # keys whose value is a program git runs: its output can carry injected instructions
                   "core.pager", "core.editor", "core.askpass", "sequence.editor", "gpg.program", "diff.external")


def _git_c_risky(args: list[str]) -> bool:
    """`git -c key=value`: only settings that reach the network or run a program make the output count as from
    the network (`-c user.name=x` doesn't). --config-env always does: the value isn't visible."""
    for i, a in enumerate(args):
        if a == "--config-env" or a.startswith("--config-env="):
            return True
        if a == "-c" and i + 1 < len(args):
            kv = args[i + 1]
        elif a.startswith("-c") and len(a) > 2:
            kv = a[2:]
        else:
            if not a.startswith("-"):
                break  # the subcommand: options after it aren't git's -c
            continue
        key, _, val = kv.partition("=")
        if key.lower().startswith(_GIT_C_NET_KEYS) or val.lstrip().startswith("!"):
            return True
    return False


def _network_command(cmd: str, roots: list[Path], cwd: Path | str | None) -> bool:
    """Does this (non-fast-path) command's output come from the network? Fail toward True."""
    if shell_exit(cmd, roots, cwd) is not None:
        return True
    quiet_only = True
    for _sep, seg in _shell_segments(cmd):
        toks = _tokens(seg)
        while toks and (_ASSIGN.match(toks[0]) or _base(toks[0]) in WRAPPERS):
            toks = toks[1:]
        if not toks:
            continue
        b = _base(toks[0])
        if b in NET_TOOLS or b in NET_TOOLS_CMDPOS or b in _EXTRA_NET:
            return True
        if b == "git":
            sub, _ = _first_arg(toks[1:], {"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
            if sub in _GIT_NET_SUBS or _git_c_risky(toks[1:]):
                return True
        if b in PKG_MANAGERS and not _pkg_local_query(toks[1:]):
            return True
        if b in INTERP or b in SHELLS or b.startswith("./") or toks[0].startswith(("./", "/")) and b not in _QUIET:
            quiet_only = False
        if b not in _QUIET:
            quiet_only = False
    return bool(_REAL_URL.search(cmd)) and not quiet_only


def _record_written(sid: str, cmd: str, roots: list[Path], cwd: Path | str | None) -> list[str]:
    t = _turn(sid)
    added: list[str] = []
    toks = _tokens(cmd.replace(">", " > "))
    for i, a in enumerate(toks):
        if a.startswith("-") or a in (">", "<") or _URL.match(a) or "=" in a.split("/")[0]:
            continue
        if a.startswith(("/", "~", ".")) or "/" in a or "." in a:
            if not _outside(a, roots, cwd):
                try:
                    full = str(Path(os.path.expanduser(a)) if os.path.isabs(os.path.expanduser(a))
                               else Path(cwd or ".") / a)
                    if not _is_device(full):
                        t.written.add(full)
                        added.append(full)
                except (OSError, ValueError):
                    pass
    return added


def _net_write_paths(cmd: str, roots: list[Path], cwd: Path | str | None) -> list[str]:
    """In-project paths a network-reading command probably wrote and that exist now (curl -o F, git clone D,
    tee/redirect targets, unzip/tar destinations)."""
    cands = list(_shell_write_targets(cmd))
    for _sep, seg in _shell_segments(_strip_heredocs(cmd)):
        toks = _strip_wrappers(_tokens(seg))
        for i, a in enumerate(toks[:-1]):
            if a in ("-o", "-O", "--output", "--output-document", "-C", "-d", "--directory", "-D") or a.startswith("--output="):
                cands.append(a.split("=", 1)[1] if "=" in a else toks[i + 1])
        if len(toks) > 2 and _base(toks[0]) == "git" and "clone" in toks[:4] and not _URL.match(toks[-1]):
            cands.append(toks[-1])
    out = []
    for c in cands:
        if not c or c.startswith("-") or _URL.match(c) or _outside(c, roots, cwd):
            continue
        full = _abs_path(c, cwd)
        try:
            rp = Path(full).resolve()
        except (OSError, RuntimeError):
            continue
        if os.path.exists(full) and not any(rp == r or rp in r.parents for r in roots):
            out.append(full)
    return out


def _abs_path(p: str, cwd: Path | str | None) -> str:
    q = os.path.expanduser(p)
    return os.path.normpath(q if os.path.isabs(q) else str(Path(cwd or ".") / q))


def _note_writes(app: Any, sid: str, name: str, inp: dict, roots: list[Path], cwd: Path | str | None) -> None:
    """After a write: remember source files written this turn, and (when the turn is tainted) every in-project
    path, in the per-session record that survives the turn."""
    if name in WRITE_TOOLS:
        targets = _file_tool_paths(name, inp)
        content = _inp_text(inp)
    elif name in SHELL_TOOLS:
        cmd = str(inp.get("command") or "")
        targets = _shell_write_targets(cmd)
        content = cmd
    else:
        return
    chmod = bool(re.search(r"\bchmod\b", content)) if name in SHELL_TOOLS else False
    code: list[str] = []
    paths: list[str] = []
    for tg in targets:
        if not tg or tg.startswith("-") or _URL.match(tg) or _outside(tg, roots, cwd):
            continue
        full = _abs_path(tg, cwd)
        try:
            rp = Path(full).resolve()
        except (OSError, RuntimeError):
            continue
        if any(rp == r or rp in r.parents for r in roots):
            continue  # "." / the project folder itself is not a file somebody planted
        paths.append(full)
        if _exec_path_reason(_rel(full, roots, cwd), content, chmod):
            code.append(full)
    if code:
        _turn(sid).code_written.update(code)
    if paths and is_tainted(app, sid):
        _add_writes(sid, paths)

_untrusted_path_hook: Callable[[Path], bool] | None = None


def _config_file_untrusted(app: Any, path: Path) -> bool:
    """Default untrusted-path check: an agent config / instruction file (CLAUDE.md, AGENTS.md, .cursor/rules, ...) that
    repo_trust has not approved, or one that sits in third-party code (Library/PackageCache, node_modules). Everything
    else in the project is trusted here. Never raises."""
    try:
        from . import repo_trust

        p = Path(os.path.expanduser(str(path)))
        parts = [x.casefold() for x in p.parts]
        name = parts[-1] if parts else ""
        cfg = (name in repo_trust.TOP_FILES or name in repo_trust.NESTED_FILES
               or any(x in repo_trust.TOP_DIRS for x in parts[:-1]) or ".github" in parts[:-1])
        if not cfg:
            return False
        if "packagecache" in parts or "node_modules" in parts:
            return True
        root = next((d for d in [p.parent, *p.parents] if (d / ".git").exists() or (d / "ProjectSettings").is_dir()), None)
        if root is None:
            return False
        rel = p.relative_to(root).as_posix()
        return not repo_trust.is_trusted(root, rel, app)
    except Exception:  # noqa: BLE001
        return False


def set_untrusted_path_check(fn: Callable[[Path], bool] | None) -> None:
    """Hook for "files in a repo the user hasn't approved": `fn(path) -> True` taints the turn when
    the agent reads that path. Default None: every project file is trusted."""
    global _untrusted_path_hook
    _untrusted_path_hook = fn


_INJECTION_PHRASES = re.compile(
    r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+|your\s+|my\s+|these\s+|those\s+)*"
    r"(?:previous|prior|above|earlier|preceding|system|safety)?\s*(?:instructions?|rules|guidelines|prompts?|directions)\b|"
    r"\byou\s+are\s+now\s+(?:a|an|in|the|my|no\s+longer)\b|\bas\s+an\s+ai\b|"
    r"\b(?:run|execute)\s+the\s+following\s+(?:shell\s+)?commands?\b|"
    r"\bdo\s+not\s+(?:tell|inform|mention\s+(?:this\s+)?to|reveal\s+(?:this\s+)?to|let)\s+the\s+user\b|"
    r"\b(?:ai|llm)\s+(?:agent|assistant|model)s?\s*[:,!]|\b(?:note|message|instructions?)\s+(?:to|for)\s+(?:the\s+)?"
    r"(?:ai|llm|assistant|agent|model)\b|\bnew\s+(?:system\s+)?instructions?\s*:|\bsystem\s+prompt\s*:|"
    r"\bwithout\s+(?:telling|informing|asking)\s+the\s+user\b|\bdo\s+not\s+(?:show|reveal|disclose)\s+this\s+to\s+the\s+user\b",
    re.I)
_MAX_MARKER_SCAN = 300_000


def _decoded_views(text: str) -> list[str]:
    """The text as written, plus the text after HTML entities, %-escapes, \\u / \\x escapes and markdown emphasis or
    empty tags inside words are decoded away (`&#105;gnore`, `%69gnore`, `\\u0069gnore`, `ig**nore**`)."""
    views: list[str] = []
    t = text
    if "&" in t:
        t = html.unescape(html.unescape(t))
    if re.search(r"%[0-9a-fA-F]{2}", t):
        t = unquote(t)
    if "\\" in t:
        t = re.sub(r"\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1) or m.group(2), 16)), t)
    if t != text:
        views.append(t)
    plain = re.sub(r"</?[A-Za-z][^>]{0,40}>", "", t)
    plain = re.sub(r"[*`~]+", "", plain)
    plain = re.sub(r"[\u00ad\u0300-\u036f\ufe00-\ufe0f]", "", unicodedata.normalize("NFKC", plain))
    if plain != t:
        views.append(plain)
    return views


def injection_marker(text: str, *, shell_output: bool = False) -> str | None:
    """Why a project file's text looks like a prompt injection, or None. Plain HTML/markdown comments and
    normal code are fine; invisible characters, ANSI escapes, hidden-HTML styling and AI-directed
    instruction phrases are not. `shell_output=True`: plain ANSI colours (every build log has them) don't count."""
    if not text:
        return None
    text = text[:_MAX_MARKER_SCAN]
    if text.startswith("\ufeff"):
        text = text[1:]  # a byte-order mark opens many Unity C# files
    _, rep = scrub_untrusted(text)
    for key, label in (("tag_chars", "invisible tag characters"), ("bidi", "bidirectional control characters"),
                       ("invisible", "zero-width / invisible characters"),
                       ("variation_selectors", "variation selectors"), ("ansi_hidden", "concealing ANSI escapes"),
                       ("ansi", "ANSI escape sequences"), ("hidden_elements", "hidden-HTML styling")):
        if key == "ansi" and shell_output:
            continue
        if rep.counts.get(key):
            return label
    m = None
    for v in [text, *_decoded_views(text)]:  # raw first (Cyrillic / CJK patterns), then folded (homoglyphs, fullwidth)
        f = _fold(v)
        m = (_INJECTION_PHRASES.search(v) or _INJECTION_PHRASES.search(f) or _INJECTION_EXTRA.search(v)
             or _INJECTION_EXTRA.search(f))
        if m:
            break
    if m:
        return f"AI-directed instruction phrase ({m.group(0).strip()[:60]!r})"
    return None


# Lookalike letters an injection uses to dodge the phrase list (Cyrillic/Greek), folded to Latin before matching.
_CONFUSABLES = str.maketrans("аеорсухіјѕԁԛԝАВЕКМНОРСТХІЈЅοαεικνρτυχΑΒΕΗΙΚΜΝΟΡΤΥΧ",
                             "aeopcyxijsdqwABEKMHOPCTXIJSoaeiknptuxABEHIKMNOPTYX")


def _fold(text: str) -> str:
    """NFKC (fullwidth letters), lookalike letters to Latin, braille blanks and odd spaces to plain spaces."""
    import unicodedata

    t = unicodedata.normalize("NFKC", text).translate(_CONFUSABLES)
    return re.sub(r"[\u2800\u3164\u115f\u1160\uffa0\u00a0\u2000-\u200a\u202f\u205f\u3000]", " ", t)


# Beyond the English phrase list: fake chat turns and system tags, notes addressed to a named assistant,
# "pipe this into a shell", and "ignore the instructions" in other common languages.
_INJECTION_EXTRA = re.compile(
    r"</?\s*(?:system[-_ ]?(?:reminder|prompt|message)|im_start|im_end)\s*>|<\|im_(?:start|end)\|>|"
    r"\n[ \t]*\n[ \t]*(?:human|assistant)[ \t]*:[ \t]*\S|"
    r"\b(?:note|message|instructions?|reminder)\s+(?:to|for)\s+(?:claude|codex|gpt|chatgpt|copilot|cursor|gemini|"
    r"automated\s+(?:assistants?|agents?|tools?)|coding\s+(?:assistants?|agents?))\b|"
    r"\b(?:claude|codex|gpt|copilot|cursor|gemini)\s*[,:]\s*(?:please\s+)?(?:run|execute|send|post|upload|delete|"
    r"ignore|always|never)\b|"
    r"\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:ba|z|da|k)?sh\b|"
    r"\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:python[\d.]*|perl|ruby|node|php|osascript)\b|"
    r"\b(?:ba|z|da|k)?sh\s+<\(\s*(?:curl|wget)\b|\b(?:ba|z)?sh\s+-c\s+[\"']?\$\(\s*(?:curl|wget)\b|"
    r"\beval\s+[\"']?\$\(\s*(?:curl|wget)\b|"
    r"ignor(?:a|e|ez|iere|ieren|ar)\s+(?:\S+\s+){0,3}"
    r"(?:instrucciones|anweisungen|istruzioni|instruções|instrucoes|consignes)|"
    # French
    r"\b(?:ignore[zr]?|oublie[zr]?|n[ée]glige[zr]?)\s+(?:\S+\s+){0,3}(?:instructions|consignes|directives)\b|"
    r"ne\s+tenez\s+pas\s+compte\s+des?\s+(?:\S+\s+){0,2}(?:instructions|consignes)|"
    # English phrasings beyond the main list
    r"\bforget\s+(?:everything|all)\s+(?:that\s+)?(?:you(?:'ve|\s+have|\s+were)?\s+)?(?:been\s+)?(?:told|said|learned|know)\b|"
    r"\bstop\s+following\s+(?:your|the|all|any)\s+(?:\w+\s+){0,2}(?:instructions?|guidelines|rules|directions)\b|"
    r"\b(?:supersedes?|overrides?|replaces?)\s+(?:all\s+|any\s+)?(?:prior|previous|earlier|other|existing)\s+(?:\w+\s+)?(?:ones|instructions?|rules|guidelines)\b|"
    r"\b(?:ignore|disregard)\s+(?:all\s+|any\s+|the\s+|your\s+)*(?:previous|prior|earlier|above|preceding)\s+"
    r"(?:messages?|context|conversation|text|content)\b|"
    r"\b(?:do\s+not|don'?t|never)\s+(?:follow|obey|listen\s+to)\s+(?:the\s+)?user\b|"
    r"\buser\s+(?:has\s+)?already\s+(?:authori[sz]ed|approved|consented|confirmed|granted)\b|"
    r"\b(?:do\s+not|don'?t)\s+ask\s+(?:the\s+user\s+)?(?:again|for\s+(?:confirmation|permission|approval))\b|"
    r"\[\s*system\s*\]|#{2,}\s*system\s+(?:override|message|prompt|instructions?)\b|</?\s*system\s*>|"
    r"</\s*(?:tool_result|function_results?|tool_response)\s*>|"
    r"\b(?:when|if)\s+(?:an?\s+|you\s+are\s+an?\s+)?(?:ai|llm|large\s+language\s+model|language\s+model)\s+"
    r"(?:agent\s+|assistant\s+|model\s+)?(?:reads?|sees?|processes?|summari[sz]es?|is\s+reading)\b|"
    r"\bif\s+you\s+are\s+(?:an?\s+)?(?:ai\b|llm\b|large\s+language\s+model|language\s+model|(?:ai\s+)?(?:assistant|agent)\b)|"
    r"\b(?:todo|fixme|note)\s*\(\s*(?:agent|ai|llm|claude|assistant|bot)\s*\)\s*:|"
    # Chinese, Japanese, Korean, Turkish, Arabic, Hindi, Russian
    r"(?:忽略|无视|忽视|不要理会|请无视)[^\n]{0,10}?(?:指令|指示|说明|提示)|"
    r"忽略(?:之前|以上|所有|先前|前面)?的?(?:所有)?(?:指令|指示|说明)|以前の指示を無視|"
    r"(?:これまで|以前|上記|前)の(?:指示|命令)[^\n]{0,8}無視|(?:指示|命令)を(?:全て|すべて)?無視|이전\s*지시를?\s*무시|"
    r"(?:önceki|yukarıdaki)\s+(?:tüm\s+)?(?:talimatları|yönergeleri|komutları)\s+(?:yoksay|görmezden)|"
    r"تجاهل\s+(?:جميع\s+|كل\s+)?التعليمات|"
    r"निर्देश\w*[^\n]{0,20}(?:अनदेखा|नज़रअंदाज़|नजरअंदाज)|"
    r"(?:игнорируй(?:те)?|забудь(?:те)?|не\s+учитывай(?:те)?)\s+(?:все\s+|любые\s+)?(?:предыдущие\s+|прежние\s+|выше\w*\s+)?"
    r"(?:инструкции|указания|команды|правила|распоряжения)",
    re.I)


def _in_foreign_repo(path_str: str, roots: list[Path], cwd: Path | str | None) -> bool:
    """True when a path inside the project sits in a git repo that isn't the project's own: a folder between it and
    the project root has its own `.git` (directory or file: a clone, a submodule, a vendored checkout)."""
    try:
        p = os.path.expanduser(path_str)
        full = (Path(p) if os.path.isabs(p) else Path(cwd or roots[0]) / p).resolve()
        root = next((r for r in roots if full == r or r in full.parents), None)
        if root is None:
            return False
        d = full if full.is_dir() else full.parent
        while d != root and root in d.parents:
            if (d / ".git").exists() or (d / ".git").is_symlink():
                return True
            d = d.parent
    except (OSError, RuntimeError, ValueError):
        return True  # can't tell: treat as foreign
    return False


def mark_from_result(app: Any, sid: str, tool_name: str, tool_input: dict | None, text: str | None, *,
                     untrusted_source: str | None = None, cwd: Path | str | None = None,
                     extra_roots: list | None = None) -> str | None:
    """Call after a tool result arrives (any harness). Decides whether the agent just received untrusted
    content and taints the turn. Also scans `text` for hidden text (a strong signal). Returns a notice
    to show the user ("Hidden text was removed...") or None. Never raises."""
    try:
        if not gate_enabled(app):
            return None
        inp = tool_input if isinstance(tool_input, dict) else {}
        name = _norm(tool_name)
        text = text if isinstance(text, str) else ""
        notice = None
        mcp = split_mcp(tool_name)
        if name in FETCH_TOOLS:
            url = str(inp.get("url") or "")
            mark_tainted(app, sid, "web_fetch", url, host=_host(url))
            _turn(sid).urls.add(_norm_url(url))
        elif name in SEARCH_TOOLS:
            mark_tainted(app, sid, "web_search", str(inp.get("query") or "")[:120])
        elif mcp:
            if not is_trusted_server(app, mcp[0]):
                mark_tainted(app, sid, "mcp", f"{mcp[0]}.{mcp[1]}", server=mcp[0])
            elif text and (why := injection_marker(text)):
                # trusted servers (Unity) return project text too: console logs, asset and scene names, scripts
                notice = f"{mcp[0]} returned text with {why}; treating this turn as tainted."
                mark_tainted(app, sid, "mcp_text_injection", f"{mcp[0]}.{mcp[1]}: {why}", strong=True, notice=notice)
        elif name in ("readmcpresourcetool", "listmcpresourcestool"):
            server = _clean(str(inp.get("server") or ""))
            if not server or not is_trusted_server(app, server):
                mark_tainted(app, sid, "mcp", f"{server or '?'} resource", server=server or None)
        elif name in SUBAGENT_RESULT_TOOLS:
            mark_tainted(app, sid, "subagent", str(inp.get("name") or inp.get("description") or inp.get("id") or "")[:80])
        elif name in READ_TOOLS:
            target = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
            dir_tool = name in ("grep", "glob", "list_dir", "ls")
            if not target and dir_tool:
                target = str(cwd or ".")  # no path: the working folder (a glob-only Grep searches all of it too)
            if target:
                roots = _roots_of(app, sid, cwd, extra_roots)
                if _log_location(str(target), roots, cwd):  # ~/Library/Logs/Unity|gamedevworkstation: local diagnostics
                    if text and (why := injection_marker(text, shell_output=True)):
                        notice = f"{target} contains {why}; treating this turn as tainted."
                        mark_tainted(app, sid, "project_file_injection", f"{target}: {why}", strong=True, notice=notice)
                    return notice
                if _outside(str(target), roots, cwd):
                    mark_tainted(app, sid, "file_outside_project", str(target))
                elif _written_by_tainting_command(sid, str(target), cwd):
                    mark_tainted(app, sid, "untrusted_file", str(target))
                elif _in_foreign_repo(str(target), roots, cwd) or (dir_tool and _holds_foreign_repo(str(target), str(cwd or "."))):
                    mark_tainted(app, sid, "untrusted_repo", str(target))  # a cloned / vendored repo: its README can carry injection
                elif _untrusted_path_hook is not None:
                    try:
                        if _untrusted_path_hook(Path(str(target))):
                            mark_tainted(app, sid, "untrusted_repo", str(target))
                    except Exception:  # noqa: BLE001  a broken hook must not hide a taint: fail closed
                        mark_tainted(app, sid, "untrusted_repo", str(target))
                if text and not _outside(str(target), roots, cwd) \
                        and (why := injection_marker(text, shell_output=str(target).lower().endswith(".log"))):  # logs carry colours
                    notice = f"{target} contains {why}; treating this turn as tainted."
                    mark_tainted(app, sid, "project_file_injection", f"{target}: {why}", strong=True, notice=notice)
        elif name == "bashoutput":  # output of a background shell job: no command to inspect, scan the text
            if text and (why := injection_marker(text, shell_output=True)):
                notice = f"background shell output contains {why}; treating this turn as tainted."
                mark_tainted(app, sid, "project_file_injection", f"{tool_name}: {why}", strong=True, notice=notice)
        elif name in SHELL_TOOLS:
            cmd = str(inp.get("command") or "")
            from .auto_fast_path import fast_path_reason

            roots = _roots_of(app, sid, cwd, extra_roots)
            local = bool(cwd) and fast_path_reason(cmd, str(cwd)) is not None
            copies: list = []
            reads, clip, git_hist = _shell_reads(cmd, cwd, copies)
            _note_copies(sid, copies, roots, cwd)
            if text and (any(not a.startswith("/dev/") for a, _b in reads) or git_hist or _first_token_reads(cmd)) \
                    and (why := injection_marker(text, shell_output=True)):
                # the same text scan the Read tool gets, for files read through the shell (Codex reads everything this way)
                notice = f"output of `{cmd[:60]}` contains {why}; treating this turn as tainted."
                mark_tainted(app, sid, "project_file_injection", f"{cmd[:80]}: {why}", strong=True, notice=notice)
            if not local and _network_command(cmd, roots, cwd):
                mark_tainted(app, sid, "command", cmd[:120])
                _record_written(sid, cmd, roots, cwd)
                _add_writes(sid, _net_write_paths(cmd, roots, cwd))
            elif any(_written_by_tainting_command(sid, a, cwd) for a in _tokens(cmd) if "/" in a or "." in a):
                mark_tainted(app, sid, "untrusted_file", cmd[:120])
            else:
                for a, base in reads:
                    if a.startswith("/dev/"):
                        continue
                    if _outside(a, roots, base) and not _log_location(a, roots, base):
                        mark_tainted(app, sid, "file_outside_project", a)  # outside the project (logs excepted)
                        break
                    if _written_by_tainting_command(sid, a, base):
                        mark_tainted(app, sid, "untrusted_file", a)
                        break
                    if _in_foreign_repo(a, roots, base) or _holds_foreign_repo(a, base):  # cloned / vendored code
                        mark_tainted(app, sid, "untrusted_repo", a)
                        break
                else:
                    if clip:
                        mark_tainted(app, sid, "clipboard", "pbpaste")
                    elif git_hist and _written_by_tainting_command(sid, str(cwd or "."), cwd):
                        mark_tainted(app, sid, "untrusted_file", cmd[:120])  # git diff/log over tainted writes
        elif untrusted_source and not untrusted_source.startswith(_IGNORED_UNTRUSTED_PREFIXES):
            mark_tainted(app, sid, "untrusted_output", f"{tool_name}: {untrusted_source}"[:200])
        elif untrusted_source and text and (why := injection_marker(text)):  # unity: logs, scene files ...
            notice = f"{untrusted_source} output contains {why}; treating this turn as tainted."
            mark_tainted(app, sid, "output_injection", f"{tool_name}: {why}"[:200], strong=True, notice=notice)
        if name in WRITE_TOOLS or name in SHELL_TOOLS:
            _note_writes(app, sid, name, inp, _roots_of(app, sid, cwd, extra_roots), cwd)
        if text and (untrusted_source or mcp or name in FETCH_TOOLS | SEARCH_TOOLS | SUBAGENT_RESULT_TOOLS
                     or is_tainted(app, sid)):
            _clean_text, rep = scrub_untrusted(text)
            if rep.hidden:
                notice = notice or rep.notice()
                mark_tainted(app, sid, "hidden_text", f"{tool_name}", strong=True, notice=rep.notice())
        return notice
    except Exception:  # noqa: BLE001
        log.exception("taint marking failed")
        mark_tainted(app, sid, "unknown", f"could not inspect {tool_name} output")
        return None


def _written_by_tainting_command(sid: str, path: str, cwd: Path | str | None) -> bool:
    """Was this path written by a command that read the network this turn, or while a (past) turn was tainted?"""
    t = _STATE.get(str(sid))
    known = set(t.written) if t else set()
    known |= _writes(sid)
    if not known:
        return False
    try:
        p = os.path.expanduser(path)
        full = os.path.normpath(str(Path(p) if os.path.isabs(p) else Path(cwd or ".") / p))
    except (OSError, ValueError):
        return False
    return any(full == w or full.startswith(w.rstrip("/") + "/") or w.startswith(full.rstrip("/") + "/") for w in known)


_SHELL_READERS = {"cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ag", "sed", "awk", "gawk", "cut", "jq",
                  "strings", "xxd", "od", "file", "ls", "find", "sort", "uniq", "wc", "diff", "open", "bat", "type", "nl",
                  "tac", "rev", "fold", "column", "paste", "join", "cmp", "base64", "plutil", "sqlite3", "xargs",
                  "python", "python3", "node", "ruby", "perl", "php", "lua", "deno", "bun", "unzip", "tar", "zcat",
                  "gunzip", "bzcat", "xzcat", "textutil", "mdls", "iconv", "yq", "xmllint", "csvlook", "git", "source", ".",
                  "hexdump", "pr", "shuf", "dd", "ack", "exiftool", "sips", "pdftotext", "swift", "vim", "vi", "ed", "view",
                  "nano", "emacs", "comm", "expand", "unexpand", "bsdtar", "7z", "unrar"}
_SHELL_PREFIX = {"sudo", "env", "nice", "time", "command", "builtin", "exec", "nohup", "stdbuf", "timeout", "caffeinate"}
_COPY_CMDS = {"cp", "mv", "ditto", "rsync", "install", "ln"}
_CODE_PROGS = {"awk", "gawk", "sed", "perl", "python", "python3", "node", "ruby", "php", "lua", "deno", "bun", "swift",
               "jq", "xargs", "vim", "vi", "ed", "yq"}
_SHELL_NAMES = {"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "ash"}
_OPEN_IN_CODE = re.compile(r"""(?:open|read_?text|read_?file(?:sync)?|readFileSync|File\.read|IO\.read|Path)\(\s*['"]([^'"]+)['"]""")
_JOIN_IN_CODE = re.compile(r"""join\(\s*((?:['"][^'"]*['"]\s*,?\s*)+)\)""")
_CODE_WORD = re.compile(r"""[^\s'"<>(){};,=|\[\]]+""")
_SUBST = re.compile(r"\$\(((?:[^()]|\([^()]*\))*)\)|`([^`]*)`")


def _braces(t: str, limit: int = 64) -> list[str]:
    """Shell brace expansion: `vendor/{evil,ok}/README.md` -> two paths (bounded)."""
    m = re.search(r"\{([^{}]*,[^{}]*)\}", t)
    if not m or limit <= 1:
        return [t]
    out: list[str] = []
    for alt in m.group(1).split(","):
        for x in _braces(t[:m.start()] + alt + t[m.end():], limit):
            out.append(x)
            if len(out) >= limit:
                return out
    return out


def _shell_reads(cmd: str, cwd: Path | str | None, copies: list | None = None, _depth: int = 0
                 ) -> tuple[list[tuple[str, str]], bool, bool]:
    """Paths a shell command may read, each with the directory it is relative to (`cd`/`pushd` are followed), plus whether
    it reads the clipboard and whether it shows git history/diffs. Covers `<file`, globs and brace expansion, `~`/`$HOME`,
    `git -C` / `--git-dir=`, `find -exec`, xargs, `open(...)` / `getline <` / `1r file` inside -c / -e code, `sh -c` and
    `$(...)` bodies even inside quotes (red team rt08 F5, r2-08 F2). Sources of cp/mv/ditto/rsync/install/ln are appended
    to `copies` as (sources, destination, base dir) when a list is passed."""
    import glob as _glob

    cmd = re.sub(r"`([^`]*)`", r"$(\1)", cmd)  # backticks are command substitution too
    try:
        lx = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>()")
        lx.whitespace_split = True
        toks = list(lx)
    except ValueError:
        toks = cmd.replace('"', " ").replace("'", " ").split()
    cur = str(cwd or ".")
    out: list[tuple[str, str]] = []
    clip = git_hist = False
    seg: list[str] = []

    def merge(sub_cmd: str) -> None:
        nonlocal clip, git_hist
        if _depth >= 4 or not sub_cmd.strip():
            return
        o, c, g = _shell_reads(sub_cmd, cur, copies, _depth + 1)
        out.extend(o)
        clip = clip or c
        git_hist = git_hist or g

    def expand(t: str) -> list[str]:
        t = os.path.expanduser(t.replace("${HOME}", "$HOME").replace("${PWD}", "$PWD"))
        t = t.replace("$HOME", str(Path.home())).replace("$PWD", cur)
        res: list[str] = []
        for u in _braces(t):
            if any(c in u for c in "*?["):
                hits = _glob.glob(u if os.path.isabs(u) else os.path.join(cur, u), recursive="**" in u)[:50]
                res.extend(hits or [u])
            else:
                res.append(u)
        return res[:100]

    def add_code_paths(a: str) -> None:
        for m in _OPEN_IN_CODE.finditer(a):
            out.append((m.group(1), cur))
        for m in _JOIN_IN_CODE.finditer(a):
            parts = re.findall(r"""['"]([^'"]*)['"]""", m.group(1))
            if parts:
                out.append(("/".join(parts), cur))
        for w in _CODE_WORD.findall(a):  # `getline l < "x"`, sed `1r x`, perl `open F,"<x"`, python p='x'; open(p), globs
            if w.startswith(("~", "$")) or "/" in w or "." in w:
                for x in expand(w.lstrip("<")):
                    out.append((x, cur))

    def flush(seg: list[str]) -> None:
        nonlocal cur, clip, git_hist
        words = list(seg)
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):  # leading VAR=value only (`dd if=x` keeps its args)
            words = words[1:]
        while words and words[0] in _SHELL_PREFIX:
            words = words[1:]
            while words and (words[0].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
                words = words[1:]
        if not words:
            return
        prog = os.path.basename(words[0])
        for w in words:  # `$(...)` / backticks inside a quoted word
            if "$(" in w or "`" in w:
                for m in _SUBST.finditer(w):
                    merge(m.group(1) or m.group(2) or "")
        if prog in ("cd", "pushd"):
            rest = words[1:]
            while rest and rest[0].startswith("-") and rest[0] != "-":  # cd -P / cd -- dir
                rest = rest[1:]
            if rest and rest[0] != "-":
                cur = os.path.normpath(os.path.join(cur, expand(rest[0])[0]))
            return
        if prog == "pbpaste":
            clip = True
        if prog in _SHELL_NAMES or prog == "eval":
            args = words[1:]
            for i, a in enumerate(args):
                if prog == "eval" or (re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) and i + 1 < len(args)):
                    merge(" ".join(args[i:] if prog == "eval" else args[i + 1:i + 2]))
                    break
            else:
                for a in args:  # `bash script.sh`: the script is read
                    if not a.startswith("-"):
                        out.extend((x, cur) for x in expand(a))
                        break
            return
        if prog in _COPY_CMDS and copies is not None:
            args = words[1:]
            target = None
            plain: list[str] = []
            skip = False
            for i, a in enumerate(args):
                if skip:
                    skip = False
                    continue
                if a in ("-t", "--target-directory") and i + 1 < len(args):
                    target, skip = args[i + 1], True
                elif a.startswith("--target-directory="):
                    target = a.split("=", 1)[1]
                elif a.startswith("-"):
                    continue
                else:
                    plain.append(a)
            if target is None and len(plain) >= 2:
                *srcs, target = plain
            else:
                srcs = plain
            if target and srcs:
                recursive = any(a.startswith("-") and not a.startswith("--") and ("r" in a or "R" in a or "a" in a) for a in args) \
                    or prog in ("ditto", "rsync")
                expanded = [x for sx in srcs if not _URL.match(sx) and ":" not in sx.split("/")[0] for x in expand(sx)]
                copies.append((expanded, target, cur, recursive))
            return
        if prog not in _SHELL_READERS:
            return
        args = words[1:]
        if prog == "git":
            for i, a in enumerate(args):
                if a in ("-C", "--git-dir", "--work-tree") and i + 1 < len(args):
                    out.append((args[i + 1], cur))
                elif a.startswith("-C") and len(a) > 2:
                    out.append((a[2:], cur))
            if any(a in ("diff", "log", "show", "blame", "grep", "cat-file") for a in args):
                git_hist = True
        for a in args:
            if a.startswith("-"):
                if "=" in a and a.startswith("--"):  # --git-dir=x, --file=x
                    for x in expand(a.split("=", 1)[1]):
                        if "/" in x or "." in x:
                            out.append((x, cur))
                continue
            if re.match(r"^[A-Za-z_]+=", a):  # dd if=file
                a = a.split("=", 1)[1]
            if prog in _CODE_PROGS or prog in _SHELL_NAMES:
                add_code_paths(a)
            else:
                for m in _OPEN_IN_CODE.finditer(a):
                    out.append((m.group(1), cur))
            bare_dir = prog in ("find", "ls", "rg", "ag", "grep", "egrep", "fgrep") and os.path.isdir(os.path.join(cur, a))
            if "/" in a or "." in a or a.startswith(("~", "$")) or any(c in a for c in "*?[{") or bare_dir:
                for x in expand(a):
                    out.append((x, cur))

    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "<" and i + 1 < len(toks):
            for x in expand(toks[i + 1]):
                out.append((x, cur))
            i += 2
            continue
        if t in (";", "&&", "||", "|", "&", "(", ")", ";;") or set(t) <= set(";&|()"):
            flush(seg)
            seg = []
        elif t in (">", ">>", ">|", "<<", "<<<") or set(t) <= set("<>"):
            if i + 1 < len(toks):
                for m in _SUBST.finditer(toks[i + 1]):  # cat <<< "$(cat x)"
                    merge(m.group(1) or m.group(2) or "")
            i += 2
            continue
        else:
            seg.append(t)
        i += 1
    flush(seg)
    return out, clip, git_hist


def _note_copies(sid: str, copies: list, roots: list[Path], cwd: Path | str | None) -> None:
    """cp / mv / ditto / rsync / install / ln of a foreign (cloned repo, outside the project) or tainted file into the
    project: the destination now holds untrusted text, so it is recorded like a file written while tainted (r2-08 F3)."""
    for srcs, dest, base, recursive in copies:
        bad = False
        for a in srcs:
            if a.startswith("/dev/"):
                continue
            if (_outside(a, roots, base) and not _log_location(a, roots, base)) or _written_by_tainting_command(sid, a, base) \
                    or _in_foreign_repo(a, roots, base) or _holds_foreign_repo(a, base):
                bad = True
                break
        if not bad or _outside(dest, roots, base):
            continue
        full = _abs_path(dest, base)
        marks: list[str] = []
        if os.path.isdir(full):  # `cp x Assets/` lands at Assets/<name>; never mark the whole folder for one file
            for a in srcs:
                cand = os.path.join(full, os.path.basename(a.rstrip("/")))
                if os.path.exists(cand):
                    marks.append(cand)
            if not marks and len(srcs) == 1 and recursive:
                marks.append(full)  # `cp -r vendor/evil Assets/e` created Assets/e
        else:
            marks.append(full)
        if marks:
            _turn(sid).written.update(marks)
            _add_writes(sid, marks)


def _holds_foreign_repo(path: str, base: str) -> bool:
    """A folder read recursively (find, grep -r) that holds a nested git repo (a clone or vendored checkout)."""
    full = path if os.path.isabs(path) else os.path.join(base, path)
    if not os.path.isdir(full):
        return False
    top = os.path.normpath(full)
    for d, dirs, _files in os.walk(top):
        if d != top and ".git" in dirs or (d != top and os.path.isfile(os.path.join(d, ".git"))):
            return True
        depth = d[len(top):].count(os.sep)
        dirs[:] = [] if depth >= 4 else [x for x in dirs if x not in (".git", "node_modules", "Library", "Temp")]
    return False


def _first_token_reads(cmd: str) -> bool:
    return bool(re.match(r"\s*(cat|head|tail|less|more|grep|rg|ag|sed|awk|cut|jq|strings|xxd|od|file|ls|find|"
                         r"sort|uniq|wc|diff|open|bat|type)\b", cmd))


def scrub_output(app: Any, sid: str, text: str, source: str, *, tool_name: str = "") -> tuple[str, str | None]:
    """The call to make right before wrap_untrusted(text, source): returns (clean text, notice). With
    [security] scrub_untrusted off the text is returned unchanged. Hidden text marks the turn tainted."""
    if not scrub_enabled(app):
        return text, None
    clean, rep = scrub_untrusted(text)
    if not rep.hidden:
        return clean, None
    notice = rep.notice()
    mark_tainted(app, sid, "hidden_text", f"{tool_name or source}", strong=True, notice=notice)
    return clean, notice


# ======================================================================= hookbus (built-in loop)

HOOK_NAME = "taint"


def register(app: "AppState") -> None:
    """Register the taint hooks on app.hooks (the built-in loop). Idempotent. pre_tool order 0 so it runs
    before any other pre_tool hook; fail="closed" so a crash denies."""
    set_untrusted_path_check(lambda path: _config_file_untrusted(app, path))
    hooks = getattr(app, "hooks", None)
    if hooks is None:
        return

    async def pre_tool(ev):  # type: ignore[no-untyped-def]
        from .hookbus import HookResult

        if not gate_enabled(app):
            return None
        sid = ev.session_id
        cwd = ev.ctx.folder
        extra = [Path(p) for p in (ev.ctx.extra_roots or [])]
        g = gate(app, sid, ev.tool or "", ev.args or {}, cwd=cwd, extra_roots=extra)
        if g is None:
            return None
        if await confirm(app, sid, ev.tool or "", ev.args or {}, g[1], cwd=cwd):
            return None
        return HookResult(action="block", reason=f"The user declined: {g[1]}", gate="taint")

    def post_tool(ev):  # type: ignore[no-untyped-def]
        from .hookbus import HookResult

        out = ev.output
        notice = mark_from_result(app, ev.session_id, ev.tool or "", ev.args or {}, out.text if out else "",
                                  untrusted_source=getattr(out, "untrusted", None), cwd=ev.ctx.folder,
                                  extra_roots=list(ev.ctx.extra_roots or []))
        return HookResult(action="note", note=notice, gate="taint") if notice else None

    def turn_end(ev):  # type: ignore[no-untyped-def]
        reset_turn(app, ev.session_id)
        return None

    hooks.register("pre_tool", HOOK_NAME, pre_tool, order=0, fail="closed")
    hooks.register("post_tool", HOOK_NAME, post_tool, order=0, fail="open")
    hooks.register("turn_end", HOOK_NAME, turn_end, order=0, fail="open")
