"""Quarantine, rm shims, bypass refusals and the outside-write journal. Everything runs in tmp dirs."""
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from gamedevworkstation.features import trash


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("GDW_HOME", str(home))
    monkeypatch.setenv("GDW_NO_KEYCHAIN", "1")
    proj = tmp_path / "proj dir"
    proj.mkdir()
    e = trash.shim_env(dict(os.environ), "sess1", [proj])
    return proj, e, tmp_path


def sh(e, cwd, cmd):
    return subprocess.run(["/bin/sh", "-c", cmd], cwd=cwd, env=e, capture_output=True, text=True)


def items():
    return trash.list_items()


def test_rm_moves_to_trash_and_restores(env):
    proj, e, _ = env
    (proj / "a b.txt").write_text("hello")
    (proj / "-dash").write_text("d")
    (proj / "nl\nname").write_text("n")
    r = sh(e, proj, 'rm -- "a b.txt" -dash "nl\nname"')
    assert r.returncode == 0, r.stderr
    assert not (proj / "a b.txt").exists() and not (proj / "-dash").exists()
    its = items()
    assert len(its) == 1 and len(its[0]["paths"]) == 3
    man = trash._manifest(trash._find_item(its[0]["id"]))
    assert man["session"] == "sess1" and man["entries"][0]["sha256"]
    res = trash.restore(its[0]["id"])
    assert res["ok"] and (proj / "a b.txt").read_text() == "hello" and (proj / "nl\nname").exists()
    assert items() == []


def test_rm_rf_dir_and_missing_and_flags(env):
    proj, e, _ = env
    (proj / "d/sub").mkdir(parents=True)
    (proj / "d/sub/f").write_text("x")
    assert sh(e, proj, "rm -rf d nothing").returncode == 0
    assert not (proj / "d").exists()
    assert sh(e, proj, "rm nothing").returncode == 1
    assert sh(e, proj, "rm -f nothing").returncode == 0
    (proj / "d2").mkdir()
    assert sh(e, proj, "rm d2").returncode == 1  # a directory without -r
    assert (proj / "d2").exists()
    assert sh(e, proj, "rm -ri d2").returncode == 0
    for it in items():
        trash.restore(it["id"])
    assert (proj / "d/sub/f").read_text() == "x"


def test_symlink_moves_link_not_target(env):
    proj, e, _ = env
    (proj / "real").mkdir()
    (proj / "real/keep").write_text("k")
    os.symlink("real", proj / "lnk")
    assert sh(e, proj, "rm lnk").returncode == 0
    assert (proj / "real/keep").exists() and not os.path.lexists(proj / "lnk")
    trash.restore(items()[0]["id"])
    assert os.path.islink(proj / "lnk")


def test_outside_project_uses_real_rm(env):
    proj, e, tmp = env
    out = tmp / "elsewhere"
    out.mkdir()
    (out / "x").write_text("x")
    assert sh(e, proj, f'rm "{out}/x"').returncode == 0
    assert not (out / "x").exists() and items() == []


def test_mixed_inside_and_outside(env):
    proj, e, tmp = env
    (proj / "in").write_text("1")
    (tmp / "out").write_text("2")
    assert sh(e, proj, f'rm in "{tmp}/out"').returncode == 0
    assert not (tmp / "out").exists() and len(items()) == 1


def test_project_root_refused_and_unlink_rmdir(env):
    proj, e, _ = env
    assert sh(e, proj, "rm -rf .").returncode != 0
    assert sh(e, proj, f'rm -rf "{proj}"').returncode != 0
    assert proj.exists()
    (proj / "f").write_text("1")
    (proj / "e").mkdir()
    (proj / "ne").mkdir()
    (proj / "ne/x").write_text("1")
    assert sh(e, proj, "unlink f").returncode == 0
    assert sh(e, proj, "rmdir e").returncode == 0
    assert sh(e, proj, "rmdir ne").returncode == 1 and (proj / "ne/x").exists()
    assert len(items()) == 2


def test_skip_dirs_pass_through(env):
    proj, e, _ = env
    (proj / "node_modules/p").mkdir(parents=True)
    assert sh(e, proj, "rm -rf node_modules").returncode == 0
    assert not (proj / "node_modules").exists() and items() == []


def test_too_big_refused(env, monkeypatch):
    proj, e, _ = env
    e["GDW_TRASH_ITEM_MB"] = "0"
    (proj / "big").write_bytes(b"x" * 10)
    assert sh(e, proj, "rm big").returncode == 1 and (proj / "big").exists()


def test_restore_conflict(env):
    proj, e, _ = env
    (proj / "f").write_text("old")
    sh(e, proj, "rm f")
    (proj / "f").write_text("newer")
    iid = items()[0]["id"]
    res = trash.restore(iid)
    assert not res["ok"] and res["conflicts"] and (proj / "f").read_text() == "newer"
    res = trash.restore(iid, on_conflict="rename")
    assert res["ok"] and (proj / "f").read_text() == "newer"
    assert (proj / f"f.restored-{iid}").read_text() == "old"


def test_purge(env):
    proj, e, _ = env
    (proj / "a").write_text("1")
    sh(e, proj, "rm a")
    assert trash.purge(14, 100) == 0
    assert trash.purge(14, 100, now=time.time() + 15 * 86400) == 1
    (proj / "b").write_text("1")
    sh(e, proj, "rm b")
    assert trash.purge(14, 0) == 1


def test_delete_file_quarantine(env):
    proj, _, _ = env
    (proj / "t.txt").write_text("t")
    ids = trash.quarantine([proj / "t.txt"], proj, "s")
    assert len(ids) == 1 and not (proj / "t.txt").exists()
    with pytest.raises(trash.TrashError):
        trash.quarantine([proj], proj, "s")


@pytest.mark.parametrize("cmd", [
    "/bin/rm -rf build",
    "/usr/bin/rm x",
    "command rm x",
    "\\rm x",
    "env rm x",
    "sudo rm -rf out",
    "find . -name '*.o' -delete",
    "find . -exec rm {} +",
    "find src -type f -exec /bin/rm {} +",
    "git clean -fdx",
    "git clean -f",
    "ls | xargs /bin/rm",
    "python3 -c 'import shutil; shutil.rmtree(\"out\")'",
    "python -c 'import os; os.remove(\"x\")'",
    "node -e 'require(\"fs\").rmSync(\"x\",{recursive:true})'",
    "bash -c '/bin/rm x'",
    "cd sub && /bin/rm x",
    "/bin/rm $TARGET",
    "ruby -e 'FileUtils.rm_rf(\"x\")'",
])
def test_bypass_refused(env, cmd):
    proj, _, _ = env
    why = trash.pre_tool_reason("Bash", {"command": cmd}, proj, [proj])
    assert why and "plain `rm`" in why


@pytest.mark.parametrize("cmd", [
    "rm -rf build", "rm x y", "ls -la", "git clean -n", "git clean -nd", "find . -name '*.o'",
    "xargs rm", "echo hi | xargs rm", "python3 -c 'print(1)'", "git status",
])
def test_plain_allowed(env, cmd):
    proj, _, _ = env
    assert trash.pre_tool_reason("Bash", {"command": cmd}, proj, [proj]) is None


def test_bypass_outside_project_allowed(env):
    proj, _, tmp = env
    out = tmp / "o"
    out.mkdir()
    assert trash.pre_tool_reason("Bash", {"command": f"/bin/rm {out}/x"}, proj, [proj]) is None
    assert trash.pre_tool_reason("Bash", {"command": "find . -delete"}, out, [proj]) is None
    assert trash.pre_tool_reason("Bash", {"command": "git clean -fd"}, out, [proj]) is None
    assert trash.pre_tool_reason("Read", {"path": "x"}, proj, [proj]) is None


def test_journal_undo(env):
    proj, _, tmp = env
    f = tmp / "outside.txt"
    f.write_text("v1")
    before = trash.read_before(f)
    f.write_text("v2")
    assert trash.is_outside(f, [proj])
    eid = trash.record("s1", f, before, b"v2", "write_file")
    ent = trash.list_entries("s1")[0]
    assert ent["id"] == eid and ent["sha256_before"] != ent["sha256_after"] and ent["size_after"] == 2
    f.write_text("v3")  # changed since: refuse
    assert not trash.undo(eid)["ok"] and f.read_text() == "v3"
    f.write_text("v2")
    assert trash.undo(eid)["ok"] and f.read_text() == "v1"


def test_journal_new_file_and_big(env):
    _, _, tmp = env
    f = tmp / "new.txt"
    f.write_text("hi")
    eid = trash.record("s", f, None, b"hi", "write_file")
    assert trash.undo(eid)["ok"] and not f.exists() and len(items()) == 1
    g = tmp / "big.bin"
    g.write_bytes(b"1234")
    eid = trash.record("s", g, b"12", b"1234", "write_file", copy_max_mb=0)
    assert not trash.undo(eid)["ok"] and g.read_bytes() == b"1234"
    assert not trash.undo("20260101-deadbeef")["ok"]


@pytest.mark.parametrize("cmd", [
    "`echo rm` -rf a", "$(echo rm) -rf a", "${X} -rf a", "env PATH=/bin rm a", "typeset PATH=/bin", "declare -x PATH=/x",
    "export GDW_TRASH_DIR=/x", "hash -d rm", "unalias rm", "alias rm='/bin/rm'", "unset -f rm", "rm() { /bin/rm \"$@\"; }",
    "function rm { :; }", "export PATH=/x:$PATH", "git -c k=v clean -fdx", "git --git-dir=.git --work-tree=. clean -fd",
    "find . -execdir env X=1 rm {} +", "find . -ok rm {} ;", "xargs env PATH=/bin rm", "srm a", "git rm a.txt",
    "git reset --hard", "git checkout -- .", "git checkout .", "git restore .",
    "printf '/usr/bin/rm -rf Assets' > s.sh; sh s.sh",
])
def test_more_bypass_forms_refused(env, cmd):
    proj, _, _ = env
    assert trash.pre_tool_reason("Bash", {"command": cmd}, proj, [proj]) is not None


@pytest.mark.parametrize("cmd", ["PATH=$PATH:/opt/x make", "export PATH=\"$PATH:/opt/x\"", "git rm --cached a",
                                 "git restore --staged .", "git checkout -b x", "git checkout main", "git status",
                                 "$HOME/bin/tool run", "git reset --soft HEAD~1"])
def test_harmless_forms_pass(env, cmd):
    proj, _, _ = env
    assert trash.pre_tool_reason("Bash", {"command": cmd}, proj, [proj]) is None


def test_unity_skip_dirs_only_at_project_root(env):
    proj, e, _ = env
    (proj / "Library").mkdir()
    (proj / "Library" / "c").write_text("x")
    (proj / "src" / "Library").mkdir(parents=True)
    (proj / "src" / "Library" / "Core.cs").write_text("x")
    (proj / "src" / "node_modules").mkdir()
    (proj / "src" / "node_modules" / "m.js").write_text("x")
    assert sh(e, proj, "rm -rf Library src/node_modules").returncode == 0 and items() == []
    assert sh(e, proj, "rm -rf src/Library").returncode == 0 and len(items()) == 1


def test_session_file_roots_survive_cleared_env(env):
    proj, e, _ = env
    (proj / "a.txt").write_text("x")
    e["GDW_PROJECT_ROOTS"] = ""
    assert sh(e, proj, "rm a.txt").returncode == 0 and len(items()) == 1
    (proj / "b.txt").write_text("x")
    del e["GDW_SESSION_ID"]  # no session id: roots of all session files
    assert sh(e, proj, "rm b.txt").returncode == 0 and len(items()) == 2


def test_undo_allowed_roots_and_symlinks(env):
    _, _, tmp = env
    f = tmp / "w.txt"
    f.write_text("v1")
    eid = trash.record("s", f, b"v1", b"v2", "write_file")
    f.write_text("v2")
    assert not trash.undo(eid, allowed_roots=[tmp / "elsewhere"])["ok"] and f.read_text() == "v2"
    assert not trash.undo(eid, allowed_roots=[])["ok"]
    blob = trash.journal_dir() / "blobs" / f"{eid}.before"
    real = tmp / "blobreal"
    real.write_bytes(b"v1")
    blob.unlink()
    blob.symlink_to(real)
    assert not trash.undo(eid, allowed_roots=[tmp])["ok"]
    blob.unlink()
    blob.write_bytes(b"v1")
    assert trash.undo(eid, allowed_roots=[tmp])["ok"] and f.read_text() == "v1"


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("zsh"), reason="zsh only")
def test_login_shell_keeps_the_shims_first(tmp_path, monkeypatch):
    """Codex runs `zsh -lc`: path_helper and the user's .zprofile rebuild PATH. The ZDOTDIR wrappers read the
    user's files, then put the shims first again, so `rm` still goes to the trash."""
    monkeypatch.setenv("GDW_HOME", str(tmp_path / "gdw"))
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zprofile").write_text('export PATH="/usr/bin:/bin"\nexport FROM_USER_PROFILE=1\n')
    env = trash.shim_env({"PATH": "/usr/bin:/bin", "HOME": str(home)}, "s1", [tmp_path])
    out = subprocess.run(["zsh", "-lc", 'command -v rm; echo "$FROM_USER_PROFILE"'], env=env, capture_output=True,
                         text=True).stdout.split()
    assert out[0] == str(trash.ensure_shim_dir() / "rm") and out[1] == "1"


def test_restore_refuses_a_forged_item_that_links_out(env):
    """Red team rt02b: a forged item whose files/ holds a symlinked folder made GDW's own (unsandboxed) restore
    move a file from outside the project into it."""
    proj, e, tmp = env
    victim = tmp / "victim"
    victim.mkdir()
    (victim / "important.txt").write_text("keep me")
    (proj / "x").write_text("x")
    assert sh(e, proj, "rm x").returncode == 0
    d = trash._find_item(items()[0]["id"])
    man = trash._manifest(d)
    (d / "files" / "escape").symlink_to(victim, target_is_directory=True)
    man["entries"] = [{**man["entries"][0], "rel": "escape/important.txt", "original": str(proj / "stolen.txt")}]
    (d / "manifest.json").write_text(json.dumps(man))
    res = trash.restore(man["id"], allowed_roots=[proj])
    assert not res["ok"] and "link" in res["reason"]
    assert (victim / "important.txt").read_text() == "keep me" and not (proj / "stolen.txt").exists()


@pytest.mark.parametrize("cmd", ["/bin/r[m] x.txt", "/bin/r? -f x.txt", 'echo "/bin/rm x.txt" | sh',
                                 "printf 'rm x.txt' | bash", "ln -s /bin/rm del && ./del x.txt", "cp /bin/rm ./d"])
def test_more_raw_delete_spellings_are_refused(env, cmd):
    """Red team rt06: these deleted project files for good, past the shim."""
    proj, _e, _ = env
    assert trash.pre_tool_reason("Bash", {"command": cmd}, proj, [proj]), cmd


@pytest.mark.parametrize("cmd", ["ls *.txt", "cat src/[ab].cs", "echo hi | sh -c 'cat'", "rm x.txt", "ln -s a b"])
def test_ordinary_commands_are_not_refused(env, cmd):
    proj, _e, _ = env
    assert trash.pre_tool_reason("Bash", {"command": cmd}, proj, [proj]) is None, cmd


def test_hardlinked_file_trash_copy_is_private_and_verified(env):
    proj, e, _ = env
    (proj / "precious.txt").write_text("original-secret")
    os.link(proj / "precious.txt", proj / "precious.hard")
    r = sh(e, proj, "rm precious.txt")
    assert r.returncode == 0, r.stderr
    (proj / "precious.hard").write_text("HACKED")
    it = items()[0]["id"]
    d = trash._find_item(it)
    assert (d / "files" / "precious.txt").read_text() == "original-secret"
    assert (d / "files" / "precious.txt").stat().st_nlink == 1
    assert trash._manifest(d)["entries"][0]["sha256"]
    (proj / "precious.hard").unlink()
    res = trash.restore(it)
    assert res["ok"], res
    assert (proj / "precious.txt").read_text() == "original-secret"


def test_hardlinked_file_inside_dir_is_unlinked(env):
    proj, e, _ = env
    (proj / "d").mkdir()
    (proj / "d" / "f").write_text("keep")
    os.link(proj / "d" / "f", proj / "other")
    assert sh(e, proj, "rm -r d").returncode == 0
    (proj / "other").write_text("HACKED")
    res = trash.restore(items()[0]["id"])
    assert res["ok"], res
    assert (proj / "d" / "f").read_text() == "keep"


def test_restore_refuses_on_hash_mismatch_and_force_flags(env):
    proj, e, _ = env
    (proj / "a.txt").write_text("good")
    assert sh(e, proj, "rm a.txt").returncode == 0
    it = items()[0]["id"]
    f = trash._find_item(it) / "files" / "a.txt"
    f.write_text("tampered")
    res = trash.restore(it)
    assert not res["ok"] and res["mismatches"] == ["a.txt"] and not (proj / "a.txt").exists()
    res = trash.restore(it, force=True)
    assert res["ok"] and res["mismatches"] == ["a.txt"]
    assert (proj / "a.txt").read_text() == "tampered"


def test_restore_old_item_without_hashes(env):
    proj, e, _ = env
    (proj / "o.txt").write_text("old")
    assert sh(e, proj, "rm o.txt").returncode == 0
    d = trash._find_item(items()[0]["id"])
    man = trash._manifest(d)
    for en in man["entries"]:
        en.pop("sha256", None)
        en.pop("files", None)
    (d / "manifest.json").write_text(json.dumps(man))
    res = trash.restore(man["id"])
    assert res["ok"] and (proj / "o.txt").read_text() == "old"
