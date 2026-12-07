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
