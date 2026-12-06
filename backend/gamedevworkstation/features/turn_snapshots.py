"""Whole-project snapshots before every agent turn, with rollback.

GDW's per-file snapshots (services.snapshot, the Changes card) only see files the agent wrote
through its file tools. Files created, deleted or moved by shell commands (`rm -rf Assets/Art`,
`mv`, generators) are not recoverable that way. This module snapshots the session's whole project
folder before a turn so any such change can be diffed and rolled back.

Storage (under `<data_dir>/turn-snapshots/`), the same on every platform:
- `blobs/<aa>/<sha256>`: immutable, content-addressed file copies shared by every snapshot (so an
  unchanged file costs nothing the second time). On macOS a blob is an APFS clone
  (`clonefile(2)`, instant and space-efficient); elsewhere, or if cloning fails, a plain copy.
  Never a hardlink to a live file (an in-place edit by the agent would corrupt the snapshot).
- Files over `max_file_mb` (Unity FBX, audio, textures): on macOS they are cloned like any other file (APFS clones cost
  no space or time), so a deleted big file is diffed and restored. Where cloning is not available they are only
  recorded (type `b`: size, mtime, hash), the diff shows them as "large file changed/deleted (not restorable)" and a
  restore says so.
- `<session>/<snap>.manifest.json` (path -> entry) and `<snap>.meta.json` (small, for listing).
The project's own files never go through git: `.git` is excluded from the file scan. Separately, the small, critical
git metadata is saved with each snapshot (`<snap>.git.json`, blobs in the same store): HEAD and the other top-level
files of .git, refs/**, packed-refs, config, info/, hooks/, logs/ (reflogs) and the index when it is under
`git_index_mb`. NOT objects/ (commits, trees, file contents: too big; they stay in the repository). Restoring that
metadata is a separate, explicit choice (`restore(..., git=True)`, the POST body `{"git": true}`), never part of a
default restore. After `rm -rf .git` the objects are gone and cannot be brought back from a snapshot: the restore result says so
(`git.objects_missing`, `git.dangling_refs`) and points at `git fetch` from the remote whose URL was restored in config.
The stash, worktrees' own git dirs and submodule git dirs are not captured. A restore never deletes refs created after the snapshot.

Scope: the project folder minus Library/ Temp/ Logs/ obj/ Build(s)/ UserSettings/ (unless
`include_library`), `.git`/`.hg`/`.svn`/`node_modules` at any depth, and symlinks whose target
leaves the project (recorded as skipped, never followed, never recreated or removed by restore).

Public API (sync; call with asyncio.to_thread from async code, or use `on_turn_start`):
    take(app, session, reason, *, turn_id=None) -> snapshot_id | None   (None: disabled)
    diff(app, snapshot_id) -> [{"path", "change": "added"|"modified"|"deleted", "restorable"?, "note"?}]
    restore(app, snapshot_id, paths=None) -> {"restored", "deleted", "skipped", "undo_snapshot",
                                              "not_restorable": [paths], "note"?}
    list_snapshots(app, session_id) -> [meta, newest first]
    forget_session(app, session_id)
    on_turn_start(app, session)            async, for harnesses without hookbus events
    register_hooks(app)                    built-in loop: first model_call of each main turn
    register(app_, api, S)                 GET .../turn-snapshots, GET .../{snap}/diff, POST .../{snap}/restore

Config (`[turn_snapshots]`, read via `app.config.turn_snapshots`, all optional):
    enabled = true, include_library = false, max_per_session = 20, max_total_mb = 5000,
    max_file_mb = 50, max_files = 200000, git_metadata = true, git_index_mb = 20.

Failures are loud, never silent: take() raises SnapshotError; on_turn_start (all harnesses) publishes a
`turn_snapshot.error` bus event, logs, records `status(session_id)` and posts a "No snapshot for this turn: <reason>"
notice in the chat (the turn still runs). take() refuses obviously wrong roots (home, /, ~/Documents, ~/Desktop, the
GDW data folder ...). `unchanged_since(app, session, snap)` is the cheap stat check that lets a turn reuse the
snapshot taken at the end of the previous one. restore() raises SnapshotError and changes nothing it
cannot undo: it takes a fresh snapshot of the current state first and refuses while the session runs.
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat as statmod
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, FastAPI, HTTPException

if TYPE_CHECKING:
    from ..app import AppState

log = logging.getLogger("gdw.turn_snapshots")

TOP_EXCLUDE = {"Library", "Temp", "Logs", "obj", "Builds", "Build", "UserSettings", "MemoryCaptures"}
ANY_EXCLUDE = {".git", ".hg", ".svn", "node_modules"}
ALWAYS_EXCLUDE = {".git", ".hg", ".svn"}
DEFAULTS: dict[str, Any] = {"enabled": True, "include_library": False, "max_per_session": 20,
                            "max_total_mb": 5000, "max_file_mb": 50, "max_files": 200_000,
                            "git_metadata": True, "git_index_mb": 20}
_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SNAP = re.compile(r"^[0-9]{13}-[0-9a-f]{8}$")
_LOCK = threading.RLock()


class SnapshotError(RuntimeError):
    pass


# ------------------------------------------------------------------ config / paths


def cfg(app: Any) -> dict[str, Any]:
    raw = getattr(getattr(app, "config", None), "turn_snapshots", None) or {}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k in DEFAULTS})
    return out


def store_root() -> Path:
    from ..config import data_dir
    p = data_dir() / "turn-snapshots"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _sdir(sid: str) -> Path:
    if not _ID.match(sid or ""):
        raise SnapshotError(f"bad session id {sid!r}")
    return store_root() / sid


def _blob(sha: str) -> Path:
    return store_root() / "blobs" / sha[:2] / sha


def _write_json(p: Path, obj: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".{secrets.token_hex(3)}.tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, p)


# ------------------------------------------------------------------ file primitives


_clonefile = None
if sys.platform == "darwin":
    try:
        _clonefile = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).clonefile
        _clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        _clonefile.restype = ctypes.c_int
    except (OSError, AttributeError):
        _clonefile = None


def _copy_file(src: Path, dst: Path) -> None:
    """Copy a regular file (never following a symlink at src): APFS clone when possible."""
    if _clonefile is not None:
        if _clonefile(os.fsencode(src), os.fsencode(dst), 1) == 0:  # CLONE_NOFOLLOW
            return
        if os.path.lexists(dst):
            os.unlink(dst)
    fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not statmod.S_ISREG(os.fstat(fd).st_mode):
            raise SnapshotError(f"not a regular file: {src}")
        with os.fdopen(fd, "rb", closefd=False) as fin, open(dst, "wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
    finally:
        os.close(fd)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(fd, "rb", closefd=False) as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
    finally:
        os.close(fd)
    return h.hexdigest()


class _NoClone(OSError):
    """A big file can't be cloned here and is too big to copy."""


def _ensure_blob(src: Path, sha: str, clone_only: bool = False) -> None:
    b = _blob(sha)
    if b.exists():
        return
    b.parent.mkdir(parents=True, exist_ok=True)
    tmp = b.with_name(b.name + f".{secrets.token_hex(3)}.tmp")
    try:
        if clone_only:
            if _clonefile is None or _clonefile(os.fsencode(src), os.fsencode(tmp), 1) != 0:
                if os.path.lexists(tmp):
                    os.unlink(tmp)
                raise _NoClone(f"can't clone {src.name}")
        else:
            _copy_file(src, tmp)
        os.chmod(tmp, 0o444)
        os.replace(tmp, b)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


# ------------------------------------------------------------------ scanning


_SYSTEM_TOP = {"Users", "Volumes", "Applications", "System", "Library", "private", "usr", "opt", "var", "etc", "home"}


def _check_folder(folder: str | None) -> Path:
    if not folder:
        raise SnapshotError("session has no project folder")
    p = Path(folder).expanduser()
    try:
        real = p.resolve(strict=True)
    except OSError as e:
        raise SnapshotError(f"project folder not found: {folder}") from e
    if not real.is_dir():
        raise SnapshotError(f"project folder is not a directory: {folder}")
    if len(real.parts) < 3 or real == Path.home().resolve() or real == Path(real.anchor):
        raise SnapshotError(f"refusing to snapshot {real} (too broad)")
    home = Path.home().resolve()
    broad = {home / n for n in ("Documents", "Desktop", "Downloads", "Library", "Movies", "Music", "Pictures",
                                "Public", "Applications")}
    if real in broad or real.parent == Path(real.anchor) and real.name in _SYSTEM_TOP:
        raise SnapshotError(f"refusing to snapshot {real} (too broad: pick the project folder itself)")
    try:
        from ..config import data_dir
        dd = data_dir().resolve()
    except Exception:  # noqa: BLE001
        dd = None
    if dd is not None and (real == dd or real.is_relative_to(dd) or dd.is_relative_to(real)):
        raise SnapshotError(f"refusing to snapshot {real} (it holds GameDevWorkstation's own data folder)")
    return real


def _excluded(rel_parts: tuple[str, ...], name: str, c: dict) -> bool:
    if name in ALWAYS_EXCLUDE:
        return True
    if name in ANY_EXCLUDE and name != "node_modules":
        return True
    if name == "node_modules":
        return not c["include_library"]
    return not rel_parts and name in TOP_EXCLUDE and not c["include_library"]


def _link_inside(root: Path, link: Path, target: str) -> bool:
    """True when the symlink resolves (fully, through any other links) inside the project root."""
    try:
        return Path(os.path.realpath(link)).is_relative_to(root)
    except (OSError, ValueError):
        return False


def _scan(root: Path, c: dict) -> dict[str, dict]:
    """rel path (posix) -> {t: f|l|d|x, ...}. Never follows symlinks. Raises past max_files."""
    out: dict[str, dict] = {}
    cap = int(c["max_file_mb"]) * 1024 * 1024
    max_files = int(c["max_files"])
    stack: list[tuple[Path, tuple[str, ...]]] = [(root, ())]
    while stack:
        d, parts = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError as e:
            raise SnapshotError(f"can't read {d}: {e}") from e
        for e in it:
            if _excluded(parts, e.name, c):
                continue
            rel = "/".join((*parts, e.name))
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            m = st.st_mode
            if statmod.S_ISLNK(m):
                try:
                    tgt = os.readlink(e.path)
                except OSError:
                    continue
                if _link_inside(root, Path(e.path), tgt):
                    out[rel] = {"t": "l", "target": tgt}
                else:
                    out[rel] = {"t": "x", "why": "link-outside"}
            elif statmod.S_ISDIR(m):
                out[rel] = {"t": "d"}
                stack.append((Path(e.path), (*parts, e.name)))
            elif statmod.S_ISREG(m):
                ent = {"t": "f", "size": st.st_size, "mtime": st.st_mtime_ns, "ctime": st.st_ctime_ns,
                       "ino": st.st_ino, "mode": statmod.S_IMODE(m)}
                if st.st_size > cap:  # big: clone it where that is free, else record it only (not restorable)
                    ent["big"] = True
                    if _clonefile is None:
                        ent["t"] = "b"
                out[rel] = ent
            else:
                out[rel] = {"t": "x", "why": "special"}
            if len(out) > max_files:
                raise SnapshotError(
                    f"the project has more than {max_files:,} files, so this turn has no snapshot. To raise the limit, "
                    f"add `max_files = {max_files * 2}` under a `[turn_snapshots]` heading in GameDevWorkstation's "
                    f"config.toml and restart it (a bigger limit makes each snapshot slower; folders like Library/ "
                    f"and node_modules are already left out)")
    return out


def _same_stat(a: dict, b: dict) -> bool:
    return all(a.get(k) == b.get(k) for k in ("size", "mtime", "ctime", "ino", "mode"))


_FILE = ("f", "b")  # stored file kinds: restorable copy / large file recorded only


# ------------------------------------------------------------------ git metadata (never objects/)

_GIT_DIRS = ("refs", "info", "hooks", "logs")
_GIT_FILE_CAP = 1 << 20          # one metadata file over this is not saved (packed-refs of a huge repo, ...)
_GIT_MAX_FILES = 20_000


def _git_capture(root: Path, c: dict, store: bool = True) -> dict:
    """The git metadata of `root` as {"present", "kind", "entries": {rel-to-.git: {sha,size,mode}}, "head", "refs",
    "notes"}. store=False hashes only (for diffs). Never raises."""
    doc: dict[str, Any] = {"present": False, "kind": None, "entries": {}, "head": None, "refs": {}, "notes": []}
    if not c.get("git_metadata", True):
        doc["notes"].append("git metadata snapshots are off (git_metadata = false)")
        return doc
    g = root / ".git"
    try:
        m = os.lstat(g).st_mode
    except OSError:
        return doc
    if statmod.S_ISLNK(m):
        doc["notes"].append(".git is a symlink: not captured")
        return doc
    if statmod.S_ISREG(m):  # a linked worktree / submodule: the real git dir is elsewhere
        try:
            doc.update(present=True, kind="file", gitfile=g.read_text("utf-8", errors="replace")[:4096])
        except OSError:
            pass
        doc["notes"].append(".git is a file (linked worktree): its git dir is outside the project and not captured")
        return doc
    if not statmod.S_ISDIR(m):
        return doc
    doc.update(present=True, kind="dir")
    index_cap = int(c.get("git_index_mb", 20)) * 1024 * 1024
    ents = doc["entries"]

    def add(path: Path, rel: str, cap: int) -> None:
        if len(ents) >= _GIT_MAX_FILES or rel.endswith(".lock") or rel in ("gc.pid", "gc.log"):
            return
        try:
            st = os.lstat(path)
            if not statmod.S_ISREG(st.st_mode):
                return
            if st.st_size > cap:
                doc["notes"].append(f"{rel} is over {cap // (1024 * 1024) or 1} MB: not saved")
                return
            sha = _sha256(path)
            if store:
                _ensure_blob(path, sha)
            ents[rel] = {"sha": sha, "size": st.st_size, "mode": statmod.S_IMODE(st.st_mode)}
        except (OSError, SnapshotError) as ex:
            log.warning("turn snapshot: git metadata %s skipped: %s", rel, ex)

    try:
        for e in os.scandir(g):
            if e.is_file(follow_symlinks=False):
                add(Path(e.path), e.name, index_cap if e.name == "index" else _GIT_FILE_CAP)
        for d in _GIT_DIRS:
            base = g / d
            if not base.is_dir() or base.is_symlink():
                continue
            for dp, dn, fn in os.walk(base):
                dn[:] = [x for x in dn if not os.path.islink(os.path.join(dp, x))]
                for n in fn:
                    pth = Path(dp) / n
                    add(pth, pth.relative_to(g).as_posix(), _GIT_FILE_CAP)
    except OSError as ex:
        doc["notes"].append(f"git metadata partly unreadable: {ex}")
    if len(ents) >= _GIT_MAX_FILES:
        doc["notes"].append(f"git metadata truncated at {_GIT_MAX_FILES} files")
    doc["head"], doc["refs"] = _git_refs(g)
    return doc


def _git_refs(g: Path) -> tuple[str | None, dict[str, str]]:
    """(HEAD text, ref name -> sha) read from loose refs and packed-refs."""
    refs: dict[str, str] = {}
    try:
        for line in (g / "packed-refs").read_text("utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) == 2 and not line.startswith(("#", "^")) and re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
                refs[parts[1]] = parts[0]
    except OSError:
        pass
    base = g / "refs"
    if base.is_dir() and not base.is_symlink():
        for dp, dn, fn in os.walk(base):
            for n in fn:
                pth = Path(dp) / n
                try:
                    txt = pth.read_text("utf-8", errors="replace").strip()
                except OSError:
                    continue
                if re.fullmatch(r"[0-9a-f]{40,64}", txt):
                    refs[pth.relative_to(g).as_posix()] = txt
    try:
        head = (g / "HEAD").read_text("utf-8", errors="replace").strip()
    except OSError:
        head = None
    return head, refs


def _git_summary(doc: dict) -> dict:
    return {"present": doc["present"], "kind": doc["kind"], "files": len(doc["entries"]), "refs": len(doc["refs"]),
            "head": doc["head"], "notes": doc["notes"][:5]}


def _load_git(snapshot_id: str) -> dict | None:
    for sd in store_root().iterdir():
        gp = sd / f"{snapshot_id}.git.json"
        if sd.name != "blobs" and gp.is_file():
            try:
                return json.loads(gp.read_text("utf-8"))
            except (OSError, ValueError):
                return None
    return None


def git_diff(app: Any, snapshot_id: str) -> dict:
    """How the git metadata (refs, HEAD, config, hooks, index ...) differs now from the snapshot:
    {"saved": bool, "present_now": bool, "changes": [{"path", "change"}]}. Paths are relative to .git."""
    meta, _ = _load(snapshot_id)
    saved = _load_git(snapshot_id)
    root = _check_folder(meta["folder"])
    now = _git_capture(root, cfg(app), store=False)
    if not saved or not saved.get("present"):
        return {"saved": False, "present_now": now["present"], "changes": []}
    out = []
    for rel, e in saved["entries"].items():
        cur = now["entries"].get(rel)
        if cur is None:
            out.append({"path": rel, "change": "deleted"})
        elif cur["sha"] != e["sha"]:
            out.append({"path": rel, "change": "modified"})
    out += [{"path": rel, "change": "added"} for rel in now["entries"] if rel not in saved["entries"]]
    out.sort(key=lambda x: x["path"])
    return {"saved": True, "present_now": now["present"], "changes": out}


def _git_missing_commits(g: Path, root: Path, shas: list[str]) -> list[str] | None:
    """The shas that are not in the repository's object database (None: git not usable to tell)."""
    import subprocess

    if not shas:
        return []
    if not (g / "objects").is_dir():
        return list(shas)
    try:
        r = subprocess.run(["git", "--git-dir", str(g), "cat-file", "--batch-check"], input="\n".join(shas) + "\n",
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, cwd=root,
                           env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 and not r.stdout:
        return None
    return [ln.split()[0] for ln in r.stdout.splitlines() if ln.strip().endswith("missing")]


def _restore_git(root: Path, doc: dict | None) -> dict:
    """Write the snapshot's git metadata back into root/.git. Only called when the user asked for it."""
    if not doc or not doc.get("present"):
        raise SnapshotError("this snapshot has no .git metadata to restore (the project was not a git repository then, "
                            "or git_metadata was off)")
    g = root / ".git"
    try:
        m = os.lstat(g).st_mode
    except FileNotFoundError:
        m = None
    if m is not None and statmod.S_ISLNK(m):
        raise SnapshotError(".git is a symlink; refusing to write through it")
    if doc["kind"] == "file":
        if m is None and doc.get("gitfile"):
            g.write_text(doc["gitfile"], encoding="utf-8")
            return {"restored": 1, "unchanged": 0, "objects_missing": None, "dangling_refs": [],
                    "note": "restored the .git file; the git dir it points to was outside the snapshot"}
        return {"restored": 0, "unchanged": 1, "objects_missing": None, "dangling_refs": [],
                "note": ".git exists already (a linked worktree pointer); nothing restored"}
    if m is not None and not statmod.S_ISDIR(m):
        raise SnapshotError(".git exists and is not a directory; refusing to replace it")
    had_objects = (g / "objects").is_dir()
    g.mkdir(exist_ok=True)
    for sub in ("objects/info", "objects/pack"):  # an empty but valid object store, so git can run and fetch
        (g / sub).mkdir(parents=True, exist_ok=True)
    restored = unchanged = 0
    for rel in sorted(doc["entries"]):
        e = doc["entries"][rel]
        if not _GIT_REL.fullmatch(rel):
            continue
        leaf = g / rel
        try:
            if os.path.isfile(leaf) and not os.path.islink(leaf) and _sha256(leaf) == e["sha"]:
                unchanged += 1
                continue
        except OSError:
            pass
        blob = _blob(e["sha"])
        if not blob.is_file():
            raise SnapshotError(f"snapshot data for .git/{rel} is missing")
        leaf = _make_parent(g, rel)
        if os.path.lexists(leaf) and statmod.S_ISDIR(os.lstat(leaf).st_mode):
            shutil.rmtree(leaf)
        tmp = leaf.with_name(leaf.name + f".gdwrestore{secrets.token_hex(3)}")
        try:
            _copy_file(blob, tmp)
            os.chmod(tmp, e.get("mode", 0o644) | 0o200)
            os.replace(tmp, leaf)
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        restored += 1
    refs = dict(doc.get("refs") or {})
    missing = _git_missing_commits(g, root, sorted(set(refs.values())))
    dangling = sorted(n for n, sha in refs.items() if missing is None or sha in set(missing))[:100] if missing else []
    res: dict[str, Any] = {"restored": restored, "unchanged": unchanged, "objects_missing": not had_objects,
                           "dangling_refs": dangling}
    if not had_objects:
        res["note"] = ("Restored the git metadata (HEAD, branches, tags, config, hooks, index) but NOT the commits: git "
                       "objects are not part of snapshots and .git/objects was gone, so every restored branch points at "
                       "a commit that no longer exists. Get the objects back with `git fetch` (the remote URL in config "
                       "was restored) or from a backup or another clone.")
    elif dangling:
        res["note"] = (f"{len(dangling)} restored ref(s) point at commits that are not in this repository (garbage "
                       "collected or lost); run `git fetch` or check `git reflog`.")
    elif missing is None:
        res["objects_missing"] = None
        res["note"] = "Restored the git metadata; could not check the commits (git is not available)."
    return res


_GIT_REL = re.compile(r"^(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9_.@+=,~ -]+(?:/[A-Za-z0-9_.@+=,~ -]+)*$")


# ------------------------------------------------------------------ manifests


def _load(snapshot_id: str) -> tuple[dict, dict]:
    """(meta, entries) for a snapshot id; SnapshotError if unknown."""
    if not _SNAP.match(snapshot_id or ""):
        raise SnapshotError("unknown snapshot")
    for sd in store_root().iterdir():
        mp = sd / f"{snapshot_id}.meta.json"
        if sd.name != "blobs" and mp.is_file():
            try:
                meta = json.loads(mp.read_text("utf-8"))
                entries = json.loads((sd / f"{snapshot_id}.manifest.json").read_text("utf-8"))
            except (OSError, ValueError) as e:
                raise SnapshotError(f"snapshot {snapshot_id} is unreadable: {e}") from e
            return meta, entries
    raise SnapshotError("unknown snapshot")


def list_snapshots(app: Any, session_id: str) -> list[dict]:
    sd = _sdir(session_id)
    out = []
    if sd.is_dir():
        for mp in sd.glob("*.meta.json"):
            try:
                out.append(json.loads(mp.read_text("utf-8")))
            except (OSError, ValueError):
                continue
    out.sort(key=lambda m: m["id"], reverse=True)
    return out


def _session_of(snapshot_id: str) -> str:
    return _load(snapshot_id)[0]["session_id"]


# ------------------------------------------------------------------ take


def take(app: Any, session: dict, reason: str, *, turn_id: str | None = None, _prune: bool = True) -> str | None:
    c = cfg(app)
    if not c["enabled"]:
        return None
    sid = session.get("id") or ""
    sd = _sdir(sid)
    root = _check_folder(session.get("folder"))
    with _LOCK:
        t0 = time.time()
        scan = _scan(root, c)
        prev = _latest_entries(sid)
        entries: dict[str, dict] = {}
        for rel, e in scan.items():
            if e["t"] in _FILE:
                p = prev.get(rel)
                src = root / rel
                if (p and p.get("t") == e["t"] and p.get("sha") and _same_stat(p, e)
                        and (e["t"] == "b" or _blob(p["sha"]).exists())):
                    e["sha"] = p["sha"]
                else:
                    try:
                        sha = _sha256(src)
                        if e["t"] == "f":
                            _ensure_blob(src, sha, clone_only=bool(e.get("big")))
                        else:
                            e["sha"] = sha
                    except _NoClone:  # a big file on a volume without clones: record only
                        e["t"], e["sha"] = "b", sha
                        entries[rel] = e
                        continue
                    except OSError as ex:
                        # vanished or unreadable mid-scan: record as skipped, loudly in the log
                        log.warning("turn snapshot: skipping %s: %s", rel, ex)
                        e = {"t": "x", "why": "unreadable"}
                    else:
                        e["sha"] = sha
            entries[rel] = e
        snap = f"{int(time.time() * 1000):013d}-{secrets.token_hex(4)}"
        try:
            gdoc = _git_capture(root, c)
        except Exception:  # noqa: BLE001 — the file snapshot must not fail because of git metadata
            log.warning("turn snapshot: git metadata not captured", exc_info=True)
            gdoc = {"present": False, "kind": None, "entries": {}, "head": None, "refs": {}, "notes": ["git capture failed"]}
        meta = {"id": snap, "session_id": sid, "ts": time.time(), "reason": reason, "turn_id": turn_id,
                "folder": str(root), "files": sum(1 for e in entries.values() if e["t"] in ("f", "l", "b")),
                "skipped": sum(1 for e in entries.values() if e["t"] == "x"),
                "large_not_restorable": sum(1 for e in entries.values() if e["t"] == "b"),
                "bytes": sum(e.get("size", 0) for e in entries.values()), "took_s": round(time.time() - t0, 3),
                "git": _git_summary(gdoc)}
        _write_json(sd / f"{snap}.git.json", gdoc)
        _write_json(sd / f"{snap}.manifest.json", entries)
        _write_json(sd / f"{snap}.meta.json", meta)
        if _prune:
            _prune_all(app, keep={snap})
        return snap


def _latest_entries(sid: str) -> dict:
    sd = _sdir(sid)
    metas = sorted(sd.glob("*.meta.json")) if sd.is_dir() else []
    if not metas:
        return {}
    try:
        return json.loads((sd / metas[-1].name.replace(".meta.json", ".manifest.json")).read_text("utf-8"))
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------------ diff


def _current(root: Path, c: dict, entries: dict) -> dict[str, dict]:
    """Current scan with sha filled in (reusing the snapshot's sha when stat is unchanged)."""
    cur = _scan(root, c)
    for rel, e in cur.items():
        if e["t"] not in _FILE:
            continue
        s = entries.get(rel)
        if s and s.get("t") == "b" and e["t"] == "f":  # recorded only when taken (no clone then)
            e["t"] = "b"
        if s and s.get("t") in _FILE and _same_stat(s, e):
            e["sha"] = s["sha"]
        else:
            try:
                e["sha"] = _sha256(root / rel)
            except OSError:
                e["t"], e["why"] = "x", "unreadable"
    return cur


def _differs(s: dict, e: dict) -> bool:
    if s["t"] != e["t"]:
        return True
    if s["t"] in _FILE:
        return s["sha"] != e["sha"] or s.get("mode") != e.get("mode")
    if s["t"] == "l":
        return s["target"] != e["target"]
    return False


def _large_note(kind: str) -> dict:
    return {"restorable": False, "large": True, "note": f"large file {kind} (not restorable)"}


def _compute(snap_root_meta: dict, entries: dict, c: dict) -> tuple[Path, dict, list[dict]]:
    root = _check_folder(snap_root_meta["folder"])
    cur = _current(root, c, entries)
    changes: list[dict] = []
    for rel, s in entries.items():
        if s["t"] in ("d", "x"):
            continue
        e = cur.get(rel)
        big = s["t"] == "b"
        if e is None or e["t"] == "d":
            changes.append({"path": rel, "change": "deleted", **(_large_note("deleted") if big else {})})
        elif e["t"] == "x":
            if e.get("why") == "link-outside":  # replaced by a link out of the project: restorable
                changes.append({"path": rel, "change": "modified"})
        elif _differs(s, e):
            changes.append({"path": rel, "change": "modified", **(_large_note("changed") if big else {})})
    for rel, e in cur.items():
        if e["t"] in ("f", "l", "b") and (rel not in entries or entries[rel]["t"] == "d"):
            changes.append({"path": rel, "change": "added", **(_large_note("added") if e["t"] == "b" else {})})
    changes.sort(key=lambda x: x["path"])
    return root, cur, changes


def diff(app: Any, snapshot_id: str) -> list[dict]:
    meta, entries = _load(snapshot_id)
    return _compute(meta, entries, cfg(app))[2]


def before_reader(snapshot_id: str, max_bytes: int = 512 * 1024) -> Callable[[str], str | None]:
    """Read-only: a function rel_path -> the text of that file as it was in the snapshot (None when it was
    absent, not a regular file, over `max_bytes`, or unreadable). Loads the manifest once."""
    try:
        entries = _load(snapshot_id)[1]
    except SnapshotError:
        entries = {}

    def read(rel: str) -> str | None:
        e = entries.get(rel)
        if not e or e.get("t") != "f" or not e.get("sha"):
            return None
        try:
            p = _blob(e["sha"])
            return p.read_text("utf-8", errors="replace") if p.stat().st_size <= max_bytes else None
        except OSError:
            return None
    return read


# ------------------------------------------------------------------ restore


def _norm_rel(p: str) -> str:
    if not isinstance(p, str) or not p or p.startswith("/") or "\\" in p or "\0" in p:
        raise SnapshotError(f"bad path {p!r}")
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if not parts or ".." in parts:
        raise SnapshotError(f"bad path {p!r}")
    return "/".join(parts)


def _selected(rel: str, sel: list[str] | None) -> bool:
    return sel is None or any(rel == s or rel.startswith(s + "/") for s in sel)


def _parent_clean(root: Path, rel: str) -> bool:
    """No component above the leaf is a symlink (so nothing is reached through a link)."""
    cur = root
    for part in rel.split("/")[:-1]:
        cur = cur / part
        try:
            if statmod.S_ISLNK(os.lstat(cur).st_mode):
                return False
        except OSError:
            return True  # missing: nothing to delete there
    return True


def _make_parent(root: Path, rel: str) -> Path:
    """Create the parent dirs of rel inside root. A symlink/file in the way is unlinked (the link
    itself, never its target) and replaced by a real directory. Returns the leaf path."""
    cur = root
    for part in rel.split("/")[:-1]:
        cur = cur / part
        try:
            m = os.lstat(cur).st_mode
        except FileNotFoundError:
            os.mkdir(cur)
            continue
        if statmod.S_ISDIR(m):
            continue
        os.unlink(cur)
        os.mkdir(cur)
    return cur / rel.rsplit("/", 1)[-1]


def _remove(leaf: Path) -> None:
    try:
        m = os.lstat(leaf).st_mode
    except FileNotFoundError:
        return
    if statmod.S_ISDIR(m):
        shutil.rmtree(leaf)  # does not follow symlinks inside
    else:
        os.unlink(leaf)


def _write_entry(root: Path, rel: str, s: dict) -> bool:
    if s["t"] == "f":
        blob = _blob(s["sha"])
        if not blob.is_file():
            raise SnapshotError(f"snapshot data for {rel} is missing")
        leaf = _make_parent(root, rel)
        if os.path.lexists(leaf) and statmod.S_ISDIR(os.lstat(leaf).st_mode):
            shutil.rmtree(leaf)
        tmp = leaf.with_name(leaf.name + f".gdwrestore{secrets.token_hex(3)}")
        try:
            _copy_file(blob, tmp)
            os.chmod(tmp, s.get("mode", 0o644) | 0o200)
            os.utime(tmp, None)  # fresh mtime so Unity re-imports the restored content
            os.replace(tmp, leaf)  # replaces a symlink at leaf itself, never writes through it
        finally:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        return True
    if s["t"] == "l":
        target = s["target"]
        leaf = _make_parent(root, rel)
        if not Path(os.path.normpath(os.path.join(leaf.parent, target))).is_relative_to(root):
            return False  # lexically outside: never recreate
        if os.path.lexists(leaf):
            if os.path.islink(leaf) and os.readlink(leaf) == target:
                return True
            _remove(leaf)
        os.symlink(target, leaf)
        return True
    if s["t"] == "d":
        leaf = _make_parent(root, rel)
        if not os.path.lexists(leaf):
            os.mkdir(leaf)
        elif not statmod.S_ISDIR(os.lstat(leaf).st_mode):
            _remove(leaf)
            os.mkdir(leaf)
        return True
    return False


def restore(app: Any, snapshot_id: str, paths: list[str] | None = None, *, git: bool = False) -> dict:
    """Rewind the project files (all, or `paths`). `git=True` additionally writes the snapshot's git metadata back
    into .git (refs, HEAD, config, hooks, index); never done by default. Result "git" key: see _restore_git."""
    meta, entries = _load(snapshot_id)
    gdoc = None
    if git:
        gdoc = _load_git(snapshot_id)
        if not gdoc or not gdoc.get("present"):
            raise SnapshotError("this snapshot has no .git metadata to restore")
    sid = meta["session_id"]
    runner = getattr(app, "runner", None)
    if runner is not None and runner.is_running(sid):
        raise SnapshotError("the session is running; stop it before rewinding")
    c = cfg(app)
    sel = None if paths is None else [_norm_rel(p) for p in paths]  # [] selects nothing
    with _LOCK:
        root = _check_folder(meta["folder"])
        session = (app.store.get(sid) if getattr(app, "store", None) else None) or {"id": sid}
        undo = take(app, {**session, "id": sid, "folder": str(root)}, f"before rewind to {snapshot_id}", _prune=False)
        if undo is None:  # disabled: the undo point is mandatory, so refuse
            raise SnapshotError("turn snapshots are disabled; refusing to rewind without an undo point")
        cur = _current(root, c, entries)
        restored = deleted = skipped = 0
        not_restorable = sorted(rel for rel, s in entries.items()
                                if s["t"] == "b" and _selected(rel, sel)
                                and ((e := cur.get(rel)) is None or e["t"] == "d" or _differs(s, e)))
        # 1. remove what was added (files/links first, then now-empty added dirs, deepest first)
        added_dirs = []
        for rel, e in sorted(cur.items(), reverse=True):
            if not _selected(rel, sel) or e["t"] in ("x", "b"):
                continue
            s = entries.get(rel)
            if s is not None:
                continue  # known path: step 2 overwrites it (a skipped "x" entry is left alone)
            if not _parent_clean(root, rel):
                skipped += 1
                continue
            leaf = root / rel
            if e["t"] == "d":
                added_dirs.append(leaf)
                continue
            _remove(leaf)
            deleted += 1
        for d in added_dirs:  # deepest first thanks to reverse sort
            try:
                os.rmdir(d)
            except OSError:
                pass  # not empty (excluded contents or deselected files): leave it
        # 2. recreate / overwrite what was deleted or modified (parents before children)
        for rel in sorted(entries):
            s = entries[rel]
            if not _selected(rel, sel) or s["t"] in ("x", "b"):
                continue
            e = cur.get(rel)
            if e is not None and e["t"] == "x" and e.get("why") != "link-outside":
                skipped += 1
                continue
            if e is not None and not _differs(s, e):
                continue
            if not _write_entry(root, rel, s):
                skipped += 1
                continue
            restored += 1
        git_res = _restore_git(root, gdoc) if git else None
        _prune_all(app, keep={undo})
    out = {"restored": restored, "deleted": deleted, "skipped": skipped, "undo_snapshot": undo,
           "not_restorable": not_restorable[:100]}
    if git_res is not None:
        out["git"] = git_res
        if git_res.get("note"):
            out["note"] = git_res["note"]
    if not_restorable:
        out["note"] = ((out["note"] + " ") if out.get("note") else "") + (f"{len(not_restorable)} large file(s) over max_file_mb changed and could not be restored "
                       "(no file clones on this volume): " + ", ".join(not_restorable[:5])
                       + (" ..." if len(not_restorable) > 5 else ""))
    return out


# ------------------------------------------------------------------ retention


def _all_metas() -> list[dict]:
    out = []
    for sd in store_root().iterdir():
        if sd.is_dir() and sd.name != "blobs":
            for mp in sd.glob("*.meta.json"):
                try:
                    out.append(json.loads(mp.read_text("utf-8")))
                except (OSError, ValueError):
                    continue
    return out


def _delete_snap(sid: str, snap: str) -> None:
    sd = _sdir(sid)
    (sd / f"{snap}.manifest.json").unlink(missing_ok=True)
    (sd / f"{snap}.git.json").unlink(missing_ok=True)
    (sd / f"{snap}.meta.json").unlink(missing_ok=True)


def _gc_blobs() -> int:
    """Delete blobs no manifest references; returns the bytes left in the store."""
    live: set[str] = set()
    for m in _all_metas():
        try:
            ents = json.loads((_sdir(m["session_id"]) / f"{m['id']}.manifest.json").read_text("utf-8"))
        except (OSError, ValueError):
            continue
        live.update(e["sha"] for e in ents.values() if e.get("sha"))
        try:
            gdoc = json.loads((_sdir(m["session_id"]) / f"{m['id']}.git.json").read_text("utf-8"))
            live.update(e["sha"] for e in gdoc.get("entries", {}).values() if e.get("sha"))
        except (OSError, ValueError, AttributeError):
            pass
    total = 0
    bdir = store_root() / "blobs"
    if bdir.is_dir():
        for sub in bdir.iterdir():
            for b in sub.iterdir():
                if b.name in live and not b.name.endswith(".tmp"):
                    total += b.stat().st_size
                else:
                    try:
                        os.chmod(b, 0o644)
                        b.unlink()
                    except OSError:
                        pass
    return total


def _prune_all(app: Any, keep: set[str]) -> None:
    c = cfg(app)
    per = max(int(c["max_per_session"]), 1)
    metas = _all_metas()
    by: dict[str, list[dict]] = {}
    for m in metas:
        by.setdefault(m["session_id"], []).append(m)
    for sid, ms in by.items():
        ms.sort(key=lambda m: m["id"])
        for m in ms[:-per] if len(ms) > per else []:
            if m["id"] not in keep:
                _delete_snap(sid, m["id"])
    total = _gc_blobs()
    cap = int(c["max_total_mb"]) * 1024 * 1024
    if total <= cap:
        return
    rest = sorted((m for m in _all_metas() if m["id"] not in keep), key=lambda m: m["id"])
    for m in rest:
        _delete_snap(m["session_id"], m["id"])
        if _gc_blobs() <= cap:
            break


def forget_session(app: Any, session_id: str) -> None:
    _STATUS.pop(session_id, None)
    sd = _sdir(session_id)
    with _LOCK:
        if sd.is_dir():
            shutil.rmtree(sd, ignore_errors=True)
        _gc_blobs()


# ------------------------------------------------------------------ harness wiring


_STATUS: dict[str, dict] = {}  # session id -> how its latest snapshot went


def status(session_id: str) -> dict:
    """{"ok": bool, "snapshot": id|None, "reason": str|None, "at": ts, "kind": "start"|"end", "reused": bool}
    of the latest snapshot attempt of a session ({} before the first)."""
    return dict(_STATUS.get(session_id) or {})


def _report(app: Any, session_id: str, err: Exception, notify: bool = True) -> None:
    log.error("turn snapshot failed for %s: %s", session_id, err)
    try:
        app.bus.publish("turn_snapshot.error", {"error": str(err)}, session_id or None)
    except Exception:  # reporting must not raise
        log.debug("turn snapshot: event not published", exc_info=True)
    if notify and session_id:  # visible: the turn goes on, but nothing can be rewound to
        try:
            from . import guardrails
            guardrails.notice(app, session_id, "no_snapshot", f"No snapshot for this turn: {err}",
                              level="warning", reason=str(err))
        except Exception:
            log.warning("turn snapshot: notice not stored", exc_info=True)


def unchanged_since(app: Any, session: dict, snapshot_id: str | None) -> bool:
    """Cheap check (a stat walk, no hashing): is the project exactly as `snapshot_id` recorded it?"""
    if not snapshot_id:
        return False
    try:
        meta, entries = _load(snapshot_id)
        root = _check_folder(session.get("folder"))
        if meta.get("session_id") != session.get("id") or meta.get("folder") != str(root):
            return False
        cur = _scan(root, cfg(app))
    except (SnapshotError, OSError):
        return False
    if set(cur) != set(entries):
        return False
    for rel, e in cur.items():
        s = entries[rel]
        if e["t"] in _FILE:
            if s["t"] not in _FILE or not _same_stat(s, e):
                return False
        elif e["t"] == "l":
            if s["t"] != "l" or s.get("target") != e.get("target"):
                return False
        elif s["t"] != e["t"]:
            return False
    return True


async def on_turn_start(app: Any, session: dict, reason: str = "turn start", turn_id: str | None = None, *,
                        notify: bool = True, kind: str = "start", reuse: str | None = None) -> str | None:
    """For every harness (guardrails.turn_start, self-woken turns, the built-in loop's hook). Never raises.
    A failure is logged, published, recorded in status() and (notify) shown as "No snapshot for this turn: ...".
    reuse: the snapshot taken at the end of the previous turn, used as is while nothing changed since."""
    sid = session.get("id", "")
    if not session.get("folder"):
        return None
    try:
        if reuse and await asyncio.to_thread(unchanged_since, app, session, reuse):
            _STATUS[sid] = {"ok": True, "snapshot": reuse, "reason": None, "at": time.time(), "kind": kind,
                            "reused": True}
            return reuse
        snap = await asyncio.to_thread(take, app, session, reason, turn_id=turn_id)
        _STATUS[sid] = ({"ok": True, "snapshot": snap, "reason": None, "at": time.time(), "kind": kind,
                         "reused": False} if snap else {"ok": False, "snapshot": None, "disabled": True,
                                                        "reason": "turn snapshots are disabled", "at": time.time(),
                                                        "kind": kind})
        return snap
    except Exception as e:  # noqa: BLE001
        _STATUS[sid] = {"ok": False, "snapshot": None, "reason": str(e), "at": time.time(), "kind": kind}
        _report(app, sid, e, notify=notify)
        return None


_KEY = "turn_snapshots"


def register_hooks(app: Any) -> None:
    """Idempotent: snapshot at the first model call of each main-agent turn."""
    async def handler(ev: Any) -> None:
        t = ev.turn
        if t is None or ev.ctx.role != "main" or _KEY in t.data:
            return
        t.data[_KEY] = None
        t.data[_KEY] = await on_turn_start(app, ev.ctx.session, turn_id=str(int(t.started_at * 1000)))
        return

    app.hooks.register("model_call", "turn_snapshots.take", handler, order=1,
                       when=lambda ev: ev.extra.get("call") == 1)


# ------------------------------------------------------------------ routes


def register(app_: FastAPI, api: APIRouter, S: AppState) -> None:
    def session(sid: str) -> dict:
        s = S.store.get(sid)
        if not s:
            raise HTTPException(404, "no such session")
        return s

    def owned(sid: str, snap: str) -> dict:
        session(sid)
        try:
            meta, _ = _load(snap)
        except SnapshotError as e:
            raise HTTPException(404, str(e)) from e
        if meta["session_id"] != sid:
            raise HTTPException(404, "unknown snapshot")
        return meta

    @api.get("/sessions/{sid}/turn-snapshots")
    async def listing(sid: str) -> dict:
        session(sid)
        return {"enabled": bool(cfg(S)["enabled"]), "status": status(sid),
                "snapshots": [{k: m.get(k) for k in ("id", "ts", "turn_id", "reason", "files", "skipped", "bytes", "large_not_restorable")}
                              for m in await asyncio.to_thread(list_snapshots, S, sid)]}

    @api.get("/sessions/{sid}/turn-snapshots/{snap}/diff")
    async def snap_diff(sid: str, snap: str) -> dict:
        owned(sid, snap)
        try:
            ch = await asyncio.to_thread(diff, S, snap)
        except SnapshotError as e:
            raise HTTPException(409, str(e)) from e
        try:
            gd = await asyncio.to_thread(git_diff, S, snap)
        except SnapshotError:
            gd = {"saved": False, "present_now": False, "changes": []}
        return {"changes": ch, "count": len(ch), "git": gd}

    @api.post("/sessions/{sid}/turn-snapshots/{snap}/restore")
    async def snap_restore(sid: str, snap: str, body: dict = Body(default={})) -> dict:
        owned(sid, snap)
        paths = body.get("paths")
        if paths is not None and (not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)):
            raise HTTPException(422, "paths must be a list of strings")
        if S.runner.is_running(sid):
            raise HTTPException(409, "the session is running; stop it before rewinding")
        try:
            res = await asyncio.to_thread(lambda: restore(S, snap, paths, git=body.get("git") is True))
        except SnapshotError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True, **res}
