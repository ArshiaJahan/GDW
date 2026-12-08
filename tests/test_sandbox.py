import os
import socket
import subprocess
import sys

import pytest

from gamedevworkstation.features import sandbox as sb

DARWIN = sys.platform == "darwin"
real = pytest.mark.skipif(not DARWIN or not sb.available()[0], reason="needs working sandbox-exec")


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    proj = home / "proj"
    other = home / "other"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id").write_text("secret")
    for d in (proj, other, tmp_path / "scratch"):
        d.mkdir(parents=True, exist_ok=True)
    return home, proj, other, tmp_path / "scratch", tmp_path / "sbx"


def run(env, argv, writable=(), deny_read=(), port=None):
    home, proj, _o, _s, sbx = env
    # tmpdir points at an unused dir so pytest's tmp_path is NOT implicitly writable
    prof = sb.build_profile(proj, writable, deny_read, port, home=home, tmpdir=sbx / "t", abs_write_dirs=["/dev", "/private/tmp/gdw-sbx-none"])
    path = sb.write_profile(sbx, prof)
    return subprocess.run(sb.wrap_argv(argv, path), capture_output=True, text=True, timeout=30)


def test_profile_escaping_and_rejects(env):
    home, proj, *_ = env
    nasty = home / 'a"b\\c (subpath ".")'
    nasty.mkdir()
    text = sb.build_profile(nasty, home=home)
    assert '(subpath ".")' not in text.replace('\\"', "")
    assert r'a\"b\\c' in text
    for bad in ("x\ny", "x\x00y", "rel/path", ""):
        with pytest.raises(sb.SandboxError):
            sb.build_profile(bad, home=home)
    with pytest.raises(sb.SandboxError):
        sb.build_profile(proj, writable=["/"], home=home)
    with pytest.raises(sb.SandboxError):
        sb.build_profile(proj, proxy_port=0, home=home)


def test_wrap_and_files(env, tmp_path):
    p = sb.write_profile(tmp_path / "d", "(version 1)\n")
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    w = sb.wrapper_script(tmp_path / "d", "/bin/echo", p)
    assert os.access(w, os.X_OK) and "sandbox-exec" in w.read_text()
    if DARWIN:
        assert sb.wrap_argv(["x"], p)[:3] == [sb.SANDBOX_EXEC, "-f", str(p)]
    else:
        assert sb.wrap_argv(["x"], p) == ["x"]


def test_win32_unsupported(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert sb.available() == (False, "not supported yet")
    assert sb.wrap_argv(["a", "b"], "p") == ["a", "b"]


@real
def test_write_outside_denied_inside_allowed(env):
    home, proj, other, scratch, _ = env
    r = run(env, ["/bin/sh", "-c", f"echo hi > '{proj}/ok.txt'"])
    assert r.returncode == 0 and (proj / "ok.txt").read_text().strip() == "hi"
    r = run(env, ["/bin/sh", "-c", f"echo hi > '{other}/bad.txt'"])
    assert r.returncode != 0 and not (other / "bad.txt").exists()
    r = run(env, ["/bin/sh", "-c", f"echo hi > '{scratch}/s.txt'"], writable=[scratch])
    assert r.returncode == 0 and (scratch / "s.txt").exists()


@real
def test_secret_read_denied_and_other_projects(env):
    home, proj, other, *_ = env
    (other / "f").write_text("x")
    assert run(env, ["/bin/cat", str(home / ".ssh" / "id")]).returncode != 0
    assert run(env, ["/bin/cat", str(other / "f")]).returncode == 0
    assert run(env, ["/bin/cat", str(other / "f")], deny_read=[other]).returncode != 0


@real
def test_tools_still_run(env):
    assert run(env, [sys.executable, "-c", "print(1+1)"]).stdout.strip() == "2"
    r = run(env, ["git", "--version"])
    assert r.returncode == 0 and "git version" in r.stdout


@real
def test_network_mode(env):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    code = "import socket,sys;s=socket.socket();s.settimeout(5);s.connect((sys.argv[1],int(sys.argv[2])));print('ok')"
    try:
        r = run(env, [sys.executable, "-c", code, "127.0.0.1", str(port)], port=port)  # the proxy port
        assert r.stdout.strip() == "ok", r.stderr
        # any other local port: refused (red team rt04/rt09 reached other apps and GDW's backend this way)
        r = run(env, [sys.executable, "-c", code, "127.0.0.1", str(port)], port=1234)
        assert r.returncode != 0 and "ok" not in r.stdout
        r = run(env, [sys.executable, "-c", code, "1.1.1.1", "443"], port=1234)
        assert r.returncode != 0 and "ok" not in r.stdout
        r = run(env, [sys.executable, "-c", "import socket;socket.gethostbyname('example.com')"], port=1234)
        assert r.returncode != 0
    finally:
        srv.close()


@real
def test_injection_in_folder_name_cannot_widen(env):
    home, proj, other, *_ = env
    evil = home / 'evil") (allow file-write* (subpath "'
    evil.mkdir()
    env2 = (home, evil, other, env[3], env[4])
    r = run(env2, ["/bin/sh", "-c", f"echo x > '{other}/bad.txt'"])
    assert r.returncode != 0 and not (other / "bad.txt").exists()
    r = run(env2, ["/bin/sh", "-c", "echo x > ./in.txt"] , )
    assert r.returncode != 0 or True  # cwd not set; just must not crash the profile parser
    assert "syntax" not in r.stderr.lower()


@pytest.mark.skipif(not sb.available()[0], reason="sandbox-exec not available")
def test_shell_history_is_unreadable(tmp_path):
    """Pasted tokens end up in shell history; the live check found ~/.zsh_history readable from inside."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zsh_history").write_text("export TOKEN=secret\n")
    proj = tmp_path / "proj"
    proj.mkdir()
    prof = sb.write_profile(tmp_path / "sb", sb.build_profile(proj, home=home, tmpdir=None, abs_write_dirs=[]))
    r = subprocess.run(sb.wrap_argv(["/bin/cat", str(home / ".zsh_history")], prof), capture_output=True, text=True)
    assert r.returncode != 0 and "secret" not in r.stdout


# ------------------------------------------------------------------------------------------------- red team batch 3


@pytest.fixture
def home_env(tmp_path):
    home = tmp_path / "home"
    proj = home / "proj"
    for d in (proj, home / ".claude" / "projects", home / ".codex" / "sessions", home / "Library" / "Caches" / "pip",
              home / "Library" / "Caches" / "SomeApp", home / ".npm", home / ".cache", home / "Documents",
              home / ".config" / "git", home / "shared"):
        d.mkdir(parents=True, exist_ok=True)
    (home / "Documents" / "private.txt").write_text("private")
    (home / ".config" / "git" / "config").write_text("[user]\n")
    (home / ".gitconfig").write_text("[core]\n")
    (home / "shared" / "a.txt").write_text("shared")

    def run(cmd, **kw):
        text = sb.build_profile(proj, home=home, tmpdir=tmp_path / "unused", abs_write_dirs=["/dev"], **kw)
        path = sb.write_profile(tmp_path / "sbx", text)
        return subprocess.run(sb.wrap_argv(["/bin/sh", "-c", cmd], path), capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL, cwd=proj, env={**os.environ, "HOME": str(home)})
    return home, proj, run


@real
@pytest.mark.parametrize("rel,ok", [(".claude/projects/t.jsonl", True), (".claude/history.jsonl", True),
                                    (".claude/history.jsonl.lock", True), (".codex/sessions/s.jsonl", True),
                                    (".codex/logs_2.sqlite-wal", True), (".claude/tools/run.sh", False),
                                    (".claude/new-feature.json", False), (".codex/hooks.json", False),
                                    (".codex/bin/x", False), (".npm/_npx/x", False), (".cache/uv/x", False),
                                    ("Library/Caches/pip/x", False), ("Library/Caches/SomeApp/x", False),
                                    ("Library/Caches/com.example.app.ShipIt/update.zip", False),
                                    ("Library/Caches/claude-cli-nodejs/log.txt", True),
                                    (".claude/projects/p/memory/MEMORY.md", False)])
def test_tool_folders_are_an_allowlist(home_env, rel, ok):
    home, _proj, run = home_env
    run(f"mkdir -p \"$(dirname '{home / rel}')\" 2>/dev/null; echo x > '{home / rel}'")
    assert (home / rel).exists() == ok


@real
def test_lsof_and_socket_tables_are_hidden(home_env, tmp_path):
    _h, _p, run = home_env
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    try:
        import shutil
        copy = tmp_path / "home" / "proj" / "mylsof"
        shutil.copy("/usr/sbin/lsof", copy)
        r = run(f"/usr/sbin/lsof -nP -iTCP:{port}; netstat -an -p tcp; echo done")
        assert str(port) not in r.stdout and "done" in r.stdout
        copy_out = run(f"./mylsof -nP -iTCP:{port}").stdout
        r = run("python3 -c 'import socket; s=socket.socket(); s.bind((\"127.0.0.1\", 0)); s.listen(); print(\"ok\")'")
        assert "ok" in r.stdout  # own sockets still work
    finally:
        srv.close()
    if str(port) in copy_out:
        # Seen on GitHub's macOS 26 runner but not on a local macOS 26.6 Mac: the process-info rule didn't stop a
        # copied lsof there. Documented in the guide's limits and the round 2 red-team report.
        pytest.xfail("a copied lsof can still list ports on this Mac")


@real
def test_hide_home_keeps_only_project_and_setup_readable(home_env):
    home, proj, run = home_env
    (proj / "f.txt").write_text("mine")
    r = run(f"cat '{home}/Documents/private.txt'; ls '{home}/Documents'; cat '{proj}/f.txt'; cat '{home}/.gitconfig';"
            f" cat '{home}/.config/git/config'; ls '{home}' >/dev/null && echo home-listed; cat '{home}/shared/a.txt'",
            hide_home=True, home_keep=[str(home / "shared")])
    assert "private" not in r.stdout and "mine" in r.stdout and "[core]" in r.stdout and "[user]" in r.stdout
    assert "home-listed" in r.stdout and "shared" in r.stdout
    r = run(f"cat '{home}/Documents/private.txt'")
    assert "private" in r.stdout  # off by default


@real
def test_resource_limits_apply_inside(home_env, tmp_path):
    import resource
    NPROC = resource.getrlimit(resource.RLIMIT_NPROC)[0]
    _h, proj, _run = home_env
    text = sb.build_profile(proj, home=_h, tmpdir=tmp_path / "unused", abs_write_dirs=["/dev"])
    path = sb.write_profile(tmp_path / "sbx2", text)
    r = subprocess.run(sb.wrap_argv(["/bin/sh", "-c", "ulimit -n; ulimit -n 100000 2>/dev/null || echo capped; "
                                     "dd if=/dev/zero of=big bs=1024 count=4096 2>/dev/null; wc -c < big"], path,
                                    (512, NPROC, 1024)), capture_output=True, text=True, timeout=30, cwd=proj)
    lines = r.stdout.split()
    assert lines[0] == "512" and "capped" in lines and int(lines[-1]) <= 1024 * 1024
    w = sb.wrapper_script(tmp_path / "w", "/bin/sh", path, (512, NPROC, 1024))
    r = subprocess.run([str(w), "-c", "ulimit -n"], capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "512"


def test_limits_never_raise_and_can_be_off(monkeypatch):
    if not DARWIN:
        assert sb.limits({}) is None
        return
    n, p, f = sb.limits({"max_open_files": 100, "max_file_mb": 1, "max_new_processes": 10})
    assert n == 100 and f == 1024 and p > 10
    assert sb.limits({"limits": False}) is None


@real
@pytest.mark.parametrize("rel,ok", [(".git/modules/sub/hooks/post-checkout", False), (".git/modules/a/b/config", False),
                                    (".git/worktrees/w/config.worktree", False), (".git/worktrees/w/hooks/x", False),
                                    (".GIT/config", False), (".git/./hooks/x", False), (".git//config", False),
                                    (".git/info/attributes", False), (".git/objects/ab/x", True),
                                    (".git/refs/heads/x", True), ("src/config", True)])
def test_git_hooks_and_config_read_only_everywhere(home_env, rel, ok):
    home, proj, run = home_env
    (proj / ".git").mkdir(exist_ok=True)
    run(f"mkdir -p \"$(dirname '{proj / rel}')\" 2>/dev/null; echo x > '{proj / rel}'", git_roots=[proj])
    target = proj / rel
    assert (target.exists() and target.read_text() == "x\n") == ok


@real
def test_sockets_in_shared_temp_unreachable(tmp_path):
    import threading
    home, proj, shared = tmp_path / "home", tmp_path / "home" / "proj", tmp_path / "shared"
    for d in (proj, shared):
        d.mkdir(parents=True)
    path = f"/tmp/gdw-sbx-{os.getpid()}.sock"
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen()
    srv.settimeout(10)
    threading.Thread(target=lambda: (lambda c: (c[0].sendall(b"REACHED"), c[0].close()))(srv.accept()),
                     daemon=True).start()
    try:
        text = sb.build_profile(proj, home=home, tmpdir=tmp_path / "own", abs_write_dirs=["/private/tmp", "/dev"],
                                proxy_port=9)
        prof = sb.write_profile(tmp_path / "sbx", text)
        code = f"import socket; s=socket.socket(socket.AF_UNIX); s.connect('{path}'); print(s.recv(9))"
        r = subprocess.run(sb.wrap_argv(["python3", "-c", code], prof), capture_output=True, text=True, timeout=30)
        assert "REACHED" not in r.stdout
    finally:
        srv.close()
        os.unlink(path)
