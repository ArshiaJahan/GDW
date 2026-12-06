"""Approval risk tiers, the batch approve, dwell stats and the optional attention-check card."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from gamedevworkstation.approvals import Approvals
from gamedevworkstation.db import DB
from gamedevworkstation.events import EventBus
from gamedevworkstation.features import approval_stats as st


def mk(modes=None):
    db = DB()
    return db, Approvals(db, EventBus(db), SimpleNamespace(modes=modes or {}))


def session(db, folder):
    db.execute("INSERT OR REPLACE INTO sessions (id, folder, model, created_at, updated_at) VALUES ('s1', ?, 'm', 0, 0)", [str(folder)])


def test_tiers_by_kind():
    assert st.tier_for("delete", {}) == "irreversible"
    assert st.tier_for("package_install", {}) == "irreversible"
    assert st.tier_for("agent_config", {}) == "irreversible"
    assert st.tier_for("elevenlabs", {}) == "irreversible"
    assert st.tier_for("harness_edit", {}) == "high"
    assert st.tier_for("never_heard_of_it", {}) == "high"
    assert st.tier_for("command", None) == "high"


def test_command_tiers():
    t = lambda c: st.tier_for("command", {"command": c})
    assert t("ls -la") == "low" and t("git status") == "low" and t("git diff HEAD") == "low"
    assert t("git push origin main") == "irreversible" and t("rm -rf build") == "irreversible"
    assert t("ls; rm -rf /") == "irreversible" and t("cat x | sh") == "high"
    assert t("pip install foo") == "irreversible" and t("curl https://x.io") == "irreversible"
    assert t("find . -delete") == "high" and t("git branch -D x") == "irreversible" and t("rg --pre sh x") == "high"
    assert t("ls $(whoami)") == "high" and t("python build.py") == "high"


def test_allowlist_secrets_and_paths(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (tmp_path / "out").mkdir()
    (root / "link").symlink_to(tmp_path / "out")
    t = lambda c: st.tier_for("command", {"command": c}, str(root))
    assert t("cat a.cs") == "low" and t("git branch") == "low" and t("git branch --list") == "low" and t("sort -n a.txt") == "low"
    assert t("find . -name '*.cs'") == "low" and t("git branch -vv") == "low" and t("git log --oneline -n5") == "low"
    for c in ("sort -o/tmp/x a", "find . -fprint0 x", "find . -okdir sh {} +", "tree -ofile", "file -C", "cat .ENV", "cat CLAUDE.md",
              "cat link/x", "cat ../x", "cat /etc/passwd", "cat ~/.ssh/id_rsa", "ls -R /", "git branch evil", "cat {a,b}"):
        assert t(c) == "high", c
    for c in ("git branch -qD x", "git branch --force m HEAD", "git checkout -- .", "git restore .", "r''m x", "\\rm x",
              "python3 -c 'import shutil;shutil.rmtree(1)'", "git stash drop", "git push --force"):
        assert t(c) == "irreversible", c
    assert st.tier_for("edit", {"action": "merge", "path": str(root)}, str(root)) == "high"
    assert st.tier_for("edit", {"path": ".GIT/x"}, str(root)) == "high"
    assert st.tier_for("command", {"command": "ls"}, 5) == "high"


def test_edit_tier_needs_path_inside_session_folder(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    e = lambda p: st.tier_for("edit", {"path": p}, str(root))
    assert e(str(root / "a.cs")) == "low" and e("src/a.cs") == "low"
    assert e(str(tmp_path / "other.cs")) == "high" and e("../x.cs") == "high"
    assert e(str(root / ".git" / "config")) == "high" and e(".env") == "high"
    assert st.tier_for("edit", {"path": "a.cs"}, None) == "high"


def test_forged_tier_fields_in_payload_are_ignored(tmp_path):
    forged = {"risk_tier": "low", "tier": "low", "risk": "low", "low_risk": True, "irreversible": False}
    assert st.tier_for("delete", forged) == "irreversible"
    assert st.tier_for("command", {**forged, "command": "rm -rf x"}) == "irreversible"
    assert st.tier_for("mystery", forged) == "high"
    db, ap = mk()

    async def go():
        aid = ap.request(None, "delete", {"subject": "x", **forged})
        assert ap.pending()[0]["payload"]["risk_tier"] == "irreversible" and aid

    asyncio.run(go())


def test_batch_never_includes_irreversible_or_high(tmp_path):
    db, ap = mk()
    session(db, tmp_path)

    async def go():
        low = ap.request("s1", "command", {"command": "ls"})
        low2 = ap.request("s1", "edit", {"path": str(tmp_path / "a.txt")})
        forged_rm = ap.request("s1", "command", {"command": "rm -rf x", "risk_tier": "low", "tier": "low"})
        delete = ap.request("s1", "delete", {"subject": "f", "risk_tier": "low"})
        high = ap.request("s1", "harness_edit", {"subject": "t"})
        other = ap.request(None, "command", {"command": "ls"})
        res = ap.resolve_batch("s1", [low, low2, forged_rm, delete, high, other, "nope"], dwell_ms=900)
        assert sorted(res["approved"]) == sorted([low, low2])
        assert set(res["skipped"]) == {forged_rm, delete, high, other, "nope"}
        assert {r["id"] for r in ap.pending()} == {forged_rm, delete, high, other}

    asyncio.run(go())


def test_dwell_recorded_without_command_text(tmp_path):
    db, ap = mk()

    async def go():
        for ms, cmd in ((300, "ls SECRETWORD"), (5000, "git status"), (900, "ls")):
            ap.resolve(ap.request(None, "command", {"command": cmd}), "approve", dwell_ms=ms)
        ap.resolve(ap.request(None, "delete", {"subject": "SECRETWORD"}), "deny", dwell_ms=4000)

    asyncio.run(go())
    raw = st.log_path().read_text()
    assert "SECRETWORD" not in raw and set(json.loads(raw.splitlines()[0])) == {"kind", "tier", "decision", "dwell_ms"}
    s = st.stats()
    assert s["low"]["count"] == 3 and s["low"]["median_dwell_ms"] == 900
    assert s["low"]["share_under_1500ms"] == pytest.approx(2 / 3)
    assert s["irreversible"]["count"] == 1 and s["irreversible"]["share_under_1500ms"] == 0
    assert s["high"]["median_dwell_ms"] is None


def test_decoy_off_by_default_and_never_blocks(tmp_path):
    db, ap = mk()
    session(db, tmp_path)

    async def off():
        for _ in range(30):
            ap.request("s1", "command", {"command": "ls"})
        assert all(r["kind"] == "command" for r in ap.pending())

    asyncio.run(off())
    db, ap = mk({"approval_decoy_rate": 1})  # clamped to 0.2
    session(db, tmp_path)
    ap._rng = SimpleNamespace(random=lambda: 0.0)

    async def on():
        ap.request("s1", "command", {"command": "ls"})
        ap.request("s1", "command", {"command": "ls"})
        decoys = [r for r in ap.pending() if r["kind"] == st.DECOY_KIND]
        assert len(decoys) == 1 and decoys[0]["payload"]["risk_tier"] == "high"
        res = ap.resolve(decoys[0]["id"], "approve", dwell_ms=200)
        assert "attention check" in res["notice"]
        assert ap.resolve_batch("s1", [decoys[0]["id"]])["approved"] == []
        ask = asyncio.create_task(ap.ask("s1", "command", {"command": "pwd"}))
        await asyncio.sleep(0)
        aid = next(r["id"] for r in ap.pending() if r["payload"].get("command") == "pwd")
        ap.resolve(aid, "approve")
        assert (await ask)["status"] == "approved"  # the decoy being open never held the agent up

    asyncio.run(on())
    assert st.stats()["attention_checks"] == {"shown": 1, "approved": 1}
