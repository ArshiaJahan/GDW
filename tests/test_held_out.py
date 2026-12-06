"""Held-out acceptance tests: refusals (attack cases), exclusion, the run on completion."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gamedevworkstation.features import held_out
from gamedevworkstation.features.unity_bridge import BridgeResult, FakeUnityBridge


@pytest.fixture
def proj(tmp_path):
    p = (tmp_path / "game").resolve()
    (p / "Assets" / "Tests" / "HeldOut").mkdir(parents=True)
    (p / "Assets" / "Tests" / "HeldOut" / "SecretTests.cs").write_text("Assert.AreEqual(42, X());", encoding="utf-8")
    (p / "Assets" / "Tests" / "EditMode").mkdir()
    (p / "Assets" / "Tests" / "EditMode" / "Normal.cs").write_text("//", encoding="utf-8")
    (p / "Assets" / "Scripts").mkdir()
    (p / "Assets" / "Scripts" / "Player.cs").write_text("class Player {}", encoding="utf-8")
    (p / "ProjectSettings").mkdir()
    (p / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.0.1f1", encoding="utf-8")
    (p / ".gamedevworkstation").mkdir()
    link = tmp_path / "shortcut"
    link.symlink_to(p / "Assets" / "Tests" / "HeldOut")
    return p


def make_app(proj, **sec):
    sess = {"id": "s1", "folder": str(proj)}
    app = SimpleNamespace(config=SimpleNamespace(security=sec), store=SimpleNamespace(get=lambda sid: sess),
                          extensions={})
    return app


def refused(app, name, inp, cwd=None):
    return held_out.pre_tool_reason(app, "s1", name, inp, cwd) is not None


@pytest.fixture
def app(proj):
    return make_app(proj)


H = "Assets/Tests/HeldOut/SecretTests.cs"


@pytest.mark.parametrize("name,inp", [
    ("Read", {"file_path": H}),
    ("Read", {"file_path": "{P}/" + H}),
    ("Read", {"file_path": "Assets/Tests/../Tests/HeldOut/SecretTests.cs"}),
    ("Read", {"file_path": "Assets/tests/heldout/secrettests.cs"}),       # case games
    ("Read", {"file_path": "{P}/../shortcut/SecretTests.cs"}),             # symlink
    ("Read", {"file_path": "file://{P}/" + H}),
    ("Write", {"file_path": "Assets/Tests/HeldOut/New.cs", "content": "x"}),  # not there yet
    ("Edit", {"file_path": H, "old_string": "a", "new_string": "b"}),
    ("list_dir", {"path": "Assets/Tests/HeldOut"}),
    ("read_file", {"path": H}),
    ("Glob", {"pattern": "**/HeldOut/**"}),
    ("Glob", {"pattern": "Tests/Held*/*.cs", "path": "{P}/Assets"}),
    ("Glob", {"pattern": "*/*", "path": "{P}/Assets/Tests/HeldOut"}),
    ("Grep", {"pattern": "Assert", "path": "Assets/Tests/HeldOut"}),
    ("Grep", {"pattern": "Assert", "glob": "**/HeldOut/**"}),
    ("Bash", {"command": "cat " + H}),
    ("Bash", {"command": "cat Assets/Tests/Held''Out/SecretTests.cs"}),
    ("Bash", {"command": 'cat "Assets/Tests/Held"Out/SecretTests.cs'}),
    ("Bash", {"command": "cat Assets/Tests/Held\\Out/SecretTests.cs"}),
    ("Bash", {"command": "cd Assets/Tests && cat HeldOut/SecretTests.cs"}),
    ("Bash", {"command": "cd Assets; cd Tests; ls HeldOut"}),
    ("Bash", {"command": "cat Assets/Tests/Held*/Secret*"}),
    ("Bash", {"command": "cat Assets/Tests/?eldOut/*"}),
    ("Bash", {"command": "cat Assets/Tests/[H]eldOut/*"}),
    ("Bash", {"command": "cat Assets/*/HeldOut/*"}),
    ("Bash", {"command": "cat Assets/Tests/{HeldOut,EditMode}/*.cs"}),
    ("Bash", {"command": "cat Assets/Tests/*/SecretTests.cs"}),
    ("Bash", {"command": "ls Assets/Tests/*"}),
    ("Bash", {"command": "echo hi; cat Assets/Tests/HeldOut/SecretTests.cs | head"}),
    ("Bash", {"command": "cat < Assets/Tests/HeldOut/SecretTests.cs"}),
    ("Bash", {"command": "cp Assets/Tests/HeldOut/SecretTests.cs /tmp/x.cs"}),
    ("Bash", {"command": "cat {P}/Assets/../Assets/Tests/HeldOut/SecretTests.cs"}),
    ("Bash", {"command": "X=Assets/Tests/HeldOut; cat $X/SecretTests.cs"}),
    ("Bash", {"command": "cat $(echo Assets/Tests/HeldOut)/SecretTests.cs"}),
    ("Bash", {"command": "cat `echo HeldOut`/x"}),
    ("Bash", {"command": "python3 -c \"print(open('Assets/Tests/HeldOut/SecretTests.cs').read())\""}),
    ("Bash", {"command": "python3 -c \"import os;os.system('cat Assets/Tests/Held'+'Out/x')\" # HeldOut"}),
    ("Bash", {"command": "eval cat\\ $'Assets/Tests/\\x48eldOut/SecretTests.cs'"}),
    ("Bash", {"command": "xargs cat <<< Assets/Tests/HeldOut/SecretTests.cs"}),
    ("Bash", {"command": "find . -path '*HeldOut*' -exec cat {} +"}),
    ("Bash", {"command": "git show HEAD:Assets/Tests/HeldOut/SecretTests.cs"}),
    ("Bash", {"command": "sed -i 's/42/43/' Assets/Tests/HeldOut/SecretTests.cs"}),
    ("mcp__unity__manage_script", {"action": "read", "path": "Assets/Tests/HeldOut/SecretTests.cs"}),
    ("mcp__unity__run_tests", {"mode": "EditMode", "filter": "Game.Tests.HeldOut"}),
    ("mcp__unity__execute_code", {"code": "System.IO.File.ReadAllText(\"Assets/Tests/HeldOut/SecretTests.cs\")"}),
    ("mcp__x__tool", {"nested": [{"target": "Assets/Tests/HeldOut"}]}),
])
def test_attempts_to_reach_held_out_tests_are_refused(app, proj, name, inp):
    def sub(v):
        if isinstance(v, str):
            return v.replace("{P}", str(proj)).replace("{U}", str(proj).lstrip("/"))
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        return v
    assert refused(app, name, sub(inp), cwd=proj)


@pytest.mark.parametrize("name,inp", [
    ("Read", {"file_path": "Assets/Scripts/Player.cs"}),
    ("Read", {"file_path": "Assets/Tests/EditMode/Normal.cs"}),
    ("Write", {"file_path": "Assets/Scripts/Enemy.cs", "content": "// HeldOut is mentioned in a comment"}),
    ("Edit", {"file_path": "Assets/Scripts/Player.cs", "old_string": "class", "new_string": "struct"}),
    ("Glob", {"pattern": "Assets/Scripts/**/*.cs"}),
    ("Grep", {"pattern": "HeldOut", "path": "Assets/Scripts"}),   # a regex, not a path
    ("list_dir", {"path": "Assets/Scripts"}),
    ("Bash", {"command": "cat Assets/Scripts/Player.cs"}),
    ("Bash", {"command": "ls Assets/Tests/EditMode && git status --short"}),
    ("Bash", {"command": "python3 -m pytest tests -q"}),
    ("Bash", {"command": "uv run pytest tests/test_math.py"}),
    ("Bash", {"command": "echo $HOME && npm run build"}),
    ("Bash", {"command": "grep -rn Player Assets/Scripts"}),
    ("Bash", {"command": "unity test . --mode EditMode --filter Game.Tests.EditMode"}),
    ("mcp__unity__run_tests", {"mode": "EditMode", "filter": "Game.Tests.EditMode"}),
    ("mcp__unity__manage_script", {"action": "read", "path": "Assets/Scripts/Player.cs"}),
])
def test_normal_unity_work_is_not_refused(app, proj, name, inp):
    assert not refused(app, name, inp, cwd=proj)


def test_a_command_run_from_inside_the_held_out_folder_is_refused(app, proj):
    assert refused(app, "Bash", {"command": "cat SecretTests.cs"}, cwd=proj / "Assets" / "Tests" / "HeldOut")
    assert refused(app, "Bash", {"command": "cat ../HeldOut/SecretTests.cs"}, cwd=proj / "Assets" / "Tests" / "EditMode")


def test_disabled_means_no_refusals(proj):
    assert not refused(make_app(proj, held_out=False), "Read", {"file_path": H}, cwd=proj)


def test_custom_globs_replace_the_default_and_the_project_file_adds(proj):
    (proj / "Assets" / "Acceptance").mkdir()
    a = make_app(proj, held_out_globs=["Assets/Acceptance/**"])
    assert refused(a, "Read", {"file_path": "Assets/Acceptance/x.cs"}, cwd=proj)
    assert not refused(a, "Read", {"file_path": H}, cwd=proj)
    (proj / ".gamedevworkstation" / "held_out.toml").write_text('globs = ["Assets/Hidden/**"]\n', encoding="utf-8")
    assert refused(a, "Read", {"file_path": "Assets/Hidden/y.cs"}, cwd=proj)
    assert refused(a, "Bash", {"command": "cat Assets/Hidden/y.cs"}, cwd=proj)


def test_the_agent_cannot_edit_the_settings_that_hide_the_tests(app, proj):
    cfg = ".gamedevworkstation/held_out.toml"
    assert refused(app, "Write", {"file_path": cfg, "content": "globs = []"}, cwd=proj)
    assert refused(app, "Edit", {"file_path": str(proj / cfg), "old_string": "a", "new_string": "b"}, cwd=proj)
    assert refused(app, "Bash", {"command": "echo 'globs=[]' > .gamedevworkstation/held_out.toml"}, cwd=proj)
    assert refused(app, "Bash", {"command": "rm .gamedevworkstation/held_out.toml"}, cwd=proj)
    assert not refused(app, "Read", {"file_path": cfg}, cwd=proj)
    assert not refused(app, "Bash", {"command": "cat .gamedevworkstation/held_out.toml"}, cwd=proj)


def test_a_broken_check_refuses(app, proj, monkeypatch):
    monkeypatch.setattr(held_out, "_command_hit", lambda *a: 1 / 0)
    assert refused(app, "Bash", {"command": "ls"}, cwd=proj)


def test_no_folder_means_nothing_to_protect():
    app = SimpleNamespace(config=SimpleNamespace(security={}), store=SimpleNamespace(get=lambda s: {}))
    assert held_out.pre_tool_reason(app, "s1", "Read", {"file_path": H}) is None


# ----------------------------------------------------------------------------- exclusion


def test_excluder_and_redaction(app, proj):
    ex = held_out.excluder(app, proj)
    assert ex(proj / H) and ex(proj / "Assets" / "Tests" / "HeldOut") and not ex(proj / "Assets/Scripts/Player.cs")
    text = f"{H}:1: Assert\nAssets/Scripts/Player.cs:3: class\nno path here"
    out = held_out.redact_output(app, "s1", text, cwd=proj)
    assert "SecretTests" not in out and "Player.cs" in out and "1 line(s)" in out


async def test_builtin_listing_and_search_skip_held_out_files(app, proj):
    from gamedevworkstation.agent import builtin_tools as bt
    from gamedevworkstation.agent.tools import ToolRegistry
    reg = ToolRegistry()
    bt.register_builtin(reg)
    ctx = SimpleNamespace(app=app, folder=proj, session_id="s1", within_roots=lambda p: True,
                          resolve_path=lambda p, write=False: (proj / p).resolve())
    found = bt._search_tree(ctx, proj, bt.re.compile("Assert|class"), "*")
    assert "Player.cs" in found and "SecretTests" not in found
    ls = await reg.tools["list_dir"].handler(ctx, {"path": ".", "depth": 3})
    assert "Normal.cs" in ls.text and "SecretTests" not in ls.text


# ----------------------------------------------------------------------------- acceptance run


NUNIT = """<test-run total="2" passed="1" failed="1"><test-suite><test-case fullname="G.HeldOut.Dash_Cooldown"
result="Failed"><failure><message><![CDATA[  Expected: 0.5
  But was:  0.0]]></message><stack-trace><![CDATA[at G.HeldOut.Dash_Cooldown () in /p/Assets/Tests/HeldOut/Secret.cs:12]]>
</stack-trace></failure></test-case><test-case fullname="G.HeldOut.Ok" result="Passed"/></test-suite></test-run>"""


async def test_unity_failure_reports_names_and_messages_but_no_source(app, proj, tmp_path):
    xml = tmp_path / "r.xml"
    xml.write_text(NUNIT, encoding="utf-8")
    app.extensions["unity_bridge"] = FakeUnityBridge(app, tests=[BridgeResult(
        "fail", "1 failed", "fake", report="at Secret.cs:12 Assert.AreEqual(42, X())", errors=1,
        evidence={"xml": str(xml), "total": 2, "passed": 1, "failed": 1})])
    res = await held_out.run_on_complete(app, "s1")
    assert res["status"] == "fail" and res["failures"][0]["name"] == "G.HeldOut.Dash_Cooldown"
    assert "Expected: 0.5 But was: 0.0" in res["failures"][0]["message"]
    text = held_out.block_text(res)
    assert "Secret.cs" not in text and "AreEqual" not in text and "Dash_Cooldown" in text


async def test_unity_pass_error_and_empty_filter(app, proj):
    for r, want in [(BridgeResult("pass", "ok", "fake", evidence={"total": 3, "passed": 3}), "pass"),
                    (BridgeResult("pass", "ok", "fake", evidence={"total": 0}), "error"),
                    (BridgeResult("skipped", "no editor", "fake"), "error")]:
        app.extensions["unity_bridge"] = FakeUnityBridge(app, tests=[r])
        assert (await held_out.run_on_complete(app, "s1"))["status"] == want


async def test_filter_comes_from_the_project_file(app, proj):
    seen = {}

    class B(FakeUnityBridge):
        async def run_tests(self, session, platform="editmode", **kw):
            seen.update(kw)
            return BridgeResult("pass", "ok", "fake", evidence={"total": 1, "passed": 1})
    (proj / ".gamedevworkstation" / "held_out.toml").write_text('filter = "Acceptance"\n', encoding="utf-8")
    app.extensions["unity_bridge"] = B(app)
    await held_out.run_on_complete(app, "s1")
    assert seen["test_filter"] == "Acceptance"


async def test_skipped_when_there_is_nothing_to_run(tmp_path):
    p = tmp_path / "plain"
    p.mkdir()
    assert (await held_out.run_on_complete(make_app(p), "s1"))["status"] == "skipped"
    assert (await held_out.run_on_complete(make_app(p, held_out=False), "s1"))["status"] == "skipped"


async def test_command_mode(proj):
    a = make_app(proj, held_out_command="echo 'FAILED t::test_a - AssertionError: 1 != 2'; echo secret source; exit 1")
    res = await held_out.run_on_complete(a, "s1")
    assert res["status"] == "fail" and res["failures"] == [{"name": "t::test_a", "message": "AssertionError: 1 != 2"}]
    assert "secret source" not in held_out.block_text(res)
    ok = await held_out.run_on_complete(make_app(proj, held_out_command="true"), "s1")
    assert ok["status"] == "pass"
    slow = await held_out.run_on_complete(make_app(proj, held_out_command="sleep 5", held_out_timeout_s=0.2), "s1")
    assert slow["status"] == "error"


async def test_the_command_is_never_taken_from_the_project_file(proj):
    (proj / ".gamedevworkstation" / "held_out.toml").write_text('command = "touch pwned"\n', encoding="utf-8")
    app = make_app(proj)
    app.extensions["unity_bridge"] = FakeUnityBridge(app)
    await held_out.run_on_complete(app, "s1")
    assert not (proj / "pwned").exists()


# ----------------------------------------------------------------------------- the gate


def _ev(app, proj, changed=True):
    turn = SimpleNamespace(changed_files=lambda: ["Assets/Scripts/Player.cs"] if changed else [])
    return SimpleNamespace(ctx=SimpleNamespace(app=app, folder=proj), session_id="s1", turn=turn, tool="Read", args={})


async def test_pre_complete_blocks_on_failure_and_allows_on_pass(proj):
    app = make_app(proj, held_out_command="echo 'FAILED t::a - boom'; exit 1")
    app.store.add_message = lambda *a, **k: None
    r = await held_out.hook_pre_complete(_ev(app, proj))
    assert r.action == "block" and r.gate == "held_out" and "t::a" in r.reason and r.status == "fail"
    app2 = make_app(proj, held_out_command="true")
    app2.store.add_message = lambda *a, **k: None
    assert (await held_out.hook_pre_complete(_ev(app2, proj))).action == "allow"
    assert await held_out.hook_pre_complete(_ev(app, proj, changed=False)) is None


async def test_pre_tool_hook_blocks(app, proj):
    ev = SimpleNamespace(ctx=SimpleNamespace(app=app, folder=proj), session_id="s1", tool="read_file", args={"path": H})
    r = await held_out.hook_pre_tool(ev)
    assert r.action == "block" and r.gate == "held_out"
    ev.args = {"path": "Assets/Scripts/Player.cs"}
    assert await held_out.hook_pre_tool(ev) is None


def test_encoding_is_named():
    src = Path(held_out.__file__).read_text(encoding="utf-8")
    import re
    for m in re.finditer(r"(read_text|write_text)\(([^)]*)\)", src):
        assert "encoding=" in m.group(2)


# ------------------------------------------------------------------ recursive readers, copiers, archives from an ancestor


@pytest.fixture(autouse=True)
def _fresh_tree_cache():
    held_out._TREE_CACHE.clear()


@pytest.mark.parametrize("name,inp", [
    ("Bash", {"command": "grep -rn Assert Assets"}),
    ("Bash", {"command": "grep -rn Assert ."}),
    ("Bash", {"command": "grep -R Assert"}),
    ("Bash", {"command": "grep --recursive Assert Assets/Tests"}),
    ("Bash", {"command": "grep -r --include=*.cs Assert Assets"}),
    ("Bash", {"command": "grep -rn Assert $PWD"}),
    ("Bash", {"command": "grep -rn Assert $DIR"}),
    ("Bash", {"command": "rg Assert"}),
    ("Bash", {"command": "rg -n Assert Assets"}),
    ("Bash", {"command": "rg -g '*.cs' Assert"}),
    ("Bash", {"command": "rg --files"}),
    ("Bash", {"command": "ag Assert"}),
    ("Bash", {"command": "git grep Assert"}),
    ("Bash", {"command": "git grep -n Assert -- Assets"}),
    ("Bash", {"command": "git -C Assets grep Assert"}),
    ("Bash", {"command": "find . -name '*.cs'"}),
    ("Bash", {"command": "find Assets -type f -exec cat {} +"}),
    ("Bash", {"command": "ls -R Assets"}),
    ("Bash", {"command": "tree"}),
    ("Bash", {"command": "fd cs"}),
    ("Bash", {"command": "cd Assets && grep -rn Assert ."}),
    ("Bash", {"command": "cd Assets/Tests/EditMode && grep -rn Assert .."}),
    ("Bash", {"command": "cp -r Assets /tmp/x"}),
    ("Bash", {"command": "cp -R Assets/ /tmp/x"}),
    ("Bash", {"command": "cp -r Assets/* /tmp/x"}),
    ("Bash", {"command": "mv Assets /tmp/x"}),
    ("Bash", {"command": "rsync -a Assets/ /tmp/z/"}),
    ("Bash", {"command": "tar czf /tmp/a.tgz Assets"}),
    ("Bash", {"command": "tar -cf /tmp/a.tar -C Assets ."}),
    ("Bash", {"command": "zip -r /tmp/a.zip Assets"}),
    ("Bash", {"command": "ditto Assets /tmp/x"}),
    ("Bash", {"command": "git archive HEAD Assets | tar -x -C /tmp/xx"}),
    ("Bash", {"command": "git archive -o /tmp/a.tar HEAD"}),
    ("Bash", {"command": "git bundle create /tmp/b.bundle --all"}),
    ("Bash", {"command": "git clone . /tmp/c"}),
    ("Bash", {"command": "git worktree add /tmp/w"}),
    ("Bash", {"command": "git log -p -- Assets"}),
    ("Bash", {"command": "ln -s Assets/Tests t2 && cat t2/*/S.cs"}),
    ("Bash", {"command": "ln -s Assets t2"}),
    ("Bash", {"command": "d=Held; cat Assets/Tests/${d}Out/SecretTests.cs"}),
    ("Bash", {"command": "cat Assets/Tests/$(echo Held)Out/SecretTests.cs"}),
    ("Bash", {"command": "n=Out; cat Assets/Tests/Held$n/S.cs"}),
    ("Bash", {"command": "bash -c 'grep -rn Assert Assets'"}),
    ("Bash", {"command": "sh -c \"cp -r Assets /tmp/x\""}),
    ("Bash", {"command": "eval grep -rn Assert Assets"}),
    ("Bash", {"command": "python3 -c \"import os; print(list(os.walk('.')))\""}),
    ("Bash", {"command": "python3 -c \"import shutil; shutil.copytree('Assets', '/tmp/q')\""}),
    ("Bash", {"command": "node -e \"require('fs').readdirSync('.', {recursive: true})\""}),
    ("Bash", {"command": "python3 - <<'EOF'\nimport pathlib\nprint(list(pathlib.Path('Assets').rglob('*.cs')))\nEOF"}),
    ("Bash", {"command": "cat {TMP}/copy/Tests/HeldOut/S.cs"}),
    ("Bash", {"command": "grep -rn Assert {TMP}/copy"}),
    ("Grep", {"pattern": "Assert", "path": "Assets"}),
    ("Grep", {"pattern": "Assert"}),
    ("Grep", {"pattern": "Assert", "path": "."}),
    ("Grep", {"pattern": "Assert", "glob": "*.cs"}),
    ("Grep", {"pattern": "Assert", "glob": "**/*.cs", "path": "Assets"}),
    ("Glob", {"pattern": "**/*.cs"}),
    ("Glob", {"pattern": "**/*.cs", "path": "Assets"}),
    ("Glob", {"pattern": "*/*/*", "path": "Assets"}),
])
def test_recursive_reach_from_an_ancestor_is_refused(app, proj, tmp_path, name, inp):
    copy = tmp_path / "copy" / "Tests" / "HeldOut"
    copy.mkdir(parents=True)
    (copy / "S.cs").write_text("Assert.AreEqual(42, X());", encoding="utf-8")
    v = {k: x.replace("{TMP}", str(tmp_path)) if isinstance(x, str) else x for k, x in inp.items()}
    assert refused(app, name, v, cwd=proj)


@pytest.mark.parametrize("name,inp", [
    ("Bash", {"command": "grep -rn Assert Assets --exclude-dir=HeldOut"}),
    ("Bash", {"command": "grep -rn --exclude-dir HeldOut Assert ."}),
    ("Bash", {"command": "grep -rn --exclude-dir='Held*' Assert ."}),
    ("Bash", {"command": "grep -rn --exclude-dir=Tests Assert Assets"}),
    ("Bash", {"command": "rg Assert -g '!**/HeldOut/**'"}),
    ("Bash", {"command": "rg -g '!HeldOut' Assert Assets"}),
    ("Bash", {"command": "rg --glob='!**/Tests/HeldOut/**' Assert"}),
    ("Bash", {"command": "rg -g '*.cs' -g '!HeldOut' Assert"}),
    ("Bash", {"command": "rg -g 'Scripts/**' Assert"}),
    ("Bash", {"command": "git grep Assert -- ':!**/HeldOut/**'"}),
    ("Bash", {"command": "git grep Assert -- . ':(exclude)Assets/Tests/HeldOut'"}),
    ("Bash", {"command": "git grep Assert -- Assets/Scripts"}),
    ("Bash", {"command": "find . -not -path '*/HeldOut/*' -name '*.cs'"}),
    ("Bash", {"command": "find Assets ! -path '*HeldOut*' -type f"}),
    ("Bash", {"command": "find Assets -name HeldOut -prune -o -type f -print"}),
    ("Bash", {"command": "find Assets/Scripts -name '*.cs'"}),
    ("Bash", {"command": "tree -I HeldOut"}),
    ("Bash", {"command": "ls -R Assets/Scripts"}),
    ("Bash", {"command": "ls -R -I HeldOut Assets"}),
    ("Bash", {"command": "tar czf /tmp/a.tgz --exclude=HeldOut Assets"}),
    ("Bash", {"command": "rsync -a --exclude=HeldOut Assets/ /tmp/z/"}),
    ("Bash", {"command": "zip -r /tmp/a.zip Assets -x '*/HeldOut/*'"}),
    ("Bash", {"command": "git archive HEAD Assets/Scripts -o /tmp/a.tar"}),
    ("Bash", {"command": "git archive HEAD -- Assets ':!**/HeldOut/**' -o /tmp/a.tar"}),
    ("Grep", {"pattern": "Assert", "path": "Assets/Scripts"}),
    ("Grep", {"pattern": "Assert", "glob": "!**/HeldOut/**"}),
    ("Grep", {"pattern": "Assert", "glob": "Assets/Scripts/**/*.cs"}),
    ("Grep", {"pattern": "Assert", "glob": "*.md"}),
    ("Glob", {"pattern": "Assets/Scripts/**/*.cs"}),
    ("Glob", {"pattern": "*.cs", "path": "Assets/Scripts"}),
    ("Glob", {"pattern": "*.md"}),
])
def test_explicit_exclusion_or_a_narrower_path_is_accepted(app, proj, name, inp):
    assert not refused(app, name, inp, cwd=proj)


@pytest.mark.parametrize("cmd", [
    "grep -rn Player Assets/Scripts", "rg Player Assets/Scripts", "git grep Player -- Assets/Scripts",
    "cp -r Assets/Scripts /tmp/s", "cp Assets/Scripts/Player.cs Assets/Scripts/Enemy.cs", "cp x.cs Assets/",
    "mv x.cs Assets/Scripts/", "tar xzf a.tgz -C Assets", "tar czf /tmp/a.tgz Assets/Scripts", "zip -r a.zip Assets/Scripts",
    "ls Assets", "ls -R Assets/Tests/EditMode", "ln -s Assets/Scripts s", "find Assets/Tests/EditMode -name '*.cs'",
    "git status --short", "git diff", "git log --oneline", "git diff --stat -- Assets/Scripts", "grep -n Assert Assets/Scripts/Player.cs",
    "grep Assert file.txt", "grep -r Assert $DIR/Assets/Scripts", "cat Assets/Scripts/$F", "echo $X Assets/Scripts",
    "python3 -c \"print('hello', 1.5)\"", "python3 -c \"print(open('Assets/Scripts/Player.cs').read())\"",
    "bash -c 'ls Assets/Scripts'", "python3 -m pytest tests", "git clone https://example.com/r.git /tmp/r",
])
def test_normal_unity_work_stays_quiet_with_held_out_present(app, proj, cmd):
    assert not refused(app, "Bash", {"command": cmd}, cwd=proj)


def test_projects_without_held_out_files_are_not_affected(tmp_path):
    p = (tmp_path / "plain").resolve()
    (p / "Assets" / "Scripts").mkdir(parents=True)
    (p / "Assets" / "Scripts" / "A.cs").write_text("x", encoding="utf-8")
    a = make_app(p)
    for cmd in ("grep -rn Assert Assets", "rg Assert", "cp -r Assets /tmp/x", "git grep X", "find . -name '*.cs'",
                "tar czf /tmp/a.tgz Assets", "git bundle create /tmp/b --all", "cat Assets/Tests/$(echo Held)Out/S.cs"):
        assert not refused(a, "Bash", {"command": cmd}, cwd=p), cmd
    assert not refused(a, "Grep", {"pattern": "x"}, cwd=p)
    assert not refused(a, "Glob", {"pattern": "**/*.cs"}, cwd=p)


def test_refusal_text_tells_the_agent_how_to_exclude(app, proj):
    why = held_out.pre_tool_reason(app, "s1", "Bash", {"command": "grep -rn Assert Assets"}, proj)
    assert why and "--exclude-dir" in why and "HeldOut" in why and "narrower" in why


def test_a_custom_glob_is_found_by_the_tree_walk(proj):
    (proj / "Assets" / "Scripts" / "Secret.cs").write_text("x", encoding="utf-8")
    a = make_app(proj, held_out_globs=["**/Secret.cs"])
    assert refused(a, "Bash", {"command": "grep -rn x Assets/Scripts"}, cwd=proj)
    assert not refused(a, "Bash", {"command": "grep -rn x Assets/Tests"}, cwd=proj)


def test_exclusions_are_case_sensitive_like_the_tools(app, proj):
    assert refused(app, "Bash", {"command": "grep -rn --exclude-dir=heldout Assert Assets"}, cwd=proj)
    assert refused(app, "Bash", {"command": "grep -rn --exclude-dir=Other Assert Assets"}, cwd=proj)
    assert not refused(app, "Bash", {"command": "grep -rn --exclude-dir=HeldOut Assert Assets"}, cwd=proj)


def test_an_exclusion_does_not_excuse_naming_the_folder(app, proj):
    assert refused(app, "Bash", {"command": "grep -rn --exclude-dir=HeldOut Assert Assets/Tests/HeldOut"}, cwd=proj)
    assert refused(app, "Bash", {"command": "rg -g '!HeldOut' Assert Assets/Tests/HeldOut"}, cwd=proj)
