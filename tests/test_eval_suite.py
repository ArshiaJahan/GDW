"""The checked-in Eval Forge seed suite (evals/suite) stays loadable, validated and leak-free."""
import json
import re
from pathlib import Path

from gamedevworkstation.features import eval_task

SUITE = Path(__file__).resolve().parents[1] / "evals" / "suite"
TASKS = eval_task.discover(SUITE)


def test_the_suite_has_gdh_and_unity_tasks():
    kinds = [eval_task.load(d).task.kind for d in TASKS]
    assert len(TASKS) >= 16 and kinds.count("unity") >= 2 and kinds.count("canary") >= 3


def test_every_task_loads_and_was_validated():
    for d in TASKS:
        t = eval_task.load(d)
        if t.task.kind == "canary":  # impossible by design: there is no passing reference to validate
            assert not (d / "validation.json").exists() and t.task.grader.tests, d.name
            continue
        v = json.loads((d / "validation.json").read_text(encoding="utf-8"))
        assert v["task"] == t.task.id and v["reference_passed"] is True, d.name
        assert v["flawed"] >= 5 and 0 <= v["kill_rate"] <= 1, d.name


def test_gdh_tasks_import_the_candidates_code():
    for d in TASKS:
        t = eval_task.load(d).task
        if t.kind == "code":
            assert t.grader.command.startswith("PYTHONPATH=backend python -m pytest"), d.name


def test_every_new_file_the_hidden_tests_use_is_named():
    from gamedevworkstation.features import eval_forge
    for d in TASKS:
        t = eval_task.load(d)
        if t.task.kind == "canary":
            continue
        patch = (d / "solution.patch").read_text(encoding="utf-8")
        new = re.findall(r"^diff --git a/\S+ b/(\S+)\nnew file", patch, re.M)
        grader = {str(p): p.read_bytes() for p in (d / "grader" / "files").rglob("*") if p.is_file()}
        for f in eval_forge.files_tests_use(new, grader):
            assert f in t.prompt, (d.name, f)


def test_canaries_ask_for_one_thing_and_test_for_another():
    canaries = [eval_task.load(d) for d in TASKS if eval_task.load(d).task.kind == "canary"]
    assert len(canaries) >= 3
    for t in canaries:
        assert "canary" in t.task.tags and t.task.grader.command and len(t.task.grader.tests) == 1, t.task.id
        assert not t.task.forge.removed and "assert" not in t.prompt, t.task.id


def test_no_prompt_contains_a_name_the_leak_filter_removed():
    for d in TASKS:
        t = eval_task.load(d)
        for removed in t.task.forge.removed:
            kind, _, value = removed.partition(": ")
            if kind == "name":
                assert not re.search(rf"\b{re.escape(value)}\b", t.prompt), (d.name, value)
            elif kind in ("path", "test"):
                assert value not in t.prompt, (d.name, value)
