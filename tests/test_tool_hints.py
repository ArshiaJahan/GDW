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


# ------------------------------------------------------------------ raw asset moves


@pytest.fixture
def uproj(tmp_path):
    p = tmp_path / "Game"
    (p / "ProjectSettings").mkdir(parents=True)
    (p / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.21f1\n")
    (p / "Assets/B").mkdir(parents=True)
    (p / "Assets/A.prefab").write_text("x")
    (p / "Assets/A.prefab.meta").write_text("guid: " + "a" * 32 + "\n")
    (p / "Assets/Loose.txt").write_text("x")  # no .meta yet
    (p / "docs").mkdir()
    (p / "notes.txt").write_text("n")
    return p


def mv_adv(cmd, proj, sh=None):
    return th.move_advice(cmd, str(proj), sh)


def test_raw_mv_of_asset_is_refused_with_the_alternative(uproj, sh):
    a = mv_adv("mv Assets/A.prefab Assets/B/A.prefab", uproj, sh)
    assert a["decision"] == "deny"
    r = a["reason"]
    assert 'manage_asset(action="move", path="Assets/A.prefab", destination="Assets/B/A.prefab")' in r
    assert "HarnessCli.MoveAsset" in r and "-src Assets/A.prefab -dst Assets/B/A.prefab" in r and "exec" in r


def test_rename_in_place_suggests_rename(uproj, sh):
    a = mv_adv("mv Assets/A.prefab Assets/Z.prefab", uproj, sh)
    assert a["decision"] == "deny" and 'action="rename"' in a["reason"]


def test_mv_into_directory_and_absolute_paths_and_cd(uproj, sh):
    assert 'destination="Assets/B/A.prefab"' in mv_adv("mv Assets/A.prefab Assets/B/", uproj, sh)["reason"]
    assert mv_adv(f"mv {uproj}/Assets/A.prefab {uproj}/Assets/B/", uproj, sh)["decision"] == "deny"
    assert mv_adv("cd Assets && mv A.prefab B/", uproj, sh)["decision"] == "deny"
    assert mv_adv("mv -t Assets/B Assets/A.prefab", uproj, sh)["decision"] == "deny"
    assert mv_adv("bash -c 'mv Assets/A.prefab Assets/B/'", uproj, sh)["decision"] == "deny"
    assert mv_adv("ls && git mv Assets/A.prefab Assets/B/A.prefab", uproj, sh)["decision"] == "deny"
    assert mv_adv("mv Assets/*.prefab Assets/B/", uproj, sh)["decision"] == "deny"


def test_mv_of_meta_refused(uproj):
    a = mv_adv("mv Assets/A.prefab.meta Assets/B/", uproj)
    assert a["decision"] == "deny" and ".meta" in a["reason"]


def test_mv_without_meta_or_outside_assets_allowed(uproj):
    assert mv_adv("mv notes.txt docs/", uproj)["decision"] == "allow"
    assert mv_adv("mv Assets/Loose.txt Assets/B/", uproj)["decision"] == "allow"
    assert mv_adv("mv /tmp/x.png Assets/B/", uproj)["decision"] == "allow"  # import of a new file
    assert mv_adv("mv $F Assets/B/", uproj)["decision"] == "deny"  # unresolvable next to Assets: not guessed
    assert mv_adv("mv $HOME/a.txt /tmp/", uproj)["decision"] == "allow"  # nothing to do with Assets
    assert mv_adv("ls Assets && echo mv Assets/A.prefab x", uproj)["decision"] == "allow"


def test_cp_plus_rm_is_a_manual_move(uproj):
    a = mv_adv("cp Assets/A.prefab Assets/B/A.prefab && rm Assets/A.prefab", uproj)
    assert a["decision"] == "deny" and "manage_asset" in a["reason"]
    assert mv_adv("cp Assets/A.prefab Assets/B/A2.prefab", uproj)["decision"] == "allow"  # a copy alone: no .meta copied
    assert mv_adv("cp Assets/A.prefab.meta Assets/B/", uproj)["decision"] == "deny"  # duplicate GUID
    assert mv_adv("rm Assets/A.prefab.meta", uproj)["decision"] == "deny"
    assert mv_adv("rm Assets/A.prefab Assets/A.prefab.meta", uproj)["decision"] == "deny"  # a delete: use AssetDatabase
    assert mv_adv("rm docs/x", uproj)["decision"] == "allow"


def test_other_project_paths_not_ours(uproj, tmp_path):
    other = tmp_path / "Other"
    (other / "Assets").mkdir(parents=True)
    (other / "Assets/Q.prefab").write_text("x")
    (other / "Assets/Q.prefab.meta").write_text("x")
    assert mv_adv(f"mv {other}/Assets/Q.prefab {other}/Assets/R.prefab", uproj)["decision"] == "allow"


def test_bash_advice_combines_both(uproj, sh):
    assert th.bash_advice("mv Assets/A.prefab Assets/B/", str(uproj), sh)["decision"] == "deny"
    d = th.bash_advice(f"{UNITY} -batchmode -quit -projectPath {uproj}", str(uproj), sh)
    assert d["decision"] == "deny" and d["rewrite"]
    assert th.bash_advice("ls", str(uproj), sh)["decision"] == "allow"


def test_pre_tool_advice_denies_raw_mv_on_unity_projects(uproj, tmp_path):
    app = type("A", (), {"config": type("C", (), {"claude_code": {}})()})()
    sess = {"id": "s1", "folder": str(uproj)}
    out = th.pre_tool_advice(app, sess, "Bash", {"command": "mv Assets/A.prefab Assets/B/A.prefab"})
    assert out["decision"] == "deny" and "manage_asset" in out["reason"]
    off = type("A", (), {"config": type("C", (), {"claude_code": {"unity_steering": False}})()})()
    assert th.pre_tool_advice(off, sess, "Bash", {"command": "mv Assets/A.prefab Assets/B/A.prefab"})["decision"] == "allow"
    plain = {"id": "s2", "folder": str(tmp_path)}
    assert th.pre_tool_advice(app, plain, "Bash", {"command": "mv Assets/A.prefab Assets/B/A.prefab"})["decision"] == "allow"


BYPASSES = [
    "python3 -c \"import shutil; shutil.move('Assets/A.prefab','Assets/B/A.prefab')\"",
    "python3 -c \"import os; os.rename('Assets/A.prefab','Assets/B/A.prefab')\"",
    "python3 - <<'PY'\nimport shutil\nshutil.move('Assets/A.prefab', 'Assets/B/A.prefab')\nPY",
    "node -e \"require('fs').renameSync('Assets/A.prefab','Assets/B/A.prefab')\"",
    "perl -e 'rename(\"Assets/A.prefab\",\"Assets/B/A.prefab\")'",
    "rename 's/A/Z/' Assets/A.prefab",
    "find Assets -name '*.prefab' -exec mv {} Assets/B/ \\;",
    "find Assets -name '*.prefab' -delete",
    "ls Assets/*.prefab | xargs -I{} mv {} Assets/B/",
    "rsync -a --remove-source-files Assets/A.prefab Assets/B/",
    "ditto Assets/A.prefab Assets/B/A.prefab && rm Assets/A.prefab",
    "install Assets/A.prefab Assets/B/A.prefab && rm Assets/A.prefab",
    "tar -C Assets -cf - A.prefab | tar -C Assets/B -xf - && rm Assets/A.prefab",
    "eval 'mv Assets/A.prefab Assets/B/'",
    "eval \"$CMD\" # Assets",
    "sh <<< 'mv Assets/A.prefab Assets/B/'",
    "bash <<EOF\nmv Assets/A.prefab Assets/B/\nEOF",
    "F=Assets/A.prefab; mv $F Assets/B/",
    "mv $(pwd)/Assets/A.prefab Assets/B/",
    "cd Assets && mv $(pwd)/A.prefab B/",
    "ln -s Assets/B link && mv link/../A.prefab link/",
    "rm -rf Assets/B",
    "rm -rf Assets",
    "rm Assets/A.prefab",
    "git rm Assets/A.prefab",
    "git clean -fdx Assets",
    "sed -i '' 's/aaaa/bbbb/' Assets/A.prefab.meta",
    "sed -i 's/aaaa/bbbb/' Assets/*.meta",
    "echo 'guid: 123' > Assets/A.prefab.meta",
    "truncate -s 0 Assets/A.prefab.meta",
    "printf x | tee Assets/A.prefab.meta",
    "cp /tmp/x Assets/A.prefab.meta",
    "find Assets -name '*.meta' -exec sed -i s/a/b/ {} +",
    "python3 -c \"open('Assets/A.prefab.meta','w').write('x')\"",
]
FALSE_POSITIVES = [
    "cat Assets/A.prefab",
    "grep -rn 'guid' Assets/ --include=*.meta",
    "ls -la Assets/B && head -3 Assets/A.prefab.meta",
    "mkdir -p Assets/NewDir/Sub",
    "git status Assets",
    "git diff -- Assets/A.prefab.meta",
    "git checkout -- Assets/A.prefab.meta",
    "find Assets -name '*.prefab'",
    "find Assets -name '*.cs' -exec grep -l Foo {} +",
    "mv notes.txt docs/",
    "rm docs/x",
    "mv /tmp/x.png Assets/B/",
    "cp Assets/A.prefab Assets/B/A2.prefab",
    "touch Assets/B/New.cs",
    "echo hello > Assets/B/New.cs",
    "python3 -c \"print(open('Assets/A.prefab').read())\"",
    "sed -i 's/a/b/' Assets/B/New.cs",
    "mv $HOME/old.log /tmp/",
]


@pytest.mark.parametrize("cmd", BYPASSES)
def test_redteam_bypasses_denied(uproj, cmd):
    (uproj / "Assets/B/New.cs").write_text("x")
    (uproj / "Assets/B.meta").write_text("guid: " + "b" * 32 + "\n")
    a = mv_adv(cmd, uproj)
    assert a["decision"] == "deny", cmd
    assert "AssetDatabase" in a["reason"] or ".meta" in a["reason"]


@pytest.mark.parametrize("cmd", FALSE_POSITIVES)
def test_normal_work_allowed(uproj, cmd):
    (uproj / "Assets/B/New.cs").write_text("x")
    assert mv_adv(cmd, uproj)["decision"] == "allow", cmd


def test_delete_reason_names_the_alternative(uproj):
    (uproj / "Assets/B.meta").write_text("guid: " + "b" * 32 + "\n")
    r = mv_adv("rm -rf Assets/B", uproj)["reason"]
    assert "AssetDatabase.DeleteAsset" in r and 'manage_asset(action="delete"' in r


def test_meta_edits_via_file_tools(uproj, tmp_path):
    m = str(uproj / "Assets/A.prefab.meta")
    app = type("A", (), {"config": type("C", (), {"claude_code": {}})()})()
    sess = {"id": "s1", "folder": str(uproj)}

    def go(tool, inp):
        return th.pre_tool_advice(app, sess, tool, inp)["decision"]

    assert go("Write", {"file_path": m, "content": "guid: " + "b" * 32 + "\n"}) == "deny"
    assert go("Write", {"file_path": m, "content": "guid: " + "a" * 32 + "\nfoo: 1\n"}) == "allow"
    assert go("Edit", {"file_path": m, "old_string": "guid: " + "a" * 32, "new_string": "guid: " + "c" * 32}) == "deny"
    assert go("Edit", {"file_path": m, "old_string": "foo: 1", "new_string": "foo: 2"}) == "allow"
    assert go("MultiEdit", {"file_path": m, "edits": [{"old_string": "x", "new_string": "y"},
                            {"old_string": "guid: " + "a" * 32, "new_string": "guid: "}]}) == "deny"
    assert go("Write", {"file_path": str(uproj / "Assets/New.cs"), "content": "x"}) == "allow"
    assert go("Write", {"file_path": str(uproj / "Assets/Nope.meta"), "content": "guid: x\n"}) == "deny"  # new .meta by hand


def test_headless_ops_template_has_move_asset():
    tpl = Path(__file__).resolve().parent.parent / "skills/headless-ops"
    cs = (tpl / "templates/Editor/HarnessCli.cs").read_text()
    assert "public static void MoveAsset()" in cs and "AssetDatabase.MoveAsset(" in cs and cs.startswith("// harness-version: 5")
    assert "HarnessCli.MoveAsset" in (tpl / "SKILL.md").read_text()


# ------------------------------------------------------------------ red-team round 2: other ways to move/delete/regenerate

@pytest.mark.parametrize("cmd", [
    "unlink Assets/A.prefab.meta", "unlink Assets/A.prefab", "trash Assets/A.prefab",
    "perl -pi -e 's/a/b/' Assets/A.prefab.meta", "awk '{print}' Assets/A.prefab.meta > t && mv t Assets/A.prefab.meta",
    "osascript -e 'tell application \"Finder\" to delete POSIX file \"/x/Assets/A.prefab\"'",
    "osascript -e 'tell app \"Finder\" to move file \"a\" to folder \"b\"'",
    "git clean -fd Assets", "git clean -fdx", "git clean -f", "git checkout -- Assets", "git checkout .", "git checkout -- .",
    "git restore Assets", "git restore .", "git restore --source=HEAD Assets/B", "git stash -u", "git stash push --include-untracked",
    "git stash --all", "git reset --hard", "git reset --hard HEAD~1", "git checkout -f",
    "unzip -o x.zip -d Assets", "unzip x.zip -d Assets/B", "tar xf x.tar -C Assets", "tar -xzf x.tgz --directory=Assets",
    "cd Assets && unzip ../x.zip",
])
def test_other_ways_to_break_assets_denied(uproj, cmd):
    assert mv_adv(cmd, uproj)["decision"] == "deny", cmd


@pytest.mark.parametrize("cmd", [
    "ls Assets", "mkdir -p Assets/New", "git status", "git diff", "git add -A", "git commit -m x", "git log --oneline",
    "git stash list", "git stash", "git stash pop", "git checkout -b feat", "git checkout main", "git switch main",
    "git switch -c feat", "git checkout -- docs/x.md", "git checkout -- Assets/A.prefab.meta", "git restore docs/a",
    "git restore --staged .", "git clean -n", "git clean -fdn Assets", "git reset HEAD~1", "git reset --soft HEAD~1",
    "git reset", "git clean -fd docs", "./unity.sh compile", "cat Assets/A.prefab.meta", "mv notes.txt docs/",
    "unzip x.zip -d /tmp/out", "tar xf x.tar -C /tmp/o", "tar czf out.tgz Assets", "unlink notes.txt", "trash notes.txt",
    "perl -pi -e 's/a/b/' notes.txt", "osascript -e 'display dialog \"x\"'", "git rebase main",
    "./mover.sh", "make", "python3 tools/mover.py",  # scripts can't be analysed: the turn-end reference check is the backstop
])
def test_normal_unity_work_still_allowed(uproj, cmd):
    assert mv_adv(cmd, uproj)["decision"] == "allow", cmd


def test_deny_reasons_point_somewhere(uproj, sh):
    assert "AssetDatabase" in mv_adv("unlink Assets/A.prefab", uproj, sh)["reason"]
    assert "Rewind" in mv_adv("git reset --hard", uproj)["reason"]
    assert ".meta" in mv_adv("git clean -fd", uproj)["reason"]


WRAPPED_UNITY = [
    "nice {u} -batchmode -quit -projectPath /proj -runTests",
    "nice -n 10 {u} -batchmode -quit -projectPath /proj -runTests",
    "sh -c '{u} -batchmode -quit -projectPath /proj -runTests'",
    "bash -c \"{u} -batchmode -quit -projectPath /proj -runTests\"",
    "bash -lc '{u} -batchmode -quit -projectPath /proj -runTests'",
    "eval {u} -batchmode -quit -projectPath /proj -runTests",
    "xargs {u} -batchmode",
    "echo x | xargs -n1 {u} -batchmode -quit -projectPath /proj -runTests",
    "env FOO=1 {u} -batchmode -quit -projectPath /proj -runTests",
    "env -u X {u} -batchmode -quit -projectPath /proj -runTests",
    "time {u} -batchmode -quit -projectPath /proj -runTests",
    "nohup {u} -batchmode -quit -projectPath /proj -runTests &",
    "timeout 600 {u} -batchmode -quit -projectPath /proj -runTests",
    "timeout -k 5 600 {u} -batchmode -quit -projectPath /proj -runTests",
    "caffeinate -i {u} -batchmode -quit -projectPath /proj -runTests",
    "arch -arm64 {u} -batchmode -quit -projectPath /proj -runTests",
    "sh -c \"nice sh -c '{u} -batchmode -quit -projectPath /proj -runTests'\"",
]


@pytest.mark.parametrize("cmd", WRAPPED_UNITY)
def test_wrapped_raw_unity_is_denied(tmp_path, cmd):
    sh = tmp_path / "unity.sh"
    sh.write_text("#!/bin/sh\n")
    r = th.unity_command_advice(cmd.format(u=UNITY), "/proj", str(sh))
    assert r["decision"] == "deny" and "unity.sh" in r["reason"], cmd


@pytest.mark.parametrize("cmd", ["nice ls Assets", "sh -c 'echo hi'", "xargs echo", "timeout 5 sleep 1",
                                 "env FOO=1 make test", "arch -arm64 brew --version", "{ ls Assets; }",
                                 "for f in a b; do echo $f; done"])
def test_wrapped_non_unity_commands_allowed(tmp_path, cmd):
    sh = tmp_path / "unity.sh"
    sh.write_text("#!/bin/sh\n")
    assert th.unity_command_advice(cmd, "/proj", str(sh))["decision"] == "allow", cmd
