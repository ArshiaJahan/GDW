"""Unity drift guards: changes that silently move the project onto different ground.

Before a tool runs (`pre_tool_reason`): an edit of ProjectSettings/ProjectVersion.txt, Packages/manifest.json or
Packages/packages-lock.json asks (approval kind "unity_drift") with the diff and the reason the agent gave (an input
field named reason / description / justification; the card says so when there is none). An edit that leaves the file
byte for byte as it is doesn't ask. Directory-level writes ask too (`rm -rf ProjectSettings`, `mv Packages x`,
`cp -r x Packages`, rsync into Packages, tar/unzip into them, `rm -rf .` in the project root), and so do the git
verbs that rewrite the working tree without naming files (pull, merge, rebase, cherry-pick, am, revert, stash,
apply, `reset --hard`, a branch checkout/switch) and `patch` / `git apply` unless the patch file can be read and
never mentions ProjectSettings/ or Packages/. The git card is deliberately simple: it says the tree's
ProjectSettings/Packages could change, it does not work out whether they will.

At turn end (`turn_end_findings`, built on the turn's snapshot diff):
- "needs_recompile": one of those files changed, so earlier compile / test results no longer count;
- "large_binary_not_lfs": a NEW binary file over the size threshold that no `filter=lfs` pattern of .gitattributes covers;
- "lfs_pointer": a Git LFS pointer file (text starting "version https://git-lfs.github.com/spec/v1") where a real
  asset should be: it was never smudged, so Unity imports a 130-byte text file (worst under Assets/). Without a
  turn snapshot every small file under Assets/ and Packages/ is checked by content (first 200 bytes), whatever its
  extension.

Config (`[unity_drift]`, every key optional): enabled = true, large_file_mb = 10, check_lfs = true.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any

log = logging.getLogger("gdw.unity_drift")

KIND = "unity_drift"
DEFAULTS: dict[str, Any] = {"enabled": True, "large_file_mb": 10.0, "check_lfs": True}
PROTECTED = {
    "projectsettings/projectversion.txt": "the Unity editor version (opening the project in another editor "
                                           "re-imports every asset and can upgrade it for good)",
    "packages/manifest.json": "which packages (and which registries) the project depends on",
    "packages/packages-lock.json": "the exact resolved package versions every machine will get",
}
LFS_MAGIC = b"version https://git-lfs.github.com/spec/v1"
BINARY_EXT = {".png", ".jpg", ".jpeg", ".tga", ".psd", ".tif", ".tiff", ".exr", ".hdr", ".bmp", ".gif", ".fbx", ".obj",
              ".blend", ".ma", ".mb", ".max", ".wav", ".mp3", ".ogg", ".aif", ".aiff", ".flac", ".mp4", ".mov", ".webm",
              ".avi", ".bundle", ".unitypackage", ".zip", ".7z", ".rar", ".dll", ".so", ".dylib", ".a", ".exe", ".ttf",
              ".otf", ".pdf", ".psb", ".ai", ".bin", ".wem", ".bank", ".cubemap", ".dds", ".ktx", ".glb", ".abc"}
MAX_FINDINGS = 40
MAX_DIFF_LINES = 40
POINTER_MAX = 1024
POINTER_HEAD = 200  # an LFS pointer's version and oid lines sit in the first ~120 bytes


def cfg(app: Any) -> dict[str, Any]:
    raw = getattr(getattr(app, "config", None), "unity_drift", None)
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            want = DEFAULTS.get(k)
            if k in DEFAULTS and (isinstance(v, type(want)) or (isinstance(want, float) and isinstance(v, int))):
                out[k] = v
    return out


def protected(path: str) -> str | None:
    """Which drift-guarded file (a PROTECTED key) this path is, else None."""
    p = path.replace("\\", "/").lower()
    return next((k for k in PROTECTED if p == k or p.endswith("/" + k)), None)


# ---------------------------------------------------------------------------------------- before a tool


_BARE = {os.path.basename(k): k for k in PROTECTED}


def _bare(word: str) -> str | None:
    return _BARE.get(os.path.basename(word.replace("\\", "/")).lower())


def is_unity_project(cwd: Path | str | None) -> bool:
    d = Path(cwd or ".")
    return any((p / "ProjectSettings" / "ProjectVersion.txt").exists() for p in [d, *list(d.parents)[:3]])


_GUARD_DIRS = {"projectsettings", "packages"}
_REMOVERS = {"rm", "rmdir", "unlink", "trash", "shred", "srm"}
_COPIERS = {"cp", "rsync", "install", "ln", "ditto", "tee", "scp", "dd", "truncate"}
_UNPACKERS = {"tar", "bsdtar", "unzip", "7z", "7za", "gunzip", "unrar"}
_GIT_TREE = {"pull", "merge", "rebase", "cherry-pick", "am", "revert", "apply", "stash", "read-tree", "update-index"}
_MAX_PATCH = 2_000_000


def _project_root(cwd: Path | str | None) -> Path | None:
    d = Path(cwd or ".").resolve()
    return next((p for p in [d, *list(d.parents)[:3]] if (p / "ProjectSettings" / "ProjectVersion.txt").exists()), None)


def _resolve(word: str, cwd: Path | str | None) -> Path:
    p = Path(word).expanduser()
    return (p if p.is_absolute() else Path(cwd or ".") / p).resolve()


def _guard_dir(word: str, cwd: Path | str | None, root: Path | None, ancestors: bool) -> str | None:
    """"ProjectSettings" / "Packages" when `word` is that directory of the Unity project (or, with `ancestors`, the
    project root or one of its parents, which holds both), else None."""
    if not word or word.startswith("-") or root is None:
        return None
    p = _resolve(word, cwd)
    for d in _GUARD_DIRS:
        if p == root / ("ProjectSettings" if d == "projectsettings" else "Packages"):
            return "ProjectSettings" if d == "projectsettings" else "Packages"
    if ancestors and (p == root or p in root.parents):
        return "the project root (it holds ProjectSettings/ and Packages/)"
    return None


def _patch_file(prog: str, args: list[str], command: str) -> str | None:
    if prog == "patch":
        for i, a in enumerate(args):
            if a in ("-i", "--input") and i + 1 < len(args):
                return args[i + 1]
            if a.startswith("--input="):
                return a.split("=", 1)[1]
    else:
        files = [a for a in args[1:] if not a.startswith("-")]
        if files:
            return files[-1]
    m = re.search(r"<\s*([^\s;&|<>]+)", command)  # `patch -p0 < x.diff`, `git apply < x.diff`
    return m.group(1).strip("'\"") if m else None


def _patch_may_touch(prog: str, args: list[str], command: str, cwd: Path | str | None) -> bool:
    if any(a in ("--check", "--stat", "--numstat", "--summary", "--dry-run", "-C", "--dry") for a in args):
        return False
    f = _patch_file(prog, args, command)
    if f:
        try:
            p = _resolve(f, cwd)
            if p.is_file() and p.stat().st_size <= _MAX_PATCH:
                return bool(re.search(r"(?i)\bprojectsettings\b|\bpackages/|\bpackages\\", p.read_text("utf-8", errors="replace")))
        except OSError:
            pass
    return True  # stdin, a file that doesn't exist yet or can't be read: unknown, so it asks


def _git_verb(args: list[str]) -> tuple[str, list[str]]:
    """(the git subcommand, its arguments) after any `-C dir` / `-c k=v` / other leading options."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    return (args[i], args[i + 1:]) if i < len(args) else ("", [])


def _git_may_rewrite_tree(verb: str, rest: list[str], cwd: Path | str | None) -> bool:
    """Does this git command change tracked files without naming them? Simple on purpose: yes for anything that
    merges, replays or stashes, `reset --hard|--merge|--keep`, and a checkout/switch of something that is not a file."""
    if verb == "stash":
        return (rest[:1] or ["push"])[0] not in ("list", "show")
    if verb in ("pull", "merge", "rebase", "cherry-pick", "am", "revert", "read-tree"):
        return not any(a in ("--abort", "--quit") for a in rest)
    if verb == "reset":
        return any(a in ("--hard", "--merge", "--keep") for a in rest)
    if verb in ("checkout", "switch"):
        if "--" in rest or any(a in ("-b", "-B", "-c", "-C", "--orphan", "--detach") for a in rest):
            return False
        names = [a for a in rest if not a.startswith("-")]
        return any(not _resolve(a, cwd).exists() for a in names)  # a branch / commit, not a path
    return False


def _directory_hits(inp: dict, cwd: Path | str | None) -> list[str]:
    """Reasons (one per shell segment) a shell command writes ProjectSettings/ or Packages/ as a whole, or rewrites
    the working tree through git / patch without naming files."""
    from .package_gate import _clean, _cmd_start, _prog, commands, expand_globs
    from .tool_hints import _segments

    root = _project_root(cwd)
    if root is None:
        return []
    out: list[str] = []
    for cmd in commands(inp):
        for seg in _segments(cmd):
            seg = _clean(seg)
            i = _cmd_start(seg)
            if i is None:
                continue
            prog, args = _prog(seg[i]), seg[i + 1:]
            words = expand_globs([a for a in args if not a.startswith("-")], cwd)
            if prog in ("sh", "bash", "zsh", "dash", "ksh"):
                for j, a in enumerate(args[:-1]):
                    if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a):
                        out += _directory_hits({"command": args[j + 1]}, cwd)
                continue
            hit = None
            if prog in _REMOVERS:
                hit = next((h for w in words if (h := _guard_dir(w, cwd, root, True))), None)
            elif prog == "mv":
                hit = next((h for k, w in enumerate(words) if (h := _guard_dir(w, cwd, root, k < len(words) - 1))), None)
            elif prog in _COPIERS:
                dest = [a for a in args if not a.startswith("-")][-1:]
                tflag = [args[k + 1] for k, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")]
                hit = next((h for w in [*dest, *tflag] if (h := _guard_dir(w, cwd, root, False))), None)
                if prog == "rsync" and not hit and "--delete" in " ".join(args):
                    hit = next((h for w in dest if (h := _guard_dir(w, cwd, root, True))), None)
            elif prog in _UNPACKERS:
                extracting = prog != "tar" and prog != "bsdtar" or any(
                    a in ("-x", "--extract", "--get") or re.fullmatch(r"-?[A-Za-z]*x[A-Za-z]*", a) and not a.startswith("--")
                    for a in args[:2])
                if extracting:
                    flagged = [args[k + 1] for k, a in enumerate(args[:-1]) if a in ("-C", "-d", "--directory", "-o")]
                    hit = next((h for w in [*flagged, *words[-1:]] if (h := _guard_dir(w, cwd, root, False))), None)
            elif prog == "git":
                verb, rest = _git_verb(args)
                if verb == "apply" and _patch_may_touch("git", ["apply", *rest], cmd, cwd):
                    out.append("`git apply` may change ProjectSettings/ or Packages/ (the patch can't be read, or it "
                               "names them)")
                elif verb != "apply" and _git_may_rewrite_tree(verb, rest, cwd):
                    out.append(f"`git {verb}` can rewrite the working tree: ProjectSettings/ and Packages/ could "
                               "change (this check is simple: it asks for any such git command and does not work "
                               "out whether they will)")
                elif verb in ("checkout", "restore", "rm", "mv", "clean", "stash"):
                    hit = next((h for w in words if (h := _guard_dir(w, cwd, root, False))), None)
            elif prog == "patch" and _patch_may_touch("patch", args, cmd, cwd):
                out.append("`patch` may change ProjectSettings/ or Packages/ (the patch can't be read, or it names them)")
            if hit:
                out.append(f"`{prog}` writes {hit} as a whole (it holds the Unity version / the package manifest)")
    return list(dict.fromkeys(out))


def _stated_reason(inp: dict) -> str:
    for k in ("reason", "description", "justification", "why"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()[:300]
    return ""


def _diff(rel: str, before: str | None, after: str | None) -> str:
    if after is None:
        return "(the change can't be previewed: a patch, a shell write or an unknown edit shape)"
    d = list(difflib.unified_diff((before or "").splitlines(), after.splitlines(), f"a/{rel}", f"b/{rel}",
                                  lineterm="", n=1))
    if not d:
        return "(no textual change)"
    return "\n".join(d[:MAX_DIFF_LINES]) + ("\n…" if len(d) > MAX_DIFF_LINES else "")


def pre_tool_reason(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None = None
                    ) -> tuple[str, str] | None:
    """(kind "unity_drift", reason) when this tool call writes one of the guarded files, else None. Never raises:
    an error becomes an ask."""
    c = cfg(app)
    if not c["enabled"]:
        return None
    inp = inp if isinstance(inp, dict) else {}
    try:
        from .package_gate import (
            _read,
            _targets,
            commands,
            edit_result,
            expand_globs,
            shell_write_words,
        )

        root = str(cwd) if cwd else None
        hits = [(t, protected(t)) for t in _targets(name, inp, root)]
        if is_unity_project(cwd):  # `cd Packages && tee manifest.json`: a bare name counts inside a Unity project
            hits += [(str(Path(cwd or ".") / w), k) for cmd in commands(inp)
                     for w in expand_globs(shell_write_words(cmd), root) if (k := _bare(w))]
        hits = list(dict.fromkeys((t, k) for t, k in hits if k))
        why = _stated_reason(inp)
        parts: list[str] = []
        for t, key in hits:
            p = Path(t)
            before = _read(p) if p.exists() else None
            after = edit_result(inp, t, str(cwd) if cwd else None, before if before is not None else "")
            if before is not None and after == before:
                continue  # writing the file back unchanged moves nothing
            parts.append(f"{key} sets {PROTECTED[key]}.\n{_diff(key, before, after)}")
        parts += _directory_hits(inp, cwd)
        if not parts:
            return None
        parts.append(f"Reason given: {why}" if why else
                     "No reason was given for this change: ask the agent why before approving.")
        parts.append("Package and editor-version changes need a fresh compile afterwards.")
        return (KIND, "Unity project settings are about to change.\n" + "\n\n".join(parts))
    except Exception:
        log.warning("unity_drift: check failed", exc_info=True)
        return (KIND, "The Unity drift guard couldn't check this tool call, so it asks to be safe.")


async def gate(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None = None) -> str | None:
    """pre_tool_reason + the approval card. Returns the refusal text, or None when the call may go on."""
    res = pre_tool_reason(app, sid, name, inp, cwd)
    if res is None:
        return None
    try:
        r = await app.approvals.ask(sid, KIND, {"subject": name, "reason": res[1]})
    except Exception:  # noqa: BLE001 - fail closed
        return res[1]
    if isinstance(r, dict) and r.get("status") == "approved":
        return None
    return f"User declined the change to the Unity project files. {res[1][:200]}"


# ---------------------------------------------------------------------------------------- Git LFS patterns


def _git_root(folder: Path) -> Path:
    for p in [folder, *list(folder.parents)[:6]]:
        if (p / ".git").exists():
            return p
    return folder


def _glob_re(pat: str) -> re.Pattern | None:
    anchored = "/" in pat.rstrip("/")
    pat = pat.lstrip("/").rstrip("/")
    out, i = "", 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
            continue
        if pat.startswith("**", i):
            out += ".*"
            i += 2
            continue
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "[":
            j = pat.find("]", i + 1)
            if j > 0:
                out += "[" + pat[i + 1:j].replace("!", "^", 1) + "]"
                i = j + 1
                continue
            out += r"\["
        else:
            out += re.escape(c)
        i += 1
    try:
        return re.compile(("" if anchored else "(?:.*/)?") + out + "$", re.IGNORECASE)
    except re.error:
        return None


class Lfs:
    """Which files .gitattributes sends through the LFS filter (later lines and deeper files win)."""

    def __init__(self, folder: Path):
        self.root = _git_root(folder)
        self._cache: dict[Path, list[tuple[re.Pattern, bool]]] = {}

    def _rules(self, d: Path) -> list[tuple[re.Pattern, bool]]:
        if d not in self._cache:
            rules: list[tuple[re.Pattern, bool]] = []
            try:
                text = (d / ".gitattributes").read_text("utf-8", errors="replace")
            except OSError:
                text = ""
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                pat, *attrs = line.split()
                f = [a for a in attrs if re.match(r"^(?:filter(?:=|$)|-filter$|!filter$)", a)]
                rx = _glob_re(pat) if f else None
                if rx:
                    rules.append((rx, f[-1] == "filter=lfs"))
            self._cache[d] = rules
        return self._cache[d]

    def covers(self, abs_path: Path) -> bool:
        try:
            rel = abs_path.relative_to(self.root)
        except ValueError:
            return False
        state = False
        d = self.root
        for part in (None, *rel.parts[:-1]):
            if part:
                d = d / part
            sub = abs_path.relative_to(d).as_posix()
            for rx, lfs in self._rules(d):
                if rx.match(sub):
                    state = lfs
        return state


# ---------------------------------------------------------------------------------------- turn end


def _is_binary(p: Path, head: bytes) -> bool:
    return p.suffix.lower() in BINARY_EXT or b"\0" in head[:8000]


def _pointer(p: Path, size: int) -> bool:
    if size > POINTER_MAX or size < len(LFS_MAGIC):
        return False
    try:
        with p.open("rb") as f:
            data = f.read(POINTER_HEAD)
    except OSError:
        return False
    return data.startswith(LFS_MAGIC) and b"oid sha256:" in data


def _finding(kind: str, rel: str, detail: str, severity: str) -> dict:
    return {"kind": kind, "path": rel, "detail": detail, "severity": severity}


def _pointer_finding(rel: str, size: int) -> dict:
    top = rel.split("/", 1)[0] in ("Assets", "Packages") or "/Assets/" in "/" + rel
    return _finding("lfs_pointer", rel, f"{rel} is a Git LFS pointer ({size} bytes of text), not the real asset: it "
                    "was never smudged, so Unity imports a broken file. Run `git lfs pull` (or `git lfs checkout`)"
                    " and check that Git LFS is installed.", "high" if top else "medium")


def turn_end_findings(app: Any, s: dict, snapshot_id: str | None) -> list[dict]:
    """Findings for the turn that just ended (blocking file I/O: call it in a thread, or use a_turn_end_findings).
    Each is {"kind", "path", "detail", "severity"}. Never raises."""
    c = cfg(app)
    folder = (s or {}).get("folder")
    if not c["enabled"] or not folder:
        return []
    try:
        return _scan(app, Path(folder), snapshot_id, c)
    except Exception:
        log.warning("unity_drift: turn-end scan failed", exc_info=True)
        return []


async def a_turn_end_findings(app: Any, s: dict, snapshot_id: str | None) -> list[dict]:
    return await asyncio.to_thread(turn_end_findings, app, s, snapshot_id)


def _changes(app: Any, snapshot_id: str | None) -> list[dict] | None:
    if not snapshot_id:
        return None
    try:
        from . import turn_snapshots

        return turn_snapshots.diff(app, snapshot_id)
    except Exception:
        log.warning("unity_drift: snapshot diff unavailable", exc_info=True)
        return None


def _scan(app: Any, folder: Path, snapshot_id: str | None, c: dict) -> list[dict]:
    out: list[dict] = []
    changes = _changes(app, snapshot_id)
    limit = int(float(c["large_file_mb"]) * 1024 * 1024)
    lfs = Lfs(folder) if c["check_lfs"] else None
    if changes is None:  # no snapshot to compare with: look for pointer files (by content) under Assets/ and Packages/
        for rel, p, size in _walk_small(folder):
            if lfs and _pointer(p, size):
                out.append(_pointer_finding(rel, size))
        return out[:MAX_FINDINGS]
    drift = sorted({ch["path"] for ch in changes if protected(ch["path"])})
    if drift:
        out.append(_finding("needs_recompile", ", ".join(drift),
                            f"{', '.join(drift)} changed this turn. Compile and test results from before the change "
                            "no longer count: run a fresh compile (script reload) before relying on the code.",
                            "high"))
    for ch in changes:
        if ch["change"] == "deleted" or protected(ch["path"]) or len(out) >= MAX_FINDINGS:
            continue
        rel = ch["path"]
        if rel.startswith(".git/") or "/.git/" in rel:
            continue
        p = folder / rel
        try:
            if p.is_symlink() or not p.is_file():
                continue
            size = p.stat().st_size
        except OSError:
            continue
        if lfs and _pointer(p, size):
            out.append(_pointer_finding(rel, size))
            continue
        if ch["change"] == "added" and size > limit:
            try:
                with p.open("rb") as f:
                    head = f.read(8192)
            except OSError:
                continue
            if _is_binary(p, head) and not (lfs and lfs.covers(p)):
                out.append(_finding("large_binary_not_lfs", rel,
                                    f"{rel} is a new {size / 1048576:.0f} MB binary that no Git LFS pattern in "
                                    ".gitattributes covers. Committed as a normal file it bloats the repository "
                                    "for good: add a pattern (`git lfs track`) before committing.",
                                    "high" if rel.startswith("Assets/") else "medium"))
    return out[:MAX_FINDINGS]


def _walk_small(folder: Path, cap: int = 60000):
    """(rel, path, size) for every small file under Assets/ and Packages/, whatever its extension: an LFS pointer
    stands in for any asset type (.bytes, .asset, .mat ...), so the content decides, not the name."""
    n = 0
    for top in ("Assets", "Packages"):
        for dp, dn, fn in os.walk(folder / top):
            dn[:] = [d for d in dn if not d.startswith(".")]
            for f in fn:
                n += 1
                if n > cap:
                    return
                p = Path(dp) / f
                try:
                    st = p.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and len(LFS_MAGIC) <= st.st_size <= POINTER_MAX:
                    yield p.relative_to(folder).as_posix(), p, st.st_size
