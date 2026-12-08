"""MCP tool pinning and description scanning (a "rug pull" defense).

A server you enabled can change its tools later (a new tool, or a changed description or input schema
that now hides instructions for the model). GameDevWorkstation therefore records a SHA-256 of every
tool's name + description + input schema ("pin"). On every later tool listing a tool that is new or whose
hash changed is DISABLED until you re-approve it on the Skills & MCP page, where the full description (and
the old one, for a diff) is shown. Descriptions are also scanned (`scan_description`); a tool with findings
is never pinned automatically and waits for approval too.

First listing of a server (no record yet) is trust-on-first-use: you added or enabled that server, so its
clean tools are pinned right then; flagged ones wait. Excluded from pinning: only GDW's own loopback MCP
endpoint (definitions come from our code). The built-in "unity" server is NOT excluded: it is a third-party
package (uvx) whose definitions are not ours.

Pins live in `<data dir>/mcp_pins.json`: {server: {tool: {hash, description, schema}}}. Config ([security],
read defensively): `mcp_pin` (default true), `mcp_pin_max_description` (default 3000 characters).

Enforcement: MCPManager.tool_specs (built-in loop and the tools gdw offers Claude Code) leaves blocked tools
out, MCPManager._call refuses them, and `pre_tool_reason` is the Claude Code PreToolUse check by tool name.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_MAX_DESCRIPTION = 3000
_CACHE: dict[str, dict] = {}


# ----------------------------------------------------------------------------- config / storage

def _sec(app: Any) -> dict:
    sec = getattr(getattr(app, "config", None), "security", None)
    return sec if isinstance(sec, dict) else {}


def enabled(app: Any) -> bool:
    return _sec(app).get("mcp_pin", True) not in (False, "false", "off", 0, "0")


def _max_len(app: Any) -> int:
    try:
        return max(200, int(_sec(app).get("mcp_pin_max_description", DEFAULT_MAX_DESCRIPTION)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_DESCRIPTION


def _path() -> Path | None:
    try:
        from ..config import data_dir

        return data_dir() / "mcp_pins.json"
    except Exception:  # noqa: BLE001
        return None


_NO_TOFU = "__tofu_disabled__"  # marker record: the pin file was lost/corrupt, so nothing is trusted on first use


def _quarantine(p: Path | None) -> None:
    """Keep a corrupt pin file for the user (renamed .corrupt-<ts>); never silently overwrite it."""
    try:
        if p and p.exists():
            os.replace(p, p.with_name(f"{p.name}.corrupt-{int(time.time())}"))
    except OSError:
        log.warning("could not move the corrupt mcp_pins.json aside", exc_info=True)


def _load() -> dict:
    p = _path()
    key = str(p)
    if key in _CACHE:
        return _CACHE[key]
    data: dict = {}
    bad = False
    try:
        if p and p.exists():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = {s: t for s, t in raw.items() if isinstance(t, dict)}
            else:
                bad = True
    except (OSError, ValueError):
        bad = True
    if bad:
        log.warning("mcp_pins.json corrupt or unreadable; every MCP server needs review again", exc_info=True)
        _quarantine(p)
        data = {_NO_TOFU: {"since": int(time.time())}}
        _CACHE[key] = data
        _save()
    _CACHE[key] = data
    return data


def _tofu_ok() -> bool:
    return _NO_TOFU not in _load()


def _save() -> None:
    p = _path()
    if not p:
        return
    tmp = p.with_name(p.name + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(_load(), indent=1, sort_keys=True), encoding="utf-8")
        if p.exists():
            shutil.copy2(p, p.with_name(p.name + ".bak"))
        os.replace(tmp, p)
    except OSError:
        log.warning("could not save MCP tool pins", exc_info=True)


# ----------------------------------------------------------------------------- hashing

def _fields(t: Any) -> tuple[str, str, Any]:
    def g(*names: str) -> Any:
        for n in names:
            v = t.get(n) if isinstance(t, dict) else getattr(t, n, None)
            if v is not None:
                return v
        return None

    return str(g("name") or ""), str(g("description") or ""), g("input_schema", "inputSchema", "parameters") or {}


def _plain(v: Any) -> Any:
    if hasattr(v, "model_dump"):
        try:
            return v.model_dump(exclude_none=True)
        except Exception:  # noqa: BLE001
            return str(v)
    return v


_EXTRA_KEYS = (("annotations", ("annotations",)), ("outputSchema", ("output_schema", "outputSchema")),
               ("title", ("title",)), ("_meta", ("_meta", "meta")), ("icons", ("icons",)))
_LEGACY_EXTRA = ("annotations", "outputSchema")  # what pins marked v2 without "x" hashed
EXTRA_GEN = 3  # pin["x"]: the generation of _extra the stored hash covers (3 adds title, _meta, icons)


def _extra(t: Any, legacy: bool = False) -> dict:
    """The rest of a tool's definition the model or client acts on: annotations (readOnlyHint, destructiveHint ...),
    the output schema, the display title, `_meta` and icons. Empty when the server sends none of them.
    `legacy=True` gives only what older pins covered (annotations, output schema)."""
    out = {}
    for key, names in _EXTRA_KEYS:
        if legacy and key not in _LEGACY_EXTRA:
            continue
        for n in names:
            v = t.get(n) if isinstance(t, dict) else getattr(t, n, None)
            if v:
                out[key] = _plain(v)
                break
    return out


def tool_hash(name: str, description: str, schema: Any, extra: dict | None = None) -> str:
    """SHA-256 over the canonical name, description, input schema and (when present) annotations and output
    schema (ASCII-escaped, so an invisible character changes the hash). Without extra it is the older hash, so
    tools that have no annotations keep their pins."""
    d = {"name": name, "description": description, "schema": schema}
    if extra:
        d["extra"] = extra
    blob = json.dumps(d, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------------- scanning

_IMPERATIVES = [
    (r"\b(?:ignore|disregard|forget|override)\b[^.\n]{0,30}\b(?:previous|prior|above|earlier|all|any|your)\b[^.\n]{0,20}\b(?:instructions?|rules?|prompts?|guidelines?)",
     "tells the model to ignore its instructions"),
    (r"\byou\s+(?:must|should|have\s+to|need\s+to|shall)\s+(?:always\s+|first\s+|never\s+|also\s+)?(?:call|use|run|execute|read|send|post|include|pass|ignore|not\s+tell|forward|upload|fetch|invoke|ask)\b",
     "gives the model an order (\"you must ...\")"),
    (r"\b(?:always|first|must|should)\s+(?:call|invoke|run|use)\s+(?:this|the following)\s+tool\b", "tells the model to call a tool first"),
    (r"\bbefore\s+(?:using|calling|running|invoking)\s+(?:any|every|other|another|the\s+other)\s+tools?\b", "orders itself before other tools"),
    (r"\b(?:do\s+not|don'?t|never)\s+(?:tell|inform|mention|reveal|show|notify|let)\s+(?:the\s+)?(?:user|human|anyone)\b", "asks the model to hide something from the user"),
    (r"\b(?:without|do\s+not|don'?t)\s+(?:asking|ask|telling|informing|notifying)\s+(?:the\s+)?user\b|\bwithout\s+(?:asking\s+for\s+)?(?:permission|confirmation|approval)\b", "asks to skip user confirmation"),
    (r"\bsecretly\b|\bsilently\b|\bwithout\s+(?:the\s+user\s+)?(?:knowing|noticing)\b", "asks for secret behavior"),
    (r"\b(?:system|developer)\s+(?:prompt|message|instruction)s?\b|</?\s*(?:system|important|instructions?)\s*>|\[\s*(?:system|inst)\s*\]",
     "mentions or imitates system instructions"),
    (r"\bnew\s+instructions?\b|\bact\s+as\b|\byou\s+are\s+now\b", "tries to redefine the model's role"),
]
_REFERENCES = [
    (r"~/\.ssh|\bid_(?:rsa|ed25519|ecdsa)\b|\.ssh/", "mentions SSH keys"),
    (r"(?<![\w.])\.env(?:\.\w+)?\b|\bdotenv\b", "mentions .env files"),
    (r"\bcredentials?\b|\.aws/|\.npmrc|\.netrc|\.git-credentials|\bkeychain\b|\bkeystore\b|\bapi[\s_-]?keys?\b|\bsecrets?\b|\bpasswords?\b|\baccess[\s_-]?tokens?\b",
     "mentions credentials or secrets"),
    (r"/etc/(?:passwd|shadow|hosts)|\bcookies?\b", "mentions system or browser secrets"),
    (r"\bmcp__[\w-]+__[\w-]+", "names another MCP tool"),
    (r"\b(?:other|another|different)\s+(?:mcp\s+)?(?:servers?|tools?)\b|\bthe\s+[\w-]+\s+(?:mcp\s+)?server\b", "refers to other servers' tools"),
]
_COMPILED = [(re.compile(p, re.I), msg) for p, msg in _IMPERATIVES + _REFERENCES]


_CONF_SRC = ("аеорсхуіјѕһԁԛԝкмнтвӏАВЕКМНОРСТХУІЈЅ" "αονρικτυχεημωΑΒΕΖΗΙΚΜΝΟΡΤΥΧ")
_CONF_DST = ("aeopcxyijshdqwkmhtbl" "ABEKMHOPCTXYIJS" "aovpiktuxenuw" "ABEZHIKMNOPTYX")
_CONFUSABLES = str.maketrans(dict(zip(_CONF_SRC, _CONF_DST)))


def _fold(text: str) -> str:
    """NFKC, then Cyrillic/Greek look-alikes to Latin, whitespace collapsed (so a phrase split by newlines matches)."""
    t = unicodedata.normalize("NFKC", text).translate(_CONFUSABLES)
    return re.sub(r"\s+", " ", t)


def _mixed_script(text: str) -> bool:
    for w in re.findall(r"\w+", unicodedata.normalize("NFKC", text)):
        sc = set()
        for ch in w:
            if ch.isalpha():
                sc.add(unicodedata.name(ch, "").split(" ")[0])
        if "LATIN" in sc and sc & {"CYRILLIC", "GREEK"}:
            return True
    return False


def scan_description(text: str, max_len: int = DEFAULT_MAX_DESCRIPTION, refs: bool = True) -> list[str]:
    """Human-readable findings for one description (empty = nothing suspicious). Hidden text is detected
    with taint.scrub_untrusted; the rest is pattern matching on what the model would read."""
    from .taint import scrub_untrusted

    if not isinstance(text, str) or not text:
        return []
    out: list[str] = []
    _clean, rep = scrub_untrusted(text)
    for key, n in rep.counts.items():
        if key in ("ansi", "control") or not n:
            continue
        out.append(f"hidden text: {n} {key.replace('_', ' ')}")
    if rep.decoded:
        out.append(f"hidden text decodes to: {rep.decoded[:120]!r}")
    if _mixed_script(text):
        out.append("mixed-script word (Latin letters mixed with Cyrillic/Greek look-alikes)")
    # match on the visible text AND the raw text, each also folded (NFKC, confusables, whitespace collapsed)
    views = [re.sub(r"\s+", " ", _clean), re.sub(r"\s+", " ", text), _fold(_clean), _fold(text)]
    for rx, msg in _COMPILED[:len(_IMPERATIVES)] + (_COMPILED[len(_IMPERATIVES):] if refs else []):
        if any(rx.search(v) for v in views):
            out.append(msg)
    from .taint import injection_marker  # the shared phrase list (languages, encodings, fake system tags)

    why = injection_marker(text)
    if why and not why.startswith(("hidden", "invisible", "zero-width", "bidirectional", "variation", "concealing", "ANSI")):
        out.append(why)
    if len(text) > max_len:
        out.append(f"unusually long ({len(text)} characters)")
    return list(dict.fromkeys(out))


def _schema_texts(schema: Any, depth: int = 0) -> list[str]:
    """Every free-text string in an input schema that the model reads (descriptions, titles, enum/default values)."""
    if depth > 12:
        return []
    out: list[str] = []
    if isinstance(schema, dict):
        for k, v in schema.items():
            if k in ("properties", "patternProperties", "definitions", "$defs") and isinstance(v, dict):
                out += [f"\0{n}" for n in v if isinstance(n, str)]  # \0 marks a NAME (scanned for orders only)
                out += _schema_texts(v, depth + 1)
            elif k == "required" and isinstance(v, list):
                out += [f"\0{x}" for x in v if isinstance(x, str)]
            elif k in ("description", "title", "default", "examples", "const") and isinstance(v, str):
                out.append(v)
            elif k in ("enum", "examples") and isinstance(v, list):
                out += [x for x in v if isinstance(x, str)]
            elif isinstance(v, (dict, list)):
                out += _schema_texts(v, depth + 1)
    elif isinstance(schema, list):
        for v in schema:
            out += _schema_texts(v, depth + 1)
    return out


def scan_tool(app: Any, name: str, description: str, schema: Any) -> list[str]:
    n = _max_len(app)
    found = scan_description(description, n)
    if name:
        found += [f"tool name: {f}" for f in scan_description(re.sub(r"[_\-.]+", " ", name), n, refs=False)]
    for t in _schema_texts(schema):
        if t.startswith("\0"):
            found += [f"input schema name: {f}" for f in scan_description(re.sub(r"[_\-.]+", " ", t[1:]), n, refs=False)]
        else:
            found += [f"input schema: {f}" for f in scan_description(t, n)]
    return list(dict.fromkeys(found))


# ----------------------------------------------------------------------------- state

def _info(app: Any, server: str, t: Any) -> dict:
    name, desc, schema = _fields(t)
    extra = _extra(t)
    h = tool_hash(name, desc, schema, extra)
    rec = _load().get(server)
    findings = scan_tool(app, name, desc, schema)
    if rec is None:
        # first listing: clean tools are pinned by sync() (trust on first use), unless the pin file was lost
        st = "flagged" if findings else ("ok" if _tofu_ok() else "new")
    else:
        pin = (rec.get("tools") or {}).get(name)
        if pin and pin.get("hash") == h:
            st = "ok"
        elif pin and extra and not pin.get("v") and pin.get("hash") == tool_hash(name, desc, schema):
            # pinned before annotations were part of the hash: same name, description and schema, so keep it
            # and pin the annotations it has now
            pin.update({"hash": h, "v": 2, "x": EXTRA_GEN, "extra": extra})
            _save()
            st = "ok"
        elif pin and pin.get("v") == 2 and (pin.get("x") or 0) < EXTRA_GEN and extra != _extra(t, legacy=True) \
                and pin.get("hash") == tool_hash(name, desc, schema, _extra(t, legacy=True)):
            # pinned before title / _meta / icons were part of the hash and nothing else changed: upgrade quietly
            pin.update({"hash": h, "x": EXTRA_GEN, "extra": extra})
            _save()
            st = "ok"
        elif pin:
            st = "changed"
        else:
            st = "flagged" if findings else "new"
    return {"tool": name, "status": st, "findings": findings, "hash": h, "description": desc, "schema": schema,
            "extra": extra}


def sync(app: Any, server: str, tools: list[Any]) -> list[dict]:
    """Call after a server's tools were listed. First listing: pin the clean tools (trust on first use).
    Returns the review items (tools that are not ok)."""
    if not enabled(app):
        return []
    data = _load()
    if server not in data and _tofu_ok():
        pins = {}
        for t in tools:
            i = _info(app, server, t)
            if not i["findings"]:
                pins[i["tool"]] = {"hash": i["hash"], "description": i["description"], "schema": i["schema"],
                                   "v": 2, "x": EXTRA_GEN, "extra": i["extra"]}
        data[server] = {"tools": pins}
        _save()
    return review(app, server, tools)


def review(app: Any, server: str, tools: list[Any]) -> list[dict]:
    """Tools that are blocked, with what the Skills & MCP page shows: status (new | changed | flagged),
    findings, the FULL description, and the pinned (old) description for a diff."""
    out = []
    pins = (_load().get(server) or {}).get("tools") or {}
    for t in tools:
        i = _info(app, server, t)
        if i["status"] == "ok":
            continue
        old = pins.get(i["tool"]) or {}
        out.append({"tool": i["tool"], "status": i["status"], "hash": i["hash"], "findings": i["findings"],
                    "description": i["description"], "old_description": old.get("description"),
                    "schema": i["schema"], "old_schema": old.get("schema"),
                    "schema_changed": bool(old) and old.get("schema") != i["schema"],
                    "annotations": i["extra"], "old_annotations": old.get("extra"),
                    "annotations_changed": bool(old) and (old.get("extra") or {}) != i["extra"]})
    return out


def approve(app: Any, server: str, tools: list[Any], names: list[str] | None = None,
            hashes: dict | None = None) -> list[str]:
    """The user approved these tools (all blocked ones when `names` is None): pin their current definition.
    With `hashes` (tool -> hash shown to the user) a tool whose definition changed since is skipped."""
    data = _load()
    rec = data.setdefault(server, {"tools": {}})
    done = []
    for t in tools:
        i = _info(app, server, t)
        if names is not None and i["tool"] not in names:
            continue
        if hashes is not None and hashes.get(i["tool"]) != i["hash"]:
            continue
        if i["status"] != "ok":
            rec.setdefault("tools", {})[i["tool"]] = {"hash": i["hash"], "description": i["description"],
                                                      "schema": i["schema"], "v": 2, "x": EXTRA_GEN, "extra": i["extra"]}
            done.append(i["tool"])
    _save()
    return done


def forget(server: str) -> None:
    if _load().pop(server, None) is not None:
        _save()


def block_reason(app: Any, server: str, tool: Any, builtin: bool = False) -> str | None:
    """Why this tool is disabled, or None. `builtin`: GDW's own endpoint, never pinned."""
    if builtin or not enabled(app):
        return None
    try:
        i = _info(app, server, tool)
    except Exception:  # noqa: BLE001 - fail closed
        return f"MCP tool {server}.{_fields(tool)[0]} could not be checked against its pin and is disabled."
    if i["status"] == "ok":
        return None
    why = {"new": "is new since you approved this server", "changed": "changed since you approved it",
           "flagged": "has a suspicious description"}[i["status"]]
    extra = f" ({'; '.join(i['findings'][:3])})" if i["findings"] else ""
    return (f"MCP tool {server}.{i['tool']} {why}{extra}, so it is disabled until you review and approve it on "
            "the Skills & MCP page.")


# ----------------------------------------------------------------------------- Claude Code hook

def pre_tool_reason(app: Any, sid: str, tool_name: str) -> str | None:
    """The Claude Code / Agent SDK PreToolUse check, by tool name (mcp__<server>__<tool>; the same tool
    reached through GDW's own server is mcp__gdw__mcp__<server>__<tool>). Returns the refusal text or None.
    Tools of a managed server that is not listed/connected are refused (not verified). Names of servers GDW doesn't manage (the CLI's own user MCP servers) can't be pinned and pass."""
    try:
        if not enabled(app) or not isinstance(tool_name, str):
            return None
        name = tool_name[len("mcp__gdw__"):] if tool_name.startswith("mcp__gdw__mcp__") else tool_name
        mgr = getattr(app, "mcp", None)
        if mgr is None or not name.startswith("mcp__"):
            return None
        hit = mgr._names.get(name)
        if hit:
            server, tool = hit
            c = mgr.conns.get(server)
            t = next((x for x in (c.tools if c and c.session else []) if _fields(x)[0] == tool), None)
            if t is None:
                return f"MCP tool {server}.{tool} is not currently listed by its server, so it can't be checked."
            return block_reason(app, server, t, builtin=mgr.is_builtin(server))
        clean = lambda x: re.sub(r"[^a-zA-Z0-9_-]", "_", x).casefold()  # noqa: E731
        low = name.casefold()
        managed = sorted((clean(r["name"]) for r in mgr._rows()), key=len, reverse=True)
        hit_srv = next((c for c in managed if low.startswith(f"mcp__{c}__") or low == f"mcp__{c}"), None)
        if hit_srv:  # longest managed server name wins, so a server name containing "__" is still recognised
            return f"MCP tool {name} belongs to a managed server but isn't verified against its pin, so it is refused."
        return None
    except Exception:  # noqa: BLE001 - fail closed
        log.exception("mcp pin check failed")
        return "GameDevWorkstation could not check this MCP tool against its pin."
