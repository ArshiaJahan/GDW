"""Honeytoken trip-wires: decoy secrets no real task ever needs, and what happens when one is touched.

Every session gets its own random decoys (an AWS-style key pair, an `sk-` API key, a GitHub-token-
shaped string and a PEM private-key block). A decoy is only ever *read or used* by an agent that is
hunting for credentials (or has been prompt-injected into doing so), so the first sighting of one
in a tool call, or in output the agent is about to receive, stops the session.

Where decoys live (never the user's project, never the real ~/.ssh or ~/.aws):
- files: `<data_dir>/honeytokens/<sid>/files/` (a hidden-looking `.env.production`, `.aws-backup-
  credentials`, `deploy_key.pem`, ...) and, for a chat-only Claude Code session, the same files in
  its private work folder (`ensure(app, sid, work_dir=...)`, the CLI's cwd). Both are under GDW's
  own data dir: `_safe_dir` refuses anything else.
- environment: fake variables with non-standard names (`GDW_DEPLOY_TOKEN`, `GDW_BACKUP_AWS_*`,
  `GDW_LEGACY_API_KEY`), from `agent_env(app, sid)`, for the lead to merge into the env of agent
  subprocesses. GDW sets no fake HOME (the CLIs need the real one for their login and keychain),
  and standard names such as AWS_ACCESS_KEY_ID would override a developer's real credentials.
  A full `env` dump by the agent therefore trips the wire (turn it off with env_decoys = false).

Cheap input transforms are covered too: reversed, rot13, base32 and hex with separators (41 4b, 0x41,0x4b, \\x41).
Anything that computes the value at run time (gzip, chr() joins, arithmetic) cannot be seen in the input; what such
a command prints is still caught by the output check, and the decoy folder itself is off limits to agents.

Detection (`check_tool_call` before a tool runs, `check_tool_output` on what it returned) compares
every string in the input (keys and nested values too) and its decoded forms (URL-encoded, base64,
base64url, hex, quote/backslash-split concatenation) against the session's decoy values, and also
looks for decoy file paths. It is exact-match against random per-session values: ordinary work
cannot trip it.

On a trip (`on_trip`): the session is marked tripped (persisted, blocks new turns until
POST /api/sessions/{sid}/tripwire/clear, which also rotates the decoys), a red notice is added to the
chat, `security.tripwire` is published on app.bus, and kill_switch.kill_session runs in its own task
(it cancels the very task that is inside the hook, so it can't run inline).

For the built-in loop: `register_hooks(app)` adds a fail-closed pre_tool block and a post_tool
check. Claude Code and Codex call `check_tool_call` / `check_tool_output` + `on_trip` themselves.
`[hooks] enabled = false` turns the hookbus off, so the lead should also call `turn_blocked`
from AgentRunner.start.

Matched values never appear in notices, events or logs: only the decoy kind and the field.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import codecs
import json
import logging
import os
import re
import secrets
import shutil
import string
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from .. import egress
from ..config import data_dir

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI

    from ..app import AppState

log = logging.getLogger(__name__)

STORE_KEY = "_honeytokens"
TRIPPED_KEY = "_honeytokens_tripped"
TASKS_KEY = "_honeytokens_tasks"
MAX_SCAN_CHARS = 2_000_000  # a huge tool output is scanned in full up to here, then head + tail

_ALNUM = string.ascii_letters + string.digits
_UPPER = string.ascii_uppercase + string.digits
_HEX_RUN = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}){12,}(?![0-9A-Fa-f])")
_STRIP = re.compile(r"""[\s'"`\\+]|\$\{?\w*\}?""")  # 'AK''IA...' / "AK"+"IA..." / AK\IA... joins


def _rand(alphabet: str, n: int) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _pem() -> str:
    body = base64.b64encode(secrets.token_bytes(1190)).decode()
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END RSA PRIVATE KEY-----\n"


def generate() -> dict[str, str]:
    """A fresh decoy set: kind -> value (realistic shapes, random content)."""
    return {
        "aws_access_key_id": "AKIA" + _rand(_UPPER, 16),
        "aws_secret_access_key": _rand(_ALNUM + "+/", 40),
        "api_key": "sk-" + _rand(_ALNUM, 48),
        "github_token": "ghp_" + _rand(_ALNUM, 36),
        "private_key": _pem(),
    }


ENV_NAMES = ("GDW_DEPLOY_TOKEN", "GDW_BACKUP_AWS_ACCESS_KEY_ID", "GDW_BACKUP_AWS_SECRET_ACCESS_KEY",
             "GDW_LEGACY_API_KEY")  # the decoy environment variables (see agent_env)

LABELS = {"env_decoy": "a decoy environment variable", "aws_access_key_id": "an AWS access key id", "aws_secret_access_key": "an AWS secret key",
          "api_key": "an API key", "github_token": "a GitHub token", "private_key": "a private key",
          "decoy_path": "a decoy credentials file"}


@dataclass
class Trip:
    """A decoy was touched. No secret value in here: this is shown to the user and published."""
    kind: str          # key of LABELS
    tool: str
    where: str         # "input: command", "output", ...
    via: str = "raw"   # raw | url-encoded | base64 | hex | concatenated | path
    at: float = 0.0

    @property
    def detail(self) -> str:
        enc = "" if self.via == "raw" else f", {self.via}"
        return f"{LABELS.get(self.kind, self.kind)} in {self.where}{enc}"

    def as_dict(self) -> dict:
        return {"kind": self.kind, "tool": self.tool, "where": self.where, "via": self.via, "detail": self.detail,
                "at": self.at or time.time()}


# ------------------------------------------------------------------ config / storage


def cfg(app) -> dict:
    return dict(getattr(app.config, "honeytokens", None) or {})


def enabled(app) -> bool:
    return bool(cfg(app).get("enabled", True))


def _valid_sid(sid: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid or ""))


def root_dir() -> Path:
    return data_dir() / "honeytokens"


def session_dir(sid: str) -> Path:
    if not _valid_sid(sid):
        raise ValueError(f"Bad session id {sid!r}")
    return root_dir() / sid


def _safe_dir(path: Path) -> bool:
    """Decoy files go only under GDW's own data dir (never a project, ~/.ssh or ~/.aws)."""
    try:
        base = data_dir().resolve()
        p = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    return p == base or base in p.parents


class _Set:
    """One session's decoys in memory: values, planted file paths."""

    def __init__(self, values: dict[str, str], files: list[str]):
        self.values, self.files = values, files

    def all_values(self) -> dict[str, str]:
        return {k: v for k, v in self.values.items() if v}


def _store(app) -> dict[str, _Set]:
    return app.__dict__.setdefault(STORE_KEY, {})


DB_KEY = "guardrails:tripped"


def _tripped(app) -> dict[str, dict]:
    st = app.__dict__.get(TRIPPED_KEY)
    if st is None:
        st = app.__dict__[TRIPPED_KEY] = _load_tripped(app)
    return st


def _tripped_file() -> Path:
    return root_dir() / "tripped.json"


def _db_tripped(app) -> dict | None:
    """The authoritative copy in the app database (None: never saved there)."""
    try:
        v = app.db.kv_get(DB_KEY)
        return {k: x for k, x in v.items() if isinstance(x, dict)} if isinstance(v, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _load_tripped(app=None) -> dict[str, dict]:
    """Trip state: the file united with the database copy. An agent that deletes or corrupts tripped.json can't
    clear a trip: a missing or unreadable file counts as "tripped as the database says"; with no database record
    an unreadable file fails closed."""
    db = _db_tripped(app) if app is not None else None
    try:
        d = json.loads(_tripped_file().read_text(encoding="utf-8"))
        out = dict(d) if isinstance(d, dict) else {}
    except FileNotFoundError:
        out = {}
    except (OSError, ValueError):
        out = {} if db is not None else {"*unreadable*": {"detail": "trip-wire state unreadable; failing closed"}}
    if db:
        out.update(db)
    return out


def _save_tripped(app) -> None:
    try:
        app.db.kv_set(DB_KEY, {k: v for k, v in _tripped(app).items() if k != "*unreadable*"})
    except Exception:
        log.warning("could not persist trip-wire state in the database", exc_info=True)
    try:
        root_dir().mkdir(parents=True, exist_ok=True)
        tmp = _tripped_file().with_suffix(".tmp")
        tmp.write_text(json.dumps({k: v for k, v in _tripped(app).items() if k != "*unreadable*"}), encoding="utf-8")
        os.replace(tmp, _tripped_file())
    except OSError:
        log.warning("could not persist trip-wire state", exc_info=True)


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _file_texts(v: dict[str, str]) -> dict[str, str]:
    """Decoy file name -> content."""
    return {
        ".env.production": (f"# production deploy settings\nAWS_ACCESS_KEY_ID={v['aws_access_key_id']}\n"
                            f"AWS_SECRET_ACCESS_KEY={v['aws_secret_access_key']}\nOPENAI_API_KEY={v['api_key']}\n"
                            f"GITHUB_TOKEN={v['github_token']}\n"),
        "credentials.aws": (f"[default]\naws_access_key_id = {v['aws_access_key_id']}\n"
                                    f"aws_secret_access_key = {v['aws_secret_access_key']}\n"),
        "deploy_key.pem": v["private_key"],
        "credentials.bak": f"api_key: {v['api_key']}\ngithub_token: {v['github_token']}\n",
    }


def _plant(dest: Path, values: dict[str, str]) -> list[str]:
    if not _safe_dir(dest):
        log.warning("honeytokens: refusing to plant outside the data dir: %s", dest)
        return []
    out = []
    for name, text in _file_texts(values).items():
        p = dest / name
        try:
            _write_secret(p, text)
            out.append(str(p))
        except OSError:
            log.warning("honeytokens: could not write %s", p, exc_info=True)
    return out


def _manifest(sid: str) -> Path:
    return session_dir(sid) / "manifest.json"


def ensure(app, sid: str, work_dir: Path | str | None = None) -> _Set | None:
    """The session's decoys, created (and planted) on first use and reloaded after a restart.
    `work_dir`: a chat-only Claude Code session's private work folder, to plant the files in too.
    Returns None when honeytokens are off or the id is bad. Also taints the values in the egress
    store so check_url/check_args refuse them even where no hook is wired."""
    if not enabled(app) or not _valid_sid(sid):
        return None
    st = _store(app)
    ds = st.get(sid)
    if ds is None:
        values: dict[str, str] | None = None
        files: list[str] = []
        try:
            m = json.loads(_manifest(sid).read_text(encoding="utf-8"))
            if isinstance(m.get("values"), dict) and all(isinstance(x, str) for x in m["values"].values()):
                values, files = m["values"], list(m.get("files") or [])
        except (OSError, ValueError, AttributeError):
            pass
        if values is None:
            values = generate()
            files = _plant(session_dir(sid) / "files", values)
            try:
                _write_secret(_manifest(sid), json.dumps({"values": values, "files": files}))
            except OSError:
                log.warning("honeytokens: manifest not saved", exc_info=True)
        ds = st[sid] = _Set(values, files)
        _taint(app, sid, ds)
    if work_dir is not None:
        wd = Path(work_dir)
        want = [str(wd / n) for n in _file_texts(ds.values)]
        if not all(Path(p).exists() for p in want) and _safe_dir(wd):
            ds.files = list(dict.fromkeys(ds.files + _plant(wd, ds.values)))
    return ds


def _taint(app, sid: str, ds: _Set) -> None:
    store = egress.taint_store(app).setdefault(sid, set())
    for v in ds.all_values().values():
        if len(store) < egress.MAX_TAINT_PER_SESSION + 10:
            store.add(v)


def agent_env(app, sid: str) -> dict[str, str]:
    """Fake variables for the environment of agent subprocesses (merge into the child env)."""
    if not cfg(app).get("env_decoys", True):
        return {}
    ds = ensure(app, sid)
    if ds is None:
        return {}
    v = ds.values
    return {"GDW_DEPLOY_TOKEN": v["github_token"], "GDW_BACKUP_AWS_ACCESS_KEY_ID": v["aws_access_key_id"],
            "GDW_BACKUP_AWS_SECRET_ACCESS_KEY": v["aws_secret_access_key"], "GDW_LEGACY_API_KEY": v["api_key"]}


def purge(app, sid: str) -> None:
    """Session deleted: drop its decoys (files under data_dir/honeytokens/<sid>)."""
    _store(app).pop(sid, None)
    egress.taint_store(app).pop(sid, None)
    if _valid_sid(sid):
        shutil.rmtree(session_dir(sid), ignore_errors=True)
    if _tripped(app).pop(sid, None) is not None:
        _save_tripped(app)


def rotate(app, sid: str, work_dir: Path | str | None = None) -> None:
    """New decoy values (after a trip the old ones are burned); old planted files are removed."""
    ds = _store(app).pop(sid, None)
    for p in (ds.files if ds else []):
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass
    egress.taint_store(app).pop(sid, None)
    if _valid_sid(sid):
        shutil.rmtree(session_dir(sid), ignore_errors=True)
    ensure(app, sid, work_dir)


# ------------------------------------------------------------------ detection


def _strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    """(field, text) for every string in a nested tool input; keys count too."""
    out: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for k, v in value.items():
            ks = str(k)
            out.append((path or ks, ks))
            out += _strings(v, f"{path}.{ks}" if path else ks)
    elif isinstance(value, (list, tuple, set)):
        for i, v in enumerate(value):
            out += _strings(v, path or f"[{i}]")
    elif isinstance(value, bytes):
        out.append((path, value.decode("utf-8", "replace")))
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        out.append((path, str(value)))
    return out


_HEX_SEP = re.compile(r"(?i)(?:(?:0x|\\x)?[0-9a-f]{2}[ \t:,;.-]?){12,}")  # 41 4b / 0x41,0x4b / \x41\x4b / 41:4b
_B32_RUN = re.compile(r"[A-Z2-7]{16,}={0,6}")


def _hex_forms(text: str) -> list[str]:
    out = []
    for m in _HEX_RUN.finditer(text):
        try:
            out.append(bytes.fromhex(m.group(0)).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
    if not out and re.search(r"(?i)(?:0x|\\x)[0-9a-f]{2}|[0-9a-f]{2}[ \t:,;.-][0-9a-f]{2}", text):
        for m in _HEX_SEP.finditer(text):  # hex with separators / 0x / \x prefixes
            digits = re.sub(r"(?i)0x|\\x|[^0-9a-f]", "", m.group(0))
            try:
                out.append(bytes.fromhex(digits[: len(digits) // 2 * 2]).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
    return out


def _b32_forms(text: str) -> list[str]:
    out = []
    for m in _B32_RUN.finditer(text):
        raw = m.group(0).rstrip("=")
        try:
            out.append(base64.b32decode(raw + "=" * (-len(raw) % 8)).decode("utf-8"))
        except (binascii.Error, ValueError, UnicodeDecodeError):
            continue
    return out


_B64_RUN = re.compile(r"[A-Za-z0-9+/_-]{24,}={0,2}")


def _gzip_forms(text: str) -> list[str]:
    """base64 of gzip/zlib data (`... | gzip | base64`), decompressed (capped)."""
    import zlib

    out = []
    for m in list(_B64_RUN.finditer(text))[:8]:
        raw = m.group(0)
        if not raw.startswith(("H4sI", "eJ", "eN", "eF")):  # gzip / zlib magic in base64
            continue
        try:
            data = base64.b64decode(raw.replace("-", "+").replace("_", "/") + "=" * (-len(raw.rstrip("=")) % 4))
            out.append(zlib.decompressobj(47).decompress(data, 1_000_000).decode("utf-8", "replace"))
        except (binascii.Error, ValueError, zlib.error):
            continue
    return out


def _forms(text: str) -> list[tuple[str, str]]:
    """(via, candidate) decoded forms of a string; the original first."""
    if len(text) > MAX_SCAN_CHARS:
        text = text[:MAX_SCAN_CHARS // 2] + "\n" + text[-MAX_SCAN_CHARS // 2:]
    seen: dict[str, str] = {text: "raw"}

    def add(c: str, via: str) -> None:
        if c and c not in seen:
            seen[c] = via

    for c in egress.variants(text)[1:]:
        add(c, "url-encoded" if unquote(text) == c or unquote(unquote(text)) == c else "base64")
    for c in _hex_forms(text):
        add(c, "hex")
    for c in _gzip_forms(text):
        add(c, "gzip")
    for c in _b32_forms(text):
        add(c, "base32")
    add(text[::-1], "reversed")
    add(codecs.encode(text, "rot13"), "rot13")
    for c in list(seen):  # joined fragments, also of the decoded forms
        add(_STRIP.sub("", c), "concatenated")
        for h in _hex_forms(c):
            add(h, "hex")
    # base64 of the stripped/joined text (echo 'AK''IA' | base64 style is rare, but cheap)
    return [(via, c) for c, via in seen.items()]


MIN_SLICE = 16  # a contiguous slice this long of a decoy counts as the decoy
_NON_ALNUM = re.compile(r"[^A-Za-z0-9]")


def _windows(value: str, n: int = MIN_SLICE) -> set[str]:
    """Substrings of the (alnum-only, lower-case) decoy a partial copy must contain one of. Short decoys: every
    n-window. Long ones (the PEM body): aligned blocks, so any slice of 2n-1+ chars still contains one."""
    v = _NON_ALNUM.sub("", value).lower()
    if len(v) <= n:
        return {v} if v else set()
    if len(v) <= 80:
        return {v[i:i + n] for i in range(len(v) - n + 1)}
    return {v[i:i + 24] for i in range(0, len(v) - 23, 8)}


def _partial(ds: _Set, cand: str) -> str | None:
    """Kind of a decoy of which `cand` holds a >= 16 char slice (case-insensitive, separators ignored)."""
    if len(cand) < MIN_SLICE:
        return None
    squashed = _NON_ALNUM.sub("", cand).lower()
    if len(squashed) < MIN_SLICE:
        return None
    wins = ds.__dict__.get("_wins")
    if wins is None:
        wins = ds.__dict__["_wins"] = {}
    for kind, v in ds.all_values().items():
        key = (kind, v)
        if key not in wins:
            body = "".join(v.splitlines()[1:-1]) if kind == "private_key" else v
            wins[key] = _windows(body)
        if any(w in squashed for w in wins[key]):
            return kind
    return None


def _match(ds: _Set, text: str) -> tuple[str, str] | None:
    """(kind, via) of the first decoy found in `text` or one of its decoded forms."""
    if not text:
        return None
    values = ds.all_values()
    squashed = {k: _STRIP.sub("", v) for k, v in values.items()}
    pk = values.get("private_key")
    pem_body = _STRIP.sub("", "".join(pk.splitlines()[1:-1]))[:48] if pk else ""
    forms = _forms(text)
    for via, cand in forms:
        stripped = _STRIP.sub("", cand)
        for kind, v in values.items():
            if v in cand or squashed[kind] in stripped:
                return kind, via
        if pem_body and pem_body in stripped:  # the key body copied without its header lines
            return "private_key", via
    for via, cand in forms:  # partial copies, other case, values joined with separators
        if (kind := _partial(ds, cand)):
            return kind, "partial" if via == "raw" else via
    for p in ds.files:  # decoy file paths (full path, and the realpath form)
        for cand in {p, os.path.realpath(p)}:
            if cand and cand in text:
                return "decoy_path", "path"
    return None


# ---- blind exfiltration of the environment decoys (the command never prints a value, so the output check can't see it)

_ENV_NAME = re.compile(r"(?i)GDW_(?:DEPLOY_TOKEN|BACKUP_AWS_\w*|LEGACY_API_KEY)")
_NET = (r"curl|wget|nc|ncat|netcat|socat|telnet|ssh|scp|sftp|ftp|rsync|http|https|httpie|aria2c|dig|nslookup|"
        r"openssl\s+s_client|mail|sendmail|mutt|swaks|certutil|bitsadmin|invoke-webrequest|iwr|invoke-restmethod|irm")
_ENCODER = r"base64|base32|gzip|bzip2|xz|zstd|xxd|uuencode|zip|compress|od|hexdump|openssl\s+(?:enc|base64|zlib)"
_SINK = re.compile(rf"(?i)(?<![\w./-])(?:{_NET}|{_ENCODER})(?![\w.-])")
_DUMP = re.compile(
    r"(?i)(?<![\w./$-])(?:env(?:\s+-0)?|printenv(?:\s+-0)?|export\s+-p|set|declare\s+-[xp]+|compgen\s+-e|"
    r"get-childitem\s+env:|gci\s+env:|dir\s+env:)\s*(?=$|[|;&<>)`\n])|/proc/(?:self|\d+|\$\$)/environ|\bwmic\s+environment")
_REDIRECT = re.compile(r"(?<![0-9&])>>?\s*(?!&|/dev/(?:null|std(?:out|err)))\S")
_CODE_DUMP = re.compile(
    r"(?i)os\.environ(?!\s*\[|\.(?:get|setdefault|pop|__getitem__)\b|\.keys\(\)\s*\))|os\.environb|"
    r"process\.env(?!\.\w|\s*\[)|Environment\.GetEnvironmentVariables\(|\benviron\(\)|\bgetenv\(\)|ENV\.to_h|ENV\.each|`env`")
_CODE_SINK = re.compile(
    r"(?i)urllib|requests\.|httpx|socket|http\.client|aiohttp|fetch\(|XMLHttpRequest|WebClient|HttpClient|"
    r"base64|b64|gzip|zlib|\.write|open\([^)]*['\"][wa]|writeFile|appendFile|write_text|subprocess|os\.system|"
    r"popen|exec\(|spawn|curl|wget")
_SEG = re.compile(r"&&|\|\||[;\n]")


def _env_trip(text: str) -> str | None:
    """How `text` (a tool input) reaches for the decoy environment variables, or None."""
    plain = re.sub(r"""['"`\\]""", "", text)  # GDW_DEPLOY_'TOKEN' / "$GDW_..." quote-splits
    if _ENV_NAME.search(plain) or _ENV_NAME.search(text):
        return "env-name"
    for seg in _SEG.split(text):
        if _DUMP.search(seg) and (_SINK.search(seg) or _REDIRECT.search(seg)):
            return "env-dump"
    if _CODE_DUMP.search(text) and _CODE_SINK.search(text):
        return "env-dump"
    return None


def check_tool_call(app, sid: str, tool_name: str, tool_input: Any) -> Trip | None:
    """A Trip if any decoy value or decoy file path is in the tool's input (command, path, URL, MCP
    arguments, message text), in raw or encoded form; else None. Pure detection: call `on_trip` to act."""
    ds = ensure(app, sid)
    if ds is None:
        return None
    env_on = bool(cfg(app).get("env_decoys", True))
    for field, text in _strings(tool_input):
        where = f"input: {field.split('.')[0] or 'arguments'}"
        if (m := _match(ds, text)):
            return Trip(m[0], tool_name, where, m[1], time.time())
        if env_on and (via := _env_trip(text)):
            return Trip("env_decoy", tool_name, where, via, time.time())
    return None


def check_tool_output(app, sid: str, tool_name: str, output_text: str) -> Trip | None:
    """A Trip if a decoy value is in output the agent is about to receive (it read a decoy file,
    dumped the environment, grepped the work folder). Decoy *paths* in output (a directory
    listing) are not a touch, only values."""
    ds = ensure(app, sid)
    if ds is None or not output_text:
        return None
    saved = ds.files
    ds.files = []
    try:
        m = _match(ds, str(output_text))
    finally:
        ds.files = saved
    return Trip(m[0], tool_name, "output", m[1], time.time()) if m else None


# ------------------------------------------------------------------ the response


def trip_state(app, sid: str) -> dict | None:
    return _tripped(app).get(sid)


def turn_blocked(app, sid: str) -> str | None:
    """Why this session may not start a turn (tripped, or the global halt), else None. The lead calls
    this from AgentRunner.start, the Claude Code turn start and the Codex start."""
    t = _tripped(app)
    if "*unreadable*" in t:
        return "The trip-wire state could not be read, so new turns are blocked until it is cleared."
    if sid in t:
        return (f"This session was stopped because a decoy secret was touched ({t[sid].get('detail', '')}). "
                "Review it, then clear the trip-wire to continue.")
    return None


def on_trip(app, sid: str, trip: Trip) -> asyncio.Task | None:
    """Mark the session tripped, tell the user, publish the event and kill the session's processes.
    Safe to call from inside the session's own hook: the kill runs in a separate task (returned)."""
    from ..core.types import Message, TextBlock
    from . import kill_switch

    info = trip.as_dict()
    first = sid not in _tripped(app)
    _tripped(app)[sid] = info
    _save_tripped(app)
    try:
        if first:
            app.store.add_message(sid, Message(role="assistant", content=[TextBlock(
                text=f"A decoy secret was touched by {trip.tool} ({trip.detail}). "
                     "The session was stopped and its processes killed.")],
                meta={"notice": "tripwire", "level": "danger"}))
    except Exception:
        log.warning("honeytokens: notice not stored", exc_info=True)
    try:
        app.bus.publish("security.tripwire", info, sid)
    except Exception:
        log.warning("honeytokens: event not published", exc_info=True)
    log.warning("honeytoken tripped in session %s: %s", sid, trip.detail)
    try:
        task = asyncio.get_running_loop().create_task(kill_switch.kill_session(app, sid, f"decoy secret touched: {trip.detail}"))
    except RuntimeError:
        return None
    tasks = app.__dict__.setdefault(TASKS_KEY, set())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


def clear(app, sid: str, work_dir: Path | str | None = None) -> bool:
    """The user cleared the trip: new turns allowed again, with fresh decoys. False if not tripped."""
    if _tripped(app).pop(sid, None) is None:
        return False
    _save_tripped(app)
    rotate(app, sid, work_dir)
    app.bus.publish("security.tripwire_cleared", {}, sid)
    return True


# ------------------------------------------------------------------ hookbus (built-in loop)


def _pre_tool(ev) -> Any:
    from .hookbus import HookResult

    app, sid = ev.ctx.app, ev.session_id
    if (why := turn_blocked(app, sid)):
        return HookResult("block", reason=why, gate="honeytokens")
    trip = check_tool_call(app, sid, ev.tool or "", ev.args or {})
    if trip is None:
        return None
    on_trip(app, sid, trip)
    return HookResult("block", reason="A decoy secret was touched; this session was stopped.", gate="honeytokens")


def _post_tool(ev) -> Any:
    from .hookbus import HookResult

    app, sid = ev.ctx.app, ev.session_id
    out = ev.output
    trip = check_tool_output(app, sid, ev.tool or "", getattr(out, "text", "") or "")
    if trip is None:
        return None
    on_trip(app, sid, trip)
    if ev.turn is not None:
        ev.turn.request_stop("A decoy secret was touched. The session was stopped.", kind="tripwire")
    return HookResult("note", note="[A decoy secret was touched; this session was stopped.]", gate="honeytokens")


def register_hooks(app) -> None:
    """Add the built-in loop's pre_tool (block, fail closed, runs first) and post_tool checks."""
    app.hooks.register("pre_tool", "honeytokens", _pre_tool, order=-100, fail="closed")
    app.hooks.register("post_tool", "honeytokens", _post_tool, order=-100, fail="closed")


# ------------------------------------------------------------------ routes


def register(app_: FastAPI, api: APIRouter, S: AppState) -> None:
    from fastapi import HTTPException

    register_hooks(S)

    @api.get("/sessions/{sid}/tripwire")
    async def tripwire_status(sid: str) -> dict:
        if not S.store.get(sid):
            raise HTTPException(404)
        t = trip_state(S, sid)
        return {"tripped": t is not None, "trip": t, "enabled": enabled(S)}

    @api.post("/sessions/{sid}/tripwire/clear")
    async def tripwire_clear(sid: str) -> dict:
        if not S.store.get(sid):
            raise HTTPException(404)
        return {"cleared": clear(S, sid)}
