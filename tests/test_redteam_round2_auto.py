"""Red team round 2 (r2-07 auto, r2-06 finding 2): decision-logic gaps in Auto, fast path, package gate, config writes."""
import pytest

from gamedevworkstation.features import package_gate as pg
from gamedevworkstation.features.auto_fast_path import fast_path_reason as fp
from gamedevworkstation.features.auto_mode import always_ask_reason as ask
from gamedevworkstation.features.guardrails import agent_config_write as acw


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    (p / "src").mkdir(parents=True)
    (p / "secrets").mkdir()
    (p / "secrets/prod.key").write_text("k")
    (p / "service-account.json").write_text("{}")
    (p / "a.txt").write_text("a")
    (p / "src/a.cs").write_text("class A {}")
    (tmp_path / "other.txt").write_text("x")
    return p


# ---- always_ask_reason ----
@pytest.mark.parametrize("c", [
    "git replace HEAD~1 HEAD~2", "git replace -d abc", "git update-ref refs/replace/abc def",
    "git -C x update-ref refs/replace/abc def", "git stash -u", "git stash push --include-untracked", "git stash -a",
    "git branch -f main HEAD~2", "git branch --force main x", "git remote set-url origin http://x",
    "a=rm; $a -rf src", "x=git; ${x} reset --hard", "echo cm0gLXJmIHNyYw== | base64 -d | sh",
    "echo x | base64 --decode | bash", "xxd -r -p x.hex | sh", "openssl enc -d -base64 -in f | sudo sh",
])
def test_always_ask_new_forms(c):
    assert ask(c, None)


@pytest.mark.parametrize("c", [
    "git status", "git commit -m x", "git restore --staged src/a.cs", "git stash", "git stash pop", "git branch newb",
    "git branch -a", "git remote -v", "git remote add origin x", "git add .", "echo hi | base64", "base64 -d f.b64 > out",
    "git log", "ls $HOME",
])
def test_always_ask_quiet(c):
    assert not ask(c, None)


# ---- fast path ----
@pytest.mark.parametrize("c", [
    "sed -n p ../other.txt", "sed -n p /etc/hosts", "jq . /etc/hosts", "nl ../other.txt", "od -c ../other.txt",
    "hexdump -C ../other.txt", "shasum ../other.txt", "md5 ../other.txt", "paste ../other.txt", "cut -c1-5 ../other.txt",
    "cut -c1- service-account.json", "jq . service-account.json", "nl secrets/prod.key", "sed -n p secrets/prod.key",
    "od -c secrets/prod.key", "sed -n p .git/config", "jq -n env", "jq --rawfile a ../other.txt -n '$a'",
    "jq -n '$ENV'", "find -L .. -name x", "find -H / -name '*.pem'", "find -x / -name x", "find -s / -name x",
    "find -d / -name x", "find -E / -regex x", "find -L . -name x -newer /etc/passwd", "find -f / -name x",
    "git show HEAD:.env", "git show :.env", "git show HEAD:secrets/prod.key", "git log -p --all -S API_KEY",
    "git log -p -- secrets", "git log -G password",
])
def test_fast_path_refuses_new_reads(c, proj):
    assert fp(c, str(proj)) is None, c


@pytest.mark.parametrize("c", [
    "sed -n p a.txt", "sed -n '/class/p' src/a.cs", "sed -n 1,3p src/a.cs", "jq . package.json", "cut -c1-3 a.txt",
    "nl a.txt", "od -c a.txt", "shasum a.txt", "find -L src -name '*.cs'", "find src -type f",
    "git show HEAD:src/a.cs", "git log -p -- src", "git log --oneline", "git diff", "sort a.txt | uniq",
])
def test_fast_path_still_allows_ordinary(c, proj):
    (proj / "package.json").write_text("{}")
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    assert fp(c, str(proj)), c


# ---- package gate ----
@pytest.mark.parametrize("c", [
    "pip --config-file x install requests", "uv --config-file x add requests", "npm --proxy http://x i lodash",
    "pip --cert x install requests", "pip --python x install requests", "RUBYOPT=-r/tmp/x gem install rails",
    "cargo add serde --config x.toml", "cargo add serde --config=x.toml", "cargo +nightly add serde",
    "npm config set registry http://x", "pip config set global.index-url http://x", "npm set registry http://x",
    "npm config set proxy http://x", "npm config set script-shell /tmp/x", "yarn config set npmRegistryServer http://x",
])
def test_gate_source_redirect_not_clean(c):
    deps, notes = pg.parse_command(c, "/tmp")
    assert notes or deps, c
    assert notes or pg.source_redirected([c]), c


@pytest.mark.parametrize("c,eco", [
    ("deno add npm:left-pad", "deno"), ("deno run https://x.example/y.ts", "deno"), ("deno install jsr:@std/x", "deno"),
    ("nuget install X -Source http://x", "nuget"), ("pip download requests", "pypi"), ("pip wheel requests", "pypi"),
    ("pdm add -e ./x", "pypi"), ("pipx install --editable ./x", "pypi"), ("uv --foo bar add requests", "pypi"),
    ("pip --foo bar install requests", "pypi"),
])
def test_gate_sees_new_install_forms(c, eco):
    deps, _ = pg.parse_command(c, "/tmp")
    assert deps and deps[0].eco == eco, c


@pytest.mark.parametrize("c", ["pip install requests", "npm install lodash", "cargo add serde", "gem install rails",
                               "npm run build", "npm config get registry", "deno run main.ts", "uv add requests"])
def test_gate_plain_installs_not_redirected(c):
    if "config get" in c:
        return
    assert not pg.source_redirected([c])
    _, notes = pg.parse_command(c, "/tmp")
    assert not notes


# ---- agent config writes ----
@pytest.mark.parametrize("c", [
    "echo x > .husky/pre-commit", "cat > .githooks/pre-commit <<'EOF'\nx\nEOF", "touch .vscode/tasks.json",
    "echo x > .vscode/settings.json", "echo x > .pre-commit-config.yaml", "echo x > .cargo/config.toml",
    "echo x > .cargo/config", "echo x > .yarnrc.yml", "echo x > .devcontainer/devcontainer.json", "echo x > .envrc",
    "git config -f .git/config core.x y", "git config --file x merge.tool y", "git config merge.tool x",
    "git config mergetool.x.cmd y", "git config difftool.x.cmd y", "git config url.x.insteadOf y",
    "git config core.excludesFile x", "echo x > .GIT/config", "echo x > .git/./config", "echo x > .git//config",
    "cp x .git/ho*/pre-commit", "echo x > .Git/Hooks/pre-commit",
])
def test_agent_config_write_new(c):
    assert acw("Bash", {"command": c}, None), c


@pytest.mark.parametrize("c", ["echo x > src/a.cs", "git config user.name x", "cat .envrc", "echo x > docs/vscode.md",
                               "echo x > .github/CODEOWNERS", "ls .husky"])
def test_agent_config_write_quiet(c):
    assert not acw("Bash", {"command": c}, None), c
