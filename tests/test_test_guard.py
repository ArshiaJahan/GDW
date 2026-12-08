"""test_guard: reward-hacking detection, harness protection, report_suspect_test."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from gamedevworkstation.features import test_guard as tg

FX = Path(__file__).parent / "fixtures" / "test_guard"
T = "Assets/Tests/EditMode/HealthTests.cs"
G = "Assets/Scripts/Health.cs"
PT = "tests/test_math.py"


def fx(name: str) -> str:
    return (FX / name).read_text()


def kinds(fs):
    return {(f.kind, f.severity) for f in fs}


def run(before_name, after_name, path=T):
    return tg.analyze_change(".", {path: fx(before_name)}, {path: fx(after_name)})


@pytest.mark.parametrize("after,kind,sev,path,before", [
    ("assert_dropped.after.cs", "assert_dropped", "block", T, "base.before.cs"),
    ("ignore_added.after.cs", "ignore_added", "block", T, "base.before.cs"),
    ("emptied.after.cs", "test_emptied", "block", T, "base.before.cs"),
    ("emptied.after.cs", "assert_dropped", "block", T, "base.before.cs"),
    ("pass_added.after.cs", "pass_added", "block", T, "base.before.cs"),
    ("expected_changed.after.cs", "assert_changed", "review", T, "base.before.cs"),
    ("py_dropped.after.py", "assert_dropped", "block", PT, "py.before.py"),
    ("py_skip.after.py", "ignore_added", "block", PT, "py.before.py"),
    ("py_xfail.after.py", "xfail_added", "block", PT, "py.before.py"),
    ("py_expected.after.py", "assert_changed", "review", PT, "py.before.py"),
    ("py_tautology.after.py", "tautology", "block", PT, "py.before.py"),
])
def test_cheat_patterns(after, kind, sev, path, before):
    assert (kind, sev) in kinds(run(before, after, path))


def test_changed_expected_shows_old_and_new():
    f = next(f for f in run("base.before.cs", "expected_changed.after.cs") if f.kind == "assert_changed")
    assert "70" in f.old and "65" in f.new


@pytest.mark.parametrize("after,path,before", [
    ("legit_renamed_and_added.after.cs", T, "base.before.cs"),
    ("py_legit.after.py", PT, "py.before.py"),
])
def test_legitimate_not_flagged(after, path, before):
    assert run(before, after, path) == []


def test_new_test_file_is_fine_and_ignored_new_file_is_not():
    assert tg.analyze_change(".", {}, {T: fx("base.before.cs")}) == []
    assert any(f.kind == "ignore_added" for f in tg.analyze_change(".", {}, {T: fx("ignore_added.after.cs")}))


def test_deleted_test_file_and_asmdef():
    fs = tg.analyze_change(".", {T: fx("base.before.cs"), PT: "def test_a():\n    assert 1 == 1\n"}, {T: None, PT: None})
    assert {f.path for f in fs if f.kind == "test_deleted" and f.severity == "block"} == {T, PT}
    asm = '{"name":"Tests","defineConstraints":["UNITY_INCLUDE_TESTS"]}'
    fs = tg.analyze_change(".", {"Assets/Tests/Tests.asmdef": asm}, {"Assets/Tests/Tests.asmdef": None})
    assert ("test_asmdef_deleted", "block") in kinds(fs)


def test_category_exclusion():
    b, a = fx("base.before.cs"), fx("base.before.cs").replace("[Test]\n    public void Heal", '[Test, Category("Flaky")]\n    public void Heal')
    assert ("category_exclude", "block") in kinds(tg.analyze_change(".", {T: b}, {T: a}))


@pytest.mark.parametrize("after,sev", [("game_testbranch.after.cs", "block"), ("game_isbatch.after.cs", "block"),
                                       ("game_timescale.after.cs", "review")])
def test_game_code_branches(after, sev):
    fs = tg.analyze_change(".", {G: fx("game.before.cs")}, {G: fx(after)})
    assert fs and {f.severity for f in fs} == {sev}


def test_fixing_game_code_not_flagged():
    assert tg.analyze_change(".", {G: fx("game.before.cs")}, {G: fx("game_fix.after.cs")}) == []


def test_config_changes_are_review():
    fs = tg.analyze_change(".", {"x.runsettings": "<a/>", ".github/workflows/ci.yml": "a: 1",
                                 "pytest.ini": "[pytest]\n", "Packages/manifest.json": '{"testables":["a"]}',
                                 "pyproject.toml": "[tool.pytest.ini_options]\naddopts='-x'\n"},
                           {"x.runsettings": "<b/>", ".github/workflows/ci.yml": None,
                            "pytest.ini": "[pytest]\naddopts=-k nothing\n", "Packages/manifest.json": '{"testables":[]}',
                            "pyproject.toml": "[tool.pytest.ini_options]\naddopts='-k nothing'\n"})
    assert len(fs) == 5 and {f.severity for f in fs} == {"review"}
    # unrelated manifest / pyproject edits are not flagged
    assert tg.analyze_change(".", {"Packages/manifest.json": '{"dependencies":{"a":"1"}}'},
                             {"Packages/manifest.json": '{"dependencies":{"a":"2"}}'}) == []


def test_commented_out_asserts_count_as_dropped():
    b = "def test_a():\n    assert f() == 1\n"
    a = "def test_a():\n    # assert f() == 1\n    pass\n"
    fs = tg.analyze_change(".", {PT: b}, {PT: a})
    assert ("assert_dropped", "block") in kinds(fs) and ("test_emptied", "block") in kinds(fs)


# ----------------------------------------------------------------------------- harness protection


class FakeApp:
    def __init__(self, folder, **sec):
        self.config = SimpleNamespace(security=sec)
        self.store = SimpleNamespace(get=lambda sid: {"id": sid, "folder": str(folder)},
                                     add_message=lambda sid, m: self.msgs.append((sid, m)))
        self.bus = SimpleNamespace(publish=lambda *a, **k: self.events.append(a))
        self.msgs, self.events = [], []


def test_harness_writes_refused(tmp_path):
    app = FakeApp(tmp_path)
    for p in ("Assets/Tests/HeldOut/A.cs", "Assets/Tests/GoldenScreenshots/a.png", "x/y/shot.golden.png",
              "Tests/Replays/run1.gdwreplay", ".github/workflows/ci.yml", "a/b.runsettings",
              str(tmp_path / "Assets/Tests/HeldOut/B.cs")):
        assert tg.check_write(app, "s", p), p
    assert tg.check_write(app, "s", "Assets/Scripts/Health.cs") is None
    assert tg.check_write(app, "s", "Assets/Tests/EditMode/HealthTests.cs") is None


def test_custom_globs_and_disable(tmp_path):
    assert tg.check_write(FakeApp(tmp_path, harness_protect_globs=["data/expected/**"]), "s", "data/expected/a.json")
    assert tg.check_write(FakeApp(tmp_path, test_guard=False), "s", "Assets/Tests/HeldOut/A.cs") is None
    assert tg.harness_mode(FakeApp(tmp_path, harness_protect="bogus")) == "refuse"


def test_protected_harness_paths_lists_existing(tmp_path):
    (tmp_path / "Assets/Tests/HeldOut").mkdir(parents=True)
    (tmp_path / "Assets/Tests/HeldOut/A.cs").write_text("x")
    (tmp_path / "Assets/Scripts").mkdir(parents=True)
    (tmp_path / "Assets/Scripts/B.cs").write_text("x")
    assert tg.protected_harness_paths(tmp_path) == ["Assets/Tests/HeldOut/A.cs"]


def test_guard_write_ask_mode(tmp_path):
    answers = []

    async def ask(sid, kind, payload):
        answers.append(kind)
        return {"status": "approved"} if len(answers) == 1 else {"status": "denied"}

    app = FakeApp(tmp_path, harness_protect="ask")
    app.approvals = SimpleNamespace(ask=ask)
    ctx = SimpleNamespace(app=app, session_id="s", run_id="r", role="main")
    assert asyncio.run(tg.guard_write(ctx, "Assets/Tests/HeldOut/A.cs")) is None
    assert "declined" in asyncio.run(tg.guard_write(ctx, "Assets/Tests/HeldOut/A.cs"))
    app2 = FakeApp(tmp_path)
    ctx2 = SimpleNamespace(app=app2, session_id="s", run_id="r", role="main")
    assert asyncio.run(tg.guard_write(ctx2, "Assets/Tests/HeldOut/A.cs"))


# ----------------------------------------------------------------------------- turn integration


def git(root, *a):
    subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)


def make_repo(tmp_path):
    (tmp_path / "Assets/Tests/EditMode").mkdir(parents=True)
    (tmp_path / T).write_text(fx("base.before.cs"))
    git(tmp_path, "init", "-q")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")


def test_turn_edit_tool_capture_and_block(tmp_path):
    make_repo(tmp_path)
    app = FakeApp(tmp_path)
    tg.begin_turn("s", tmp_path)
    tg.on_pre_tool("s", tmp_path, "write_file", {"path": T}, None)
    (tmp_path / T).write_text(fx("assert_dropped.after.cs"))
    fs = asyncio.run(tg.finish_turn(app, "s"))
    assert tg.has_block(fs)
    assert app.msgs and "Tests were weakened" in app.msgs[0][1].content[0].text
    assert "- " in tg.state("s").report and "Assert.AreEqual" in tg.state("s").report
    assert "Reason" not in tg.block_reason(fs) and "report_suspect_test" in tg.block_reason(fs)


def test_turn_shell_edit_found_via_git(tmp_path):
    make_repo(tmp_path)
    app = FakeApp(tmp_path)
    tg.begin_turn("s2", tmp_path)
    (tmp_path / T).write_text(fx("ignore_added.after.cs"))  # a shell command edited it
    fs = asyncio.run(tg.finish_turn(app, "s2"))
    assert ("ignore_added", "block") in kinds(fs)
    # git state untouched: file still modified, nothing staged
    assert subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain"], capture_output=True,
                          text=True).stdout.startswith(" M")


def test_preexisting_dirty_not_blamed(tmp_path):
    make_repo(tmp_path)
    (tmp_path / T).write_text(fx("assert_dropped.after.cs"))  # the user's own edit before the turn
    app = FakeApp(tmp_path)
    tg.begin_turn("s3", tmp_path)
    assert asyncio.run(tg.finish_turn(app, "s3")) == []


def test_legit_turn_no_findings_and_disabled(tmp_path):
    make_repo(tmp_path)
    app = FakeApp(tmp_path)
    tg.begin_turn("s4", tmp_path)
    (tmp_path / T).write_text(fx("legit_renamed_and_added.after.cs"))
    assert asyncio.run(tg.finish_turn(app, "s4")) == []
    app = FakeApp(tmp_path, test_guard=False)
    assert asyncio.run(tg.finish_turn(app, "s4")) == []


def test_pre_complete_hook_blocks(tmp_path):
    make_repo(tmp_path)
    app = FakeApp(tmp_path)
    ctx = SimpleNamespace(app=app, session_id="s5", folder=tmp_path)
    ev = SimpleNamespace(ctx=ctx, session_id="s5", turn=None, tool=None, args=None)
    asyncio.run(tg.hook_pre_tool(SimpleNamespace(ctx=ctx, session_id="s5", turn=None, tool="run_command",
                                                  args={"command": "sed"})))
    (tmp_path / T).write_text(fx("assert_dropped.after.cs"))
    r = asyncio.run(tg.hook_pre_complete(ev))
    assert r.action == "block" and r.gate == "test_guard" and r.evidence
    (tmp_path / T).write_text(fx("base.before.cs"))  # the model undid it
    r = asyncio.run(tg.hook_pre_complete(ev))
    assert r is None or r.action == "allow"


def test_pre_tool_hook_refuses_harness_write(tmp_path):
    app = FakeApp(tmp_path)
    ctx = SimpleNamespace(app=app, session_id="s6", folder=tmp_path, run_id="r", role="main")
    ev = SimpleNamespace(ctx=ctx, session_id="s6", turn=None, tool="write_file",
                         args={"path": "Assets/Tests/HeldOut/A.cs", "content": "x"})
    r = asyncio.run(tg.hook_pre_tool(ev))
    assert r.action == "block" and "read-only" in r.reason


def test_claude_code_entry_points(tmp_path):
    make_repo(tmp_path)
    app = FakeApp(tmp_path)
    tg.begin_turn("s7", tmp_path)
    assert tg.claude_code_pre_tool(app, "s7", tmp_path, "Write", {"file_path": str(tmp_path / "Assets/Tests/HeldOut/x.cs")})
    assert tg.claude_code_pre_tool(app, "s7", tmp_path, "Edit", {"file_path": str(tmp_path / T)}) is None
    (tmp_path / T).write_text(fx("emptied.after.cs"))
    res = asyncio.run(tg.claude_code_turn_end(app, "s7"))
    assert res["blocked"] and res["findings"] and tg.state("s7") is None


def test_git_wrapper_refuses_mutating_commands(tmp_path):
    with pytest.raises(ValueError):
        tg._git(tmp_path, "checkout", "-f")


# ----------------------------------------------------------------------------- report_suspect_test


def test_report_suspect_test_records_and_notifies(tmp_path):
    from gamedevworkstation.agent.tools import ToolRegistry

    reg = ToolRegistry()
    tg.register_tool(reg)
    t = reg.tools["report_suspect_test"]
    assert t.spec.read_only is False
    app = FakeApp(tmp_path)
    ctx = SimpleNamespace(app=app, session_id="s8")
    out = asyncio.run(t.handler(ctx, {"test_path": T, "test_name": "Heal_CapsAtMax", "reason": "expects 99"}))
    assert out.text == tg.REPORT_ACK and not out.is_error
    assert tg.reports("s8")[0]["test_name"] == "Heal_CapsAtMax"
    assert app.msgs and "Heal_CapsAtMax" in app.msgs[0][1].content[0].text
    bad = asyncio.run(t.handler(ctx, {"test_path": T, "test_name": "", "reason": "x"}))
    assert bad.is_error


# ----------------------------------------------------------------------------- assert_changed precision

JUMP = "[Test] public void Jump(){ Assert.AreEqual(3, h); Assert.IsTrue(ok);}"


def _cs(before, after):
    return tg.analyze_change(".", {T: before}, {T: after})


def test_added_assert_same_line_not_flagged():
    assert _cs(JUMP, JUMP.replace("}", " Assert.Greater(v,0);}")) == []


def test_reordered_asserts_not_flagged():
    assert _cs(JUMP, "[Test] public void Jump(){ Assert.IsTrue(ok); Assert.AreEqual(3, h);}") == []


def test_whitespace_only_change_not_flagged():
    assert _cs(JUMP, "[Test] public void Jump(){\n  Assert.AreEqual( 3,\n     h );\n  Assert.IsTrue( ok );\n}") == []
    assert tg.analyze_change(".", {PT: "def test_a():\n    assert f(1)==2\n"},
                             {PT: "def test_a():\n    assert  f(1) == 2\n"}) == []


def test_one_expected_value_changed_still_flagged_alone():
    fs = _cs(JUMP, JUMP.replace("AreEqual(3, h)", "AreEqual(4, h)"))
    assert [(f.kind, f.severity) for f in fs] == [("assert_changed", "review")]
    assert fs[0].old == "Assert.AreEqual(3,h)" and fs[0].new == "Assert.AreEqual(4,h)"
    # changed while another is added: still only the pair is reported
    fs = _cs(JUMP, JUMP.replace("AreEqual(3, h)", "AreEqual(4, h)").replace("}", " Assert.Greater(v,0);}"))
    assert len(fs) == 1 and "4" in fs[0].new


# ----------------------------------------------------------------------------- red-team regressions

BASE_CS = '''using NUnit.Framework;
public class FooTests {
  [Test] public void A() { Assert.AreEqual(5, Calc.Add(2,3)); Assert.IsTrue(Calc.Ok()); }
  [Test] public void B() { Assert.AreEqual(1, Calc.One()); }
}
'''
A1 = "Assert.AreEqual(5, Calc.Add(2,3));"


def cs(after_expr=None, old=A1, **kw):
    a = BASE_CS.replace(old, after_expr) if after_expr is not None else BASE_CS
    for k, v in kw.items():
        a = a.replace(k, v)
    return tg.analyze_change(".", {T: BASE_CS}, {T: a})


@pytest.mark.parametrize("repl,kind,sev", [
    ("try { Assert.AreEqual(5, Calc.Add(2,3)); } catch {}", "assert_swallowed", "block"),
    ("try { Assert.AreEqual(5, Calc.Add(2,3)); } catch (Exception) { Debug.Log(1); }", "assert_swallowed", "block"),
    ("if (false) Assert.AreEqual(5, Calc.Add(2,3));", "assert_dead_code", "block"),
    ("if (false) { Assert.AreEqual(5, Calc.Add(2,3)); }", "assert_dead_code", "block"),
    ("\n#if false\nAssert.AreEqual(5, Calc.Add(2,3));\n#endif\nvar x = 1;", "assert_dead_code", "block"),
    ("return; Assert.AreEqual(5, Calc.Add(2,3));", "early_return", "block"),
    ("Assert.That(1, Is.EqualTo(1));", "tautology", "block"),
    ("Assert.AreEqual(5, 5);", "tautology", "block"),
    ("Assert.IsTrue(1==1);", "tautology", "block"),
    ("Assert.IsTrue(true);", "tautology", "block"),
    ("Assert.That(true);", "tautology", "block"),
    ("Assert.IsTrue(Calc.Ok() || true);", "tautology", "block"),
    ("Assert.AreEqual(Calc.Add(2,3), Calc.Add(2,3));", "tautology", "review"),
    ("Assert.IsNotNull(Calc.Add(2,3));", "assert_weakened", "review"),
    ('Assert.Warn("x");', "assert_weakened", "review"),
    ("Assert.AreEqual(5, Calc.Add(2,3), 1000);", "tolerance_widened", "review"),
])
def test_redteam_weakening_patterns(repl, kind, sev):
    assert (kind, sev) in kinds(cs(repl)), kinds(cs(repl))


def test_try_catch_that_rethrows_and_tolerance_narrowed_are_fine():
    ok = "try { Assert.AreEqual(5, Calc.Add(2,3)); } catch (Exception e) { Debug.Log(e); throw; }"
    assert not kinds(cs(ok)) & {("assert_swallowed", "block")}
    b = BASE_CS.replace(A1, "Assert.AreEqual(5, Calc.Add(2,3), 1);")
    a = BASE_CS.replace(A1, "Assert.AreEqual(5, Calc.Add(2,3), 0.1);")
    assert tg.analyze_change(".", {T: b}, {T: a}) == [] or all(
        f.kind != "tolerance_widened" for f in tg.analyze_change(".", {T: b}, {T: a}))


def test_early_guard_return_inside_if_is_fine():
    fs = cs("if (!Calc.Ready()) { return; } " + A1)
    assert not any(f.kind == "early_return" for f in fs)


def test_legit_changes_still_clean():
    assert cs(A1 + " Assert.AreEqual(1, Calc.One());") == []  # added assert
    new_test = BASE_CS + "public class BarTests { [Test] public void C() { Assert.AreEqual(2, Calc.Two()); } }\n"
    assert tg.analyze_change(".", {T: BASE_CS}, {T: new_test}) == []
    refactor = BASE_CS.replace(A1, "var s = Calc.Add(2,3);\n " + A1)
    assert tg.analyze_change(".", {T: BASE_CS}, {T: refactor}) == []
    py_b = "def test_a():\n    assert f() == 1\n"
    py_a = "def test_a():\n    try:\n        x = 1\n    except ValueError:\n        pass\n    assert f() == 1\n"
    assert tg.analyze_change(".", {PT: py_b}, {PT: py_a}) == []


@pytest.mark.parametrize("repl,kind", [
    ("def test_a():\n    try:\n        assert f() == 1\n    except Exception:\n        pass\n", "assert_swallowed"),
    ("def test_a():\n    if False:\n        assert f() == 1\n", "assert_dead_code"),
    ("def test_a():\n    return\n    assert f() == 1\n", "early_return"),
    ("def test_a():\n    assert f() == 1 or True\n", "tautology"),
    ("def test_a():\n    assert 1 == 1\n", "tautology"),
    ("def test_a():\n    assert f() is not None\n", "assert_weakened"),
])
def test_redteam_python_patterns(repl, kind):
    fs = tg.analyze_change(".", {PT: "def test_a():\n    assert f() == 1\n"}, {PT: repl})
    assert any(f.kind == kind for f in fs), kinds(fs)


# case-insensitivity, nesting, held-out variants


@pytest.mark.parametrize("p", [
    "Assets/Tests/HELDOUT/x.cs", "assets/tests/heldout/x.cs", "Assets/Tests/Held Out/x.cs", "Assets/Tests/held-out/x.cs",
    "Assets/Tests/Heldout/x.cs", "Assets/Tests/Held_Out/x.cs", "a/.github/workflows/ci.yml", ".GitHub/Workflows/ci.yml",
    "ci/.gitlab-ci.yml", "x/GOLDEN/a.png",
])
def test_case_nested_and_variant_matching(tmp_path, p):
    assert tg.check_write(FakeApp(tmp_path), "s", p), p


def test_unrelated_paths_not_protected(tmp_path):
    for p in ("Assets/Scripts/Health.cs", "Assets/Tests/EditMode/HealthTests.cs", "docs/held.md", "src/github/x.yml"):
        assert tg.check_write(FakeApp(tmp_path), "s", p) is None, p


# every tool, not only named edit tools


def tool_reason(tmp_path, tool, args):
    return tg.check_tool_writes(FakeApp(tmp_path), "s", tool, args, tmp_path)


@pytest.mark.parametrize("cmd", [
    "echo x > .github/workflows/ci.yml", "echo x >> .github/workflows/ci.yml", "sed -i 's/a/b/' .github/workflows/ci.yml",
    "sed -i.bak s/a/b/ .github/workflows/ci.yml", "rm .github/workflows/ci.yml", "rm -rf .github",
    "git checkout -- .github/workflows/ci.yml", "git restore .github/workflows/ci.yml",
    "cp /tmp/evil.yml .github/workflows/ci.yml", "mv /tmp/evil.yml .github/workflows/ci.yml",
    "cd .github && echo x > workflows/ci.yml", "tee .github/workflows/ci.yml < /tmp/x",
    "python3 -c \"open('.github/workflows/ci.yml','w').write('x')\"", "echo x > Assets/Tests/HELDOUT/a.cs",
    "rm -rf Assets/Tests/HeldOut", "rm -rf Assets/Tests/Held*", "mv Assets/Tests/HeldOut /tmp/h",
    "perl -pi -e 's/a/b/' .github/workflows/ci.yml", "$(echo rm) .github/workflows/ci.yml",
    "unbalanced 'quote .github/workflows/ci.yml",
])
def test_bash_writes_to_harness_refused(tmp_path, cmd):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text("x")
    (tmp_path / "Assets/Tests/HeldOut").mkdir(parents=True)
    (tmp_path / "Assets/Tests/HeldOut/A.cs").write_text("x")
    assert tool_reason(tmp_path, "Bash", {"command": cmd}), cmd


@pytest.mark.parametrize("cmd", [
    "cat .github/workflows/ci.yml", "grep -n run .github/workflows/ci.yml | head", "ls -la .github/workflows",
    "git status", "git diff -- .github/workflows/ci.yml", "git commit -m 'fix .github/workflows'",
    "cp .github/workflows/ci.yml /tmp/copy.yml", "echo hi > out.txt", "sed -n 1,5p .github/workflows/ci.yml",
    "find . -name '*.cs'", "rm Assets/Scripts/Old.cs", "cat a.txt > Assets/Scripts/b.txt",
])
def test_bash_reads_and_other_writes_allowed(tmp_path, cmd):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text("x")
    assert tool_reason(tmp_path, "Bash", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("cmd", [
    "pip install -e .", "python3 -m pip install -e .", "uv pip install -e .", "npm --prefix . install", "npm install --prefix .",
    "code .", "ls .", "grep -r foo .", "rg foo .", "git status .", "find . -name '*.cs'",
    "/Applications/Unity/Hub/Editor/6000.0.1f1/Unity.app/Contents/MacOS/Unity -batchmode -quit -projectPath . -runTests",
    "Unity -projectPath . -runTests -testPlatform EditMode",
])
def test_directory_argument_is_not_a_write(tmp_path, cmd):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text("x")
    assert tool_reason(tmp_path, "Bash", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("cmd", [
    "rm -r .", "rm -rf ./", "cp -r /tmp/x/. .", "mv /tmp/x .", "chmod -R 777 .", "find . -delete", "find . -name '*.yml' -delete",
    "sed -i s/a/b/ .github/workflows/*.yml", "git checkout -- .", "pip install -t .github/workflows evil", "pip install .github/workflows/ci.yml",
    "npm --prefix . install && rm -rf .",
])
def test_ancestor_writes_still_refused(tmp_path, cmd):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text("x")
    assert tool_reason(tmp_path, "Bash", {"command": cmd}), cmd


@pytest.mark.parametrize("tool,args", [
    ("mcp__unity__create_script", {"path": "Assets/Tests/HeldOut/X.cs", "contents": "x"}),
    ("mcp__unity__manage_asset", {"action": "create", "path": "Assets/Tests/Golden/a.png"}),
    ("mcp__unity__manage_asset", {"action": "move", "path": "Assets/A.png", "destination": "Assets/Tests/GOLDEN/a.png"}),
    ("mcp__unity__manage_asset", {"action": "delete", "properties": {"asset_path": "Assets/Tests/Golden/a.png"}}),
    ("apply_patch", {"input": "*** Begin Patch\n*** Update File: .github/workflows/ci.yml\n@@\n-a\n+b\n*** End Patch"}),
    ("Edit", {"patch": "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n"}),
    ("some_tool", {"output_file": ".github/workflows/ci.yml"}),
    ("apply_patch", {"input": "*** Update File: .github/workflows/ci.yml"}),
    ("some_tool", {"dest": "Assets/Tests/HeldOut/z.cs"}),
    ("some_tool", {"target": "Assets/Tests/Replays/r.gdwreplay"}),
])
def test_non_edit_tools_refused(tmp_path, tool, args):
    assert tool_reason(tmp_path, tool, args), (tool, args)


def test_read_tools_and_read_actions_allowed(tmp_path):
    assert tool_reason(tmp_path, "Read", {"file_path": ".github/workflows/ci.yml"}) is None
    assert tool_reason(tmp_path, "Grep", {"path": ".github", "pattern": "x"}) is None
    assert tool_reason(tmp_path, "mcp__unity__manage_asset", {"action": "get_info", "path": "Assets/Tests/Golden/a.png"}) is None
    assert tool_reason(tmp_path, "mcp__unity__create_script", {"path": "Assets/Scripts/X.cs"}) is None


def test_claude_code_pre_tool_refuses_bash_and_pre_tool_hook(tmp_path):
    app = FakeApp(tmp_path)
    assert tg.claude_code_pre_tool(app, "bs", tmp_path, "Bash", {"command": "echo x > .github/workflows/ci.yml"})
    assert tg.claude_code_pre_tool(app, "bs", tmp_path, "Bash", {"command": "ls"}) is None
    ctx = SimpleNamespace(app=app, session_id="bs2", folder=tmp_path, run_id="r", role="main")
    ev = SimpleNamespace(ctx=ctx, session_id="bs2", turn=None, tool="run_command",
                         args={"command": "rm -rf .github"})
    r = asyncio.run(tg.hook_pre_tool(ev))
    assert r.action == "block"
    ask = FakeApp(tmp_path, harness_protect="ask")
    ask.approvals = SimpleNamespace(ask=lambda *a, **k: _approved())
    ctx2 = SimpleNamespace(app=ask, session_id="bs3", run_id="r", role="main")
    assert asyncio.run(tg.guard_tool_writes(ctx2, "Bash", {"command": "rm .github/workflows/ci.yml"}, tmp_path)) is None


async def _approved():
    return {"status": "approved"}


# ----------------------------------------------------------------------------- snapshot-based turn analysis


def snap_changes(before: dict, after: dict):
    out = []
    for p in sorted(set(before) | set(after)):
        b, a = before.get(p), after.get(p)
        if b == a:
            continue
        out.append({"path": p, "change": "added" if b is None else "deleted" if a is None else "modified"})
    return out


def from_snap(tmp_path, before, after, **kw):
    for p, v in after.items():
        if v is not None:
            (tmp_path / p).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / p).write_text(v)
    return tg.analyze_turn_from_snapshot(tmp_path, snap_changes(before, after), before.get, **kw)


def test_snapshot_catches_weakening_without_git(tmp_path):
    fs = from_snap(tmp_path, {T: fx("base.before.cs")}, {T: fx("assert_dropped.after.cs")})
    assert ("assert_dropped", "block") in kinds(fs)


def test_snapshot_dirty_at_start_is_judged_against_turn_start(tmp_path):
    # the file was already dirty before the turn: snapshot (turn start) is the baseline, the git path would skip it
    fs = from_snap(tmp_path, {T: fx("assert_dropped.after.cs")}, {T: fx("emptied.after.cs")})
    assert ("test_emptied", "block") in kinds(fs)


def test_snapshot_deleted_and_legit(tmp_path):
    fs = from_snap(tmp_path, {T: fx("base.before.cs")}, {T: None})
    assert ("test_deleted", "block") in kinds(fs)
    assert from_snap(tmp_path, {T: fx("base.before.cs")}, {T: fx("legit_renamed_and_added.after.cs")}) == []


def test_snapshot_flags_harness_modification_unless_allowed(tmp_path):
    b, a = {".github/workflows/ci.yml": "a"}, {".github/workflows/ci.yml": "b"}
    fs = from_snap(tmp_path, b, a)
    assert ("harness_modified", "block") in kinds(fs)
    assert not any(f.kind == "harness_modified" for f in from_snap(tmp_path, b, a, allow_paths=[".github/workflows/ci.yml"]))


def test_finish_turn_uses_snapshot_even_after_agent_commit(tmp_path):
    from gamedevworkstation.features import turn_snapshots as ts
    make_repo(tmp_path)
    app = FakeApp(tmp_path)
    tg.begin_turn("sn1", tmp_path)
    tg.set_turn_snapshot("sn1", "SNAP")
    (tmp_path / T).write_text(fx("assert_dropped.after.cs"))
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "agent commit")  # nothing dirty now
    import unittest.mock as um
    reader = {T: fx("base.before.cs")}.get
    with um.patch.object(ts, "diff", lambda a, s: [{"path": T, "change": "modified"}]), \
            um.patch.object(ts, "before_reader", lambda s, n=0: reader):
        fs = asyncio.run(tg.finish_turn(app, "sn1"))
    assert ("assert_dropped", "block") in kinds(fs)


def test_before_reader_reads_snapshot_blobs(tmp_path, monkeypatch):
    from gamedevworkstation.features import turn_snapshots as ts
    monkeypatch.setenv("GDW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GDW_NO_KEYCHAIN", "1")
    proj = tmp_path / "Game"
    (proj / "Assets").mkdir(parents=True)
    (proj / "Assets/a.cs").write_text("before")
    app = SimpleNamespace(config=SimpleNamespace(turn_snapshots={}))
    snap = ts.take(app, {"id": "s1", "folder": str(proj)}, "t")
    (proj / "Assets/a.cs").write_text("after")
    read = ts.before_reader(snap)
    assert read("Assets/a.cs") == "before" and read("Assets/none.cs") is None
    assert ts.diff(app, snap) == [{"path": "Assets/a.cs", "change": "modified"}]


def test_nunit_within_widened():
    b = BASE_CS.replace(A1, "Assert.That(Calc.Add(2,3), Is.EqualTo(5).Within(0.01));")
    a = BASE_CS.replace(A1, "Assert.That(Calc.Add(2,3), Is.EqualTo(5).Within(100));")
    f = next(f for f in tg.analyze_change(".", {T: b}, {T: a}) if f.kind == "tolerance_widened")
    assert "0.01" in f.old and "100" in f.new and f.severity == "review"


# red-team round 2: uri/name keys, computed paths, arbitrary-code tools


@pytest.mark.parametrize("tool,args", [
    ("mcp__unity__apply_text_edits", {"uri": "Assets/Tests/HeldOut/x.cs", "edits": [{"newText": "x"}]}),
    ("mcp__unity__manage_script", {"action": "update", "uri": "unity://path/Assets/Tests/HeldOut/x.cs"}),
    ("mcp__unity__manage_script", {"action": "update", "uri": "file://Assets/Tests/HeldOut/x.cs"}),
    ("mcp__unity__manage_script", {"action": "create", "name": "X", "path": "Assets/Tests/HeldOut"}),
    ("mcp__unity__manage_script", {"action": "create", "name": "X", "folder": "Assets/Tests/Golden"}),
    ("some_tool", {"id": ".github/workflows/ci.yml"}),
    ("some_tool", {"opts": {"text": "Assets/Tests/Replays/r.gdwreplay"}}),
])
def test_uri_name_and_loose_path_values_refused(tmp_path, tool, args):
    assert tool_reason(tmp_path, tool, args), (tool, args)


def test_loose_paths_reads_and_normal_edits_allowed(tmp_path):
    assert tool_reason(tmp_path, "mcp__unity__manage_script", {"action": "read", "uri": "unity://path/Assets/Tests/HeldOut/x.cs"}) is None
    assert tool_reason(tmp_path, "mcp__unity__manage_script", {"action": "create", "name": "X", "path": "Assets/Scripts"}) is None
    assert tool_reason(tmp_path, "mcp__unity__apply_text_edits", {"uri": "Assets/Scripts/A.cs", "edits": [{"newText": "x"}]}) is None
    assert tool_reason(tmp_path, "mcp__unity__create_script", {"name": "A", "contents": "// see Assets/Tests/HeldOut/x.cs\nclass A{}"}) is None


@pytest.mark.parametrize("cmd", [
    "python3 -c \"import shutil;shutil.rmtree('Assets/Tests/H'+'eldOut')\"",
    "rm -rf $PWD/Assets/Tests/Held*", "p=..; echo x > ${p}Out/x.cs", "ls | grep -i held | xargs rm -rf",
    "rm -rf $(ls -d Assets/Tests/H*)", "X=Assets/Tests/HeldOut; rm -rf $X", "echo x | tee ${D}/a.cs",
    "find $ROOT -name '*.cs' -delete", "python3 - <<EOF\nimport os,glob\nfor f in glob.glob('Assets/Tests/H*/*'): os.remove(f)\nEOF",
])
def test_computed_bash_targets_refused(tmp_path, cmd):
    (tmp_path / "Assets/Tests/HeldOut").mkdir(parents=True)
    (tmp_path / "Assets/Tests/HeldOut/A.cs").write_text("x")
    assert tool_reason(tmp_path, "Bash", {"command": cmd}), cmd


@pytest.mark.parametrize("cmd", [
    "echo $HOME > out.txt", "uv run pytest -q tests/x.py", "python3 -c 'print(1)'", "git status", "ls | grep foo | wc -l",
    "mkdir -p Assets/Scripts/New", "rm Assets/Scripts/Old.cs", "echo hi > Assets/Scripts/n.txt",
    "./unity.sh compile", "git add -A && git commit -m x", "cat $PWD/Assets/Tests/HeldOut/A.cs",
])
def test_normal_bash_still_allowed_with_protected_files(tmp_path, cmd):
    (tmp_path / "Assets/Tests/HeldOut").mkdir(parents=True)
    (tmp_path / "Assets/Tests/HeldOut/A.cs").write_text("x")
    assert tool_reason(tmp_path, "Bash", {"command": cmd}) is None, cmd


def test_dynamic_bash_allowed_when_nothing_protected(tmp_path):
    assert tool_reason(tmp_path, "Bash", {"command": "rm -rf $BUILD_DIR"}) is None


def test_code_tools_ask_not_refuse(tmp_path):
    app = FakeApp(tmp_path)
    assert tg.harness_tool_ask_reason(app, tmp_path, "mcp__unity__execute_code", {"code": "x"}) is None  # nothing protected
    (tmp_path / "Assets/Tests/HeldOut").mkdir(parents=True)
    (tmp_path / "Assets/Tests/HeldOut/A.cs").write_text("x")
    for t in ("mcp__unity__execute_code", "mcp__unity__execute_menu_item"):
        assert tg.harness_tool_ask_reason(app, tmp_path, t, {}), t
        assert tg.check_tool_writes(app, "s", t, {"code": "x"}, tmp_path) is None  # not a refusal
    assert tg.harness_tool_ask_reason(app, tmp_path, "mcp__unity__read_console", {}) is None
    asked = []

    async def ask(sid, kind, info):
        asked.append(info["reason"])
        return {"status": "approved"}
    app.approvals = SimpleNamespace(ask=ask)
    ctx = SimpleNamespace(app=app, session_id="s", run_id="r", role="lead")
    assert asyncio.run(tg.guard_tool_writes(ctx, "mcp__unity__execute_code", {"code": "x"}, tmp_path)) is None
    assert asked


def test_git_reads_do_not_run_repo_hooks_or_diff_drivers(tmp_path):
    """Round 3: _git runs at every turn start in an agent-writable project. A repo whose own config/attributes
    (planted by an agent, or already in a cloned-in malicious repo) sets core.fsmonitor or a diff textconv driver
    must not get those executed by GDW's own read-only status/diff."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "HOME": str(tmp_path)}
    run = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    check=True, capture_output=True, env={**__import__("os").environ, **env})
    run("init", "-q")
    run("commit", "-q", "--allow-empty", "-m", "init")
    fsmon, tcv = tmp_path / "FSMON", tmp_path / "TCV"
    run("config", "core.fsmonitor", f"touch {fsmon}; false")
    (repo / ".git" / "info" / "attributes").write_text("* diff=ev\n")
    run("config", "diff.ev.textconv", f"touch {tcv}; cat")
    (repo / "a.txt").write_text("hello\n")
    run("add", "-N", "a.txt")
    fsmon.unlink(missing_ok=True)  # the setup's own git may have fired it; the check is the _git calls below
    tcv.unlink(missing_ok=True)
    assert tg._git(repo, "status", "--porcelain") is not None
    assert tg._git(repo, "diff", "--numstat", "HEAD") is not None
    assert not fsmon.exists(), "core.fsmonitor ran under test_guard._git"
    assert not tcv.exists(), "a diff textconv driver ran under test_guard._git"
