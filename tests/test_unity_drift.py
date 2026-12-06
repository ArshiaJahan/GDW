"""Unity drift guards (features/unity_drift.py)."""
import json
from types import SimpleNamespace

import pytest
from gamedevworkstation.features import unity_drift as ud

POINTER = ("version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 123456\n").encode()


class FakeApprovals:
    def __init__(self, status="approved"):
        self.status, self.asked = status, []

    async def ask(self, sid, kind, payload):
        self.asked.append((kind, payload))
        return {"status": self.status}


def mkapp(**cfg):
    return SimpleNamespace(config=SimpleNamespace(unity_drift=cfg), approvals=FakeApprovals())


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "Game"
    (p / "ProjectSettings").mkdir(parents=True)
    (p / "Packages").mkdir()
    (p / "Assets").mkdir()
    (p / ".git").mkdir()
    (p / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.0.30f1\n", encoding="utf-8")
    (p / "Packages" / "manifest.json").write_text(json.dumps({"dependencies": {"com.unity.ugui": "2.0.0"}}), encoding="utf-8")
    return p


def run(proj, name, inp, **cfg):
    return ud.pre_tool_reason(mkapp(**cfg), "s", name, inp, proj)


# ----------------------------------------------------------------------------------------- pre_tool


def test_edit_project_version_asks_with_diff(proj):
    f = proj / "ProjectSettings" / "ProjectVersion.txt"
    kind, why = run(proj, "Edit", {"file_path": str(f), "old_string": "6000.0.30f1", "new_string": "6000.1.0f1"})
    assert kind == "unity_drift"
    assert "-m_EditorVersion: 6000.0.30f1" in why and "+m_EditorVersion: 6000.1.0f1" in why
    assert "No reason was given" in why and "fresh compile" in why


def test_stated_reason_is_shown(proj):
    f = proj / "Packages" / "manifest.json"
    new = json.dumps({"dependencies": {"com.unity.ugui": "2.0.0", "com.unity.cinemachine": "3.0.0"}})
    _kind, why = run(proj, "Write", {"file_path": str(f), "content": new, "reason": "Need Cinemachine for the camera rig"})
    assert "Reason given: Need Cinemachine" in why and "cinemachine" in why and "No reason" not in why


def test_lock_file_and_relative_paths(proj):
    assert run(proj, "Write", {"file_path": "Packages/packages-lock.json", "content": "{}"})[0] == "unity_drift"
    assert run(proj, "Write", {"path": "Packages/manifest.json", "content": "{}"})[0] == "unity_drift"
    assert run(proj, "Write", {"file_path": "Packages/../Packages/./manifest.json", "content": "{}"})[0] == "unity_drift"


@pytest.mark.parametrize("cmd", [
    "echo 'm_EditorVersion: 1' > ProjectSettings/ProjectVersion.txt",
    "echo x >> Packages/manifest.json",
    "sed -i '' 's/6000/6001/' ProjectSettings/ProjectVersion.txt",
    "jq '.dependencies.x=\"1\"' Packages/manifest.json > /tmp/m && mv /tmp/m Packages/manifest.json",
    "cp /tmp/lock.json Packages/packages-lock.json",
    "cd Packages && tee manifest.json < /tmp/m",
    "git checkout HEAD~3 -- Packages/manifest.json",
    "rm Packages/packages-lock.json",
    "python3 -c \"open('Packages/manifest.json','w').write('{}')\"",
    "bash -c 'echo x > Packages/manifest.json'",
    "echo x > \"Packages/manifest.json\"",
    "echo x 1>Packages/manifest.json",
    "perl -pi -e 's/a/b/' Packages/manifest.json",
])
def test_shell_writes_ask(proj, cmd):
    res = run(proj, "Bash", {"command": cmd})
    assert res and res[0] == "unity_drift", cmd


@pytest.mark.parametrize("cmd", [
    "cat Packages/manifest.json", "grep -n unity Packages/manifest.json", "git diff Packages/manifest.json",
    "git log -- ProjectSettings/ProjectVersion.txt", "jq .dependencies Packages/manifest.json", "ls Packages",
    "head -3 ProjectSettings/ProjectVersion.txt", "sed -n 1,5p Packages/manifest.json", "wc -l Packages/packages-lock.json",
    "echo manifest.json", "npm install", "cat Packages/manifest.json > /tmp/copy.json",
])
def test_reads_do_not_ask(proj, cmd):
    assert run(proj, "Bash", {"command": cmd}) is None, cmd


def test_unrelated_files_and_tools(proj):
    assert run(proj, "Write", {"file_path": str(proj / "Assets" / "A.cs"), "content": "x"}) is None
    assert run(proj, "Write", {"file_path": str(proj / "Other" / "manifest.json"), "content": "x"}) is None
    assert run(proj, "Write", {"file_path": str(proj / "ProjectSettings" / "ProjectSettings.asset"), "content": "x"}) is None
    assert run(proj, "Read", {"file_path": str(proj / "Packages" / "manifest.json")}) is None
    assert run(proj, "Bash", None) is None


def test_patch_asks_without_preview(proj):
    patch = "*** Begin Patch\n*** Update File: ProjectSettings/ProjectVersion.txt\n@@\n-a\n+b\n*** End Patch"
    kind, why = run(proj, "apply_patch", {"input": patch})
    assert kind == "unity_drift" and "can't be previewed" in why


def test_disabled(proj):
    assert run(proj, "Write", {"file_path": "Packages/manifest.json", "content": "{}"}, enabled=False) is None


def test_unreadable_target_fails_closed(proj, monkeypatch):
    import gamedevworkstation.features.package_gate as pg

    monkeypatch.setattr(pg, "edit_result", lambda *a, **k: 1 / 0)
    res = run(proj, "Write", {"file_path": "Packages/manifest.json", "content": "{}"})
    assert res and res[0] == "unity_drift"


async def test_gate_asks_and_respects_answer(proj):
    app = mkapp()
    inp = {"file_path": "Packages/manifest.json", "content": "{}"}
    assert await ud.gate(app, "s", "Write", inp, proj) is None
    assert app.approvals.asked[0][0] == "unity_drift"
    app.approvals = FakeApprovals("denied")
    assert "declined" in await ud.gate(app, "s", "Write", inp, proj)
    assert await ud.gate(app, "s", "Write", {"file_path": "Assets/A.cs", "content": ""}, proj) is None


# ----------------------------------------------------------------------------------------- gitattributes


def lfs_for(proj, text, rel):
    (proj / ".gitattributes").write_text(text, encoding="utf-8")
    return ud.Lfs(proj).covers(proj / rel)


@pytest.mark.parametrize("attrs,rel,want", [
    ("*.png filter=lfs diff=lfs merge=lfs -text\n", "Assets/a/b.png", True),
    ("*.png filter=lfs\n", "Assets/a/b.PNG", True),
    ("*.png filter=lfs\n", "Assets/a/b.jpg", False),
    ("*.psd filter=lfs\n*.png filter=lfs\n", "Assets/x.psd", True),
    ("Assets/Art/** filter=lfs\n", "Assets/Art/deep/x.fbx", True),
    ("Assets/Art/** filter=lfs\n", "Assets/Other/x.fbx", False),
    ("/Assets/Art/*.fbx filter=lfs\n", "Assets/Art/x.fbx", True),
    ("/Assets/Art/*.fbx filter=lfs\n", "Assets/Art/sub/x.fbx", False),
    ("**/Models/*.fbx filter=lfs\n", "Assets/Models/x.fbx", True),
    ("*.png filter=lfs\n*.png -filter\n", "Assets/x.png", False),
    ("*.png filter=lfs\nAssets/raw/*.png filter=\n", "Assets/raw/x.png", False),
    ("# *.png filter=lfs\n", "Assets/x.png", False),
    ("*.png text\n", "Assets/x.png", False),
    ("*.fbx filter=lfs\n", "Assets/model.fbx.meta", False),
])
def test_lfs_patterns(proj, attrs, rel, want):
    assert lfs_for(proj, attrs, rel) is want


def test_nested_gitattributes_and_no_file(proj):
    assert ud.Lfs(proj).covers(proj / "Assets" / "x.png") is False
    (proj / "Assets" / ".gitattributes").write_text("*.png filter=lfs\n", encoding="utf-8")
    assert ud.Lfs(proj).covers(proj / "Assets" / "x.png") is True
    assert ud.Lfs(proj).covers(proj / "Other" / "x.png") is False


def test_gitattributes_above_the_unity_folder(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".gitattributes").write_text("*.png filter=lfs\n", encoding="utf-8")
    game = repo / "Game"
    (game / "Assets").mkdir(parents=True)
    assert ud.Lfs(game).covers(game / "Assets" / "x.png") is True


# ----------------------------------------------------------------------------------------- turn end


def changes(monkeypatch, *items):
    monkeypatch.setattr(ud, "_changes", lambda app, snap: [{"path": p, "change": c} for p, c in items])


def end(proj, snap="snap1", **cfg):
    return ud.turn_end_findings(mkapp(**cfg), {"folder": str(proj)}, snap)


def put(proj, rel, data):
    p = proj / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def test_needs_recompile_after_manifest_change(proj, monkeypatch):
    changes(monkeypatch, ("Packages/manifest.json", "modified"), ("ProjectSettings/ProjectVersion.txt", "modified"))
    f = end(proj)
    assert [x["kind"] for x in f] == ["needs_recompile"]
    assert "Packages/manifest.json" in f[0]["path"] and "fresh compile" in f[0]["detail"]
    changes(monkeypatch, ("Packages/packages-lock.json", "deleted"))
    assert end(proj)[0]["kind"] == "needs_recompile"
    changes(monkeypatch, ("Assets/A.cs", "modified"))
    assert end(proj) == []


def test_large_binary_without_lfs(proj, monkeypatch):
    put(proj, "Assets/Big.fbx", b"\0" * (11 * 1024 * 1024))
    changes(monkeypatch, ("Assets/Big.fbx", "added"))
    f = end(proj)
    assert f[0]["kind"] == "large_binary_not_lfs" and f[0]["severity"] == "high" and "11 MB" in f[0]["detail"]


def test_large_binary_covered_by_lfs_or_small_or_text_or_modified(proj, monkeypatch):
    (proj / ".gitattributes").write_text("*.fbx filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
    put(proj, "Assets/Big.fbx", b"\0" * (11 * 1024 * 1024))
    put(proj, "Assets/Small.png", b"\x89PNG\0" * 1000)
    put(proj, "Assets/Notes.txt", b"hello world\n" * (1024 * 1024))
    put(proj, "Assets/Old.wav", b"\0" * (11 * 1024 * 1024))
    changes(monkeypatch, ("Assets/Big.fbx", "added"), ("Assets/Small.png", "added"), ("Assets/Notes.txt", "added"),
            ("Assets/Old.wav", "modified"))
    assert end(proj) == []


def test_threshold_is_configurable(proj, monkeypatch):
    put(proj, "Assets/Mid.png", b"\0" * (2 * 1024 * 1024))
    changes(monkeypatch, ("Assets/Mid.png", "added"))
    assert end(proj) == []
    assert end(proj, large_file_mb=1)[0]["kind"] == "large_binary_not_lfs"


def test_unknown_extension_binary_detected_by_content(proj, monkeypatch):
    put(proj, "Assets/Data.xyz", b"\x00\x01\x02" * (4 * 1024 * 1024))
    changes(monkeypatch, ("Assets/Data.xyz", "added"))
    assert end(proj)[0]["kind"] == "large_binary_not_lfs"


def test_lfs_pointer_under_assets(proj, monkeypatch):
    put(proj, "Assets/Tex/hero.png", POINTER)
    put(proj, "Tools/thing.bin", POINTER)
    changes(monkeypatch, ("Assets/Tex/hero.png", "modified"), ("Tools/thing.bin", "added"))
    f = end(proj)
    assert [(x["kind"], x["severity"]) for x in f] == [("lfs_pointer", "high"), ("lfs_pointer", "medium")]
    assert "git lfs pull" in f[0]["detail"]


def test_pointer_lookalikes_are_not_pointers(proj, monkeypatch):
    put(proj, "Assets/doc.txt", b"We use version https://git-lfs.github.com/spec/v1 pointers.\n")  # not at the start
    put(proj, "Assets/fake.png", b"version https://git-lfs.github.com/spec/v1\n")                   # no oid
    put(proj, "Assets/huge.png", POINTER + b"x" * 5000)                                            # too big to be one
    changes(monkeypatch, ("Assets/doc.txt", "added"), ("Assets/fake.png", "added"), ("Assets/huge.png", "added"))
    assert end(proj) == []


def test_git_dir_symlinks_and_deleted_are_skipped(proj, monkeypatch):
    put(proj, ".git/x.png", POINTER)
    (proj / "Assets" / "link.png").symlink_to(proj / ".git" / "x.png")
    changes(monkeypatch, (".git/x.png", "added"), ("Assets/link.png", "added"), ("Assets/gone.png", "deleted"),
            ("Assets/missing.png", "added"))
    assert end(proj) == []


def test_check_lfs_off_and_disabled(proj, monkeypatch):
    put(proj, "Assets/hero.png", POINTER)
    changes(monkeypatch, ("Assets/hero.png", "modified"))
    assert end(proj, check_lfs=False) == []
    assert end(proj, enabled=False) == []
    assert ud.turn_end_findings(mkapp(), {}, "snap") == []


def test_no_snapshot_scans_assets_for_pointers(proj):
    put(proj, "Assets/hero.png", POINTER)
    put(proj, "Assets/real.png", b"\x89PNG" + b"\0" * 5000)
    f = end(proj, snap=None)
    assert [(x["kind"], x["path"]) for x in f] == [("lfs_pointer", "Assets/hero.png")]


def test_snapshot_failure_degrades_not_raises(proj, monkeypatch):
    from gamedevworkstation.features import turn_snapshots

    def boom(app, sid):
        raise RuntimeError("no snapshot")

    monkeypatch.setattr(turn_snapshots, "diff", boom)
    put(proj, "Assets/hero.png", POINTER)
    assert end(proj, snap="gone")[0]["kind"] == "lfs_pointer"


def test_findings_are_capped(proj, monkeypatch):
    items = []
    for i in range(80):
        put(proj, f"Assets/p{i}.png", POINTER)
        items.append((f"Assets/p{i}.png", "added"))
    changes(monkeypatch, *items)
    assert len(end(proj)) == ud.MAX_FINDINGS


async def test_async_wrapper(proj, monkeypatch):
    changes(monkeypatch, ("Packages/manifest.json", "modified"))
    f = await ud.a_turn_end_findings(mkapp(), {"folder": str(proj)}, "s")
    assert f and f[0]["kind"] == "needs_recompile"


def test_with_real_turn_snapshot_diff(proj, tmp_path, monkeypatch):
    """The snapshot diff shape this module relies on: dicts with path + change."""
    from gamedevworkstation.features import turn_snapshots as ts

    monkeypatch.setenv("GDW_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ts, "store_root", lambda: (tmp_path / "store").mkdir(exist_ok=True) or tmp_path / "store")
    app = SimpleNamespace(config=SimpleNamespace(turn_snapshots={}, unity_drift={}))
    s = {"id": "sess", "folder": str(proj)}
    try:
        snap = ts.take(app, s, "test")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"snapshots unavailable here: {e}")
    if not snap:
        pytest.skip("no snapshot")
    (proj / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    put(proj, "Assets/hero.png", POINTER)
    f = ud.turn_end_findings(app, s, snap)
    assert {x["kind"] for x in f} == {"needs_recompile", "lfs_pointer"}


# ----------------------------------------------------------------------------------------- fix round: bypasses


@pytest.mark.parametrize("cmd", [
    "rm -rf ProjectSettings", "rm -rf ./Packages/", "rm -rf .", "rm -rf *", "mv Packages Packages.old", "mv ProjectSettings /tmp/x",
    "cp -r /tmp/evil Packages", "cp -r /tmp/evil Packages/", "rsync -a /tmp/evil/ Packages/", "cp -t Packages /tmp/x",
    "tar -xf /tmp/x.tar -C Packages", "unzip -o /tmp/x.zip -d ProjectSettings",
    "git stash pop", "git stash", "git stash apply", "git pull", "git pull --rebase", "git merge main", "git rebase main",
    "git cherry-pick abc123", "git revert HEAD", "git reset --hard HEAD~1", "git checkout main", "git switch develop",
    "git apply x.diff", "patch -p0 < x.diff", "patch -p1 -i x.diff", "cd /tmp && git -C /x pull",
    "bash -c 'rm -rf Packages'", "echo x; git pull",
])
def test_directory_level_and_tree_rewriting_commands_ask(proj, cmd):
    res = run(proj, "Bash", {"command": cmd})
    assert res and res[0] == "unity_drift", cmd


def test_git_card_says_it_is_simple(proj):
    assert "could change" in run(proj, "Bash", {"command": "git pull"})[1]
    assert "does not work out" in run(proj, "Bash", {"command": "git merge main"})[1]


def test_patch_that_cannot_touch_the_guarded_dirs_is_quiet(proj):
    (proj / "x.diff").write_text("--- a/Assets/a.cs\n+++ b/Assets/a.cs\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")
    (proj / "y.diff").write_text("--- a/Packages/manifest.json\n+++ b/Packages/manifest.json\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")
    for cmd in ("git apply x.diff", "patch -p1 < x.diff", "patch -p1 -i x.diff", "git apply --check y.diff", "git apply --stat y.diff"):
        assert run(proj, "Bash", {"command": cmd}) is None, cmd
    for cmd in ("git apply y.diff", "patch -p1 < y.diff", "git apply missing.diff", "cat x.diff | patch -p1"):
        assert run(proj, "Bash", {"command": cmd}), cmd


@pytest.mark.parametrize("cmd", [
    "git status", "git diff", "git log --oneline", "git stash list", "git stash show", "git checkout -b feature/x",
    "git switch -c feature/y", "git checkout -- Assets/a.cs", "git checkout Assets/a.cs", "git reset HEAD Assets/a.cs",
    "git reset --soft HEAD~1", "git commit -am x", "git push", "git fetch", "git merge --abort", "git add -A",
    "cp a.txt .", "cp -r Assets/Art Assets/Art2", "mv Assets/a.cs Assets/b.cs", "rm -rf Library", "rm -rf Temp Logs",
    "rm Assets/x.txt", "rsync -a src/ Assets/", "tar -czf out.tgz Packages", "tar -tf x.tar", "unzip x.zip -d Assets",
    "cat ProjectSettings/ProjectVersion.txt", "ls Packages", "grep -r foo Packages", "mkdir -p Assets/New", "touch Assets/n.txt",
    "cd Packages && ls", "rm -rf Packages/com.local.pkg/Tests",
])
def test_normal_unity_work_stays_quiet(proj, cmd):
    (proj / "Assets" / "a.cs").write_text("class A {}\n", encoding="utf-8")
    assert run(proj, "Bash", {"command": cmd}) is None, cmd


def test_directory_checks_only_apply_inside_a_unity_project(tmp_path):
    (tmp_path / "Packages").mkdir()
    assert ud.pre_tool_reason(mkapp(), "s", "Bash", {"command": "rm -rf Packages"}, tmp_path) is None
    assert ud.pre_tool_reason(mkapp(), "s", "Bash", {"command": "git pull"}, tmp_path) is None


def test_glob_spelling_a_guarded_file_asks(proj):
    for cmd in ("cp /tmp/m.json Packages/m*.json", "cp /tmp/m.json Packages/man?fest.json", "cp /tmp/v ProjectSettings/Project*.txt",
                "cp /tmp/v ProjectSettings/ProjectVersion.t[x]t"):
        assert run(proj, "Bash", {"command": cmd}), cmd


def test_noop_write_of_the_manifest_does_not_ask(proj):
    f = proj / "Packages" / "manifest.json"
    same = f.read_text(encoding="utf-8")
    assert run(proj, "Write", {"file_path": str(f), "content": same}) is None
    assert run(proj, "Edit", {"file_path": str(f), "old_string": "2.0.0", "new_string": "2.0.0"}) is None
    assert run(proj, "Write", {"file_path": str(f), "content": same + " "})  # any change still asks
    assert run(proj, "Write", {"file_path": str(f), "content": "{}"})
    pv = proj / "ProjectSettings" / "ProjectVersion.txt"
    assert run(proj, "Write", {"file_path": str(pv), "content": pv.read_text(encoding="utf-8")}) is None


def test_no_snapshot_pointer_found_by_content_whatever_the_extension(proj):
    for rel in ("Assets/Data/blob.bytes", "Assets/Mats/a.mat", "Assets/noext", "Packages/com.x/Runtime/data.asset", "Assets/Art/Hero.png"):
        f = proj / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(POINTER)
    (proj / "Assets" / "small.txt").write_text("version https://git-lfs.github.com/spec/v1 is the magic line\n", encoding="utf-8")
    (proj / "Assets" / "real.bytes").write_bytes(b"\0" * 64)
    found = {f["path"] for f in ud.turn_end_findings(mkapp(), {"folder": str(proj), "id": "x"}, None) if f["kind"] == "lfs_pointer"}
    assert found == {"Assets/Data/blob.bytes", "Assets/Mats/a.mat", "Assets/noext", "Packages/com.x/Runtime/data.asset", "Assets/Art/Hero.png"}
