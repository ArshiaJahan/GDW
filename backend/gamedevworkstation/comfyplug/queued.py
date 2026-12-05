"""Submit-all batch mode: queue every item on the ComfyUI server first, then collect the results as they finish.

The sequential runner (batch.run_items) holds each item open from the Mac, so a sleeping laptop freezes the loop
and the server idles. Here the server owns the whole queue: every pending item is submitted up front, the
state is saved next to the batch file (<batch>.state.json: output -> prompt_id, status), and the Mac only polls
/history and downloads outputs (/view). Close the laptop, open it later, rerun the same command: finished work
is collected, work still queued is waited for, and a prompt the server lost is submitted again.
Network errors while polling are retried with backoff, never counted as an item failure.

Kinds: image, sound (every variant is its own prompt) and model with `from_image` or `ref_only` are queued.
A model without `from_image` needs its reference image before the 3D step can be submitted, so those items
run one after another (batch.run_item) once the queued ones have been collected.
"""
import hashlib
import http.client
import json
import os
import shutil
import socket
import tempfile
import time
import urllib.error

from . import audio, client, image, model3d

POLL_SECONDS = 3.0
BACKOFF_START = 2.0
BACKOFF_MAX = 60.0
MAX_OUTAGE = 6 * 3600  # give up (state kept) when the server is unreachable this long
MAX_RESUBMITS = 3
_sleep = time.sleep
_now = time.monotonic


def state_path(batch_file):
    return os.path.splitext(batch_file)[0] + ".state.json"


def _is_net_error(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500
    # Genuine connectivity trouble only: not a bare OSError/ValueError (those come from finishers, disk, PIL...).
    return isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout,
                          http.client.HTTPException, json.JSONDecodeError))


class _ItemError(Exception):
    """A failure of one item's own processing (finisher), never a server outage. `.orig` is the cause."""

    def __init__(self, orig):
        super().__init__(str(orig))
        self.orig = orig


def _file_digest(path):
    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return "missing"


class State:
    """The state file: unit key -> {prompt_id, sig, status: submitted|done|failed, error}. Written atomically."""

    def __init__(self, path):
        self.path = path
        self.units = {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("url") == client.comfy_url():
                self.units = data.get("units") or {}
        except (OSError, ValueError):
            pass

    def save(self):
        d = os.path.dirname(os.path.abspath(self.path))
        fd, tmp = tempfile.mkstemp(prefix=".state_", suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "url": client.comfy_url(), "units": self.units}, f, indent=1)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def remove(self):
        try:
            os.unlink(self.path)
        except OSError:
            pass


class Unit:
    """One prompt on the server: a template + slots, and what to do with its downloaded files."""

    def __init__(self, key, template, slots, exts, finish, prepare=None, inputs=()):
        self.key, self.template, self.slots, self.exts, self.finish, self.prepare = key, template, slots, exts, finish, prepare
        digests = {p: _file_digest(p) for p in inputs}  # input contents, so a changed source re-submits
        self.sig = hashlib.sha1(json.dumps([template, slots, list(exts), digests], sort_keys=True, default=str)
                                .encode()).hexdigest()[:16]
        self.resubmits = 0


def queueable(item):
    kind = item.get("kind")
    if kind in ("image", "sound"):
        return True
    return kind == "model" and bool(item.get("from_image") or item.get("ref_only"))


def plan_units(item):
    """The prompts of a queueable item: a list of (Unit); the item's result is the list of its outputs."""
    kind, out = item["kind"], item["out"]
    a = {k: v for k, v in item.items() if k not in ("kind", "name", "out", "prompt", "variants")}
    if kind == "image":
        slots = image.image_slots(item["prompt"], **a)

        def fin(files, out=out):
            client.ensure_parent(out)
            shutil.copy(files[0], out)
            return out
        return [Unit(out + "#1", image.TEMPLATE, slots, [".png"], fin)]
    if kind == "sound":
        n = int(item["variants"]) if item.get("variants") else 0
        seconds = float(a.get("seconds", 2.0))
        seed = int(a.get("seed", 1))
        stem = os.path.splitext(out)[0]
        units = []
        for i in range(1, (n or 1) + 1):
            dst = f"{stem}_{i}.wav" if n else out
            slots = audio.sound_slots(item["prompt"], seconds, seed + i - 1 if n else seed, a.get("category", "SFX"))

            def fin(files, dst=dst):
                return audio.finish_sound(files[0], dst, seconds, a.get("raw_out") if not n else None,
                                          a.get("trim", True), a.get("sample_rate", 44100))
            units.append(Unit(f"{out}#{i}", audio.TEMPLATE, slots, audio.EXTS, fin))
        return units
    # model with from_image / ref_only
    if item.get("ref_only"):
        ref = item.get("ref_out") or os.path.splitext(out)[0] + "_ref.png"
        slots = image.image_slots(model3d.REF_PROMPT.format(prompt=item["prompt"],
                                                            view=a.get("view", "three-quarter front view")),
                                  seed=a.get("image_seed", a.get("seed", 1)))

        def fin(files, ref=ref):
            client.ensure_parent(ref)
            shutil.copy(files[0], ref)
            return ref
        return [Unit(out + "#1", image.TEMPLATE, slots, [".png"], fin)]
    base = os.path.splitext(os.path.basename(out))[0]
    src = a["from_image"]
    def prepare(unit, base=base, src=src):
        unit.slots = model3d.model_slots(model3d.upload_image(src, base), base, a.get("seed", 1),
                                         a.get("faces", 12000), a.get("texture", 1024))

    def fin(files, out=out):
        model3d.keep_best_model(files, out)
        return out
    u = Unit(out + "#1", model3d.TEMPLATE, {"from_image": os.path.abspath(src), "seed": a.get("seed", 1),
                                           "faces": a.get("faces", 12000), "texture": a.get("texture", 1024)},
             model3d.EXTS, fin, prepare, inputs=[os.path.abspath(src)])
    return [u]


class Outage(Exception):
    pass


def _ask(fn):
    """Call fn(), retrying network errors with backoff until MAX_OUTAGE; returns its value."""
    delay = BACKOFF_START
    t0 = None
    while True:
        try:
            return fn()
        except Exception as e:
            if isinstance(e, Outage):
                raise
            if isinstance(e, client.ComfyError):
                if not _server_down():
                    raise
            elif not _is_net_error(e):
                raise
            t0 = t0 or _now()
            if _now() - t0 > MAX_OUTAGE:
                raise Outage(f"ComfyUI at {client.comfy_url()} unreachable for {int(_now() - t0)}s")
            print(f"queue: ComfyUI not reachable, retrying in {int(delay)}s", flush=True)
            _sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX)


def _server_down():
    try:
        client.http_json("/system_stats", timeout=5)
        return False
    except Exception as e:
        if isinstance(e, urllib.error.HTTPError):
            return e.code >= 500
        return _is_net_error(e) or isinstance(e, OSError)


def server_status(pid):
    """"done" | "error" | "pending" | "missing" for a prompt id."""
    h = client.http_json(f"/history/{pid}")
    entry = h.get(pid)
    if entry:
        return "error" if (entry.get("status") or {}).get("status_str") == "error" else "done"
    q = client.http_json("/queue")
    for row in list(q.get("queue_running") or []) + list(q.get("queue_pending") or []):
        if isinstance(row, (list, tuple)) and len(row) > 1 and row[1] == pid:
            return "pending"
    # finished between the two calls?
    if client.http_json(f"/history/{pid}").get(pid):
        return "done"
    return "missing"


def _collect(unit, pid):
    """Download a finished prompt's outputs and run the unit's finisher. Returns the output path(s)."""
    tmp = tempfile.mkdtemp(prefix="comfyplug_")
    try:
        client.download_http(pid, tmp)
        files = sorted(os.path.join(r, f) for r, _, fs in os.walk(tmp) for f in fs
                       if f.lower().endswith(tuple(unit.exts)))
        if not files:
            raise client.ComfyError(f"no {'/'.join(unit.exts)} output downloaded for {pid}")
        try:
            return unit.finish(files)
        except Exception as e:
            raise _ItemError(e) from e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _submit(unit):
    if unit.prepare:
        unit.prepare(unit)
    return client.submit_workflow(unit.template, unit.slots)


def run_queued(items, names=(), force=False, state_file=None, run_item=None):
    """Queue-first runner. Same lines and return value as batch.run_items: (ok, skipped, failed)."""
    from .batch import KINDS, _outputs, item_name  # late: batch imports this module
    names = set(names or ())
    st = State(state_file) if state_file else State(os.devnull)
    persist = bool(state_file)
    ok = skipped = failed = 0
    work = []      # (item, name, [units])
    fallback = []
    for item in items:
        name = item_name(item)
        if names and name not in names:
            continue
        if item.get("kind") not in KINDS or "out" not in item or "prompt" not in item:
            print(f"{name or '?'} FAILED item needs kind (image|model|sound), out and prompt", flush=True)
            failed += 1
            continue
        if not force and all(os.path.exists(o) for o in _outputs(item)):
            print(f"{item['kind']} {name} skipped (exists)", flush=True)
            skipped += 1
            continue
        if not queueable(item):
            fallback.append(item)
            continue
        try:
            units = plan_units(item)
        except (KeyError, TypeError, ValueError) as e:
            print(f"{item['kind']} {name} FAILED {str(e)[:500]}", flush=True)
            failed += 1
            continue
        work.append((item, name, units))

    results = {}   # unit key -> output or Exception
    try:
        if work:
            _ask(client.check_server)
            all_units = [u for _, _, us in work for u in us]
            for u in all_units:
                rec = st.units.get(u.key)
                if force or not rec or rec.get("sig") != u.sig or rec.get("status") == "failed":
                    st.units.pop(u.key, None)
                elif rec.get("status") == "done":
                    st.units.pop(u.key, None)  # output is gone (else the item was skipped): do it again
            queued = 0
            for u in all_units:
                if u.key in st.units:
                    continue
                try:
                    pid = _ask(lambda u=u: _submit(u))
                except (Exception, SystemExit) as e:
                    if isinstance(e, Outage):
                        raise
                    results[u.key] = client.ComfyError(str(e) or type(e).__name__)
                    continue
                st.units[u.key] = {"prompt_id": pid, "sig": u.sig, "status": "submitted"}
                queued += 1
                if persist:
                    st.save()
            print(f"queue: {queued} submitted, {len(all_units) - queued - len(results)} resumed from "
                  f"{os.path.basename(state_file) if state_file else 'memory'}", flush=True)
            _collect_all(all_units, st, results, persist)
    except Outage as e:
        if persist:
            st.save()
        raise client.ComfyError(f"{e}. Progress is saved in {state_file}; rerun the batch to resume.")

    for item, name, units in work:
        errs = [results[u.key] for u in units if isinstance(results.get(u.key), Exception)]
        if errs:
            print(f"{item['kind']} {name} FAILED {str(errs[0])[:500]}", flush=True)
            failed += 1
        else:
            outs = [results[u.key] for u in units]
            print(f"{item['kind']} {name} ok {', '.join(map(str, outs))}", flush=True)
            ok += 1
    for item in fallback:
        name = item_name(item)
        try:
            res = run_item(item)
            print(f"{item['kind']} {name} ok {res}", flush=True)
            ok += 1
        except (client.ComfyError, OSError, KeyError, TypeError, SystemExit) as e:
            print(f"{item['kind']} {name} FAILED {str(e)[:500]}", flush=True)
            failed += 1
    print(f"done: {ok} ok, {skipped} skipped, {failed} failed", flush=True)
    if persist:
        if failed or any(isinstance(v, Exception) for v in results.values()):
            st.save()
        else:
            st.remove()
    return ok, skipped, failed


def _collect_all(units, st, results, persist):
    pending = [u for u in units if u.key not in results]
    delay = BACKOFF_START
    outage_t0 = None
    while pending:
        progressed = False
        for u in list(pending):
            rec = st.units[u.key]
            try:
                status = server_status(rec["prompt_id"])
                if status == "done":
                    results[u.key] = _collect(u, rec["prompt_id"])
                    rec["status"] = "done"
                elif status == "error":
                    results[u.key] = client.ComfyError(f"ComfyUI reported an error for {rec['prompt_id']}")
                    rec["status"] = "failed"
                elif status == "missing":
                    u.resubmits += 1
                    if u.resubmits > MAX_RESUBMITS:
                        results[u.key] = client.ComfyError(f"prompt {rec['prompt_id']} keeps disappearing")
                        rec["status"] = "failed"
                    else:
                        print(f"queue: {u.key} was lost by the server, submitting again", flush=True)
                        rec["prompt_id"] = _submit(u)
                outage_t0, delay = None, BACKOFF_START
            except Outage:
                raise
            except _ItemError as e:
                results[u.key] = e.orig if isinstance(e.orig, client.ComfyError) else client.ComfyError(str(e.orig) or type(e.orig).__name__)
                rec["status"] = "failed"
            except client.ComfyError as e:
                if _server_down():
                    outage_t0, delay = _outage(outage_t0, delay)
                    break
                results[u.key] = e
                rec["status"] = "failed"
            except Exception as e:
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    results[u.key] = client.ComfyError(f"ComfyUI answered {e.code}")
                    rec["status"] = "failed"
                elif _is_net_error(e):
                    outage_t0, delay = _outage(outage_t0, delay)
                    break
                else:
                    results[u.key] = client.ComfyError(str(e) or type(e).__name__)
                    rec["status"] = "failed"
            if u.key in results:
                pending.remove(u)
                progressed = True
            if persist:
                st.save()
        else:
            if pending and not progressed:
                _sleep(POLL_SECONDS)


def _outage(t0, delay):
    t0 = t0 if t0 is not None else _now()
    if _now() - t0 > MAX_OUTAGE:
        raise Outage(f"ComfyUI at {client.comfy_url()} unreachable for {int(_now() - t0)}s")
    print(f"queue: ComfyUI not reachable, retrying in {int(delay)}s", flush=True)
    _sleep(delay)
    return t0, min(delay * 2, BACKOFF_MAX)
