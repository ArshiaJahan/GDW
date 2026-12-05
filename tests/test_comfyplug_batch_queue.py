"""comfyplug submit-all batch mode (queued.py): a fake ComfyUI HTTP server, comfy-cli submission faked."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gamedevworkstation.comfyplug import batch, cli, client, queued


class FakeComfy:
    """/system_stats, /history/<id>, /queue and /view over real HTTP. Jobs finish one per tick()."""

    def __init__(self):
        self.jobs = {}        # pid -> "pending" | "done"
        self.submitted = []   # (pid, label) in submit order
        self.polls = 0
        self.down = False
        self.n = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if fake.down:
                    self.connection.close()  # no reply: the client sees a dropped connection
                    return
                path = self.path.split("?")[0]
                if path == "/system_stats":
                    return self.reply({"system": {}})
                if path.startswith("/history/"):
                    fake.polls += 1
                    pid = path.rsplit("/", 1)[1]
                    if fake.jobs.get(pid) == "done":
                        out = {"filename": f"{pid}.png", "subfolder": "", "type": "output"}
                        return self.reply({pid: {"status": {"status_str": "success"},
                                                 "outputs": {"9": {"images": [out]}}}})
                    return self.reply({})
                if path == "/queue":
                    pend = [[i, p, {}] for i, (p, s) in enumerate(fake.jobs.items()) if s == "pending"]
                    return self.reply({"queue_running": pend[:1], "queue_pending": pend[1:]})
                if path == "/view":
                    body = b"PNGDATA"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def reply(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def submit(self, template, slots):
        self.n += 1
        pid = f"p{self.n}"
        self.jobs[pid] = "pending"
        self.submitted.append((pid, slots.get("459/452.prompt", "")))
        return pid

    def tick(self):
        for pid, s in self.jobs.items():
            if s == "pending":
                self.jobs[pid] = "done"
                return

    def forget(self, pid):
        self.jobs.pop(pid, None)


@pytest.fixture
def comfy(monkeypatch):
    fake = FakeComfy()
    monkeypatch.setitem(client._settings, "url", fake.url)
    monkeypatch.setitem(client._settings, "cli", None)
    monkeypatch.delenv("COMFY_URL", raising=False)
    monkeypatch.setattr(client, "submit_workflow", fake.submit)
    sleeps = []
    monkeypatch.setattr(queued, "_sleep", lambda s: (sleeps.append(s), fake.tick()))
    fake.sleeps = sleeps
    yield fake
    fake.httpd.shutdown()


def make_items(tmp_path, n=3):
    return [{"kind": "image", "name": f"i{k}", "out": str(tmp_path / f"i{k}.png"), "prompt": f"prompt {k}"}
            for k in range(n)]


def write_batch(tmp_path, items):
    p = tmp_path / "batch.json"
    p.write_text(json.dumps(items), encoding="utf-8")
    return str(p)


def test_submits_everything_before_collecting(comfy, tmp_path, capsys):
    items = make_items(tmp_path)
    polls_at_submit = []
    orig = comfy.submit
    comfy_submit = lambda t, s: (polls_at_submit.append(comfy.polls), orig(t, s))[1]
    import gamedevworkstation.comfyplug.client as c
    c.submit_workflow = comfy_submit
    try:
        res = batch.run_batch_file(write_batch(tmp_path, items), mode="queue")
    finally:
        c.submit_workflow = orig
    assert res == (3, 0, 0)
    assert polls_at_submit == [0, 0, 0]          # nothing was polled until all three were queued
    assert [p for _, p in comfy.submitted] == ["prompt 0", "prompt 1", "prompt 2"]
    for it in items:
        assert open(it["out"], "rb").read() == b"PNGDATA"
    out = capsys.readouterr().out
    for it in items:
        assert f"image {it['name']} ok {it['out']}" in out
    assert "done: 3 ok, 0 skipped, 0 failed" in out
    assert not (tmp_path / "batch.state.json").exists()   # clean finish removes the state file


def test_outage_while_polling_is_not_an_item_failure(comfy, tmp_path, capsys):
    items = make_items(tmp_path, 2)
    # after submitting, the server drops off the network for a few polls (the laptop slept / VPN dropped)
    orig_status = queued.server_status
    state = {"calls": 0}

    def flaky(pid):
        state["calls"] += 1
        comfy.down = 1 <= state["calls"] <= 4
        return orig_status(pid)
    queued.server_status = flaky
    try:
        res = batch.run_batch_file(write_batch(tmp_path, items), mode="queue")
    finally:
        queued.server_status = orig_status
    assert res == (2, 0, 0)
    out = capsys.readouterr().out
    assert "FAILED" not in out
    assert "not reachable, retrying" in out
    backoffs = [s for s in comfy.sleeps if s >= queued.BACKOFF_START]
    assert backoffs[:3] == [2.0, 4.0, 8.0]       # exponential backoff


def test_resume_after_restart_collects_without_resubmitting(comfy, tmp_path, capsys, monkeypatch):
    items = make_items(tmp_path)
    path = write_batch(tmp_path, items)

    class Killed(BaseException):
        pass

    def die(_):
        raise Killed()
    monkeypatch.setattr(queued, "_sleep", die)      # the process dies (laptop closed) on its first wait
    with pytest.raises(Killed):
        batch.run_batch_file(path, mode="queue")
    state = json.load(open(tmp_path / "batch.state.json"))
    assert {u["status"] for u in state["units"].values()} == {"submitted"}
    assert len(comfy.submitted) == 3
    for pid in list(comfy.jobs):                   # the PC kept working while the Mac slept
        comfy.jobs[pid] = "done"
    capsys.readouterr()
    monkeypatch.setattr(queued, "_sleep", lambda s: comfy.tick())
    res = batch.run_batch_file(path, mode="queue")  # same command again
    assert res == (3, 0, 0)
    assert len(comfy.submitted) == 3                # nothing was submitted a second time
    assert "3 resumed" in capsys.readouterr().out


def test_lost_prompt_is_resubmitted_once(comfy, tmp_path, capsys):
    items = make_items(tmp_path, 2)
    path = write_batch(tmp_path, items)
    orig_status = queued.server_status
    lost = {"done": False}

    def lossy(pid):
        if pid == "p1" and not lost["done"]:
            lost["done"] = True
            comfy.forget("p1")                     # server restarted: queue and history are empty for p1
        return orig_status(pid)
    queued.server_status = lossy
    try:
        res = batch.run_batch_file(path, mode="queue")
    finally:
        queued.server_status = orig_status
    assert res == (2, 0, 0)
    assert [p for _, p in comfy.submitted] == ["prompt 0", "prompt 1", "prompt 0"]
    assert "was lost by the server" in capsys.readouterr().out


def test_finished_items_are_not_resubmitted(comfy, tmp_path, capsys):
    items = make_items(tmp_path, 3)
    (tmp_path / "i0.png").write_bytes(b"old")
    res = batch.run_batch_file(write_batch(tmp_path, items), mode="queue")
    assert res == (2, 1, 0)
    assert [p for _, p in comfy.submitted] == ["prompt 1", "prompt 2"]
    assert (tmp_path / "i0.png").read_bytes() == b"old"
    assert "image i0 skipped (exists)" in capsys.readouterr().out


def test_long_outage_gives_up_but_keeps_state(comfy, tmp_path, monkeypatch):
    path = write_batch(tmp_path, make_items(tmp_path, 1))
    clock = {"t": 0.0}
    monkeypatch.setattr(queued, "_now", lambda: clock["t"])
    monkeypatch.setattr(queued, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + 3600))
    orig_status = queued.server_status

    def down_after_submit(pid):
        comfy.down = True
        return orig_status(pid)
    monkeypatch.setattr(queued, "server_status", down_after_submit)
    with pytest.raises(client.ComfyError, match="rerun the batch to resume"):
        batch.run_batch_file(path, mode="queue")
    state = json.load(open(tmp_path / "batch.state.json"))
    assert [u["status"] for u in state["units"].values()] == ["submitted"]


def test_model_without_reference_runs_sequentially(comfy, tmp_path, capsys, monkeypatch):
    ran = []
    monkeypatch.setattr(batch, "run_item", lambda item: ran.append(item["name"]) or item["out"])
    items = make_items(tmp_path, 1) + [{"kind": "model", "name": "m", "out": str(tmp_path / "m.glb"), "prompt": "x"}]
    res = batch.run_batch_file(write_batch(tmp_path, items), mode="queue")
    assert res == (2, 0, 0)
    assert ran == ["m"] and len(comfy.submitted) == 1


def test_sound_variants_are_one_prompt_each():
    item = {"kind": "sound", "out": "o/s.wav", "prompt": "click", "variants": 3, "seed": 5, "seconds": 1}
    units = queued.plan_units(item)
    assert [u.key for u in units] == ["o/s.wav#1", "o/s.wav#2", "o/s.wav#3"]
    assert [u.slots["52.seed"] for u in units] == [5, 6, 7]


def test_mode_default_and_cli_flags(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(queued, "run_queued", lambda *a, **k: calls.append("queue") or (0, 0, 0))
    monkeypatch.setattr(batch, "run_items", lambda *a, **k: calls.append("seq") or (0, 0, 0))
    path = write_batch(tmp_path, [])
    monkeypatch.setitem(client._settings, "url", None)
    monkeypatch.delenv("COMFY_URL", raising=False)
    batch.run_batch_file(path)                      # local server: sequential
    monkeypatch.setitem(client._settings, "url", "http://100.64.0.2:8188")
    batch.run_batch_file(path)                      # server on another machine: submit-all
    batch.run_batch_file(path, mode="sequential")
    assert calls == ["seq", "queue", "seq"]
    seen = []
    monkeypatch.setattr(cli, "run_batch_file", lambda f, n, force, mode: seen.append(mode) or (0, 0, 0))
    for flag in ("--resume", "--queue", "--sequential"):
        assert cli.main(["batch", path, flag]) == 0
    assert cli.main(["batch", path]) == 0
    assert seen == ["queue", "queue", "sequential", None]


def test_finisher_value_error_fails_only_that_item(comfy, tmp_path, capsys, monkeypatch):
    items = make_items(tmp_path, 2)
    orig = queued._collect

    def bad_first(unit, pid):
        if unit.key.endswith("i0.png#1"):
            raise queued._ItemError(ValueError("bad wav"))
        return orig(unit, pid)
    monkeypatch.setattr(queued, "_collect", bad_first)
    res = batch.run_batch_file(write_batch(tmp_path, items), mode="queue")
    assert res == (1, 0, 1)
    out = capsys.readouterr().out
    assert "image i0 FAILED bad wav" in out and "image i1 ok" in out
    assert "not reachable" not in out
    state = json.load(open(tmp_path / "batch.state.json"))
    assert sorted(u["status"] for u in state["units"].values()) == ["done", "failed"]


def test_real_finisher_value_error_is_not_an_outage(comfy, tmp_path, capsys, monkeypatch):
    items = make_items(tmp_path, 2)
    real = queued.shutil.copy
    calls = []

    def boom(src, dst):
        calls.append(dst)
        if len(calls) == 1:
            raise ValueError("cannot decode")
        return real(src, dst)
    monkeypatch.setattr(queued.shutil, "copy", boom)
    res = batch.run_batch_file(write_batch(tmp_path, items), mode="queue")
    assert res[2] == 1 and res[0] == 1
    out = capsys.readouterr().out
    assert "FAILED cannot decode" in out and "not reachable" not in out


def test_prepare_value_error_fails_item_without_retry(comfy, tmp_path, capsys):
    src = tmp_path / "src.png"
    src.write_bytes(b"x")
    item = {"kind": "model", "name": "m", "out": str(tmp_path / "m.glb"), "prompt": "p", "from_image": str(src)}
    units = queued.plan_units(item)

    def prepare(u):
        raise ValueError("bad image")
    units[0].prepare = prepare
    with pytest.raises(ValueError):
        queued._submit(units[0])  # surfaces as-is from _submit ...
    sleeps_before = len(comfy.sleeps)
    with pytest.raises(ValueError):
        queued._ask(lambda: queued._submit(units[0]))  # ... and _ask does not retry it
    assert len(comfy.sleeps) == sleeps_before


def test_changed_input_image_changes_signature(tmp_path):
    src = tmp_path / "src.png"
    item = {"kind": "model", "name": "m", "out": str(tmp_path / "m.glb"), "prompt": "p", "from_image": str(src)}
    src.write_bytes(b"one")
    a = queued.plan_units(item)[0].sig
    assert queued.plan_units(item)[0].sig == a
    src.write_bytes(b"two")
    assert queued.plan_units(item)[0].sig != a
