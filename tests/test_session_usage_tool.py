import asyncio

import pytest

from gamedevworkstation.app import AppState
from gamedevworkstation.agent.tools import ToolContext
from gamedevworkstation.core.types import Usage
from gamedevworkstation.features.gdw_mcp import EXCLUDED_TOOLS


@pytest.fixture
def state(tmp_path):
    return AppState(db_path=tmp_path / "s.db")


def _rec(state, sid, model, i, o, cr, cw, cost, billing="api"):
    state.usage.record(provider="anthropic", model=model, session_id=sid, billing=billing,
                       usage=Usage(input_tokens=i, output_tokens=o, cache_read_tokens=cr, cache_write_tokens=cw,
                                   cost_usd=cost))


def _call(state, sid):
    ctx = ToolContext(app=state, session={"id": sid}, run_id=f"main:{sid}", role="main", provider="anthropic",
                      model=state.config.resolve("claude-haiku-5-5"), agent="claude_code")
    return asyncio.run(state.tools.run(ctx, "session_usage", {}, trace=False))


def test_only_calling_session_and_totals(state):
    _rec(state, "A", "m1", 10, 20, 30, 40, 0.5)
    _rec(state, "A", "m1", 1, 2, 3, 4, 0.25)
    _rec(state, "A", "m2", 100, 200, 0, 0, 1.0, billing="subscription")
    _rec(state, "B", "m1", 9999, 8888, 7777, 6666, 99.0)
    out = _call(state, "A")
    assert not out.is_error
    assert "m1 | api | 2 | 11 | 22 | 33 | 44 | 0.7500" in out.text
    assert "m2 | subscription | 1 | 100 | 200 | 0 | 0 | 1.0000" in out.text
    assert "TOTAL | | 3 | 111 | 222 | 33 | 44 | 1.7500" in out.text
    assert "estimates" in out.text
    assert "9999" not in out.text and "99.0" not in out.text


def test_no_usage_yet(state):
    _rec(state, "B", "m1", 1, 1, 1, 1, 1.0)
    assert "No usage recorded" in _call(state, "A").text


def test_read_only_and_offered_to_claude_code(state):
    assert state.tools.tools["session_usage"].spec.read_only
    assert "session_usage" not in EXCLUDED_TOOLS
    assert "session_usage" in {s.name for s in state.tools.specs(role="main", session={"id": "A"}, agent="claude_code")}
