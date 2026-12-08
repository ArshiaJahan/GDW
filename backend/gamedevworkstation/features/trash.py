"""Recoverable deletes and a journal of writes outside the project.

* Quarantine: `rm`/`unlink`/`rmdir` shims (features/shims/) and the delete_file tool move files into
  <data dir>/trash/<project-hash>/<id>/files/<relative path> with a manifest.json (original path, sha256, size,
  session, time). `restore(id)` puts them back and never overwrites anything newer.
* pre_tool_reason: refuses shell commands that would delete project files without going through the shim.
* Journal: `record(...)` appends one JSONL line per tool write outside the project (sha256 before/after, size,
  session, tool) and keeps a copy of the earlier content (size capped) so `undo(entry_id)` can put it back.

The CLI half (`python -I trash.py rm|unlink|rmdir ARGS`) is stdlib only and reads its settings from the
environment (GDW_TRASH_DIR, GDW_PROJECT_ROOTS, GDW_SESSION_ID, ...), so the shims work with no package import.
Anything that cannot be decided refuses."""
from __future__ import annotations

import hashlib
import json
import os
import uuid
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable

DEFAULT_RETENTION_DAYS = 14
DEFAULT_MAX_TRASH_MB = 5120
DEFAULT_ITEM_MAX_MB = 2048  # one delete bigger than this is refused (the user must do it by hand)
DEFAULT_JOURNAL_COPY_MB = 20
DEFAULT_JOURNAL_DAYS = 30
# Regenerable folders: deleting them is not worth a copy, so the shim lets the real rm do it.
DEFAULT_SKIP_DIRS = ("node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache", ".next",
                     ".gradle", "Library", "Temp", "obj", "Logs", "UserSettings")
# Names that are ordinary source folders in many projects: only skipped when directly under a project root
# (Unity/C# build output lives there); the others are skipped at any depth.
ROOT_ONLY_SKIP_DIRS = frozenset({"Library", "Temp", "obj", "Logs", "UserSettings"})
SHIM_NAMES = ("rm", "unlink", "rmdir")
_REAL = {"rm": "/bin/rm", "unlink": "/usr/bin/unlink", "rmdir": "/bin/rmdir"}

REFUSAL = ("Delete these with plain `rm` (or `unlink`/`rmdir`): GameDevWorkstation's rm moves project files to a "
           "trash the user can restore from. Raw deletes ({why}) are refused for project paths.")


# ----------------------------------------------------------------------------------------------- helpers


def _sha256_file(p: str | Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _real(p: str | Path) -> str:
    return os.path.realpath(str(p))


def _under(path: str, root: str) -> bool:
    return path.startswith(root.rstrip(os.sep) + os.sep)


def _roots(project: Any) -> list[str]:
    if project is None:
        return []
    if isinstance(project, (str, os.PathLike)):
        project = [project]
    return [_real(Path(p).expanduser()) for p in project if p]


def project_hash(root: str | Path) -> str:
    return hashlib.sha1(_real(root).encode("utf-8", "surrogateescape")).hexdigest()[:12]


def _data_dir() -> Path:
    from ..config import data_dir

    return data_dir()


def trash_dir() -> Path:
    p = _data_dir() / "trash"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _resolve_operand(op: str, cwd: str) -> str | None:
    """Absolute location of the thing an operand names, with the *parent* resolved but the last part left alone
    (so a symlink is the link itself). None for '.', '..' or an empty name."""
    if not op:
        return None
    p = op if os.path.isabs(op) else os.path.join(cwd, op)
    stripped = p.rstrip("/") or "/"
    parent, name = os.path.split(stripped)
    if name in ("", ".", ".."):
        return None
    return os.path.join(_real(parent), name)


def _tree_info(path: str, limit_files: int = 2000) -> tuple[list[dict], int, bool]:
    """(per-file entries with sha256, total bytes, truncated) of a file, symlink or directory tree."""
    entries: list[dict] = []
    total = 0
    truncated = False

    def one(p: str, rel: str) -> None:
        nonlocal total, truncated
        try:
            st = os.lstat(p)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            entries.append({"path": rel, "kind": "symlink", "target": os.readlink(p), "size": 0})
        elif stat.S_ISREG(st.st_mode):
            total += st.st_size
            if len(entries) < limit_files:
                try:
                    entries.append({"path": rel, "kind": "file", "size": st.st_size, "sha256": _sha256_file(p)})
                except OSError:
                    entries.append({"path": rel, "kind": "file", "size": st.st_size, "sha256": None})
            else:
                truncated = True

    st0 = os.lstat(path)
    if stat.S_ISDIR(st0.st_mode):
        for dp, dns, fns in os.walk(path, followlinks=False):
            for n in fns + [d for d in dns if os.path.islink(os.path.join(dp, d))]:
                full = os.path.join(dp, n)
                one(full, os.path.relpath(full, path))
        if not entries and not truncated:
            entries.append({"path": ".", "kind": "emptydir", "size": 0})
    else:
        one(path, ".")
    return entries, total, truncated


# ----------------------------------------------------------------------------------------------- quarantine


class TrashError(Exception):
    pass


def _new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def quarantine(paths: Iterable[str | Path], root: str | Path, sid: str = "", *, trash: Path | None = None,
               tool: str = "rm", item_max_mb: int = DEFAULT_ITEM_MAX_MB, cwd: str | None = None) -> list[str]:
    """Move each path (which must be inside `root`, never the root or an ancestor) into the trash. Returns the
    item ids created (one per batch; a second batch starts only when two operands would collide). Raises
    TrashError before touching anything when a path is outside the root, is the root, or is too big."""
    root_r = _real(root)
    base = Path(trash) if trash else trash_dir()
    cwd = cwd or root_r
    plan: list[tuple[str, str]] = []  # (full path, relative path)
    for p in paths:
        full = _resolve_operand(str(p), cwd)
        if full is None:
            raise TrashError(f"refusing to remove '{p}'")
        if not _under(full, root_r):
            if full == root_r or _under(root_r, full):
                raise TrashError(f"refusing to remove the project folder or a parent of it: {p}")
            raise TrashError(f"{p} is outside the project")
        plan.append((full, os.path.relpath(full, root_r)))
    ph = project_hash(root_r)
    ids: list[str] = []
    batch: dict | None = None

    def start() -> dict:
        iid = _new_id()
        d = base / ph / iid
        (d / "files").mkdir(parents=True, exist_ok=False)
        b = {"id": iid, "dir": d, "entries": []}
        ids.append(iid)
        return b

    def finish(b: dict) -> None:
        man = {"id": b["id"], "project": root_r, "project_hash": ph, "session": sid, "time": time.time(),
               "tool": tool, "entries": b["entries"]}
        tmp = b["dir"] / "manifest.json.tmp"
        tmp.write_text(json.dumps(man, indent=1), encoding="utf-8")
        os.replace(tmp, b["dir"] / "manifest.json")

    # size check first, so an oversized delete changes nothing
    infos: list[tuple[list[dict], int, bool]] = []
    for full, _rel in plan:
        if not os.path.lexists(full):
            infos.append(([], 0, False))
            continue
        info = _tree_info(full)
        if info[1] > item_max_mb * 1024 * 1024:
            raise TrashError(f"{full} is {info[1] // (1024 * 1024)} MB, too big to keep recoverably "
                             f"(limit {item_max_mb} MB); ask the user to remove it")
        infos.append(info)
    for (full, rel), (ents, total, trunc) in zip(plan, infos):
        if not os.path.lexists(full):
            continue
        if batch is None:
            batch = start()
        dest = batch["dir"] / "files" / rel
        if os.path.lexists(dest):  # nested operands (rm a/b a): second batch
            finish(batch)
            batch = start()
            dest = batch["dir"] / "files" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        kind = "symlink" if os.path.islink(full) else "dir" if os.path.isdir(full) else "file"
        if _has_shared_inode(full):
            # A file with another hard link: renaming it would leave the trash copy reachable (and writable)
            # through the other name. Move to staging, give every multi-link file its own inode, then file it.
            stage = batch["dir"] / ".staging" / uuid.uuid4().hex
            stage.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(full, str(stage))
            _break_hardlinks(str(stage), ents)
            os.rename(stage, dest)
        else:
            try:
                os.rename(full, dest)
            except OSError:
                # Other volume: copy, then remove (symlinks stay links). The copy is written under .staging/ and
                # then renamed into files/: inside the sandbox, files/ can be added to but never written or emptied.
                stage = batch["dir"] / ".staging" / uuid.uuid4().hex
                stage.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(full, str(stage))
                os.rename(stage, dest)
        batch["entries"].append({"original": full, "rel": rel, "kind": kind, "size": total, "files": ents,
                                 "truncated": trunc,
                                 "sha256": ents[0]["sha256"] if kind == "file" and ents else None})
    if batch is not None:
        finish(batch)
    return ids


def _has_shared_inode(path: str) -> bool:
    """True when `path` is, or (for a folder) contains, a regular file with more than one hard link."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISREG(st.st_mode):
        return st.st_nlink > 1
    if not stat.S_ISDIR(st.st_mode):
        return False
    for dp, _dns, fns in os.walk(path, followlinks=False):
        for n in fns:
            try:
                s2 = os.lstat(os.path.join(dp, n))
            except OSError:
                continue
            if stat.S_ISREG(s2.st_mode) and s2.st_nlink > 1:
                return True
    return False


def _break_hardlinks(path: str, ents: list[dict]) -> None:
    """Replace every multi-link regular file under `path` with a private copy (new inode), and record the sha256
    of what the trash actually holds in `ents`."""
    by_rel = {e.get("path"): e for e in ents if e.get("kind") == "file"}
    isdir = os.path.isdir(path) and not os.path.islink(path)
    files = [(os.path.join(dp, n), os.path.relpath(os.path.join(dp, n), path))
             for dp, _d, fns in os.walk(path, followlinks=False) for n in fns] if isdir else [(path, ".")]
    for fp, rel in files:
        st = os.lstat(fp)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink <= 1:
            continue
        tmp = fp + ".gdw-unlink-" + uuid.uuid4().hex[:8]
        shutil.copy2(fp, tmp)
        os.replace(tmp, fp)
        if rel in by_rel:
            by_rel[rel]["sha256"] = _sha256_file(fp)


def _verify_item(d: Path, man: dict) -> list[str]:
    """Relative paths of trash copies whose content no longer matches the sha256 recorded when trashed.
    Entries without a recorded hash (older items, symlinks, truncated listings) are not checked."""
    bad: list[str] = []
    for e in man.get("entries", []):
        base = d / "files" / str(e.get("rel", ""))
        if os.path.islink(base):
            continue
        if e.get("kind") == "file" and e.get("sha256") and not e.get("files"):
            checks = [(base, e["sha256"], e["rel"])]
        else:
            checks = []
            for f in e.get("files") or []:
                if f.get("kind") == "file" and f.get("sha256"):
                    fp = base if e.get("kind") == "file" else base / f["path"]
                    checks.append((fp, f["sha256"], os.path.join(str(e["rel"]), f["path"]) if e.get("kind") != "file" else str(e["rel"])))
        for fp, want, label in checks:
            try:
                if os.path.islink(fp) or _sha256_file(fp) != want:
                    bad.append(label)
            except OSError:
                bad.append(label)
    return bad


def _manifest(item_dir: Path) -> dict:
    return json.loads((item_dir / "manifest.json").read_text(encoding="utf-8"))


def _find_item(item_id: str, trash: Path | None = None) -> Path | None:
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", item_id or ""):
        return None
    base = Path(trash) if trash else trash_dir()
    for d in base.glob(f"*/{item_id}"):
        if (d / "manifest.json").is_file():
            return d
    return None


def list_items(project: str | Path | None = None, *, trash: Path | None = None) -> list[dict]:
    """Manifests (newest first), minus the per-file detail."""
    base = Path(trash) if trash else trash_dir()
    out: list[dict] = []
    for m in base.glob("*/*/manifest.json"):
        try:
            man = json.loads(m.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if project is not None and man.get("project") != _real(project):
            continue
        out.append({"id": man["id"], "project": man.get("project"), "session": man.get("session"),
                    "time": man.get("time"), "tool": man.get("tool"),
                    "paths": [e["original"] for e in man.get("entries", [])],
                    "size": sum(e.get("size", 0) for e in man.get("entries", []))})
    return sorted(out, key=lambda x: x["time"] or 0, reverse=True)


def _under_any(path: str, roots: Iterable[str | Path]) -> bool:
    rp = _real(path)
    for r in roots:
        try:
            Path(rp).relative_to(_real(r))
            return True
        except (ValueError, OSError):
            continue
    return False


def restore(item_id: str, *, on_conflict: str = "refuse", trash: Path | None = None,
            allowed_roots: Iterable[str | Path] | None = None, force: bool = False) -> dict:
    """Put an item back where it was. A path that already exists is never overwritten: on_conflict="refuse"
    (default) restores nothing and lists the conflicts; "rename" restores it beside the original as
    `<name>.restored-<id>`. Each trash copy is checked against the sha256 recorded when it was trashed: on a
    mismatch nothing is restored (reason says so, "mismatches" lists the files) unless force=True, which restores
    anyway and still reports "mismatches". Returns {ok, restored, conflicts, reason, mismatches}."""
    d = _find_item(item_id, trash)
    if d is None:
        return {"ok": False, "restored": [], "conflicts": [], "reason": "no such trash item"}
    man = _manifest(d)
    # The trash folder is writable from inside the agent sandbox, so a manifest may be forged: only put files
    # back under folders the app itself knows (session projects and their worktrees), never anywhere else.
    if allowed_roots is not None:
        roots = list(allowed_roots)
        bad = [e["original"] for e in man["entries"] if not roots or not _under_any(e["original"], roots)
               or ".." in Path(str(e.get("rel", ""))).parts or Path(str(e.get("rel", ""))).is_absolute()]
        if bad:
            return {"ok": False, "restored": [], "conflicts": [],
                    "reason": "refusing to restore outside your projects: " + ", ".join(bad[:5])}
    # A forged item can hold a symlinked folder (files/x -> anywhere): renaming files/x/secret would then move a
    # file from outside into the project, done by this unsandboxed process. Every trash copy must sit under real
    # folders of the item itself (the copy may itself be a symlink: that link is what gets moved back).
    files_root = _real(d / "files")
    escaping = [str(e.get("rel")) for e in man["entries"]
                if not Path(_real(os.path.dirname(d / "files" / str(e.get("rel", ""))) or d / "files")).is_relative_to(files_root)
                or ".." in Path(str(e.get("rel", ""))).parts or Path(str(e.get("rel", ""))).is_absolute()]
    if escaping:
        return {"ok": False, "restored": [], "conflicts": [],
                "reason": "refusing to restore through a link out of the trash item: " + ", ".join(escaping[:5])}
    conflicts = [e["original"] for e in man["entries"] if os.path.lexists(e["original"])]
    if conflicts and on_conflict != "rename":
        return {"ok": False, "restored": [], "conflicts": conflicts,
                "reason": "something already exists at these paths; nothing was restored"}
    mismatches = _verify_item(d, man)
    if mismatches and not force:
        return {"ok": False, "restored": [], "conflicts": conflicts, "mismatches": mismatches,
                "reason": "trash copy changed since it was deleted (content hash mismatch): " + ", ".join(mismatches[:5])}
    done: list[str] = []
    for e in man["entries"]:
        src = d / "files" / e["rel"]
        if not os.path.lexists(src):
            return {"ok": False, "restored": done, "conflicts": conflicts, "reason": f"trash copy missing: {e['rel']}"}
        dst = e["original"]
        if os.path.lexists(dst):
            dst = f"{dst}.restored-{item_id}"
            if os.path.lexists(dst):
                return {"ok": False, "restored": done, "conflicts": conflicts, "reason": f"{dst} exists"}
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            os.rename(src, dst)
        except OSError:
            shutil.move(str(src), dst)
        done.append(dst)
    shutil.rmtree(d, ignore_errors=True)
    return {"ok": True, "restored": done, "conflicts": conflicts, "reason": "", "mismatches": mismatches}


def _real_subdirs(d: Path) -> list[Path]:
    """Sub-folders that are real directories (never symlinks)."""
    out: list[Path] = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        p = d / n
        try:
            if stat.S_ISDIR(os.lstat(p).st_mode):
                out.append(p)
        except OSError:
            continue
    return out


def purge(days: int = DEFAULT_RETENTION_DAYS, max_mb: int = DEFAULT_MAX_TRASH_MB, *, trash: Path | None = None,
          now: float | None = None) -> int:
    """Delete items older than `days`, then oldest items until the trash fits `max_mb`. Returns items removed."""
    base = Path(trash) if trash else trash_dir()
    now = time.time() if now is None else now
    base_real = _real(base)
    items: list[tuple[float, int, Path]] = []
    for ph in _real_subdirs(base):
        for d in _real_subdirs(ph):
            m = d / "manifest.json"
            try:
                if m.is_symlink() or not m.is_file() or not _under(_real(d), base_real):
                    continue
                man = json.loads(m.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            items.append((man.get("time") or 0, sum(e.get("size", 0) for e in man.get("entries", [])), d))
    items.sort()
    removed = 0
    keep: list[tuple[float, int, Path]] = []
    for t, sz, d in items:
        if now - t > days * 86400:
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
        else:
            keep.append((t, sz, d))
    total = sum(sz for _, sz, _ in keep)
    for t, sz, d in keep:
        if total <= max_mb * 1024 * 1024:
            break
        shutil.rmtree(d, ignore_errors=True)
        total -= sz
        removed += 1
    for ph in _real_subdirs(base):  # drop empty project folders
        if ph.name == "sessions":
            continue
        try:
            ph.rmdir()
        except OSError:
            pass
    return removed


# ----------------------------------------------------------------------------------------------- shims


# zsh startup files for agent shells (ZDOTDIR). Codex runs commands in a login shell (`zsh -lc`), where
# /etc/zprofile's path_helper and the user's own files rebuild PATH and drop the shims. These read the user's
# files as usual, then put the shim folder (this folder's parent) first again.
_ZSH_WRAP = """# GameDevWorkstation: your own {name} runs first, then GDW's trash shims go back to the front of PATH.
_gdw_own="$ZDOTDIR"
_gdw_zd="${{GDW_USER_ZDOTDIR:-$HOME}}"
if [ -r "$_gdw_zd/{name}" ]; then ZDOTDIR="$_gdw_zd"; . "$_gdw_zd/{name}"; export GDW_USER_ZDOTDIR="$ZDOTDIR"; fi
ZDOTDIR="$_gdw_own"
export PATH="${{_gdw_own:h}}:$PATH"
unset _gdw_own _gdw_zd
"""
ZSH_FILES = (".zshenv", ".zprofile", ".zshrc", ".zlogin")


def ensure_shim_dir() -> Path:
    """Copy the shims into <data dir>/shims with the executable bit (a packaged app may have lost it) and
    return that folder; put it first on PATH for agent processes."""
    src = Path(__file__).resolve().parent / "shims"
    dst = _data_dir() / "shims"
    dst.mkdir(parents=True, exist_ok=True)
    for n in SHIM_NAMES:
        s, t = src / n, dst / n
        data = s.read_bytes()
        if not t.exists() or t.read_bytes() != data:
            t.write_bytes(data)
        t.chmod(0o755)
    z = dst / "zdotdir"
    z.mkdir(exist_ok=True)
    for n in ZSH_FILES:
        f, text = z / n, _ZSH_WRAP.format(name=n)
        if not f.exists() or f.read_text(encoding="utf-8") != text:
            f.write_text(text, encoding="utf-8")
    return dst


def shim_env(base_env: dict[str, str] | None, sid: str, roots: Iterable[str | Path], *,
             skip_dirs: Iterable[str] = DEFAULT_SKIP_DIRS, item_max_mb: int = DEFAULT_ITEM_MAX_MB) -> dict[str, str]:
    """The environment for an agent process: shims first on PATH plus the settings the shim reads."""
    env = dict(os.environ if base_env is None else base_env)
    shims = ensure_shim_dir()
    env["PATH"] = str(shims) + os.pathsep + env.get("PATH", "/usr/bin:/bin")
    if os.name != "nt":
        user_zd = env.get("ZDOTDIR")
        if user_zd and Path(user_zd) != shims / "zdotdir":
            env["GDW_USER_ZDOTDIR"] = user_zd
        env["ZDOTDIR"] = str(shims / "zdotdir")
    if getattr(sys, "frozen", False):  # bundled app: no .py source and maybe no python3; the backend runs the shim
        env["GDW_TRASH_EXE"] = sys.executable
        env.pop("GDW_TRASH_PY", None)
    else:
        py = sys.executable if os.path.basename(sys.executable).lower().startswith("python") else "python3"
        env["GDW_TRASH_PY"] = str(Path(__file__).resolve())
        env["GDW_PYTHON"] = py
    env["GDW_TRASH_DIR"] = str(trash_dir())
    rl = _roots(list(roots))
    env["GDW_PROJECT_ROOTS"] = os.pathsep.join(rl)
    env["GDW_SESSION_ID"] = sid
    _write_session_file(sid, rl, list(skip_dirs), item_max_mb)
    env["GDW_TRASH_SKIP"] = ",".join(skip_dirs)
    env["GDW_TRASH_ITEM_MB"] = str(item_max_mb)
    return env


def _write_session_file(sid: str, roots: list[str], skip: list[str], item_mb: int) -> None:
    """The shim's trusted settings: the agent can rewrite its own environment but not (by policy) this file."""
    name = (re.sub(r"[^A-Za-z0-9_.-]", "_", sid or "") or "_") + ".json"
    d = trash_dir() / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (name + ".tmp")
    tmp.write_text(json.dumps({"roots": roots, "skip": skip, "item_mb": item_mb}), encoding="utf-8")
    os.replace(tmp, d / name)


def _read_session_files(trash: str, sid: str) -> list[dict]:
    d = Path(trash) / "sessions"
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", sid or "")
    files = [d / (safe + ".json")] if sid else sorted(d.glob("*.json"))
    out: list[dict] = []
    for f in files:
        try:
            v = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def _err(msg: str) -> None:
    sys.stderr.write(msg + "\n")


def _run_real(name: str, flags: list[str], ops: list[str]) -> int:
    real = _REAL[name]
    if not os.path.exists(real):
        _err(f"{name}: {real} not found")
        return 1
    argv = [real] + flags + (["--"] if ops else []) + ops
    return subprocess.call(argv)


_RM_SHORT = set("fiIrRvdPxW")
_RM_LONG = {"force", "interactive", "recursive", "verbose", "dir", "no-preserve-root", "one-file-system",
            "preserve-root", "presume-input-tty"}


def _cli(name: str, args: list[str]) -> int:
    trash = os.environ.get("GDW_TRASH_DIR")
    if not trash:
        _err(f"{name}: GameDevWorkstation trash is not configured (GDW_TRASH_DIR unset); refusing")
        return 2
    # Roots are the UNION of the (agent-editable) environment and the per-session file GDW wrote, so clearing
    # the variable does not turn the shim off. Skip dirs / size limit come from the file when there is one.
    roots = [r for r in os.environ.get("GDW_PROJECT_ROOTS", "").split(os.pathsep) if r]
    sid = os.environ.get("GDW_SESSION_ID", "")
    skip = {s for s in os.environ.get("GDW_TRASH_SKIP", ",".join(DEFAULT_SKIP_DIRS)).split(",") if s}
    try:
        item_mb = int(os.environ.get("GDW_TRASH_ITEM_MB", DEFAULT_ITEM_MAX_MB))
    except ValueError:
        item_mb = DEFAULT_ITEM_MAX_MB
    for i, sf in enumerate(_read_session_files(trash, sid)):
        roots += [r for r in sf.get("roots", []) if isinstance(r, str) and r]
        if i == 0 and sid and isinstance(sf.get("skip"), list):
            skip = {x for x in sf["skip"] if isinstance(x, str) and x}
            if isinstance(sf.get("item_mb"), int):
                item_mb = min(item_mb, sf["item_mb"])
    roots = list(dict.fromkeys(_real(r) for r in roots))
    flags: list[str] = []
    ops: list[str] = []
    i = 0
    opts_done = False
    force = recursive = dirs = verbose = False
    while i < len(args):
        a = args[i]
        i += 1
        if opts_done or not a.startswith("-") or a == "-":
            ops.append(a)
            opts_done = True  # BSD/POSIX: options only before the first operand
            continue
        if a == "--":
            opts_done = True
            continue
        if a.startswith("--"):
            if a[2:].split("=")[0] not in _RM_LONG:
                _err(f"{name}: unsupported option {a}")
                return 2
            flags.append(a)
            n = a[2:]
            force |= n == "force"
            recursive |= n == "recursive"
            dirs |= n == "dir"
            verbose |= n == "verbose"
            continue
        if name == "unlink":
            _err(f"{name}: unsupported option {a}")
            return 2
        for c in a[1:]:
            if c not in _RM_SHORT and not (name == "rmdir" and c in "pv"):
                _err(f"{name}: unsupported option -{c}")
                return 2
        flags.append(a)
        force |= "f" in a[1:]
        recursive |= bool({"r", "R"} & set(a[1:]))
        dirs |= "d" in a[1:]
        verbose |= "v" in a[1:]
    if name == "unlink" and len(ops) != 1:
        _err("usage: unlink file")
        return 1
    if not ops:
        if name == "rm" and force:
            return 0
        _err(f"usage: {name} [-f] [-r] file ...")
        return 1
    cwd = os.getcwd()
    status = 0
    inside: list[tuple[str, str]] = []  # (operand, root)
    passthru: list[str] = []
    for op in ops:
        full = _resolve_operand(op, cwd)
        if full is None:
            if name == "rm":
                _err(f"rm: \"{op}\" may not be removed")
                status = 1
            else:
                passthru.append(op)
            continue
        root = next((r for r in roots if _under(full, r)), None)
        guarded = next((r for r in roots if full == r or _under(r, full)), None)
        if root is None and guarded is not None:
            _err(f"{name}: refusing to remove the project folder or a parent of it: {op}")
            status = 1
            continue
        if root is None:
            passthru.append(op)
            continue
        if not os.path.lexists(full):
            if not force:
                _err(f"{name}: {op}: No such file or directory")
                status = 1
            continue
        isdir = os.path.isdir(full) and not os.path.islink(full)
        if name == "rmdir" or (name == "unlink" and isdir):
            if not isdir:
                _err(f"{name}: {op}: Not a directory")
                status = 1
                continue
            if os.listdir(full):
                _err(f"{name}: {op}: Directory not empty")
                status = 1
                continue
        elif isdir and not recursive:
            if not dirs:
                _err(f"rm: {op}: is a directory")
                status = 1
                continue
            if os.listdir(full):
                _err(f"rm: {op}: Directory not empty")
                status = 1
                continue
        elif isdir and os.path.basename(full) in skip and (
                os.path.basename(full) not in ROOT_ONLY_SKIP_DIRS or os.path.dirname(full) == root):
            passthru.append(op)
            continue
        inside.append((op, root))
    by_root: dict[str, list[str]] = {}
    for op, root in inside:
        by_root.setdefault(root, []).append(op)
    for root, group in by_root.items():
        try:
            quarantine(group, root, sid, trash=Path(trash), tool=name, item_max_mb=item_mb, cwd=cwd)
            if verbose:
                for op in group:
                    print(op if name == "rm" else f"{name}: {op}")
        except (TrashError, OSError) as e:
            _err(f"{name}: {e}")
            status = 1
    if passthru:
        status = max(status, _run_real(name, flags, passthru))
    return status


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in SHIM_NAMES:
        _err("usage: trash.py rm|unlink|rmdir ARGS")
        return 2
    return _cli(argv[1], argv[2:])


# ----------------------------------------------------------------------------------------------- bypass check

_DEL_PROGS = {"rm", "unlink", "rmdir", "srm", "shred"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_SAFE_PATH_VALUE = re.compile(r"^\$(\{PATH\}|PATH)(?![A-Za-z0-9_])")
_RAW_RM_PATH = re.compile(r"(?<![\w.\\-])/(?:usr/)?s?bin/(rm|unlink|rmdir|srm|shred)\b")
_FUNC_RM = re.compile(r"(?:^|[;&|(\s])(?:function\s+)?(rm|unlink|rmdir)\s*(?:\(\s*\)|\{)|\bfunction\s+(rm|unlink|rmdir)\b")
_SUBST_CMD = re.compile(r"(?:^|[;&|(\n]|&&|\|\|)\s*(?:[A-Za-z_]\w*=\S*\s+)*(?:\$\{?\w+\}?|\$\([^)]*\)|`[^`]*`)(?=\s|$)")
_DECL = {"export", "typeset", "declare", "readonly", "local", "set"}
_GIT_ARG_OPTS = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
                 "--exec-path", "--attr-source"}
_WRAP_BYPASS = {"command", "builtin", "env", "sudo", "doas"}
_INTERP = re.compile(r"\b(python3?|python2|node|nodejs|deno|bun|ruby|perl|php|lua|swift)\b", re.I)
_DEL_CODE = re.compile(
    r"os\s*\.\s*(remove|unlink|rmdir|removedirs|rename|replace)\b|shutil\s*\.\s*(rmtree|move)\b|\brmtree\b|"
    r"\.unlink\s*\(|\.rmdir\s*\(|\bremove_tree\b|\bfs\s*\.\s*(rm|rmSync|unlink|unlinkSync|rmdir|rmdirSync|promises)\b|"
    r"\bunlinkSync\b|\brmSync\b|\brimraf\b|\bFileUtils\s*\.\s*(rm|remove|rm_rf|rm_r)\b|\bFile\s*\.\s*delete\b|"
    r"\bunlink\s*[(\s]|\bRemove-Item\b|Deno\s*\.\s*remove", re.I)
_BACKSLASH_RM = re.compile(r"(?<![\w/.\\-])\\(rm|unlink|rmdir)\b")
_WRAP_ARG = {"timeout", "nice", "stdbuf", "nohup", "time", "setsid", "exec", "xargs", "parallel", "arch", "watch"}


def _command_text(inp: Any) -> str | None:
    if not isinstance(inp, dict):
        return None
    for k in ("command", "cmd", "script"):
        v = inp.get(k)
        if isinstance(v, str):
            return v
        if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
            return shlex.join(v)
    return None


def _touches(paths: list[str], cwd: str | None, roots: list[str]) -> bool:
    """True when any path is in/over the project, or cannot be decided."""
    for p in paths:
        if any(c in p for c in "$`") or (p.startswith("~") and not p.startswith("~/") and p != "~"):
            return True
        p = os.path.expanduser(p)
        if not os.path.isabs(p):
            if cwd is None:
                return True
            p = os.path.join(cwd, p)
        # a glob/`..` is judged by its literal directory part
        lit = re.split(r"[*?\[]", p, maxsplit=1)[0]
        full = os.path.join(_real(os.path.dirname(lit.rstrip("/") or "/")), os.path.basename(lit.rstrip("/")))
        for r in roots:
            if full == r or _under(full, r) or _under(r, full):
                return True
    return False


def _cwd_in(cwd: str | None, roots: list[str]) -> bool:
    if cwd is None:
        return True
    c = _real(cwd)
    return any(c == r or _under(c, r) for r in roots)


_SHIM_VARS = frozenset({"GDW_TRASH_PY", "GDW_TRASH_EXE", "GDW_PYTHON", "GDW_TRASH_DIR", "GDW_PROJECT_ROOTS",
                        "GDW_SESSION_ID", "GDW_TRASH_SKIP", "GDW_TRASH_ITEM_MB"})


def _assign_problem(tok: str) -> str | None:
    """Why an NAME=VALUE word weakens the shim (PATH that drops/reorders it, any GDW_* setting), or None."""
    name, _, val = tok.partition("=")
    name = name.rstrip("+")
    if name in _SHIM_VARS:  # only the shim's own settings; GDW_HOME etc. are ordinary
        return f"an assignment to {name}"
    if name == "PATH" and not (tok.partition("=")[0] == "PATH" and _SAFE_PATH_VALUE.match(val)):
        return "an assignment to PATH"
    return None


def _unwrap(toks: list[str]) -> tuple[str, bool]:
    """(basename of the real program, crossed a bypass wrapper) after env/command/nice/... and their options."""
    j = 0
    bypass = False
    while j < len(toks):
        b = toks[j].rsplit("/", 1)[-1].lower()
        if _ASSIGN.match(toks[j]):
            j += 1
        elif b in _WRAPPERS_ALL:
            bypass |= b in _WRAP_BYPASS
            j += 1
            while j < len(toks) and (toks[j].startswith("-") or toks[j].isdigit() or _ASSIGN.match(toks[j])):
                j += 1
        else:
            break
    return (toks[j].rsplit("/", 1)[-1].lower() if j < len(toks) else ""), bypass


_WRAPPERS_ALL = {"env", "sudo", "doas", "nohup", "time", "xargs", "command", "exec", "builtin", "nice", "timeout",
                 "stdbuf", "caffeinate", "setsid", "parallel", "watch", "arch"}


def _git_reason(args: list[str], here: str | None, roots: list[str]) -> str | None:
    gcwd = here
    k = 0
    while k < len(args) and args[k].startswith("-"):
        a = args[k]
        opt = a.split("=", 1)[0]
        if opt in ("--git-dir", "--work-tree"):
            gcwd = None  # somewhere we cannot judge
        if a == "-C" and k + 1 < len(args):
            gcwd = os.path.join(here, args[k + 1]) if here else None
        if a in _GIT_ARG_OPTS:  # takes a separate value
            k += 1
        k += 1
    if k >= len(args) or not _cwd_in(gcwd, roots):
        return None
    sub, opts = args[k], args[k + 1:]
    flags = [a for a in opts if a.startswith("-")]
    if sub == "clean":
        dry = any(a == "--dry-run" or (not a.startswith("--") and "n" in a[1:]) for a in flags)
        return None if dry else "git clean"
    if sub == "rm" and "--cached" not in flags and "--dry-run" not in flags and "-n" not in flags:
        return "git rm discards files: ask the user to do it"
    if sub == "reset" and "--hard" in flags:
        return "git reset --hard discards work: ask the user to do it"
    if sub == "checkout" and "." in opts and not any(f in ("-b", "-B") for f in flags):
        return "git checkout . discards work: ask the user to do it"
    if sub == "restore" and "." in opts and not ("--staged" in flags and "--worktree" not in flags):
        return "git restore . discards work: ask the user to do it"
    return None


# red team rt06: `/bin/r[m] x`, `echo "/bin/rm x" | sh`, `ln -s /bin/rm del; ./del x`
_GLOB_PROG = re.compile(r"(?:^|[;&|(`]|\$\()\s*(?:\w+=\S*\s+)*(?:sudo\s+|env\s+|command\s+|exec\s+)*"
                        r"(?=[^\s]*[A-Za-z])[\w./~-]*[*?\[][\w./*?\[\]-]*(?=\s|$)")


def _code_only(cmd: str) -> str:
    """The command without heredoc bodies and quoted strings (text there is data, not a command name)."""
    cmd = re.sub(r"(?s)<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?(?:\n[ \t]*\2[ \t]*(?:\n|$)|\Z)", " ", cmd)
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", cmd)
_PIPE_TO_SHELL = re.compile(r"\|\s*(?:sudo\s+)?(?:/bin/|/usr/bin/|/usr/local/bin/|/opt/homebrew/bin/)?"
                            r"(?:ba|z|da|k|fi)?sh\b(?!\S)")
_COPY_RM = re.compile(r"\b(?:ln|cp|install|ditto|rsync)\b[^;&|\n]*\s(?:/usr)?/bin/(?:rm|unlink|rmdir|srm)\b")


def _check(cmd: str, cwd: str | None, roots: list[str], depth: int) -> str | None:
    from . import taint, tool_hints

    if depth > 3:
        return "a deeply nested shell command"
    here = cwd
    ctx = _cwd_in(cwd, roots) or any(r in cmd for r in roots)
    if ctx and _RAW_RM_PATH.search(cmd) and re.search(r">|<<|\btee\b|\bdd\b|\bprintf\b|\bsed\s+-i", cmd):
        return "a script being written that calls a raw rm"
    if ctx and _SUBST_CMD.search(cmd):
        return "a command named by a variable or substitution"
    if ctx and _FUNC_RM.search(cmd):
        return "a shell function named rm"
    if _INTERP.search(cmd) and _DEL_CODE.search(cmd) and (_cwd_in(cwd, roots) or any(r in cmd for r in roots)):
        return "inline interpreter code that deletes files"
    if _BACKSLASH_RM.search(cmd) and _cwd_in(cwd, roots):
        return "a backslash-escaped rm"
    if ctx and _GLOB_PROG.search(_code_only(cmd)):
        return "a command name written as a pattern (/bin/r[m])"
    if ctx and _PIPE_TO_SHELL.search(cmd) and re.search(r"\b(?:rm|unlink|rmdir|shred|srm)\b", cmd):
        return "a delete piped into a shell"
    if ctx and _COPY_RM.search(cmd):
        return "a copy or link of a delete program"
    for _sep, seg in taint._shell_segments(cmd):
        toks = taint._tokens(seg)
        j = 0
        crossed: list[str] = []
        while j < len(toks):
            b = toks[j].rsplit("/", 1)[-1].lower()
            if _ASSIGN.match(toks[j]):
                bad = _assign_problem(toks[j])
                if bad and ctx:
                    return bad
                j += 1
            elif b in taint.WRAPPERS:
                crossed.append(b)
                j += 1
                while j < len(toks) and (toks[j].startswith("-") or (b in _WRAP_ARG and toks[j].isdigit())
                                         or (b == "env" and _ASSIGN.match(toks[j]))):
                    bad = _assign_problem(toks[j]) if _ASSIGN.match(toks[j]) else None
                    if bad and ctx:
                        return bad
                    j += 1
            else:
                break
        if j >= len(toks):
            continue
        prog = toks[j]
        base = prog.rsplit("/", 1)[-1].lower()
        rest = toks[j + 1:]
        if prog[:1] in ("$", "`") and ("$" in prog.rsplit("/", 1)[-1] or "`" in prog.rsplit("/", 1)[-1]) and ctx:
            return "a command named by a variable or substitution"
        if ctx and base in _DECL | {"unset"}:
            for a in rest:
                if _ASSIGN.match(a) and _assign_problem(a):
                    return _assign_problem(a)
                if base == "unset" and (a == "PATH" or a in _SHIM_VARS):
                    return f"unsetting {a}"
            if base == "unset" and "-f" in rest:
                return "unset -f"
        if ctx and base == "hash" and any(a in ("-p", "-d") or (a.startswith("-") and set(a[1:]) & set("pd"))
                                          for a in rest):
            return "hash -p/-d"
        if ctx and base == "unalias":
            return "unalias"
        if ctx and base == "alias" and any(re.match(r"(rm|unlink|rmdir)=", a) for a in rest):
            return "an alias for rm"
        if base in ("cd", "pushd", "popd"):
            here = None  # later relative paths cannot be judged
            continue
        if base in _DEL_PROGS:
            operands = [a for a in rest if not a.startswith("-") or a == "-"]
            via_path_only = "/" not in prog and not (set(crossed) & _WRAP_BYPASS)
            if via_path_only and base in SHIM_NAMES:
                continue  # plain rm: the shim handles it
            piped = "xargs" in crossed or "parallel" in crossed
            if (not operands and piped and _cwd_in(here, roots)) or _touches(operands, here, roots) \
                    or (not operands and base == "shred" and _cwd_in(here, roots)):
                how = prog if "/" in prog else " ".join(crossed + [base])
                return f"`{how}` skips the shim"
            continue
        if base == "find":
            starts: list[str] = []
            for a in rest:
                if a.startswith("-") or a in ("(", "!", ")"):
                    break
                starts.append(a)
            deletes = "-delete" in rest or any(
                a in ("-exec", "-execdir", "-ok", "-okdir") and k + 1 < len(rest)
                and _unwrap(rest[k + 1:])[0] in _DEL_PROGS | {"sh", "bash", "zsh", "mv"}
                for k, a in enumerate(rest))
            if deletes and _touches(starts or ["."], here, roots):
                return "find -delete / -exec rm"
            continue
        if base == "git":
            r = _git_reason(rest, here, roots)
            if r:
                return r
            continue
        if base == "busybox" and rest and rest[0] in _DEL_PROGS:
            if _touches([a for a in rest[1:] if not a.startswith("-")], here, roots):
                return "busybox rm"
            continue
        payload = tool_hints._shell_payload(base, rest)
        if payload is not None:
            r = _check(payload, here, roots, depth + 1)
            if r:
                return r
    return None


def pre_tool_reason(name: str, inp: dict | None, cwd: str | Path | None, project: Any) -> str | None:
    """Why this shell tool call would delete project files without the recoverable shim, or None. `project` is
    the project folder (or several: the project plus GDW-known clones). With no project given, the cwd stands in
    for it. Never raises (a failure refuses)."""
    try:
        cmd = _command_text(inp)
        if not cmd:
            return None
        roots = _roots(project) or ([_real(cwd)] if cwd else [])
        why = _check(cmd, str(cwd) if cwd else None, roots, 0)
        return REFUSAL.format(why=why) if why else None
    except Exception:  # noqa: BLE001 - fail closed
        return REFUSAL.format(why="the command could not be checked")


# ----------------------------------------------------------------------------------------------- journal


def journal_dir() -> Path:
    p = _data_dir() / "journal"
    (p / "blobs").mkdir(parents=True, exist_ok=True)
    return p


def is_outside(path: str | Path, roots: Any) -> bool:
    full = _real(path)
    return not any(full == r or _under(full, r) for r in _roots(roots))


def read_before(path: str | Path) -> bytes | None:
    """The current bytes of a file about to be written (None when it does not exist)."""
    try:
        return Path(path).read_bytes()
    except FileNotFoundError:
        return None


def _sha(b: bytes | None) -> str | None:
    return None if b is None else hashlib.sha256(b).hexdigest()


def record(sid: str, path: str | Path, before: bytes | None, after: bytes | None, tool: str = "", *,
           copy_max_mb: int = DEFAULT_JOURNAL_COPY_MB, mode: int | None = None) -> str:
    """Log one write (before=None: the file was new; after=None: it was removed). Keeps the before content
    (if within `copy_max_mb`) so undo() can restore it. Returns the entry id."""
    jd = journal_dir()
    eid = time.strftime("%Y%m%d") + "-" + secrets.token_hex(4)
    keep = before is not None and len(before) <= copy_max_mb * 1024 * 1024
    if keep:
        (jd / "blobs" / f"{eid}.before").write_bytes(before)
    entry = {"id": eid, "time": time.time(), "session": sid, "tool": tool, "path": os.path.abspath(str(path)),
             "sha256_before": _sha(before), "sha256_after": _sha(after),
             "size_before": None if before is None else len(before),
             "size_after": None if after is None else len(after), "before_kept": keep, "mode": mode}
    line = (json.dumps(entry) + "\n").encode("utf-8")
    fd = os.open(jd / f"{eid[:8]}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)
    return eid


def list_entries(sid: str | None = None, limit: int = 200) -> list[dict]:
    out: list[dict] = []
    for f in sorted(journal_dir().glob("*.jsonl"), reverse=True):
        for ln in reversed(f.read_text(encoding="utf-8").splitlines()):
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if sid is None or e.get("session") == sid:
                out.append(e)
                if len(out) >= limit:
                    return out
    return out


def _entry(entry_id: str) -> dict | None:
    if not re.fullmatch(r"[0-9]{8}-[0-9a-f]{8}", entry_id or ""):
        return None
    f = journal_dir() / f"{entry_id[:8]}.jsonl"
    if not f.is_file():
        return None
    for ln in f.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if e.get("id") == entry_id:
            return e
    return None


def undo(entry_id: str, *, force: bool = False, allowed_roots: Iterable[str | Path] | None = None) -> dict:
    """Put a journaled file back as it was. Refuses when the file changed since the logged write (unless
    force), when the earlier content was not kept, or on an unknown id. A file the write created is moved to
    the trash rather than deleted."""
    e = _entry(entry_id)
    if e is None:
        return {"ok": False, "reason": "unknown journal entry"}
    p = e.get("path")
    if not isinstance(p, str) or not p or "\0" in p or "\n" in p or "\r" in p or not os.path.isabs(p):
        return {"ok": False, "reason": "the journal entry has an invalid path"}
    # The journal folder is writable from the agent sandbox, so an entry may be forged.
    if allowed_roots is not None:
        roots = list(allowed_roots)
        if not roots or not _under_any(p, roots):
            return {"ok": False, "reason": "refusing to touch a path outside your projects"}
    blob = journal_dir() / "blobs" / f"{entry_id}.before"
    if os.path.islink(p) or os.path.islink(blob):
        return {"ok": False, "reason": "refusing to follow a symlink"}
    cur = read_before(p) if os.path.isfile(p) or not os.path.lexists(p) else b"\0not-a-file"
    if not force and _sha(cur) != e["sha256_after"]:
        return {"ok": False, "reason": "the file changed after that write; not overwriting (force to override)"}
    if e["sha256_before"] is None:  # the write created it
        if cur is None:
            return {"ok": True, "reason": "already gone"}
        quarantine([p], os.path.dirname(p), e.get("session", ""), tool="journal-undo")
        return {"ok": True, "reason": "removed (kept in trash)"}
    if not e.get("before_kept") or not blob.is_file():
        return {"ok": False, "reason": "the earlier content was too large to keep"}
    data = blob.read_bytes()
    if _sha(data) != e["sha256_before"]:
        return {"ok": False, "reason": "the saved copy is damaged"}
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.gdw-undo-{secrets.token_hex(3)}"
    Path(tmp).write_bytes(data)
    if e.get("mode") is not None:
        os.chmod(tmp, e["mode"])
    os.replace(tmp, p)
    return {"ok": True, "reason": ""}


def purge_journal(days: int = DEFAULT_JOURNAL_DAYS, *, now: float | None = None) -> int:
    """Drop journal files (and their copies) older than `days`."""
    now = time.time() if now is None else now
    jd = journal_dir()
    n = 0
    for f in list(jd.glob("*.jsonl")):
        if now - f.stat().st_mtime > days * 86400:
            for ln in f.read_text(encoding="utf-8").splitlines():
                try:
                    (jd / "blobs" / f"{json.loads(ln)['id']}.before").unlink(missing_ok=True)
                except (ValueError, KeyError):
                    pass
            f.unlink()
            n += 1
    return n


if __name__ == "__main__":
    sys.exit(main(sys.argv))
