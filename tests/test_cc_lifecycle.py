"""Claude Code turn lifecycle: activity states, self-woken turns, turn close fallback and the tool watchdog."""
from __future__ import annotations

import asyncio

from gamedevworkstation.features import claude_code as ccm

from .test_claude_code import _eventually, live, rig  # noqa: F401  (the fake-CLI rig fixture)


def _asst(text=None, tool=None, mid="m1"):
    blocks = ([{"type": "text", "text": text}] if text else [])
    if tool:
        blocks.append({"type": "tool_use", "id": tool[0], "name": tool[1], "input": tool[2]})
    return {"type": "assistant", "message": {"id": mid, "model": "claude-sonnet-5-5", "content": blocks}}


def _result(origin=None, n=1):
    ev = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "num_turns": n,
          "uuid": f"r{n}", "total_cost_usd": 0.01 * n, "usage": {"input_tokens": 5, "output_tokens": 7}}
    if origin:
        ev["origin"] = {"kind": origin}
    return ev


def _tool_result(tid, text="ok"):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}}


def _note(task_id, status):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": f"<task-notification><task-id>{task_id}</task-id><status>{status}</status>"
                                 f"</task-notification>"}]}}


async def _proc(rig):
    await rig.send()
    p = rig.cc.procs[rig.sid]
    assert p.turn is None
    return p


async def test_background_job_shows_waiting_then_idle(rig):
    p = await _proc(rig)
    assert rig.cc.activity(rig.sid)["state"] == "idle"
    p.turn = ccm.Turn(sid=rig.sid, model="claude-sonnet-5-5", effort="low", jid=None, gate=None)
    p._on_event(_asst(tool=("t1", "Bash", {"command": "sleep 99", "run_in_background": True})))
    assert rig.cc.activity(rig.sid)["state"] == "working"
    p._on_event(_tool_result("t1", "Command running in background with ID: bg42"))
    p._on_event(_asst("I'll continue when the monitor reports.", mid="m2"))
    p._on_event(_result())
    assert p.turn is None
    a = rig.cc.activity(rig.sid)
    assert (a["state"], a["running"], a["background_tasks"]) == ("waiting_on_background", False, 1)
    p._on_event(_note("bg42", "completed"))
    a = rig.cc.activity(rig.sid)  # the CLI now wakes itself to read the notification
    assert (a["state"], a["background_tasks"], a["self_woken"]) == ("working", 0, True)
    p._on_event(_asst("Done.", mid="m3"))
    p._on_event(_result(n=2))
    assert rig.cc.activity(rig.sid)["state"] == "idle"


async def test_monitor_notification_progress_keeps_it_waiting(rig):
    p = await _proc(rig)
    p.turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    p._on_event(_asst(tool=("t1", "Monitor", {"command": "tail -f x"})))
    p._on_event(_tool_result("t1", "Monitor started (task id: mon7)"))
    p._on_event(_result())
    p._on_event(_note("mon7", "running"))
    assert rig.cc.activity(rig.sid)["background_tasks"] == 1


async def test_self_woken_turn_is_running_and_closes_on_result(rig):
    p = await _proc(rig)
    p._on_event(_note("bg1", "running"))  # the CLI wakes itself on a notification
    assert p.turn is not None and p.turn.implicit
    assert rig.app.store.get(rig.sid)["status"] == "running"
    a = rig.cc.activity(rig.sid)
    assert a["state"] == "working" and a["running"] and a["self_woken"]
    p._on_event(_asst("The batch finished.", mid="w1"))
    assert any("The batch finished." in m.text() for m in rig.app.store.messages(rig.sid) if m.role == "assistant")
    before = rig.app.db.one("SELECT COUNT(*) AS n FROM usage_records WHERE session_id=?", [rig.sid])["n"]
    p._on_event(_result(origin="task-notification", n=2))  # an origin-tagged result still ends an implicit turn
    assert p.turn is None
    assert rig.app.store.get(rig.sid)["status"] == "idle"
    assert rig.app.db.one("SELECT COUNT(*) AS n FROM usage_records WHERE session_id=?", [rig.sid])["n"] == before + 1
    assert rig.cc.activity(rig.sid)["state"] == "idle"


async def test_waiting_for_user_when_an_approval_is_pending(rig):
    p = await _proc(rig)
    p.turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    rig.cc.pending_approvals = lambda sid: 1  # type: ignore[method-assign]
    assert rig.cc.activity(rig.sid)["state"] == "waiting_for_user"
    assert rig.cc.activity(rig.sid)["running"] is True


async def test_turn_closes_when_no_result_follows_the_final_reply(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.3, watch_tick_s=0.05)
    turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    p.turn = turn
    p._on_event(_asst("All done.", mid="f1"))
    assert p.turn is turn
    await asyncio.wait_for(asyncio.shield(turn.done), 3)
    assert p.turn is None and turn.done.result()["exited"] is False


async def test_turn_with_origin_tagged_result_still_closes(rig):
    """Root cause of the stuck turn: the only result of the user's turn carried a task-notification origin."""
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.3, watch_tick_s=0.05)
    turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    p.turn = turn
    p._on_event(_asst("Report.", mid="f2"))
    p._on_event(_result(origin="task-notification", n=3))
    assert p.turn is turn  # not closed by the result itself
    await asyncio.wait_for(asyncio.shield(turn.done), 3)
    assert p.turn is None


async def test_no_close_while_a_tool_is_in_flight_or_events_keep_coming(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.2, watch_tick_s=0.05)
    turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    p.turn = turn
    p._on_event(_asst(tool=("t9", "Bash", {"command": "make"}), mid="g1"))
    await asyncio.sleep(0.5)
    assert p.turn is turn


async def test_tool_watchdog_posts_one_notice_and_exposes_the_tool(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(tool_watchdog_s=0.2, watch_tick_s=0.05, turn_close_grace_s=0)
    p.turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    p._on_event(_asst(tool=("t5", "Monitor", {"command": "wait"}), mid="h1"))
    a = rig.cc.activity(rig.sid)
    assert a["tool"] == "Monitor" and a["tool_running_for_s"] is not None

    def notices():
        return [m for m in rig.app.store.messages(rig.sid) if m.meta.get("notice") == "tool_watchdog"]

    await _eventually(notices)
    await asyncio.sleep(0.3)
    assert len(notices()) == 1 and "Stop" in notices()[0].text() and "Monitor" in notices()[0].text()
    assert p.turn is not None  # never auto-killed


async def test_watchdog_off_with_zero(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(tool_watchdog_s=0, watch_tick_s=0.05, turn_close_grace_s=0)
    p.turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    p._on_event(_asst(tool=("t6", "Bash", {"command": "x"}), mid="h2"))
    await asyncio.sleep(0.3)
    assert not [m for m in rig.app.store.messages(rig.sid) if m.meta.get("notice") == "tool_watchdog"]


def test_session_api_exposes_activity(live, tmp_path):
    from .test_claude_code import _project

    sid = live.session(_project(tmp_path))
    s = live.get(sid)
    assert s["running"] is False
    assert s["activity"]["state"] == "idle" and s["activity"]["tool"] is None


def test_background_task_ids_parse_from_real_cli_outputs():
    from gamedevworkstation.features.claude_code import BG_TASK_ID
    bash = "Command running in background with ID: bts1l87zh. Output is being written to: /tmp/x.output"
    monitor = "Monitor started (task bu7ttv42k, expires in 30m unless the source ends first; you get one notice)"
    assert BG_TASK_ID.search(bash).group(1) == "bts1l87zh"
    assert BG_TASK_ID.search(monitor).group(1) == "bu7ttv42k"


# ------------------------------------------------ review fixes (premature close, superseding, stuck implicit turns)


def _delta(reason):
    return {"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": reason}}}


def _start():
    return {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "x"}}}


def _user_turn(rig, p):
    p.turn = ccm.Turn(sid=rig.sid, model="m", effort=None, jid=None, gate=None)
    return p.turn


async def test_turn_not_closed_while_other_events_keep_arriving(rig):
    """Hook/compaction/stream events inside the grace window keep the turn open (measured from the LAST event)."""
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.4, watch_tick_s=0.05)
    turn = _user_turn(rig, p)
    p._on_event(_asst("Final.", mid="a1"))
    for _ in range(8):
        await asyncio.sleep(0.1)
        p._on_event({"type": "system", "subtype": "hook_started"})
    assert p.turn is turn
    await asyncio.wait_for(asyncio.shield(turn.done), 3)  # then truly idle: it closes


async def test_text_with_a_non_final_stop_reason_never_closes_the_turn(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.2, watch_tick_s=0.05)
    turn = _user_turn(rig, p)
    p._on_event(_start())
    p._on_event(_asst("Let me look at that...", mid="a2"))
    p._on_event(_delta("max_tokens"))
    assert not p.settled
    await asyncio.sleep(0.6)
    assert p.turn is turn
    p._on_event(_start())
    p._on_event(_asst("Done.", mid="a3"))
    p._on_event(_delta("end_turn"))
    assert p.settled
    await asyncio.wait_for(asyncio.shield(turn.done), 3)


async def test_no_close_with_a_background_task_known(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.2, watch_tick_s=0.05)
    turn = _user_turn(rig, p)
    p.bg["b"] = {"label": "Bash", "task_id": "b", "since": 0}
    p._on_event(_asst("Done.", mid="a4"))
    await asyncio.sleep(0.6)
    assert p.turn is turn


def test_default_grace_is_two_minutes():
    assert ccm.TURN_CLOSE_GRACE_S == 120


async def _queued(rig, p, *, busy=True, **cfg):
    """A self-woken run is open and a user message arrives: returns (implicit turn, run_turn task, sent list)."""
    sent: list[dict] = []

    async def send(obj):
        sent.append(obj)

    p.send = send  # type: ignore[method-assign]
    rig.app.config.claude_code.update(watch_tick_s=0.05, **cfg)
    p._on_event(_note("bg1", "completed"))
    implicit = p.turn
    assert implicit is not None and implicit.implicit
    if busy:
        p._on_event(_asst(tool=("t1", "Bash", {"command": "make"}), mid="w1"))
    rig.app.store.add_message(rig.sid, ccm.Message.user("next"))
    task = asyncio.create_task(rig.cc.run_turn(rig.app.store.get(rig.sid)))
    await asyncio.sleep(0.3)
    return implicit, task, sent


def _user_sends(sent):
    return [o for o in sent if o.get("type") == "user"]


async def test_user_message_is_queued_behind_a_self_woken_run_and_gets_its_own_result(rig):
    p = await _proc(rig)
    implicit, task, sent = await _queued(rig, p, implicit_wait_s=30)
    assert p.turn is implicit and not _user_sends(sent)  # nothing is written while the run is going
    notices = [m for m in rig.app.store.messages(rig.sid) if m.meta.get("notice") == "queued_behind_self_woken"]
    assert len(notices) == 1
    assert rig.cc.activity(rig.sid)["state"] == "working"
    p._on_event(_result(n=2))  # the self-woken run's own result
    assert implicit.done.done()
    user_turn = await _eventually(lambda: p.turn if p.turn is not implicit and p.turn is not None else None)
    await _eventually(lambda: _user_sends(sent))
    assert not user_turn.done.done()
    p._on_event(_result(n=3))
    await asyncio.wait_for(task, 3)
    assert user_turn.done.done()


async def test_idle_self_woken_run_closed_by_grace_then_user_message_runs(rig):
    p = await _proc(rig)
    implicit, task, sent = await _queued(rig, p, busy=False, implicit_wait_s=30, turn_close_grace_s=0.3)
    assert not _user_sends(sent)
    await asyncio.wait_for(asyncio.shield(implicit.done), 3)  # idle-grace close
    user_turn = await _eventually(lambda: p.turn if p.turn is not implicit and p.turn is not None else None)
    await _eventually(lambda: _user_sends(sent))
    p._on_event(_result(n=2))  # a single result ends the user turn (never swallowed)
    await asyncio.wait_for(task, 3)
    assert user_turn.done.done()


async def test_late_result_of_the_self_woken_run_cannot_end_the_user_turn(rig):
    p = await _proc(rig)
    implicit, task, sent = await _queued(rig, p, busy=False, implicit_wait_s=30, turn_close_grace_s=0)
    assert not _user_sends(sent) and p.turn is implicit
    p._on_event(_result(n=2))  # idle for a while, then its result: it ends the self-woken run only
    user_turn = await _eventually(lambda: p.turn if p.turn is not implicit and p.turn is not None else None)
    await _eventually(lambda: _user_sends(sent))
    assert not user_turn.done.done()
    p._on_event(_asst("answer", mid="a1"))
    p._on_event(_result(n=3))
    await asyncio.wait_for(task, 3)


async def test_single_result_after_queued_dispatch_finishes_the_user_turn(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0)
    implicit, task, sent = await _queued(rig, p, implicit_wait_s=30, turn_close_grace_s=0)
    p._on_event(_result(n=2))
    user_turn = await _eventually(lambda: p.turn if p.turn is not implicit and p.turn is not None else None)
    await _eventually(lambda: _user_sends(sent) and not user_turn.preparing)
    p._on_event(_asst("answer", mid="a1"))
    p._on_event(_result(n=3))
    await asyncio.wait_for(task, 3)
    assert user_turn.done.done() and p.turn is None


async def test_stop_after_dispatch_of_a_queued_message_ends_it_on_the_interrupt_result(rig):
    p = await _proc(rig)
    implicit, task, sent = await _queued(rig, p, implicit_wait_s=30, turn_close_grace_s=0)
    p._on_event(_result(n=2))
    user_turn = await _eventually(lambda: p.turn if p.turn is not implicit and p.turn is not None else None)
    await _eventually(lambda: _user_sends(sent) and not user_turn.preparing)
    user_turn.stop_outcome = "interrupted"
    r = _result(n=3)
    r["terminal_reason"] = "aborted_tools"
    p._on_event(r)
    assert user_turn.done.done()


async def test_implicit_wait_limit_interrupts_the_self_woken_run_then_dispatches(rig):
    p = await _proc(rig)
    implicit, task, sent = await _queued(rig, p, implicit_wait_s=0.2, interrupt_wait_s=2)
    for _ in range(100):  # the fake CLI answers the interrupt control request with an aborted result
        if implicit.stop_outcome:
            break
        await asyncio.sleep(0.02)
    assert implicit.stop_outcome == "interrupted"
    assert not _user_sends(sent)  # still not sent until the interrupted run has ended
    r = _result(n=2)
    r["terminal_reason"] = "aborted_tools"
    p._on_event(r)
    user_turn = await _eventually(lambda: p.turn if p.turn is not implicit and p.turn is not None else None)
    await _eventually(lambda: _user_sends(sent))
    p._on_event(_result(n=3))
    await asyncio.wait_for(task, 3)
    assert user_turn.done.done()


async def test_stop_while_queued_cancels_the_run_and_the_queued_message(rig):
    p = await _proc(rig)
    implicit, task, sent = await _queued(rig, p, implicit_wait_s=30, interrupt_wait_s=2)
    task.cancel()  # what Stop does to the runner's task
    stop = asyncio.create_task(rig.cc.stop_activity(rig.sid))
    await _eventually(lambda: implicit.stop_outcome)
    r = _result(n=2)
    r["terminal_reason"] = "aborted_tools"
    p._on_event(r)
    assert await asyncio.wait_for(stop, 3) is True
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert implicit.done.done() and p.turn is None
    assert not _user_sends(sent)  # the queued message never reached the CLI
    assert any(m.role == "user" for m in rig.app.store.messages(rig.sid))  # it stays in the chat as sent-but-not-run


async def test_trailing_events_after_a_forced_close_open_no_implicit_turn(rig):
    p = await _proc(rig)
    turn = _user_turn(rig, p)
    p._on_event(_asst(tool=("t1", "Bash", {"command": "x"}), mid="s1"))
    turn.stop_outcome = "interrupted"  # Stop
    p._on_event(_result())
    assert p.turn is None
    p._on_event(_start())
    p._on_event(_asst("trailing", mid="s2"))
    assert p.turn is None and rig.cc.activity(rig.sid)["state"] == "idle"
    p._on_event(_note("bg9", "completed"))  # a clear new-wake signal
    assert p.turn is not None and p.turn.implicit


async def test_trailing_events_after_a_grace_close_are_ignored_until_init(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.2, watch_tick_s=0.05)
    turn = _user_turn(rig, p)
    p._on_event(_asst("Done.", mid="g1"))
    await asyncio.wait_for(asyncio.shield(turn.done), 3)
    p._on_event(_asst("late", mid="g2"))
    assert p.turn is None
    p._on_event({"type": "system", "subtype": "init", "session_id": "s"})
    p._on_event(_asst("woken", mid="g3"))
    assert p.turn is not None and p.turn.implicit


async def test_stuck_implicit_turn_closes_when_the_cli_goes_idle(rig):
    p = await _proc(rig)
    rig.app.config.claude_code.update(turn_close_grace_s=0.3, watch_tick_s=0.05)
    p._on_event(_start())  # a self-woken burst that never produces a result
    implicit = p.turn
    assert implicit is not None and implicit.implicit
    await asyncio.wait_for(asyncio.shield(implicit.done), 3)
    assert p.turn is None and rig.app.store.get(rig.sid)["status"] == "idle"


async def test_tool_running_for_counts_from_the_tool_start(rig):
    p = await _proc(rig)
    _user_turn(rig, p)
    p._on_event(_asst(tool=("t1", "Bash", {"command": "x"}), mid="k1"))
    name, started = p.tools["t1"]
    p.tools["t1"] = (name, started - 125)  # the call began 125 s ago ...
    p.last_event_at = ccm.time.monotonic()  # ... though an event just arrived
    a = rig.cc.activity(rig.sid)
    assert a["tool"] == "Bash" and 125 <= a["tool_running_for_s"] <= 127
