"""unity_refs: Unity reference-integrity firewall."""
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gamedevworkstation.features import unity_refs as ur

FIX = Path(__file__).parent / "fixtures" / "unity_refs" / "project"
ENEMY, RED, GONE, MAIN = "e" * 32, "a" * 32, "d" * 32, "1" * 32


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "Game"
    shutil.copytree(FIX, p)
    return p


@pytest.fixture
def cache(tmp_path):
    return tmp_path / "cache"


def kinds(findings):
    return sorted((f.kind, f.path) for f in findings)


def check(proj, cache, mutate):
    before = ur.scan(proj, cache_dir=cache)
    mutate(proj)
    return ur.compare(before, ur.scan(proj, cache_dir=cache))


def test_scan_graph(proj, cache):
    g = ur.scan(proj, cache_dir=cache)
    assert g.assets["Assets/Prefabs/Enemy.prefab"] == ENEMY
    assert g.assets["Assets/Prefabs"] == "2" * 32
    assert g.assets["Packages/com.local.pkg/Runtime/Thing.prefab"] == "b" * 32
    assert ("Assets/Notes.txt") in g.missing_meta
    assert "Assets/Data.asset" in g.binary and "Assets/Data.asset" not in g.refs
    assert (RED, 2100000) in g.refs["Assets/Prefabs/Enemy.prefab"]
    assert (ENEMY, 100) in g.refs["Assets/Scenes/Main.unity"]
    # built-in GUIDs are known, the never-existing one is dangling
    assert g.known("0000000000000000e000000000000000") and g.known("0000000000000000f000000000000000")
    assert list(g.dangling()) == [("Assets/Scenes/Main.unity", GONE)]
    assert not any(p.startswith("Packages/com.local.pkg") for p in g.missing_meta)


def test_clean_rescan_has_no_findings(proj, cache):
    assert check(proj, cache, lambda p: None) == []


def test_shell_mv_leaving_meta_behind(proj, cache):
    def mutate(p):
        (p / "Assets/Prefabs/Enemy.prefab").rename(p / "Assets/Enemy.prefab")
    f = check(proj, cache, mutate)
    ks = kinds(f)
    assert ("missing_meta", "Assets/Enemy.prefab") in ks
    assert ("orphan_meta", "Assets/Prefabs/Enemy.prefab.meta") in ks
    assert ("asset_deleted_referenced", "Assets/Prefabs/Enemy.prefab") in ks
    dang = [x for x in f if x.kind == "dangling_ref"]
    assert [d.path for d in dang] == ["Assets/Scenes/Main.unity"]
    assert dang[0].guid == ENEMY and dang[0].guid_path == "Assets/Prefabs/Enemy.prefab"
    # the pre-existing dangling GONE is not re-reported
    assert all(d.guid != GONE for d in dang)


def test_deleted_meta(proj, cache):
    f = check(proj, cache, lambda p: (p / "Assets/Materials/Red.mat.meta").unlink())
    assert ("meta_deleted", "Assets/Materials/Red.mat") in kinds(f)
    assert any(x.kind == "dangling_ref" and x.guid == RED for x in f)


def test_regenerated_guid(proj, cache):
    def mutate(p):
        m = p / "Assets/Prefabs/Enemy.prefab.meta"
        m.write_text(m.read_text().replace(ENEMY, "f" * 32))
    f = check(proj, cache, mutate)
    assert ("guid_changed", "Assets/Prefabs/Enemy.prefab") in kinds(f)
    assert any(x.kind == "dangling_ref" and x.path == "Assets/Scenes/Main.unity" and x.guid == ENEMY for x in f)


def test_hand_edited_broken_guid(proj, cache):
    def mutate(p):
        s = p / "Assets/Scenes/Main.unity"
        s.write_text(s.read_text().replace(ENEMY, "9" * 32))
    f = check(proj, cache, mutate)
    assert kinds(f) == [("dangling_ref", "Assets/Scenes/Main.unity")]
    assert f[0].guid == "9" * 32 and "unknown" in f[0].guid_path and f[0].file_ids == [100]


def test_asset_deleted_while_referenced(proj, cache):
    def mutate(p):
        (p / "Assets/Prefabs/Enemy.prefab").unlink()
        (p / "Assets/Prefabs/Enemy.prefab.meta").unlink()
    f = check(proj, cache, mutate)
    d = [x for x in f if x.kind == "asset_deleted_referenced"]
    assert d and d[0].referrers == ["Assets/Scenes/Main.unity"]


def test_rm_rf_folder_reports_orphan_meta_and_referenced_asset(proj, cache):
    def mutate(p):
        shutil.rmtree(p / "Assets/Prefabs")  # `rm -rf Assets/Prefabs`: folder .meta stays behind
    f = check(proj, cache, mutate)
    ks = kinds(f)
    assert ("orphan_meta", "Assets/Prefabs.meta") in ks
    assert ("asset_deleted_referenced", "Assets/Prefabs/Enemy.prefab") in ks
    assert any(x.kind == "dangling_ref" and x.path == "Assets/Scenes/Main.unity" for x in f)


def test_orphan_meta_alone_is_reported(proj, cache):
    f = check(proj, cache, lambda p: (p / "Assets/Data.asset").unlink())
    assert kinds(f) == [("orphan_meta", "Assets/Data.asset.meta")]


def test_notice_names_the_turn_snapshot(proj):
    app, sess = fake_app(), {"id": "s1", "folder": str(proj)}
    ur.on_turn_start(app, sess)
    (proj / "Assets/Prefabs/Enemy.prefab").unlink()
    findings = ur.on_turn_end(app, sess, snapshot_id="snap-42")
    assert any(f.kind == "asset_deleted_referenced" for f in findings)
    _, msg = app.store.msgs[0]
    assert "snap-42" in msg.content[0].text and msg.meta["snapshot_id"] == "snap-42"


def test_deleting_unreferenced_asset_is_fine(proj, cache):
    def mutate(p):
        (p / "Assets/Data.asset").unlink()
        (p / "Assets/Data.asset.meta").unlink()
    assert check(proj, cache, mutate) == []


def test_proper_move_is_clean(proj, cache):
    def mutate(p):
        (p / "Assets/Other").mkdir()
        (p / "Assets/Other.meta").write_text("fileFormatVersion: 2\nguid: " + "8" * 32 + "\nfolderAsset: yes\n")
        for suffix in ("", ".meta"):
            (p / f"Assets/Prefabs/Enemy.prefab{suffix}").rename(p / f"Assets/Other/Enemy.prefab{suffix}")
    assert check(proj, cache, mutate) == []


def test_moved_scene_keeps_its_old_dangling_quiet(proj, cache):
    def mutate(p):
        for suffix in ("", ".meta"):
            (p / f"Assets/Scenes/Main.unity{suffix}").rename(p / f"Assets/Scenes/Level1.unity{suffix}")
    assert check(proj, cache, mutate) == []


def test_duplicate_guid(proj, cache):
    def mutate(p):
        shutil.copy(p / "Assets/Materials/Red.mat", p / "Assets/Materials/Blue.mat")
        shutil.copy(p / "Assets/Materials/Red.mat.meta", p / "Assets/Materials/Blue.mat.meta")
    f = check(proj, cache, mutate)
    assert kinds(f) == [("duplicate_guid", "Assets/Materials/Blue.mat"), ("duplicate_guid", "Assets/Materials/Red.mat")]


def test_new_asset_without_meta_and_preexisting_one_ignored(proj, cache):
    f = check(proj, cache, lambda p: (p / "Assets/New.prefab").write_text("%YAML 1.1\n--- !u!1 &1\nGameObject:\n"))
    assert kinds(f) == [("missing_meta", "Assets/New.prefab")]  # Notes.txt (already without .meta) is not re-reported


def test_package_cache_guids_are_known(proj, cache):
    pc = proj / "Library/PackageCache/com.unity.x@1.0/Runtime"
    pc.mkdir(parents=True)
    (pc / "X.cs.meta").write_text("fileFormatVersion: 2\nguid: " + "7" * 31 + "a\n")
    s = proj / "Assets/Scenes/Main.unity"
    s.write_text(s.read_text() + "  x: {fileID: 1, guid: " + "7" * 31 + "a, type: 3}\n")
    assert ur.scan(proj, cache_dir=cache).known("7" * 31 + "a")


def test_cache_reuses_unchanged_files(proj, cache):
    g1 = ur.scan(proj, cache_dir=cache)
    assert g1.stats["files_read"] > 0
    g2 = ur.scan(proj, cache_dir=cache)
    assert g2.stats["files_read"] == 0 and g2.refs == g1.refs and g2.assets == g1.assets
    p = proj / "Assets/Scenes/Main.unity"
    p.write_text(p.read_text() + "# change\n")
    assert ur.scan(proj, cache_dir=cache).stats["files_read"] == 1


def test_scan_3000_assets_fast_with_cache(tmp_path):
    root = tmp_path / "Big"
    (root / "ProjectSettings").mkdir(parents=True)
    (root / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.21f1\n")
    for d in range(30):
        folder = root / "Assets" / f"d{d}"
        folder.mkdir(parents=True)
        for i in range(100):
            n = d * 100 + i
            guid = f"{n:032x}"
            ref = f"{(n + 1) % 3000:032x}"
            (folder / f"a{i}.prefab").write_text(
                "%YAML 1.1\n--- !u!1 &1\nGameObject:\n  m_Name: a\n" +
                "".join(f"  c{k}: {{fileID: {k}, guid: {ref}, type: 3}}\n" for k in range(5)))
            (folder / f"a{i}.prefab.meta").write_text(f"fileFormatVersion: 2\nguid: {guid}\n")
    cache = tmp_path / "c"
    ur.scan(root, cache_dir=cache)  # cold
    t = time.perf_counter()
    g = ur.scan(root, cache_dir=cache)
    warm = time.perf_counter() - t
    assert g.stats["assets"] == 3000 and g.stats["files_read"] == 0 and not g.dangling()
    assert warm < 3.0, warm


def test_format_notice_groups_by_asset(proj, cache):
    f = check(proj, cache, lambda p: (p / "Assets/Materials/Red.mat.meta").unlink())
    text = ur.format_notice(f)
    assert "Unity references broke" in text and "`Assets/Materials/Red.mat`" in text and "roll" in text.lower()
    assert list(ur.group_by_asset(f))[0] <= list(ur.group_by_asset(f))[-1]


class FakeStore:
    def __init__(self):
        self.msgs = []

    def add_message(self, sid, msg):
        self.msgs.append((sid, msg))


def fake_app(**cfg):
    return SimpleNamespace(store=FakeStore(), config=SimpleNamespace(unity_refs=cfg))


def test_turn_integration_posts_notice(proj):
    app, sess = fake_app(), {"id": "s1", "folder": str(proj)}
    assert ur.on_turn_start(app, sess) is not None
    (proj / "Assets/Materials/Red.mat.meta").unlink()
    findings = ur.on_turn_end(app, sess)
    assert findings and len(app.store.msgs) == 1
    sid, msg = app.store.msgs[0]
    assert sid == "s1" and msg.meta["notice"] == "unity_refs" and "Unity references broke" in msg.content[0].text
    assert ur.on_turn_end(app, sess) == []  # the kept graph was consumed


def test_turn_integration_clean_and_non_unity(proj, tmp_path):
    app, sess = fake_app(), {"id": "s1", "folder": str(proj)}
    ur.on_turn_start(app, sess)
    assert ur.on_turn_end(app, sess) == [] and not app.store.msgs
    other = {"id": "s2", "folder": str(tmp_path)}
    assert ur.on_turn_start(app, other) is None and ur.on_turn_end(app, other) == []
    off = fake_app(enabled=False)
    assert ur.on_turn_start(off, sess) is None


def test_notify_off_still_returns_findings(proj):
    app, sess = fake_app(notify=False), {"id": "s1", "folder": str(proj)}
    ur.on_turn_start(app, sess)
    (proj / "Assets/Materials/Red.mat.meta").unlink()
    assert ur.on_turn_end(app, sess) and not app.store.msgs


def test_register_hooks_uses_known_events():
    from gamedevworkstation.features import hookbus

    bus = hookbus.HookBus(SimpleNamespace(config=SimpleNamespace(hooks={})))
    ur.register_hooks(bus)
