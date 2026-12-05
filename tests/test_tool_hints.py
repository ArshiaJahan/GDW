"""tool_hints: mid-turn skill hints and steering raw Unity commands to unity.sh."""
from pathlib import Path

import pytest

from gamedevworkstation import skills as sk
from gamedevworkstation.features import tool_hints as th

UNITY = "/Applications/Unity/Hub/Editor/6000.3.21f1/Unity.app/Contents/MacOS/Unity"


@pytest.fixture
def sh(tmp_path):
    p = tmp_path / "unity.sh"
    p.write_text("#!/bin/sh\n")
    return str(p)


def adv(cmd, sh, proj="/proj"):
    return th.unity_command_advice(cmd, proj, sh)


def test_hint_rules_name_real_skills():
    names = {s["name"] for s in sk.list_skills()}
    for _, _, _, skills, _ in th.HINT_RULES:
        assert set(skills) <= names


def test_hint_once_per_skill_and_respects_loaded():
    st = {"loaded": [], "hinted": set()}
    cmd = {"command": f"{UNITY} -batchmode -runTests -testPlatform PlayMode"}
    h1 = th.skill_hint(st, "Bash", cmd)
    assert "headless-ops" in h1 and "read_skill('headless-ops')" in h1
    h2 = th.skill_hint(st, "Bash", cmd)
    assert "play-verify" in h2
    assert th.skill_hint(st, "Bash", cmd) is None
    st2 = {"loaded": ["headless-ops", "play-verify"], "hinted": set()}
    assert th.skill_hint(st2, "Bash", cmd) is None


def test_hint_skips_unavailable_skills():
    st = {"loaded": [], "hinted": set(), "available": {"play-verify"}}
    assert "play-verify" in th.skill_hint(st, "Bash", {"command": "x -runTests"})


@pytest.mark.parametrize("tool,inp,skill", [
    ("Edit", {"file_path": "Assets/Scripts/Game.asmdef", "new_string": "{}"}, "compile-fix-loop"),
    ("Write", {"file_path": "Assets/Player.cs", "content": "var rb = GetComponent<Rigidbody2D>();"}, "physics-doctor"),
    ("Edit", {"file_path": "Assets/Save.cs", "new_string": "PlayerPrefs.SetInt(k, 1);"}, "save-safety"),
    ("Bash", {"command": "python run_comfyui_batch.py --n 20"}, "asset-pipeline"),
    ("Edit", {"file_path": "Assets/Scenes/Main.unity", "new_string": "m_Name: A"}, "scene-prefab-safety"),
    ("Bash", {"command": "skills/headless-ops/scripts/unity.sh compile"}, "compile-fix-loop"),
])
def test_hint_signals(tool, inp, skill):
    h = th.skill_hint({"loaded": [], "hinted": set()}, tool, inp)
    assert h and f"read_skill('{skill}')" in h


def test_no_hint_for_plain_tools():
    st = {"loaded": [], "hinted": set()}
    assert th.skill_hint(st, "Read", {"file_path": "a.unity"}) is None
    assert th.skill_hint(st, "Bash", {"command": "ls"}) is None
    assert th.skill_hint(st, "Edit", {"file_path": "a.md", "new_string": "hi"}) is None


def test_non_unity_commands_allowed(sh):
    for c in ["ls -la", "git status", "grep Unity.app/Contents/MacOS/Unity notes.txt",
              "echo Unity -batchmode", f"{sh} test editmode", ""]:
        assert adv(c, sh) == {"decision": "allow", "reason": "", "rewrite": None}


def test_editmode_tests_rewritten(sh):
    r = adv(f"{UNITY} -batchmode -nographics -projectPath /proj -runTests -testPlatform EditMode "
            f"-testFilter Foo.Bar -testResults /tmp/r.xml -logFile /tmp/l.log", sh)
    assert r["decision"] == "deny"
    assert r["rewrite"] == f"{sh} --project /proj --log /tmp/l.log test editmode --filter Foo.Bar --results /tmp/r.xml"
    assert r["rewrite"] in r["reason"] and "3 minutes" in r["reason"]


def test_playmode_default_platform_and_wrappers(sh):
    r = adv(f"cd /proj && nohup timeout 600 {UNITY} -batchmode -runTests -testPlatform playmode | tee out.txt", sh)
    assert r["decision"] == "deny" and "test playmode" in r["rewrite"]
    r = adv(f"FOO=1 {UNITY} -batchmode -runTests -testCategory Fast -assemblyNames A", sh)
    assert "test editmode --category Fast --assembly A" in r["rewrite"]


def test_execute_method_and_compile(sh):
    r = adv(f"{UNITY} -batchmode -quit -projectPath /proj -executeMethod My.Tool.Run -foo bar", sh)
    assert r["rewrite"].endswith("exec My.Tool.Run -foo bar") and "--no-quit" not in r["rewrite"]
    r = adv(f"{UNITY} -batchmode -projectPath /proj -executeMethod Harness.Assets.XBatch", sh)
    assert r["rewrite"].endswith("exec Harness.Assets.XBatch --no-quit")
    r = adv(f"{UNITY} -batchmode -quit -projectPath /proj", sh)
    assert r["rewrite"].endswith("compile")


def test_unmappable_allows_with_timeout_tip(sh):
    r = adv(f"{UNITY} -batchmode -quit -createProject /tmp/new", sh)
    assert r["decision"] == "allow" and "--timeout" in r["reason"] and r["rewrite"] is None
    r = adv(f"{UNITY} -batchmode -runTests -testPlatform iOS", sh)
    assert r["decision"] == "allow" and "--timeout" in r["reason"]


def test_missing_unity_sh_and_other_project(tmp_path, sh):
    r = th.unity_command_advice(f"{UNITY} -batchmode -runTests", "/proj", str(tmp_path / "nope.sh"))
    assert r["decision"] == "allow" and "--timeout" in r["reason"]
    r = adv(f"{UNITY} -batchmode -projectPath /elsewhere -runTests", sh)
    assert r == {"decision": "allow", "reason": "", "rewrite": None}
    assert adv(f"{UNITY} -projectPath /proj", sh)["decision"] == "allow"  # no -batchmode


def test_windows_binary(sh):
    r = adv('"C:\\Program Files\\Unity\\Editor\\Unity.exe" -batchmode -quit', sh)
    assert r["decision"] == "deny"


class _App:
    def __init__(self, **cfg):
        self.config = type("C", (), {"claude_code": cfg})()


def _project(tmp_path):
    (tmp_path / "ProjectSettings").mkdir()
    (tmp_path / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.21f1\n")
    return str(tmp_path)


def test_pre_tool_advice_combines_and_honours_switches(tmp_path):
    folder = _project(tmp_path)
    s = {"id": "s1", "folder": folder, "settings": {"loaded_skills": []}}
    th.reset_turn("s1")
    cmd = {"command": f"{UNITY} -batchmode -quit -projectPath {folder}"}
    r = th.pre_tool_advice(_App(), s, "Bash", cmd)
    assert r["decision"] == "deny" and "unity.sh" in r["rewrite"]
    r = th.pre_tool_advice(_App(unity_steering=False), s, "Bash", cmd)
    assert r["decision"] == "allow" and r["reason"] == ""
    r = th.pre_tool_advice(_App(), s, "Edit", {"file_path": "A.asmdef"})
    assert r["decision"] == "allow" and "compile-fix-loop" in r["additional_context"]
    assert th.pre_tool_advice(_App(), s, "Edit", {"file_path": "A.asmdef"})["additional_context"] is None
    th.reset_turn("s1")
    assert th.pre_tool_advice(_App(tool_hints=False), s, "Edit", {"file_path": "A.asmdef"})["additional_context"] is None
    th.reset_turn("s1")
    s["settings"]["loaded_skills"] = ["compile-fix-loop"]
    assert th.pre_tool_advice(_App(), s, "Edit", {"file_path": "A.asmdef"})["additional_context"] is None


def test_non_unity_folder_not_steered(tmp_path):
    s = {"id": "s2", "folder": str(tmp_path), "settings": {}}
    r = th.pre_tool_advice(_App(), s, "Bash", {"command": f"{UNITY} -batchmode -quit"})
    assert r["decision"] == "allow"


def test_relative_project_path_uses_session_folder(sh, tmp_path):
    proj = str(tmp_path)
    r = adv(f"{UNITY} -batchmode -runTests -projectPath .", sh, proj)
    assert r["decision"] == "deny"
    r = adv(f"cd {proj} && {UNITY} -batchmode -runTests -projectPath .", sh, "/somewhere/else")
    assert r["decision"] == "allow"  # cd'd out of the session project into another one
    sub = tmp_path / "sub"
    sub.mkdir()
    r = adv(f"cd {sub} && {UNITY} -batchmode -runTests -projectPath ..", sh, proj)
    assert r["decision"] == "deny"
    r = adv(f"cd sub; {UNITY} -batchmode -runTests -projectPath .", sh, proj)
    assert r == {"decision": "allow", "reason": "", "rewrite": None}  # now in another dir


def test_unity_hidden_on_later_line_is_detected(sh, tmp_path):
    r = adv(f"echo hi\n{UNITY} -batchmode -runTests -projectPath .", sh, str(tmp_path))
    assert r["decision"] == "deny"
    r = adv(f'echo "a\nb"\n{UNITY} -batchmode -quit', sh, str(tmp_path))
    assert r["decision"] == "deny"
    assert adv('echo "x\nUnity -batchmode"', sh)["decision"] == "allow"


def test_turn_state_is_bounded_and_forgettable(monkeypatch):
    th._TURN_STATE.clear()
    for i in range(th._MAX_SESSIONS + 20):
        th._turn_state(f"s{i}")
    assert len(th._TURN_STATE) == th._MAX_SESSIONS
    th.forget("s90")
    assert "s90" not in th._TURN_STATE
    t = {"v": 0.0}
    monkeypatch.setattr(th, "_now", lambda: t["v"])
    th._turn_state("old")
    t["v"] = th._STATE_TTL + 1
    th._turn_state("new")
    assert "old" not in th._TURN_STATE


def test_skill_list_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(sk, "list_skills", lambda: calls.append(1) or [{"name": "a"}])
    t = {"v": 1e6}
    monkeypatch.setattr(th, "_now", lambda: t["v"])
    th._SKILLS_CACHE.update(at=-1e18, names=set())
    assert th._available_skills() == {"a"}
    th._available_skills()
    assert len(calls) == 1
    t["v"] += th._SKILLS_TTL + 1
    th._available_skills()
    assert len(calls) == 2
