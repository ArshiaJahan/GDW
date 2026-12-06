"""Unity reference-integrity firewall: did this turn break GUID links between assets?

Unity ties assets together with `{fileID: N, guid: G, type: T}` references inside YAML assets and a
`<asset>.meta` file holding each asset's GUID. A shell `mv` that leaves the .meta behind, a deleted .meta,
a regenerated .meta or a hand-edited GUID silently breaks every reference to that asset. This module
snapshots the reference graph before a turn and compares it with the graph after.

- `scan(project_dir) -> RefGraph`: every asset under Assets/ and Packages/ (local packages) with its .meta GUID,
  every reference found by a regex scan (no YAML parse) of text-serialized assets. Per-file cache keyed by
  (mtime_ns, size) in `<data_dir>/unity_refs/<project hash>.json`, so a re-scan only reads changed files.
  Binary-serialized assets are skipped (listed in `RefGraph.binary`). Built-in GUIDs
  (0000000000000000e000000000000000 and friends) and the GUIDs of Library/PackageCache packages are known, never dangling.
- `compare(before, after) -> list[Finding]`: new problems only (see `KINDS`).
- `on_turn_start(app, session)` / `on_turn_end(app, session) -> findings`: scan and keep, compare and post a
  "Unity references broke" notice. Both are synchronous and can take seconds on a big project: from async
  code call `await asyncio.to_thread(...)` (or the `a_on_turn_start` / `a_on_turn_end` wrappers).
  Only Unity projects (ProjectSettings/ProjectVersion.txt) are touched; anything else returns [] at once.
- `register_hooks(bus)`: registers both on the hook bus for the built-in loop (model_call #1 + turn_end).

Config (`[unity_refs]`, all optional): enabled = true, notify = true.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

YAML_EXTS = frozenset({
    ".unity", ".prefab", ".asset", ".mat", ".controller", ".anim", ".overridecontroller", ".physicmaterial",
    ".physicsmaterial2d", ".lighting", ".spriteatlas", ".spriteatlasv2", ".playable", ".mask", ".flare",
    ".guiskin", ".fontsettings", ".rendertexture", ".cubemap", ".signal", ".brush", ".terrainlayer",
    ".mixer", ".preset", ".giparams", ".lightingdata", ".inputactions_unused", ".shadervariants",
})
_REF = re.compile(rb"\{fileID: (-?\d+), guid: ([0-9a-fA-F]{32}), type: (\d+)\}")
_ZERO = "0" * 32
CACHE_VERSION = 1
KINDS = ("missing_meta", "meta_deleted", "orphan_meta", "guid_changed", "asset_deleted_referenced",
         "dangling_ref", "duplicate_guid")


def is_builtin_guid(guid: str) -> bool:
    """0000...0 and the Unity built-in resource GUIDs (0000000000000000e000000000000000 = unity_builtin_extra,
    ...f000... = unity default resources, ...d000... = editor resources)."""
    g = guid.lower()
    return g == _ZERO or bool(re.fullmatch(r"0{16}[0-9a-f]0{15}", g))


def is_unity_project(folder: Any) -> bool:
    return bool(folder) and (Path(str(folder)) / "ProjectSettings" / "ProjectVersion.txt").is_file()


# --------------------------------------------------------------------------- graph


@dataclass
class RefGraph:
    root: str = ""
    assets: dict[str, str] = field(default_factory=dict)         # asset path -> guid (asset exists AND has a .meta)
    guid_paths: dict[str, list[str]] = field(default_factory=dict)  # guid -> paths (>1 = duplicate)
    missing_meta: list[str] = field(default_factory=list)        # asset paths with no .meta
    orphan_meta: list[str] = field(default_factory=list)         # .meta paths whose asset is gone
    external_guids: set[str] = field(default_factory=set)        # Library/PackageCache metas
    refs: dict[str, list[tuple[str, int]]] = field(default_factory=dict)  # from path -> [(guid, fileID)]
    binary: list[str] = field(default_factory=list)              # YAML-extension assets that are binary (skipped)
    stats: dict[str, int] = field(default_factory=dict)

    def known(self, guid: str) -> bool:
        g = guid.lower()
        return g in self.guid_paths or g in self.external_guids or is_builtin_guid(g)

    def dangling(self) -> dict[tuple[str, str], list[int]]:
        """(from path, guid) -> fileIDs, for references whose GUID exists nowhere."""
        out: dict[tuple[str, str], list[int]] = {}
        for frm, lst in self.refs.items():
            for guid, fid in lst:
                if not self.known(guid):
                    out.setdefault((frm, guid), []).append(fid)
        return out


@dataclass
class Finding:
    kind: str            # one of KINDS
    path: str            # the asset this is about (the referrer for dangling_ref)
    detail: str          # human sentence
    guid: str = ""
    guid_path: str = ""  # human-readable path the GUID had before (or "unknown")
    file_ids: list[int] = field(default_factory=list)
    referrers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- cache


def _cache_path(project: Path, cache_dir: Path | None) -> Path:
    if cache_dir is None:
        from ..config import data_dir

        cache_dir = data_dir() / "unity_refs"
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / (hashlib.sha1(str(project.resolve()).encode()).hexdigest()[:16] + ".json")


def _load_cache(p: Path) -> dict:
    try:
        d = json.loads(p.read_text("utf-8"))
        if d.get("v") == CACHE_VERSION:
            return d.get("files") or {}
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def _save_cache(p: Path, files: dict) -> None:
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"v": CACHE_VERSION, "files": files}, separators=(",", ":")), "utf-8")
        os.replace(tmp, p)
    except OSError as e:  # a cache that can't be written only costs time
        log.warning("unity_refs cache not saved: %s", e)


_META_GUID = re.compile(rb"^guid:\s*([0-9a-fA-F]{32})\s*$", re.M)


def _read_meta_guid(path: str) -> str:
    try:
        with open(path, "rb") as f:
            m = _META_GUID.search(f.read(4096))
        return m.group(1).decode().lower() if m else ""
    except OSError:
        return ""


def _read_refs(path: str) -> tuple[bool, list[list]]:
    """(is_text_yaml, [[guid, fileID], ...] unique, sorted)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return True, []
    if not data.startswith(b"%YAML") and not data.lstrip(b"\xef\xbb\xbf").startswith(b"%YAML"):
        return False, []
    seen = {(m.group(2).decode().lower(), int(m.group(1))) for m in _REF.finditer(data)}
    seen = {(g, f) for g, f in seen if g != _ZERO}
    return True, [[g, f] for g, f in sorted(seen)]


# --------------------------------------------------------------------------- scan


def _walk(base: Path, root: Path):
    """Yield (relpath, DirEntry) for every file and directory Unity imports under `base` (skips hidden
    and `~` entries). Directories are yielded too: they have .meta files."""
    stack = [base]
    while stack:
        d = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError:
            continue
        for e in it:
            name = e.name
            if name.startswith(".") or name.endswith("~") or name.lower() in ("cvs",) or name.endswith(".tmp"):
                continue
            rel = os.path.relpath(e.path, root).replace(os.sep, "/")
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            yield rel, e, is_dir
            if is_dir:
                stack.append(Path(e.path))


def scan(project_dir: str | Path, cache_dir: Path | None = None, use_cache: bool = True) -> RefGraph:
    """Scan a Unity project. `cache_dir` defaults to `<data_dir>/unity_refs`."""
    root = Path(project_dir).expanduser()
    g = RefGraph(root=str(root))
    cpath = _cache_path(root, cache_dir) if use_cache else None
    old = _load_cache(cpath) if cpath else {}
    new: dict[str, list] = {}
    dirty = False
    n_read = 0

    def stat_of(e: os.DirEntry) -> tuple[int, int]:
        st = e.stat(follow_symlinks=False)
        return st.st_mtime_ns, st.st_size

    files: set[str] = set()
    metas: dict[str, str] = {}   # asset path -> meta guid
    for top in ("Assets", "Packages"):
        base = root / top
        if not base.is_dir():
            continue
        entries: dict[str, tuple[Any, bool]] = {}
        for rel, e, is_dir in _walk(base, root):
            entries[rel] = (e, is_dir)
        for rel, (e, is_dir) in entries.items():
            if rel.endswith(".meta") and not is_dir:
                asset = rel[:-5]
                try:
                    m, s = stat_of(e)
                except OSError:
                    continue
                c = old.get(rel)
                if c and c[0] == m and c[1] == s:
                    guid = c[2]
                    new[rel] = c
                else:
                    guid = _read_meta_guid(e.path)
                    new[rel] = [m, s, guid]
                    dirty = True
                    n_read += 1
                metas[asset] = guid
                continue
        for rel, (e, is_dir) in entries.items():
            if rel.endswith(".meta") and not is_dir:
                continue
            files.add(rel)
            if rel not in metas:
                if rel.startswith("Packages/") and rel.count("/") <= 1:
                    continue  # Packages/manifest.json and package roots (Packages/<name>) never have a .meta
                g.missing_meta.append(rel)
                guid = ""
            else:
                guid = metas[rel]
                if guid:
                    g.assets[rel] = guid
                    g.guid_paths.setdefault(guid, []).append(rel)
                else:
                    g.missing_meta.append(rel)  # a .meta with no readable guid is as good as none
            if is_dir or os.path.splitext(rel)[1].lower() not in YAML_EXTS:
                continue
            try:
                m, s = stat_of(e)
            except OSError:
                continue
            c = old.get(rel)
            if c and c[0] == m and c[1] == s:
                new[rel] = c
                text, refs = bool(c[2]), c[3]
            else:
                text, refs = _read_refs(e.path)
                new[rel] = [m, s, 1 if text else 0, refs]
                dirty = True
                n_read += 1
            if not text:
                g.binary.append(rel)
            elif refs:
                g.refs[rel] = [(x, int(f)) for x, f in refs]
    g.orphan_meta = sorted(a + ".meta" for a in metas if a not in files)

    # Registry packages live in Library/PackageCache; their GUIDs are valid reference targets.
    pc = root / "Library" / "PackageCache"
    if pc.is_dir():
        for rel, e, is_dir in _walk(pc, root):
            if is_dir or not rel.endswith(".meta"):
                continue
            try:
                m, s = stat_of(e)
            except OSError:
                continue
            c = old.get(rel)
            if c and c[0] == m and c[1] == s:
                guid = c[2]
                new[rel] = c
            else:
                guid = _read_meta_guid(e.path)
                new[rel] = [m, s, guid]
                dirty = True
                n_read += 1
            if guid:
                g.external_guids.add(guid)

    g.missing_meta.sort()
    g.binary.sort()
    g.stats = {"assets": len(g.assets), "refs": sum(len(v) for v in g.refs.values()),
               "files_read": n_read, "binary": len(g.binary)}
    if cpath and (dirty or set(old) != set(new)):
        _save_cache(cpath, new)
    return g


# --------------------------------------------------------------------------- compare


def compare(before: RefGraph, after: RefGraph) -> list[Finding]:
    """New integrity problems: what `after` has wrong that `before` didn't. Sorted by asset path."""
    out: list[Finding] = []
    old_guid_path: dict[str, str] = {}
    for p, gd in before.assets.items():
        old_guid_path.setdefault(gd, p)

    def where(guid: str) -> str:
        if guid in old_guid_path:
            return old_guid_path[guid]
        if guid in after.guid_paths:
            return after.guid_paths[guid][0]
        return "unknown (no asset in the project had this GUID before either)"

    # assets without .meta
    before_missing = set(before.missing_meta)
    for p in after.missing_meta:
        if p in before.assets:
            out.append(Finding("meta_deleted", p, f"{p}: its .meta file is gone but the asset remains, so Unity will "
                               f"generate a new GUID and every reference to the old one ({before.assets[p]}) breaks. "
                               f"Restore {p}.meta (git checkout).", guid=before.assets[p], guid_path=p))
        elif p not in before_missing:
            out.append(Finding("missing_meta", p, f"{p}: new asset without a .meta file (a shell move/copy leaves it "
                               f"behind). Unity will give it a fresh GUID: references to the old location break."))

    # .meta left without asset
    before_orphans = set(before.orphan_meta)
    for m in after.orphan_meta:
        if m not in before_orphans:
            out.append(Finding("orphan_meta", m, f"{m}: the asset was removed or moved but its .meta stayed. "
                               f"Unity deletes the .meta on next import, losing the GUID "
                               f"{before.assets.get(m[:-5], '')}.", guid=before.assets.get(m[:-5], ""),
                               guid_path=m[:-5]))

    # same path, different GUID
    for p, gd in after.assets.items():
        old = before.assets.get(p)
        if old and old != gd:
            out.append(Finding("guid_changed", p, f"{p}: GUID changed {old} -> {gd} (.meta regenerated or edited); "
                               f"references to {old} are now broken.", guid=old, guid_path=p))

    # referrers of each GUID after the turn
    referrers: dict[str, list[str]] = {}
    for frm, lst in after.refs.items():
        for gd, _ in lst:
            referrers.setdefault(gd, [])
            if not referrers[gd] or referrers[gd][-1] != frm:
                referrers[gd].append(frm)

    # asset gone (GUID no longer anywhere) while something still references it
    for gd, p in old_guid_path.items():
        if after.known(gd) or gd not in referrers:
            continue
        if p in after.assets or p in after.missing_meta:
            continue  # same path still there: guid_changed / meta_deleted covers it
        refs = referrers[gd]
        out.append(Finding("asset_deleted_referenced", p, f"{p} (GUID {gd}) no longer exists but "
                           f"{len(refs)} asset(s) still reference it.", guid=gd, guid_path=p, referrers=refs[:20]))

    # new dangling references
    b_dang = before.dangling()
    for (frm, gd), fids in sorted(after.dangling().items()):
        prev = b_dang.get((frm, gd))
        if prev is None and frm not in before.refs:
            # the referrer may be a moved/renamed asset: compare with its old path via its GUID
            ag = after.assets.get(frm)
            old_frm = before.guid_paths.get(ag, [None])[0] if ag else None
            if old_frm:
                prev = b_dang.get((old_frm, gd))
        if prev is not None:
            continue
        gp = where(gd)
        out.append(Finding("dangling_ref", frm, f"{frm}: references GUID {gd} ({gp}) which no longer exists "
                           f"(fileIDs {', '.join(map(str, sorted(set(fids))[:5]))}).", guid=gd, guid_path=gp,
                           file_ids=sorted(set(fids))))

    # duplicate GUIDs
    b_dups = {(g, tuple(sorted(ps))) for g, ps in before.guid_paths.items() if len(ps) > 1}
    for gd, ps in sorted(after.guid_paths.items()):
        if len(ps) > 1 and (gd, tuple(sorted(ps))) not in b_dups:
            for p in sorted(ps):
                out.append(Finding("duplicate_guid", p, f"{p}: shares GUID {gd} with " +
                                   ", ".join(x for x in sorted(ps) if x != p) +
                                   " (a copied .meta). Unity keeps one at random.", guid=gd, guid_path=p))
    out.sort(key=lambda f: (f.path, KINDS.index(f.kind) if f.kind in KINDS else 99))
    return out


def group_by_asset(findings: list[Finding]) -> dict[str, list[Finding]]:
    g: dict[str, list[Finding]] = {}
    for f in findings:
        g.setdefault(f.path, []).append(f)
    return g


def format_notice(findings: list[Finding], limit: int = 25, rollback_hint: bool = True,
                  snapshot_id: str | None = None) -> str:
    lines = [f"**Unity references broke** this turn ({len(findings)} problem(s) in "
             f"{len(group_by_asset(findings))} asset(s)):"]
    shown = 0
    for path, fs in group_by_asset(findings).items():
        if shown >= limit:
            lines.append(f"- ... and more ({len(findings) - sum(len(v) for v in list(group_by_asset(findings).values())[:shown])} more)")
            break
        lines.append(f"- `{path}`")
        for f in fs:
            lines.append(f"  - {f.detail}")
        shown += 1
    if rollback_hint and snapshot_id:
        lines.append(f"\nTo undo, open Rewind and restore the snapshot taken when this turn started "
                     f"(`{snapshot_id}`), or ask me to restore the .meta files / move the assets properly with "
                     "AssetDatabase.MoveAsset.")
    elif rollback_hint:
        lines.append("\nTo undo, roll the turn back (restore this turn's snapshot), or ask me to restore the .meta "
                     "files / move the assets properly with AssetDatabase.MoveAsset.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- turn integration

_KEPT: dict[str, RefGraph] = {}
_MAX_KEPT = 32


def _cfg(app: Any) -> dict:
    return dict(getattr(getattr(app, "config", None), "unity_refs", None) or {})


def _target(app: Any, session: dict) -> tuple[str, str] | None:
    cfg = _cfg(app)
    folder = session.get("folder") if isinstance(session, dict) else None
    if not cfg.get("enabled", True) or not folder or not is_unity_project(folder):
        return None
    return str(session.get("id") or folder), str(folder)


def on_turn_start(app: Any, session: dict) -> RefGraph | None:
    """Scan and keep the graph for this session. Never raises (a failed scan just means no comparison)."""
    t = _target(app, session)
    if not t:
        return None
    sid, folder = t
    try:
        g = scan(folder)
    except Exception:  # noqa: BLE001 - the firewall must never break a turn
        log.exception("unity_refs scan failed")
        _KEPT.pop(sid, None)
        return None
    _KEPT[sid] = g
    while len(_KEPT) > _MAX_KEPT:
        _KEPT.pop(next(iter(_KEPT)))
    return g


def on_turn_end(app: Any, session: dict, snapshot_id: str | None = None) -> list[Finding]:
    """Compare with the graph kept at turn start; post a notice when something broke. The kept graph is dropped."""
    t = _target(app, session)
    if not t:
        return []
    sid, folder = t
    before = _KEPT.pop(sid, None)
    if before is None:
        return []
    try:
        findings = compare(before, scan(folder))
    except Exception:  # noqa: BLE001
        log.exception("unity_refs compare failed")
        return []
    if findings and _cfg(app).get("notify", True):
        _post_notice(app, session, findings, snapshot_id)
    return findings


def _post_notice(app: Any, session: dict, findings: list[Finding], snapshot_id: str | None = None) -> None:
    from ..core.types import Message, TextBlock

    sid = str(session.get("id") or "")
    if not sid:
        return
    try:
        app.store.add_message(sid, Message(
            role="assistant", content=[TextBlock(text=format_notice(findings, snapshot_id=snapshot_id))],
            meta={"notice": "unity_refs", "unity_refs": [f.to_dict() for f in findings[:100]],
                  **({"snapshot_id": snapshot_id} if snapshot_id else {})}))
    except Exception:  # noqa: BLE001
        log.exception("unity_refs notice not posted")


async def a_on_turn_start(app: Any, session: dict) -> None:
    await asyncio.to_thread(on_turn_start, app, session)


async def a_on_turn_end(app: Any, session: dict, snapshot_id: str | None = None) -> list[Finding]:
    return await asyncio.to_thread(on_turn_end, app, session, snapshot_id)


def forget(session_id: str) -> None:
    _KEPT.pop(session_id, None)


def register_hooks(bus: Any) -> None:
    """Built-in loop: scan on the first model call of a turn, compare at turn_end (every harness fires turn_end)."""
    def first_call(ev: Any):
        if (ev.extra or {}).get("call") == 1:
            return a_on_turn_start(ev.ctx.app, ev.ctx.session)
        return None

    async def end(ev: Any):
        await a_on_turn_end(ev.ctx.app, ev.ctx.session)

    bus.register("model_call", "unity_refs.start", first_call, order=900)
    bus.register("turn_end", "unity_refs.end", end, order=900)
