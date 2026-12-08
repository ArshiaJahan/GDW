import asyncio
import hashlib
import os
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from gamedevworkstation.app import AppState
from gamedevworkstation.features import turn_snapshots as ts
from gamedevworkstation.features.hookbus import HookEvent, TurnState

H = {"Authorization": "Bearer t"}


@pytest.fixture
def app(tmp_path):
    return AppState(db_path=tmp_path / "t.db")


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "work" / "game"
    (d / "Assets" / "Art").mkdir(parents=True)
    (d / "Assets" / "Art" / "hero.png").write_bytes(b"\x89PNG\x00\x01\x02" * 100)
    (d / "Assets" / "Art" / "hero.png.meta").write_text("guid: 1\n")
    (d / "Assets" / "Player.cs").write_text("class Player {}\n")
    (d / "ProjectSettings").mkdir()
    (d / "ProjectSettings" / "p.asset").write_text("v1\n")
    (d / "Library").mkdir()
    (d / "Library" / "cache.bin").write_text("cache")
    return d


def conf(app, d):
    object.__setattr__(app.config, "turn_snapshots", d)


def sess(app, proj):
    return app.store.create(folder=str(proj))


def tree(root):
    out = {}
    for dp, dn, fn in os.walk(root):
        for n in (*dn, *fn):
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                out[rel] = ("l", os.readlink(p))
            elif os.path.isfile(p):
                out[rel] = ("f", hashlib.sha1(open(p, "rb").read()).hexdigest())
            else:
                out[rel] = ("d",)
    return out


def changes(app, snap):
    return {c["path"]: c["change"] for c in ts.diff(app, snap)}


def test_shell_style_changes_roundtrip(app, proj):
    s = sess(app, proj)
    before = tree(proj)
    snap = ts.take(app, s, "t")
    assert changes(app, snap) == {}
    shutil.rmtree(proj / "Assets" / "Art")                       # rm -rf
    (proj / "Assets" / "Gen").mkdir()
    (proj / "Assets" / "Gen" / "a.cs").write_text("gen")         # generator
    os.rename(proj / "Assets" / "Player.cs", proj / "Assets" / "Hero.cs")  # mv
    (proj / "ProjectSettings" / "p.asset").write_text("v2\n")    # modify
    (proj / "Library" / "cache.bin").write_text("changed")       # excluded
    ch = changes(app, snap)
    assert ch == {"Assets/Art/hero.png": "deleted", "Assets/Art/hero.png.meta": "deleted",
                  "Assets/Gen/a.cs": "added", "Assets/Player.cs": "deleted", "Assets/Hero.cs": "added",
                  "ProjectSettings/p.asset": "modified"}
    r = ts.restore(app, snap)
    assert r["undo_snapshot"] and r["restored"] >= 4
    after = tree(proj)
    after.pop("Library/cache.bin"), before.pop("Library/cache.bin")
    assert after == before
    assert (proj / "Assets/Art/hero.png").read_bytes() == b"\x89PNG\x00\x01\x02" * 100  # binary exact
    assert (proj / "Library" / "cache.bin").read_text() == "changed"  # excluded dir untouched
    assert changes(app, snap) == {}


def test_restore_undo(app, proj):
    s = sess(app, proj)
    snap = ts.take(app, s, "t")
    (proj / "Assets" / "Player.cs").write_text("changed\n")
    (proj / "new.txt").write_text("n")
    undo = ts.restore(app, snap)["undo_snapshot"]
    assert (proj / "Assets" / "Player.cs").read_text() == "class Player {}\n" and not (proj / "new.txt").exists()
    ts.restore(app, undo)
    assert (proj / "Assets" / "Player.cs").read_text() == "changed\n" and (proj / "new.txt").read_text() == "n"


def test_partial_restore_and_bad_paths(app, proj):
    snap = ts.take(app, sess(app, proj), "t")
    (proj / "Assets" / "Player.cs").write_text("x")
    (proj / "ProjectSettings" / "p.asset").write_text("x")
    ts.restore(app, snap, ["Assets"])
    assert (proj / "Assets" / "Player.cs").read_text() == "class Player {}\n"
    assert (proj / "ProjectSettings" / "p.asset").read_text() == "x"
    assert ts.restore(app, snap, [])["restored"] == 0
    for bad in ("../x", "/etc/passwd", "a/../../b", "", "a\\b"):
        with pytest.raises(ts.SnapshotError):
            ts.restore(app, snap, [bad])
    (proj / "ProjectSettings" / "p.asset").read_text() == "x"


def test_executable_bit_and_fresh_mtime(app, proj):
    f = proj / "run.sh"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o755)
    snap = ts.take(app, sess(app, proj), "t")
    f.unlink()
    time.sleep(0.02)
    t0 = time.time()
    ts.restore(app, snap)
    assert os.access(f, os.X_OK) and f.stat().st_mtime >= t0 - 1


def test_symlink_outside_not_followed_or_restored(app, proj, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    os.symlink(outside, proj / "Assets" / "ext")                  # dir link out
    os.symlink(outside / "secret.txt", proj / "Assets" / "s.txt")  # file link out
    os.symlink("Player.cs", proj / "Assets" / "inside")           # fine, relative inside
    snap = ts.take(app, sess(app, proj), "t")
    _, entries = ts._load(snap)
    assert entries["Assets/ext"]["t"] == "x" and entries["Assets/s.txt"]["t"] == "x"
    assert entries["Assets/inside"]["t"] == "l"
    assert not any(k.startswith("Assets/ext/") for k in entries)
    # agent removes the outside links and links in-project; restore must not recreate or delete anything outside
    os.unlink(proj / "Assets" / "ext")
    os.unlink(proj / "Assets" / "inside")
    ts.restore(app, snap)
    assert not os.path.lexists(proj / "Assets" / "ext")
    assert os.readlink(proj / "Assets" / "inside") == "Player.cs"
    assert (outside / "secret.txt").read_text() == "secret"


def test_directory_replaced_by_symlink_is_not_written_through(app, proj, tmp_path):
    outside = tmp_path / "outside2"
    outside.mkdir()
    snap = ts.take(app, sess(app, proj), "t")
    shutil.rmtree(proj / "Assets" / "Art")
    os.symlink(outside, proj / "Assets" / "Art")                  # attack: dir -> link out
    ts.restore(app, snap)
    assert list(outside.iterdir()) == []                          # nothing written outside
    assert not os.path.islink(proj / "Assets" / "Art")
    assert (proj / "Assets" / "Art" / "hero.png").exists()
    # and added files under a now-linked dir are never deleted through the link
    (outside / "keep.txt").write_text("k")
    shutil.rmtree(proj / "Assets" / "Art")
    os.symlink(outside, proj / "Assets" / "Art")
    ts.restore(app, snap)
    assert (outside / "keep.txt").read_text() == "k"


def test_file_replaced_by_symlink_to_outside(app, proj, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("orig")
    snap = ts.take(app, sess(app, proj), "t")
    os.unlink(proj / "Assets" / "Player.cs")
    os.symlink(victim, proj / "Assets" / "Player.cs")
    ts.restore(app, snap)
    assert victim.read_text() == "orig" and not os.path.islink(proj / "Assets" / "Player.cs")
    assert (proj / "Assets" / "Player.cs").read_text() == "class Player {}\n"


@pytest.mark.skipif(ts._clonefile is None, reason="APFS clones (macOS)")
def test_big_file_is_cloned_diffed_and_restored(app, proj):
    conf(app, {"max_file_mb": 1})
    big = proj / "Assets" / "big.fbx"
    big.write_bytes(b"0" * (2 * 1024 * 1024))
    snap = ts.take(app, sess(app, proj), "t")
    assert changes(app, snap) == {}
    big.unlink()
    assert changes(app, snap) == {"Assets/big.fbx": "deleted"}
    res = ts.restore(app, snap)
    assert big.read_bytes()[:1] == b"0" and not res["not_restorable"]


def test_big_file_without_clone_is_recorded_not_restorable(app, proj, monkeypatch):
    monkeypatch.setattr(ts, "_clonefile", None)
    conf(app, {"max_file_mb": 1})
    big = proj / "Assets" / "big.fbx"
    big.write_bytes(b"0" * (2 * 1024 * 1024))
    snap = ts.take(app, sess(app, proj), "t")
    assert ts._load(snap)[0]["large_not_restorable"] == 1
    assert changes(app, snap) == {}
    big.unlink()
    (proj / "Assets" / "Player.cs").write_text("evil")
    ch = {c["path"]: c for c in ts.diff(app, snap)}
    assert ch["Assets/big.fbx"]["change"] == "deleted" and ch["Assets/big.fbx"]["restorable"] is False
    assert ch["Assets/big.fbx"]["note"] == "large file deleted (not restorable)"
    res = ts.restore(app, snap)
    assert res["not_restorable"] == ["Assets/big.fbx"] and "large file" in res["note"]
    assert not big.exists() and (proj / "Assets" / "Player.cs").read_text() == "class Player {}\n"
    # a changed big file is reported, never overwritten or removed; a new one is left alone
    big2 = proj / "Assets" / "new.fbx"
    big2.write_bytes(b"1" * (2 * 1024 * 1024))
    snap2 = ts.take(app, sess(app, proj), "t2")
    big2.write_bytes(b"2" * (2 * 1024 * 1024))
    assert {c["path"]: c["note"] for c in ts.diff(app, snap2) if c.get("large")} == \
        {"Assets/new.fbx": "large file changed (not restorable)"}
    ts.restore(app, snap)
    assert big2.read_bytes()[:1] == b"2"


def test_refuses_too_broad_roots(app, tmp_path, monkeypatch):
    home = tmp_path / "h"
    for n in ("Documents", "Desktop"):
        (home / n).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for f in (home, home / "Documents", home / "Desktop", ts.store_root().parent, ts.store_root(), "/"):
        with pytest.raises(ts.SnapshotError, match="refusing"):
            ts._check_folder(str(f))


def test_failed_snapshot_is_loud_and_recorded(app, tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / "Documents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    s = app.store.create(folder=str(home / "Documents"))
    assert asyncio.run(ts.on_turn_start(app, s)) is None
    (n,) = [m for m in app.store.messages(s["id"]) if m.meta.get("notice") == "no_snapshot"]
    assert n.text().startswith("No snapshot for this turn: ") and "refusing" in n.text()
    st = ts.status(s["id"])
    assert st["ok"] is False and "refusing" in st["reason"]
    # too many files: same notice, the turn is not blocked (None, no raise)
    d = tmp_path / "p"
    d.mkdir()
    for i in range(5):
        (d / f"f{i}").write_text("x")
    conf(app, {"max_files": 2})
    s2 = app.store.create(folder=str(d))
    assert asyncio.run(ts.on_turn_start(app, s2)) is None
    assert [m for m in app.store.messages(s2["id"]) if m.meta.get("notice") == "no_snapshot"]
    conf(app, {})
    assert asyncio.run(ts.on_turn_start(app, s2)) and ts.status(s2["id"])["ok"] is True


def test_unchanged_since_and_reuse(app, proj):
    s = sess(app, proj)
    snap = ts.take(app, s, "turn end")
    assert ts.unchanged_since(app, s, snap)
    assert asyncio.run(ts.on_turn_start(app, s, reuse=snap)) == snap
    assert ts.status(s["id"])["reused"] is True
    (proj / "Assets" / "Player.cs").write_text("class Player { int x; }\n")
    assert not ts.unchanged_since(app, s, snap)
    new = asyncio.run(ts.on_turn_start(app, s, reuse=snap))
    assert new and new != snap
    (proj / "Assets" / "extra.txt").write_text("e")
    assert not ts.unchanged_since(app, s, new)


def test_include_library(app, proj):
    conf(app, {"include_library": True})
    snap = ts.take(app, sess(app, proj), "t")
    (proj / "Library" / "cache.bin").write_text("zzz")
    assert changes(app, snap) == {"Library/cache.bin": "modified"}


def test_git_dir_never_touched(app, proj):
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    # no background auto-maintenance: it creates and removes objects/maintenance.lock while the tree is read
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                    "commit", "-qm", "i"], cwd=proj, check=True)
    (proj / "dirty.txt").write_text("d")
    git_before = {k: v for k, v in tree(proj / ".git").items()}
    stat_before = {k: os.stat(proj / ".git" / k).st_mtime_ns for k, v in git_before.items() if v[0] == "f"}
    idx = (proj / ".git" / "index").read_bytes()
    snap = ts.take(app, sess(app, proj), "t")
    _, entries = ts._load(snap)
    assert not any(k == ".git" or k.startswith(".git/") for k in entries)
    (proj / "dirty.txt").unlink()
    (proj / "Assets" / "Player.cs").write_text("x")
    ts.restore(app, snap)
    ts.diff(app, snap)
    assert tree(proj / ".git") == git_before
    assert {k: os.stat(proj / ".git" / k).st_mtime_ns for k in stat_before} == stat_before
    assert (proj / ".git" / "index").read_bytes() == idx
    assert subprocess.run(["git", "stash", "list"], cwd=proj, capture_output=True, text=True).stdout == ""


def test_retention_per_session_and_global_and_forget(app, proj, tmp_path):
    conf(app, {"max_per_session": 3})
    s = sess(app, proj)
    ids = []
    for i in range(5):
        (proj / "Assets" / "Player.cs").write_text(f"v{i}" * 1000)
        ids.append(ts.take(app, s, f"r{i}"))
    assert [m["id"] for m in ts.list_snapshots(app, s["id"])] == ids[:1:-1]
    # blobs of pruned snapshots are collected (v0, v1 gone)
    blobs = [b for d in (ts.store_root() / "blobs").iterdir() for b in d.iterdir()]
    assert len(blobs) < 8 and any(True for _ in blobs)
    # global cap: tiny cap keeps only the newest of the session
    conf(app, {"max_per_session": 10, "max_total_mb": 0})
    (proj / "Assets" / "Player.cs").write_text("final" * 1000)
    last = ts.take(app, s, "last")
    assert [m["id"] for m in ts.list_snapshots(app, s["id"])] == [last]
    assert (ts.store_root() / s["id"]).exists()
    ts.forget_session(app, s["id"])
    assert not (ts.store_root() / s["id"]).exists()
    assert not [b for d in (ts.store_root() / "blobs").iterdir() for b in d.iterdir()]


def test_dedupe_blobs_across_snapshots(app, proj):
    s = sess(app, proj)
    ts.take(app, s, "a")
    n1 = len([b for d in (ts.store_root() / "blobs").iterdir() for b in d.iterdir()])
    ts.take(app, s, "b")
    n2 = len([b for d in (ts.store_root() / "blobs").iterdir() for b in d.iterdir()])
    assert n1 == n2


def test_stale_stat_cache_not_trusted_after_same_size_edit(app, proj):
    s = sess(app, proj)
    p = proj / "Assets" / "Player.cs"
    ts.take(app, s, "a")
    st = p.stat()
    p.write_text("class Hacker{}\n"[:len("class Player {}\n")].ljust(len("class Player {}\n") - 1) + "\n")
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # preserve mtime; ctime still moves
    snap2 = ts.take(app, s, "b")
    p.write_text("other\n")
    ts.restore(app, snap2)
    assert p.read_text().startswith("class Hacker")


def test_refuses_dangerous_folders_and_missing(app, tmp_path):
    for f in (None, "", str(tmp_path / "nope"), "/", str(os.path.expanduser("~"))):
        with pytest.raises(ts.SnapshotError):
            ts.take(app, {"id": "s1", "folder": f}, "t")
    with pytest.raises(ts.SnapshotError):
        ts.take(app, {"id": "../x", "folder": str(tmp_path)}, "t")


def test_disabled_and_unknown(app, proj):
    conf(app, {"enabled": False})
    assert ts.take(app, sess(app, proj), "t") is None
    with pytest.raises(ts.SnapshotError):
        ts.diff(app, "0000000000000-deadbeef")
    with pytest.raises(ts.SnapshotError):
        ts.diff(app, "../../etc")


def test_disabled_after_take_refuses_restore(app, proj):
    snap = ts.take(app, sess(app, proj), "t")
    conf(app, {"enabled": False})
    (proj / "Assets" / "Player.cs").write_text("x")
    with pytest.raises(ts.SnapshotError):
        ts.restore(app, snap)
    assert (proj / "Assets" / "Player.cs").read_text() == "x"


def test_max_files_fails_loudly(app, proj):
    conf(app, {"max_files": 2})
    with pytest.raises(ts.SnapshotError):
        ts.take(app, sess(app, proj), "t")


def test_restore_refused_while_running(app, proj):
    s = sess(app, proj)
    snap = ts.take(app, s, "t")
    app.runner.is_running = lambda sid: True
    with pytest.raises(ts.SnapshotError, match="running"):
        ts.restore(app, snap)


def test_performance_2000_files(app, proj):
    for i in range(2000):
        d = proj / "Assets" / f"d{i % 40}"
        d.mkdir(exist_ok=True)
        (d / f"f{i}.txt").write_text(f"content {i}\n" * 20)
    s = sess(app, proj)
    t0 = time.time()
    snap = ts.take(app, s, "t")
    first = time.time() - t0
    t0 = time.time()
    ts.take(app, s, "t2")
    second = time.time() - t0
    t0 = time.time()
    assert ts.diff(app, snap) == []
    d_t = time.time() - t0
    shutil.rmtree(proj / "Assets")
    t0 = time.time()
    ts.restore(app, snap)
    r_t = time.time() - t0
    assert first < 15 and second < 5 and d_t < 5 and r_t < 15, (first, second, d_t, r_t)
    assert ts.diff(app, snap) == []


def test_hook_once_per_turn_and_on_turn_start(app, proj):
    s = sess(app, proj)
    ts.register_hooks(app)
    ts.register_hooks(app)  # idempotent
    from gamedevworkstation.agent.tools import ToolContext
    ctx = ToolContext(app=app, session=s, run_id="r", role="main")
    turn = TurnState(s["id"], time.time(), folder=proj)

    async def go():
        for call in (1, 1):
            await app.hooks.fire(HookEvent("model_call", ctx, turn=turn, extra={"call": call}))
        await app.hooks.fire(HookEvent("model_call", ctx, turn=turn, extra={"call": 2}))
        sub = ToolContext(app=app, session=s, run_id="r2", role="subagent")
        await app.hooks.fire(HookEvent("model_call", sub, turn=TurnState(s["id"], 0, folder=proj), extra={"call": 1}))
        return await ts.on_turn_start(app, {"id": s["id"], "folder": "/nope"})  # never raises

    assert asyncio.run(go()) is None
    snaps = ts.list_snapshots(app, s["id"])
    assert len(snaps) == 1 and snaps[0]["turn_id"] == str(int(turn.started_at * 1000))
    assert turn.data["turn_snapshots"] == snaps[0]["id"]


def test_routes(tmp_path, proj):
    from fastapi import APIRouter, FastAPI
    a = AppState(db_path=tmp_path / "r.db")
    fa, api = FastAPI(), APIRouter(prefix="/api")
    ts.register(fa, api, a)
    fa.include_router(api)
    c = TestClient(fa)
    sid = a.store.create(folder=str(proj))["id"]
    snap = ts.take(a, a.store.get(sid), "t")
    (proj / "Assets" / "Player.cs").write_text("zz")
    r = c.get(f"/api/sessions/{sid}/turn-snapshots").json()
    assert r["snapshots"][0]["id"] == snap and r["enabled"]
    d = c.get(f"/api/sessions/{sid}/turn-snapshots/{snap}/diff").json()
    assert d["changes"] == [{"path": "Assets/Player.cs", "change": "modified"}]
    other = a.store.create(folder=str(proj))["id"]
    assert c.get(f"/api/sessions/{other}/turn-snapshots/{snap}/diff").status_code == 404
    assert c.get("/api/sessions/nope/turn-snapshots").status_code == 404
    assert c.post(f"/api/sessions/{sid}/turn-snapshots/{snap}/restore", json={"paths": "x"}).status_code == 422
    a.runner.is_running = lambda s_: True
    assert c.post(f"/api/sessions/{sid}/turn-snapshots/{snap}/restore", json={}).status_code == 409
    assert (proj / "Assets" / "Player.cs").read_text() == "zz"
    a.runner.is_running = lambda s_: False
    r = c.post(f"/api/sessions/{sid}/turn-snapshots/{snap}/restore", json={}).json()
    assert r["ok"] and r["undo_snapshot"]
    assert (proj / "Assets" / "Player.cs").read_text() == "class Player {}\n"


def test_plain_copy_fallback(app, proj, monkeypatch):
    monkeypatch.setattr(ts, "_clonefile", None)
    snap = ts.take(app, sess(app, proj), "t")
    shutil.rmtree(proj / "Assets")
    ts.restore(app, snap)
    assert (proj / "Assets" / "Art" / "hero.png").read_bytes() == b"\x89PNG\x00\x01\x02" * 100


# ------------------------------------------------------------------ git metadata


def _git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def gproj(proj):
    _git(proj, "init", "-q", "-b", "main")
    _git(proj, "add", "-A")
    _git(proj, "commit", "-q", "-m", "one")
    _git(proj, "branch", "feature")
    _git(proj, "remote", "add", "origin", "https://example.invalid/r.git")
    return proj


def test_git_metadata_saved_without_objects(app, gproj):
    snap = ts.take(app, sess(app, gproj), "t")
    meta, _ = ts._load(snap)
    g = ts._load_git(snap)
    assert meta["git"]["present"] and meta["git"]["refs"] >= 2
    names = set(g["entries"])
    assert {"HEAD", "config", "refs/heads/main", "refs/heads/feature"} <= names
    assert not any(n.startswith("objects/") for n in names)
    assert "origin" in (ts._blob(g["entries"]["config"]["sha"]).read_text())
    # the git dir itself still never enters the file manifest
    assert not any(k.startswith(".git") for k in ts._load(snap)[1])


def test_default_restore_never_touches_git(app, gproj):
    snap = ts.take(app, sess(app, gproj), "t")
    _git(gproj, "branch", "-D", "feature")
    (gproj / "Assets" / "Player.cs").write_text("changed\n")
    ts.restore(app, snap)
    assert (gproj / "Assets" / "Player.cs").read_text() == "class Player {}\n"
    assert _git(gproj, "branch", "--list", "feature") == ""  # a default rewind leaves git alone


def test_restore_git_brings_back_deleted_branch_and_moved_head(app, gproj):
    snap = ts.take(app, sess(app, gproj), "t")
    old_main = _git(gproj, "rev-parse", "main")
    feature = _git(gproj, "rev-parse", "feature")
    _git(gproj, "branch", "-D", "feature")
    (gproj / "x.txt").write_text("x")
    _git(gproj, "add", "x.txt")
    _git(gproj, "commit", "-q", "-m", "two")
    _git(gproj, "reset", "-q", "--hard", "HEAD")
    assert _git(gproj, "branch", "--list", "feature") == ""
    d = ts.git_diff(app, snap)
    assert d["saved"] and {"path": "refs/heads/feature", "change": "deleted"} in d["changes"]
    res = ts.restore(app, snap, [], git=True)
    assert res["git"]["restored"] >= 2 and res["git"]["objects_missing"] is False and res["git"]["dangling_refs"] == []
    assert _git(gproj, "rev-parse", "feature") == feature
    assert _git(gproj, "rev-parse", "main") == old_main


def test_restore_git_after_rm_rf_git_says_objects_are_gone(app, gproj):
    snap = ts.take(app, sess(app, gproj), "t")
    shutil.rmtree(gproj / ".git")
    d = ts.git_diff(app, snap)
    assert d["saved"] and not d["present_now"] and any(c["change"] == "deleted" for c in d["changes"])
    res = ts.restore(app, snap, [], git=True)
    g = res["git"]
    assert g["objects_missing"] is True and "refs/heads/main" in g["dangling_refs"]
    assert "objects" in res["note"] and "git fetch" in res["note"]
    assert (gproj / ".git" / "HEAD").read_text().startswith("ref: refs/heads/main")
    assert "origin" in (gproj / ".git" / "config").read_text()
    assert (gproj / ".git" / "refs" / "heads" / "feature").is_file()


def test_restore_git_unavailable_when_snapshot_had_no_repo(app, proj):
    snap = ts.take(app, sess(app, proj), "t")
    assert ts._load(snap)[0]["git"]["present"] is False
    with pytest.raises(ts.SnapshotError, match="no .git metadata"):
        ts.restore(app, snap, git=True)


def test_git_index_over_cap_not_saved_and_gc_keeps_git_blobs(app, gproj):
    conf(app, {"git_index_mb": 0})
    snap = ts.take(app, sess(app, gproj), "t")
    g = ts._load_git(snap)
    assert "index" not in g["entries"] and any("index" in n for n in g["notes"])
    conf(app, {})
    snap2 = ts.take(app, sess(app, gproj), "t2")
    assert "index" in ts._load_git(snap2)["entries"]
    ts._gc_blobs()
    for e in ts._load_git(snap2)["entries"].values():
        assert ts._blob(e["sha"]).is_file()


def test_git_metadata_can_be_turned_off(app, gproj):
    conf(app, {"git_metadata": False})
    snap = ts.take(app, sess(app, gproj), "t")
    assert ts._load_git(snap)["present"] is False


def test_restore_git_refuses_symlinked_dotgit(app, gproj, tmp_path):
    snap = ts.take(app, sess(app, gproj), "t")
    shutil.rmtree(gproj / ".git")
    other = tmp_path / "elsewhere"
    other.mkdir()
    os.symlink(other, gproj / ".git")
    with pytest.raises(ts.SnapshotError, match="symlink"):
        ts.restore(app, snap, [], git=True)
    assert list(other.iterdir()) == []


def test_restore_route_git_flag(app, gproj, monkeypatch):
    from gamedevworkstation.config import data_dir  # noqa: F401

    s = sess(app, gproj)
    snap = ts.take(app, s, "t")
    shutil.rmtree(gproj / ".git")
    from fastapi import FastAPI

    api_app = FastAPI()
    from fastapi import APIRouter

    router = APIRouter()
    ts.register(api_app, router, app)
    api_app.include_router(router, prefix="/api")
    c = TestClient(api_app)
    r = c.post(f"/api/sessions/{s['id']}/turn-snapshots/{snap}/restore", json={"paths": [], "git": True})
    assert r.status_code == 200 and r.json()["git"]["objects_missing"] is True
    d = c.get(f"/api/sessions/{s['id']}/turn-snapshots/{snap}/diff").json()
    assert "git" in d


def test_max_files_message_tells_how_to_raise_it(app, proj):
    conf(app, {"max_files": 2})
    with pytest.raises(ts.SnapshotError) as ei:
        ts.take(app, sess(app, proj), "t")
    m = str(ei.value)
    assert "max_files = 4" in m and "[turn_snapshots]" in m and "config.toml" in m
