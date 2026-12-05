"""Async startup & section-by-section refresh (Phase 2):
- bind/listen before URL file, page opens before regen, single-thread draw_gate, ready flag after all sections
- ordered sections (wk -> clock -> 1m -> 3m -> 6m -> 1y) with section version set only after files are written
- non-blocking POST /api/refresh (202), coalescing (max 1 queued round), 429 cooldown
- palette preemption between sections without parallel drawing or half-new cache
- single data snapshot & single render gen id per round
- sync APIs sharing the unified render worker
- JS poller: section swaps after preload, no reload, text/table updates preserving listeners, >5 min slow polling.
"""
import argparse
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("MPLBACKEND", "Agg")
os.environ.setdefault("USAGE_NO_AUTO_UPDATE_CHECK", "1")

from _helpers import read_text, request, scratch, start_server, stop_server, wait_server_ready
from test_clock_palette import write_samples

import usage_history as uh  # noqa: E402

NODE = shutil.which("node")


def make_ctx(data, lang="en", privacy=False):
    a = argparse.Namespace(config=None, data_dir=data, tz="UTC", lang=lang, theme=None, pace=None, palette=None,
                           privacy=privacy, host="127.0.0.1", port=0)
    return uh.Ctx(a)


def seed_week(data):
    write_samples(data)
    d0 = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    with open(os.path.join(data, f"week-{d0}.csv"), "w", encoding="utf-8") as fh:
        fh.write(f"day,date,pct,note\n1,{d0},12,\n")


def _wait_info(info_file, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if os.path.exists(info_file):
            try:
                with open(info_file, encoding="utf-8") as fh:
                    info = json.load(fh)
                if os.path.exists(info.get("token_file", "")):
                    return info
            except (OSError, ValueError):
                pass
        time.sleep(0.02)
    raise AssertionError(f"info file did not appear within {timeout}s")


def _wait_status_ready(url, timeout=30.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        code, body = request(url + "api/status")
        if code == 200:
            j = json.loads(body)
            if j.get("charts_state") == "error":
                raise AssertionError(f"unexpected error state: {j}")
            if j.get("charts_ready") is True:
                return j
        time.sleep(0.05)
    raise AssertionError("charts_ready did not become True")


class AsyncStartupServerTests(unittest.TestCase):
    def _start_threaded_serve(self, ctx):
        stop_ev = threading.Event()
        err_box = []

        def run():
            try:
                uh.serve(ctx, stop_event=stop_ev)
            except Exception as exc:
                err_box.append(exc)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, stop_ev, err_box

    def _stop_threaded_serve(self, t, stop_ev, err_box):
        stop_ev.set()
        t.join(timeout=15)
        self.assertFalse(t.is_alive(), "serve() thread did not stop")
        self.assertEqual(err_box, [])

    def test_page_opens_without_waiting_for_regen(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(os.path.join(data, "breakdown"))
        # Newer breakdown snapshot forces GET / to exercise its non-blocking draw_lock path.
        snap = os.path.join(data, "breakdown", "snap.json")
        with open(snap, "w", encoding="utf-8") as fh:
            json.dump({"sessions": []}, fh)
        future = time.time() + 10
        os.utime(snap, (future, future))

        entered_wk = threading.Event()
        release_wk = threading.Event()
        orig_wk = uh._render_section_wk

        def blocked_wk(ctx, snap, stage_root):
            entered_wk.set()
            self.assertTrue(release_wk.wait(timeout=15))
            return orig_wk(ctx, snap, stage_root)

        ctx = make_ctx(data)
        info_file = os.path.join(data, "history_server.json")
        with mock.patch.object(uh, "_render_section_wk", side_effect=blocked_wk):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                self.assertTrue(entered_wk.wait(timeout=10), "background regen did not start")

                # Page and /api/status must answer immediately even while draw_gate is held.
                t0 = time.monotonic()
                code, body = request(info["url"])
                elapsed = time.monotonic() - t0
                self.assertEqual(code, 200)
                self.assertLess(elapsed, 2.0)
                page = body.decode("utf-8")
                self.assertIn('id="chartstatus"', page)
                self.assertIn('data-pending="1"', page)
                self.assertIn("Updating charts…", page)
                self.assertNotIn("src='data:image/png;base64,'", page)

                code, sbody = request(info["url"] + "api/status")
                self.assertEqual(code, 200)
                st = json.loads(sbody)
                self.assertFalse(st["charts_ready"])
                self.assertEqual(st["charts_state"], "drawing")

                release_wk.set()
                st2 = _wait_status_ready(info["url"])
                self.assertEqual(st2["charts_state"], "ready")

                code, body2 = request(info["url"])
                self.assertEqual(code, 200)
                page2 = body2.decode("utf-8")
                self.assertNotIn('data-pending="1"', page2)
                self.assertIn('id="chartstatus" class="info" role="status" aria-live="polite" hidden', page2)
                self.assertIn("src='data:image/png;base64,", page2)
            finally:
                release_wk.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_url_file_written_after_bind_and_listen(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        info_file = os.path.join(data, "history_server.json")

        events = []
        RealServer = http.server.ThreadingHTTPServer

        class SpyServer(RealServer):
            def server_bind(self):
                events.append(("bind", os.path.exists(info_file)))
                super().server_bind()

            def server_activate(self):
                events.append(("listen", os.path.exists(info_file)))
                super().server_activate()

            def serve_forever(self, poll_interval=0.5):
                events.append(("serve_forever", os.path.exists(info_file)))
                super().serve_forever(poll_interval=poll_interval)

        release = threading.Event()

        def held_wk(*_a):
            release.wait(timeout=15)
            return False

        ctx = make_ctx(data)
        with mock.patch.object(http.server, "ThreadingHTTPServer", SpyServer), \
                mock.patch.object(uh, "_render_section_wk", side_effect=held_wk), \
                mock.patch.object(uh, "_render_section_clock", return_value=None), \
                mock.patch.object(uh, "_render_section_range", return_value=None):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                port = int(info["url"].rsplit(":", 1)[1].rstrip("/"))
                # Single immediate TCP connect + HTTP request (no retries): server is already listening.
                with socket.create_connection(("127.0.0.1", port), timeout=2) as sk:
                    sk.sendall(f"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
                    resp = b""
                    while True:
                        chunk = sk.recv(4096)
                        if not chunk:
                            break
                        resp += chunk
                self.assertTrue(resp.startswith(b"HTTP/1.0 200") or resp.startswith(b"HTTP/1.1 200"), resp[:80])
                self.assertEqual([e[0] for e in events[:2]], ["bind", "listen"])
                self.assertFalse(events[0][1], "history_server.json existed before bind")
                self.assertFalse(events[1][1], "history_server.json existed before listen")
                release.set()
                _wait_status_ready(info["url"])
            finally:
                release.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_ready_flag_set_only_after_all_charts_written_and_versioned_urls(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        seed_week(data)
        info_file = os.path.join(data, "history_server.json")

        entered_1y = threading.Event()
        release_1y = threading.Event()
        orig_range = uh._render_section_range

        def gated_range(ctx, snap, key, stage_root):
            if key == "1y":
                entered_1y.set()
                self.assertTrue(release_1y.wait(timeout=15))
            return orig_range(ctx, snap, key, stage_root)

        ctx = make_ctx(data)
        with mock.patch.object(uh, "_render_section_range", side_effect=gated_range):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                self.assertTrue(entered_1y.wait(timeout=20))
                # wk..6m finished, 1y has NOT returned -> earlier sections ready, charts_ready must still be False.
                code, sbody = request(info["url"] + "api/status")
                self.assertEqual(code, 200)
                st = json.loads(sbody)
                self.assertFalse(st["charts_ready"])
                self.assertEqual(st["charts_state"], "drawing")
                for done_k in ("wk", "clock", "1m", "3m", "6m"):
                    self.assertIsNotNone(st["sections"][done_k], done_k)
                self.assertIsNone(st["sections"]["1y"])

                release_1y.set()
                _wait_status_ready(info["url"])

                hist = os.path.join(data, "history")
                expected_pngs = (
                    "clock-1d.png", "clock-wk-ot.png",
                    "history-1m.png", "history-3m.png", "history-6m.png", "history-1y.png",
                    "week-current.png", "week-daily.png", "week-hourly.png",
                    "week-daily-new.png", "week-hourly-new.png",
                )
                for fn in expected_pngs:
                    p = os.path.join(hist, fn)
                    self.assertTrue(os.path.isfile(p), f"missing {fn} when charts_ready became True")
                    with open(p, "rb") as fh:
                        self.assertEqual(fh.read(4), b"\x89PNG", fn)

                page = request(info["url"])[1].decode("utf-8")
                self.assertNotIn('data-pending="1"', page)
                m1 = re.search(r"src='week-daily\.png\?v=(\d+)'", page)
                m2 = re.search(r"src='week-hourly\.png\?v=(\d+)'", page)
                self.assertIsNotNone(m1, "week-daily.png missing ?v=")
                self.assertIsNotNone(m2, "week-hourly.png missing ?v=")
                ver1 = m1.group(1)

                # Subsequent render produces a new ?v= to prevent browser cache ghosting.
                time.sleep(0.01)
                uh.render_history(ctx)
                page2 = request(info["url"])[1].decode("utf-8")
                m1b = re.search(r"src='week-daily\.png\?v=(\d+)'", page2)
                self.assertIsNotNone(m1b)
                self.assertNotEqual(m1b.group(1), ver1)
            finally:
                release_1y.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_regen_runs_in_single_thread_with_draw_lock_no_parallel_drawing(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        write_samples(data)
        info_file = os.path.join(data, "history_server.json")

        tracker_lock = threading.Lock()
        active = {"n": 0, "max": 0}
        threads = []
        entered = threading.Event()
        release = threading.Event()

        orig_wk = uh._render_section_wk
        orig_clock = uh._render_section_clock
        orig_range = uh._render_section_range
        orig_pal = uh.render_palette

        def track(fn, label_fn, gate=False):
            def wrapped(*a, **kw):
                with tracker_lock:
                    active["n"] += 1
                    active["max"] = max(active["max"], active["n"])
                    threads.append((label_fn(*a), threading.get_ident()))
                if gate:
                    entered.set()
                    release.wait(timeout=15)
                try:
                    return fn(*a, **kw)
                finally:
                    with tracker_lock:
                        active["n"] -= 1
            return wrapped

        ctx = make_ctx(data)
        with mock.patch.object(uh, "_render_section_wk", side_effect=track(orig_wk, lambda *_: "wk", gate=True)), \
                mock.patch.object(uh, "_render_section_clock", side_effect=track(orig_clock, lambda *_: "clock")), \
                mock.patch.object(uh, "_render_section_range", side_effect=track(orig_range, lambda _c, _s, k, *_r: k)), \
                mock.patch.object(uh, "render_palette", side_effect=track(orig_pal, lambda *_: "render_palette")):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                self.assertTrue(entered.wait(timeout=10))
                tok = read_text(info["token_file"])

                pal_done = threading.Event()
                pal_res = {}

                def call_palette():
                    h = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}
                    pal_res["out"] = request(
                        info["url"] + "api/palette/render", "POST", h,
                        json.dumps({"name": "gold-sky", "patterns": False, "clock": "wk", "mode": "ot", "dial": "24"}).encode(),
                    )
                    pal_done.set()

                pt = threading.Thread(target=call_palette, daemon=True)
                pt.start()
                # Palette draw must block on draw_gate while wk is drawing.
                self.assertFalse(pal_done.wait(timeout=0.3), "render_palette ran in parallel with startup regen")

                release.set()
                self.assertTrue(pal_done.wait(timeout=30))
                pt.join(timeout=5)
                self.assertEqual(pal_res["out"][0], 200)
                _wait_status_ready(info["url"])

                self.assertEqual(active["max"], 1, f"parallel drawing detected: {threads}")
                startup_calls = [(name, tid) for name, tid in threads if name in uh.ROUND_SECTIONS]
                self.assertEqual([n for n, _ in startup_calls], list(uh.ROUND_SECTIONS))
                self.assertEqual(len({tid for _, tid in startup_calls}), 1)
                self.assertNotEqual(startup_calls[0][1], t.ident)
            finally:
                release.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_startup_regen_failure_sets_error_state(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        info_file = os.path.join(data, "history_server.json")

        ctx = make_ctx(data, privacy=True)
        with mock.patch.object(uh, "_render_section_clock", side_effect=RuntimeError("boom-secret")):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                t0 = time.time()
                st = None
                while time.time() - t0 < 15:
                    code, body = request(info["url"] + "api/status")
                    if code == 200:
                        j = json.loads(body)
                        if j.get("charts_state") == "error":
                            st = j
                            break
                    time.sleep(0.05)
                self.assertIsNotNone(st, "charts_state did not reach error")
                self.assertFalse(st["charts_ready"])
                self.assertEqual(st["charts_error"], "render failed")
            finally:
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_subprocess_async_start_and_manual_refresh_nonblocking(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        proc, info = start_server(
            ["usage_history.py", "serve", "--data-dir", data, "--tz", "UTC", "--port", "0"],
            os.path.join(data, "history_server.json"),
            wait_ready=False,
        )
        try:
            code, page = request(info["url"])
            self.assertEqual(code, 200)
            self.assertIn(b'id="chartstatus"', page)
            st = wait_server_ready(info["url"], wait=30, proc=proc)
            self.assertTrue(st["charts_ready"])
            self.assertEqual(st["charts_state"], "ready")

            page2 = request(info["url"])[1].decode("utf-8")
            self.assertIn("fetch('/api/refresh',{method:'POST'", page2)
            # Phase 2 manual refresh shares window.usageStartPoll instead of location.reload().
            self.assertIn("window.usageStartPoll", page2)
            rb_block = page2[page2.index("rb.onclick=function"):]
            self.assertNotIn("location.reload()", rb_block)

            tok = read_text(info["token_file"])
            h = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}
            code, body = request(info["url"] + "api/manual", "POST", h, json.dumps({"pct": "25"}).encode())
            self.assertEqual(code, 200, body)
            self.assertTrue(json.loads(body)["ok"])
        finally:
            stop_server(proc)

    def test_sections_ready_in_order_and_version_set_only_after_write(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        seed_week(data)
        info_file = os.path.join(data, "history_server.json")

        order = []
        gates = {k: (threading.Event(), threading.Event()) for k in uh.ROUND_SECTIONS}
        orig_wk = uh._render_section_wk
        orig_clock = uh._render_section_clock
        orig_range = uh._render_section_range

        def wrap_sec(k, fn):
            def inner(*a):
                order.append(k)
                gates[k][0].set()
                self.assertTrue(gates[k][1].wait(timeout=15), k)
                return fn(*a)
            return inner

        ctx = make_ctx(data)
        with mock.patch.object(uh, "_render_section_wk", side_effect=wrap_sec("wk", orig_wk)), \
                mock.patch.object(uh, "_render_section_clock", side_effect=wrap_sec("clock", orig_clock)), \
                mock.patch.object(uh, "_render_section_range", side_effect=lambda c, s, k, sr: wrap_sec(k, orig_range)(c, s, k, sr)):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                hist = os.path.join(data, "history")
                section_files = {
                    "wk": ["week-current.png", "week-daily.png", "week-hourly.png", "week-current.json"],
                    "clock": ["clock-1d.png", "clock-wk-ot.png"],
                    "1m": ["history-1m.png"],
                    "3m": ["history-3m.png"],
                    "6m": ["history-6m.png"],
                    "1y": ["history-1y.png"],
                }
                for idx, sec in enumerate(uh.ROUND_SECTIONS):
                    self.assertTrue(gates[sec][0].wait(timeout=15), sec)
                    st_before = json.loads(request(info["url"] + "api/status")[1])
                    self.assertIsNone(st_before["sections"][sec], f"{sec} version set before write finished")
                    gates[sec][1].set()
                    if idx + 1 < len(uh.ROUND_SECTIONS):
                        nxt = uh.ROUND_SECTIONS[idx + 1]
                        self.assertTrue(gates[nxt][0].wait(timeout=15), nxt)
                        st_after = json.loads(request(info["url"] + "api/status")[1])
                        self.assertIsNotNone(st_after["sections"][sec], f"{sec} version missing after write")
                        self.assertIsNone(st_after["sections"][nxt], f"{nxt} version set prematurely")
                        self.assertFalse(st_after["charts_ready"])
                    else:
                        st_after = _wait_status_ready(info["url"])
                    for fn in section_files[sec]:
                        fp = os.path.join(hist, fn)
                        self.assertTrue(os.path.isfile(fp), f"{fn} missing after {sec} ready")
                        if fn.endswith(".png"):
                            with open(fp, "rb") as fh:
                                self.assertEqual(fh.read(4), b"\x89PNG", fn)
                self.assertEqual(order, list(uh.ROUND_SECTIONS))
                self.assertEqual(len(set(st_after["sections"].values())), 1)
                self.assertEqual(st_after["completed_round"], 1)
            finally:
                for _, rel in gates.values():
                    rel.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_manual_refresh_nonblocking_coalescing_and_cooldown(self):
        import grok_usage_reader
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        write_samples(data)
        info_file = os.path.join(data, "history_server.json")

        read_calls = []
        entered_r2 = threading.Event()
        release_r2 = threading.Event()
        entered_r3 = threading.Event()
        release_r3 = threading.Event()

        def fake_read(timeout=60.0):
            n = len(read_calls) + 1
            read_calls.append(n)
            if n == 1:
                entered_r2.set()
                self.assertTrue(release_r2.wait(timeout=15))
                return {"pct": 41.0, "reset_at": None}
            if n == 2:
                entered_r3.set()
                self.assertTrue(release_r3.wait(timeout=15))
                return {"pct": 42.0, "reset_at": None}
            return {"pct": 43.0, "reset_at": None}

        ctx = make_ctx(data)
        with mock.patch.object(grok_usage_reader, "read_usage", side_effect=fake_read):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                _wait_status_ready(info["url"])
                tok = read_text(info["token_file"])
                hdr = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}

                # First refresh returns 202 immediately without blocking on read_usage.
                t0 = time.monotonic()
                c1, b1 = request(info["url"] + "api/refresh", "POST", hdr, b"{}")
                self.assertLess(time.monotonic() - t0, 1.0)
                j1 = json.loads(b1)
                self.assertEqual(c1, 202, b1)
                self.assertTrue(j1["ok"])
                self.assertEqual(j1["round"], 2)
                self.assertFalse(j1["merged"])

                self.assertTrue(entered_r2.wait(timeout=10))
                st = json.loads(request(info["url"] + "api/status")[1])
                self.assertTrue(st["busy"])
                self.assertEqual(st["phase"], "read")
                self.assertEqual(st["round"], 2)

                # Rapid clicks while refresh round 2 is still running join round 2: no second read, nothing queued.
                merged_rounds = []
                for _ in range(4):
                    cm, bm = request(info["url"] + "api/refresh", "POST", hdr, b"{}")
                    jm = json.loads(bm)
                    self.assertEqual(cm, 202, bm)
                    self.assertTrue(jm["ok"])
                    self.assertTrue(jm["merged"])
                    self.assertFalse(jm["queued"])
                    merged_rounds.append(jm["round"])
                self.assertEqual(merged_rounds, [2, 2, 2, 2])
                st = json.loads(request(info["url"] + "api/status")[1])
                self.assertIsNone(st["pending_round"])

                release_r2.set()
                deadline = time.time() + 30
                while time.time() < deadline:
                    st_end = json.loads(request(info["url"] + "api/status")[1])
                    if st_end["completed_round"] >= 2 and st_end["pending_round"] is None and not st_end["busy"]:
                        break
                    time.sleep(0.05)
                self.assertEqual(st_end["completed_round"], 2)
                self.assertFalse(entered_r3.is_set())
                self.assertEqual(len(read_calls), 1)

                # Clicking again while idle within cooldown returns 429.
                c_cd, b_cd = request(info["url"] + "api/refresh", "POST", hdr, b"{}")
                j_cd = json.loads(b_cd)
                self.assertEqual(c_cd, 429, b_cd)
                self.assertEqual(j_cd["error"], "cooldown")
                self.assertGreater(j_cd["retry_in"], 0)
            finally:
                release_r2.set()
                release_r3.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_clicks_during_startup_draw_queue_exactly_one_refresh_round(self):
        import grok_usage_reader
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        write_samples(data)
        info_file = os.path.join(data, "history_server.json")
        read_calls = []
        entered_wk = threading.Event()
        release_wk = threading.Event()
        real_wk = uh._render_section_wk

        def blocking_wk(ctx, snap, stage_root):
            if not entered_wk.is_set():
                entered_wk.set()
                self.assertTrue(release_wk.wait(timeout=15))
            return real_wk(ctx, snap, stage_root)

        def fake_read(timeout=60.0):
            read_calls.append(1)
            return {"pct": 41.0, "reset_at": None}

        ctx = make_ctx(data)
        with mock.patch.object(grok_usage_reader, "read_usage", side_effect=fake_read), \
                mock.patch.object(uh, "_render_section_wk", side_effect=blocking_wk):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                self.assertTrue(entered_wk.wait(timeout=10))  # startup round 1 (no read) is drawing
                tok = read_text(info["token_file"])
                hdr = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}
                rounds = []
                for _ in range(3):
                    c, b = request(info["url"] + "api/refresh", "POST", hdr, b"{}")
                    self.assertEqual(c, 202, b)
                    j = json.loads(b)
                    self.assertTrue(j["queued"])
                    rounds.append(j["round"])
                self.assertEqual(rounds, [2, 2, 2])
                self.assertEqual(read_calls, [])
                release_wk.set()
                deadline = time.time() + 30
                while time.time() < deadline:
                    st = json.loads(request(info["url"] + "api/status")[1])
                    if st["completed_round"] >= 2 and st["pending_round"] is None and not st["busy"]:
                        break
                    time.sleep(0.05)
                self.assertEqual(st["completed_round"], 2)
                self.assertEqual(len(read_calls), 1)
            finally:
                release_wk.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_page_data_matches_finished_round_and_follows_privacy(self):
        for privacy in (False, True):
            with self.subTest(privacy=privacy):
                d = scratch()
                self.addCleanup(shutil.rmtree, d, True)
                data = os.path.join(d, "data")
                os.makedirs(data)
                seed_week(data)
                ctx = make_ctx(data, privacy=privacy)
                t, stop_ev, err_box = self._start_threaded_serve(ctx)
                try:
                    info = _wait_info(os.path.join(data, "history_server.json"))
                    _wait_status_ready(info["url"])
                    st = json.loads(request(info["url"] + "api/status")[1])
                    c, b = request(info["url"] + "api/page-data")  # read-only: no token needed
                    self.assertEqual(c, 200, b)
                    j = json.loads(b)
                    self.assertTrue(j["ok"])
                    self.assertEqual(j["gen"], st["gen"])
                    self.assertEqual(j["round"], st["completed_round"])
                    self.assertEqual(set(j["ranges"]), {"1m", "3m", "6m", "1y"})
                    self.assertTrue(j["last_update"])
                    text = json.dumps({k: v for k, v in j.items() if k != "ledger"}, ensure_ascii=False)
                    if privacy:  # word-free like the page: no English labels, no zone name
                        for word in ("Updated", "UTC", "No ", "Week"):
                            self.assertNotIn(word, text)
                finally:
                    self._stop_threaded_serve(t, stop_ev, err_box)

    def test_palette_preempts_between_sections_no_parallel_and_cache_consistent(self):
        import grok_usage_reader
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        seed_week(data)
        info_file = os.path.join(data, "history_server.json")

        events = []
        active = {"n": 0, "max": 0}
        lock = threading.Lock()
        round_num = {"n": 0}
        wk_r2_entered = threading.Event()
        wk_r2_release = threading.Event()
        clock_r2_release = threading.Event()

        orig_wk = uh._render_section_wk
        orig_clock = uh._render_section_clock
        orig_range = uh._render_section_range
        orig_pal = uh.render_palette

        def track_wk(ctx, snap, stage_root):
            round_num["n"] += 1
            rn = round_num["n"]
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
                events.append(("wk_start", rn))
            if rn == 2:
                wk_r2_entered.set()
                self.assertTrue(wk_r2_release.wait(timeout=15))
            try:
                return orig_wk(ctx, snap, stage_root)
            finally:
                with lock:
                    active["n"] -= 1
                    events.append(("wk_end", rn))

        def track_clock(ctx, snap, stage_root):
            rn = round_num["n"]
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
                events.append(("clock_start", rn))
            if rn == 2:
                self.assertTrue(clock_r2_release.wait(timeout=15))
            try:
                return orig_clock(ctx, snap, stage_root)
            finally:
                with lock:
                    active["n"] -= 1
                    events.append(("clock_end", rn))

        def track_range(ctx, snap, key, stage_root):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            try:
                return orig_range(ctx, snap, key, stage_root)
            finally:
                with lock:
                    active["n"] -= 1

        def track_pal(*a, **kw):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
                events.append(("pal_start", round_num["n"]))
            try:
                return orig_pal(*a, **kw)
            finally:
                with lock:
                    active["n"] -= 1
                    events.append(("pal_end", round_num["n"]))

        ctx = make_ctx(data)
        with mock.patch.object(grok_usage_reader, "read_usage", return_value={"pct": 55.0, "reset_at": None}), \
                mock.patch.object(uh, "_render_section_wk", side_effect=track_wk), \
                mock.patch.object(uh, "_render_section_clock", side_effect=track_clock), \
                mock.patch.object(uh, "_render_section_range", side_effect=track_range), \
                mock.patch.object(uh, "render_palette", side_effect=track_pal):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                st1 = _wait_status_ready(info["url"])
                gen1 = st1["gen"]
                tok = read_text(info["token_file"])
                hdr = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}

                c_ref, b_ref = request(info["url"] + "api/refresh", "POST", hdr, b"{}")
                self.assertEqual(c_ref, 202, b_ref)
                self.assertTrue(wk_r2_entered.wait(timeout=15))

                pal_res = {}
                pal_done = threading.Event()

                def call_pal():
                    pal_res["out"] = request(
                        info["url"] + "api/palette/render", "POST", hdr,
                        json.dumps({"name": "gold-sky", "patterns": False, "clock": "wk", "mode": "ot", "dial": "24"}).encode(),
                    )
                    pal_done.set()

                pt = threading.Thread(target=call_pal, daemon=True)
                pt.start()
                self.assertFalse(pal_done.wait(timeout=0.25), "palette ran in parallel with wk")

                # Release wk while clock is still gated -> palette must preempt BEFORE clock starts.
                wk_r2_release.set()
                self.assertTrue(pal_done.wait(timeout=20))
                pt.join(timeout=5)
                self.assertEqual(pal_res["out"][0], 200)
                pj = json.loads(pal_res["out"][1])
                self.assertEqual(pj["v"], gen1)
                self.assertFalse(pj["cached"])
                # Verify pal_end occurred BEFORE clock_start of round 2.
                pal_idx = events.index(("pal_end", 2))
                self.assertNotIn(("clock_start", 2), events[:pal_idx])

                clock_r2_release.set()
                deadline = time.time() + 30
                while time.time() < deadline:
                    st2 = json.loads(request(info["url"] + "api/status")[1])
                    if st2["completed_round"] >= 2:
                        break
                    time.sleep(0.05)
                self.assertEqual(st2["completed_round"], 2)
                gen2 = st2["gen"]
                self.assertNotEqual(gen2, gen1)
                self.assertEqual(active["max"], 1, f"parallel drawing detected: {events}")

                # Round 2 committed gen2 -> gold-sky (drawn at gen1) must now be stale and redrawn cleanly.
                c_p2, b_p2 = request(
                    info["url"] + "api/palette/render", "POST", hdr,
                    json.dumps({"name": "gold-sky", "patterns": False, "clock": "wk", "mode": "ot", "dial": "24"}).encode(),
                )
                self.assertEqual(c_p2, 200)
                pj2 = json.loads(b_p2)
                self.assertEqual(pj2["v"], gen2)
                self.assertFalse(pj2["cached"])
            finally:
                wk_r2_release.set()
                clock_r2_release.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_single_snapshot_and_single_gen_per_round(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        seed_week(data)
        info_file = os.path.join(data, "history_server.json")

        seen_clock_samples = []
        seen_range_peaks = []
        wk_done = threading.Event()
        release_clock = threading.Event()
        gen_writes = []
        orig_wk = uh._render_section_wk
        orig_draw_clock = uh.draw_clock
        orig_draw_range = uh.draw_range
        orig_new_gen = uh._new_gen
        orig_load_weeks = uh.load_weeks

        load_weeks_calls = []

        def spy_load_weeks(ctx):
            load_weeks_calls.append(1)
            return orig_load_weeks(ctx)

        def spy_wk(ctx, snap, stage_root):
            try:
                return orig_wk(ctx, snap, stage_root)
            finally:
                wk_done.set()

        def spy_clock(ctx, samples, cks, colors, path, *a, **kw):
            self.assertTrue(release_clock.wait(timeout=15))
            seen_clock_samples.append(([v for _, v in samples], len(cks)))
            return orig_draw_clock(ctx, samples, cks, colors, path, *a, **kw)

        def spy_range(ctx, S, path, now, zl):
            seen_range_peaks.append((S["key"], [w["peak"] for w in S["weeks"]]))
            return orig_draw_range(ctx, S, path, now, zl)

        def spy_new_gen(ctx, names, gen=None):
            res = orig_new_gen(ctx, names, gen=gen)
            gen_writes.append(res)
            return res

        ctx = make_ctx(data)
        with mock.patch.object(uh, "load_weeks", side_effect=spy_load_weeks), \
                mock.patch.object(uh, "_render_section_wk", side_effect=spy_wk), \
                mock.patch.object(uh, "draw_clock", side_effect=spy_clock), \
                mock.patch.object(uh, "draw_range", side_effect=spy_range), \
                mock.patch.object(uh, "_new_gen", side_effect=spy_new_gen):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                self.assertTrue(wk_done.wait(timeout=15))

                # Mutate CSV files mid-round AFTER wk finished and BEFORE clock starts.
                with open(os.path.join(data, "samples.csv"), "a", encoding="utf-8") as fh:
                    fh.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')},77.77\n")
                d0 = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
                with open(os.path.join(data, f"week-{d0}.csv"), "a", encoding="utf-8") as fh:
                    fh.write(f"2,{d0},77.77,\n")
                uh.add_checkin(ctx, "late-user", "after-snapshot")

                release_clock.set()
                st = _wait_status_ready(info["url"])

                # Round 1 read weeks once (plus initial pending rewrite_page); test Round 2 refresh too.
                self.assertEqual(len(gen_writes), 1)
                self.assertEqual(st["gen"], gen_writes[0])
                for vals, ck_len in seen_clock_samples:
                    self.assertNotIn(77.77, vals)
                    self.assertEqual(ck_len, 0)
                for _k, peaks in seen_range_peaks:
                    self.assertNotIn(77.77, peaks)

                # Trigger Round 2 via /api/refresh (with mocked read_usage) and assert each CSV source is read strictly once.
                import grok_usage_reader
                import usage_checkins
                load_weeks_calls.clear()
                sample_calls = []
                event_calls = []
                orig_load_samples = usage_checkins.load_samples
                orig_load_events = uh.load_events
                tok = read_text(info["token_file"])
                hdr = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}
                with mock.patch.object(grok_usage_reader, "read_usage", return_value={"pct": 50.0, "reset_at": None}), \
                        mock.patch.object(usage_checkins, "load_samples",
                                          side_effect=lambda *a, **kw: (sample_calls.append(1), orig_load_samples(*a, **kw))[1]), \
                        mock.patch.object(uh, "load_events",
                                          side_effect=lambda *a, **kw: (event_calls.append(1), orig_load_events(*a, **kw))[1]):
                    c_ref, b_ref = request(info["url"] + "api/refresh", "POST", hdr, b"{}")
                    self.assertEqual(c_ref, 202, b_ref)
                    deadline = time.time() + 30
                    while time.time() < deadline:
                        st2 = json.loads(request(info["url"] + "api/status")[1])
                        if st2["completed_round"] >= 2:
                            break
                        time.sleep(0.05)
                    self.assertEqual(st2["completed_round"], 2)
                self.assertEqual(len(load_weeks_calls), 1)
                self.assertEqual(len(sample_calls), 1)
                self.assertEqual(len(event_calls), 1)
                self.assertEqual(len(gen_writes), 2)
                self.assertEqual(st2["gen"], gen_writes[1])
            finally:
                release_clock.set()
                self._stop_threaded_serve(t, stop_ev, err_box)

    def test_sync_apis_share_unified_draw_mechanism(self):
        d = scratch()
        self.addCleanup(shutil.rmtree, d, True)
        data = os.path.join(d, "data")
        os.makedirs(data)
        write_samples(data)
        info_file = os.path.join(data, "history_server.json")

        active = {"n": 0, "max": 0}
        lock = threading.Lock()
        entered_wk = threading.Event()
        release_wk = threading.Event()
        orig_wk = uh._render_section_wk
        orig_clock = uh._render_section_clock
        orig_range = uh._render_section_range
        calls = {"n": 0}

        def wrap_wk(ctx, snap, sr):
            calls["n"] += 1
            if calls["n"] == 1:
                entered_wk.set()
                self.assertTrue(release_wk.wait(timeout=15))
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            try:
                return orig_wk(ctx, snap, sr)
            finally:
                with lock:
                    active["n"] -= 1

        def wrap_other(fn):
            def inner(*a):
                with lock:
                    active["n"] += 1
                    active["max"] = max(active["max"], active["n"])
                try:
                    return fn(*a)
                finally:
                    with lock:
                        active["n"] -= 1
            return inner

        ctx = make_ctx(data)
        with mock.patch.object(uh, "_render_section_wk", side_effect=wrap_wk), \
                mock.patch.object(uh, "_render_section_clock", side_effect=wrap_other(orig_clock)), \
                mock.patch.object(uh, "_render_section_range", side_effect=wrap_other(orig_range)):
            t, stop_ev, err_box = self._start_threaded_serve(ctx)
            try:
                info = _wait_info(info_file)
                self.assertTrue(entered_wk.wait(timeout=15))
                tok = read_text(info["token_file"])
                hdr = {"Origin": info["url"].rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": tok}

                ck_done = threading.Event()
                ck_out = {}

                def post_checkin():
                    ck_out["res"] = request(info["url"] + "api/checkin", "POST", hdr,
                                            json.dumps({"name": "alice", "note": "sync-test"}).encode())
                    ck_done.set()

                ct = threading.Thread(target=post_checkin, daemon=True)
                ct.start()
                self.assertFalse(ck_done.wait(timeout=0.3), "checkin returned before unified render finished")

                release_wk.set()
                self.assertTrue(ck_done.wait(timeout=30))
                ct.join(timeout=5)
                self.assertEqual(ck_out["res"][0], 200, ck_out["res"][1])
                self.assertEqual(active["max"], 1)
                st = json.loads(request(info["url"] + "api/status")[1])
                self.assertGreaterEqual(st["completed_round"], 2)
                self.assertIn("alice", read_text(os.path.join(data, "checkins.csv")))
            finally:
                release_wk.set()
                self._stop_threaded_serve(t, stop_ev, err_box)


HARNESS = r"""
var nowMs = 1000000;
Date.now = function () { return nowMs; };
function mkEl(tag) {
  var e = {
    tagName: String(tag || 'div').toUpperCase(),
    _id: '', className: '', dataset: {}, style: {
      setProperty: function (k, v) { this[k] = v; }
    },
    attrs: {}, children: [], parentNode: null, hidden: false,
    _src: '', _text: '', listeners: {}, colSpan: 1, scrollTop: 0,
    setAttribute: function (k, v) {
      this.attrs[k] = String(v);
      if (k.indexOf('data-') === 0) {
        var dk = k.slice(5).replace(/-([a-z])/g, function (_, c) { return c.toUpperCase(); });
        this.dataset[dk] = String(v);
      }
      if (k === 'id') this.id = String(v);
    },
    getAttribute: function (k) {
      if (k === 'src') return this._src;
      if (k === 'class') return this.className;
      return (k in this.attrs) ? this.attrs[k] : null;
    },
    appendChild: function (c) {
      if (c.parentNode && c.parentNode !== this && c.parentNode.removeChild) c.parentNode.removeChild(c);
      c.parentNode = this;
      this.children.push(c);
      return c;
    },
    insertBefore: function (c, ref) {
      if (c.parentNode && c.parentNode.removeChild) c.parentNode.removeChild(c);
      c.parentNode = this;
      var i = ref ? this.children.indexOf(ref) : -1;
      if (i >= 0) this.children.splice(i, 0, c);
      else this.children.unshift(c);
      return c;
    },
    removeChild: function (c) {
      var i = this.children.indexOf(c);
      if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; }
      return c;
    },
    replaceChild: function (n, o) {
      var i = this.children.indexOf(o);
      if (i >= 0) { n.parentNode = this; o.parentNode = null; this.children[i] = n; }
      return o;
    },
    addEventListener: function (t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
    querySelectorAll: function (sel) {
      var out = [];
      function walk(node) {
        (node.children || []).forEach(function (ch) {
          if (matches(ch, sel)) out.push(ch);
          walk(ch);
        });
      }
      walk(this);
      return out;
    },
    querySelector: function (sel) { return this.querySelectorAll(sel)[0] || null; }
  };
  Object.defineProperty(e, 'id', {
    get: function () { return this._id; },
    set: function (v) { this._id = String(v); els[this._id] = this; }
  });
  Object.defineProperty(e, 'firstChild', {get: function () { return this.children[0] || null; }});
  Object.defineProperty(e, 'src', {
    get: function () { return this._src; },
    set: function (v) { this._src = String(v); this.attrs.src = this._src; }
  });
  Object.defineProperty(e, 'textContent', {
    get: function () {
      if (!this.children.length) return this._text;
      return this.children.map(function (c) { return c.textContent != null ? c.textContent : (c._text || ''); }).join('');
    },
    set: function (v) { this.children = []; this._text = v == null ? '' : String(v); }
  });
  return e;
}
function matches(el, sel) {
  if (sel === '[data-wv]') return 'data-wv' in el.attrs;
  if (sel === '[data-i][aria-pressed="true"]') return ('data-i' in el.attrs) && el.attrs['aria-pressed'] === 'true';
  if (sel === '.hscroll') return (el.className || '').split(/\s+/).indexOf('hscroll') >= 0;
  if (sel === '.clkbar') return (el.className || '').split(/\s+/).indexOf('clkbar') >= 0;
  if (sel === '.clocks') return (el.className || '').split(/\s+/).indexOf('clocks') >= 0;
  if (sel === '.chart-pending') return (el.className || '').split(/\s+/).indexOf('chart-pending') >= 0;
  if (sel === '.warn') return (el.className || '').split(/\s+/).indexOf('warn') >= 0;
  if (sel === '.tables table') return el.tagName === 'TABLE';
  if (sel === 'tr') return el.tagName === 'TR';
  var m = /^img\[data-f='([^']+)'\]$/.exec(sel);
  if (m) return el.tagName === 'IMG' && el.dataset.f === m[1];
  return false;
}

var els = {};
function reg(id, tag) { var e = mkEl(tag || 'div'); e.id = id; els[id] = e; return e; }
var chartstatus = reg('chartstatus');
chartstatus.dataset = {pending: %(pending)s};
chartstatus.textContent = %(initial_text)s;
chartstatus.hidden = %(initial_hidden)s;

var chartstr = reg('chartstr', 'script');
chartstr.textContent = JSON.stringify({
  updating: 'UPDATING', failed: 'FAILED', week_empty: 'NO_WEEK', gen: %(initial_gen)s,
  wkhot: {tabs: {week: [1,1,10,5], daily: [12,1,10,5]}, units: {day: [1,7,8,4], hour: [10,7,8,4]},
          order: [80,7,15,4], tab_week: 'Week', tab_daily: 'Daily', unit_day: 'Day', unit_hour: 'Hour',
          order_new: 'Newest', day_fmt: 'Day {d}'}
});

var lastEl = reg('last', 'span'); lastEl.textContent = 'Last: 00:00';
var navBtn = reg('nav-wk', 'button'); var navClicks = 0; navBtn.addEventListener('click', function () { navClicks++; });

var pWk = reg('p-wk', 'section'); pWk.className = 'on';
var pWkClicks = 0; pWk.addEventListener('click', function () { pWkClicks++; });
if (%(pending)s === '0') {
  var wv0 = mkEl('div'); wv0.setAttribute('data-wv', 'week');
  var wim = mkEl('img'); wim.setAttribute('data-f', 'week-current.png'); wim.src = 'data:orig-wk';
  wv0.appendChild(wim); pWk.appendChild(wv0);
} else {
  var wph = mkEl('div'); wph.className = 'info chart-pending'; wph.textContent = 'UPDATING';
  pWk.appendChild(wph);
}

var pClk = reg('p-clock', 'section');
var clkbar = mkEl('div'); clkbar.className = 'clkbar'; clkbar.hidden = %(pending)s === '1'; els.clkbar = clkbar; pClk.appendChild(clkbar);
var clocksBox = mkEl('div'); clocksBox.className = 'clocks'; pClk.appendChild(clocksBox);
if (%(pending)s === '0') {
  var f1 = mkEl('figure'), c1 = reg('clk1img', 'img'); c1.setAttribute('data-f', 'clock-1d.png'); c1.src = 'data:orig-c1'; f1.appendChild(c1);
  var f2 = mkEl('figure'), c2 = reg('clkimg', 'img'); c2.setAttribute('data-f', 'clock-wk-ot.png'); c2.src = 'data:orig-c2'; f2.appendChild(c2);
  clocksBox.appendChild(f1); clocksBox.appendChild(f2);
} else {
  var cph = mkEl('div'); cph.className = 'info chart-pending'; cph.textContent = 'UPDATING';
  clocksBox.appendChild(cph);
}

['1m', '3m', '6m', '1y'].forEach(function (k) {
  var s = reg('p-' + k, 'section');
  if (%(pending)s === '0') {
    var im = mkEl('img'); im.setAttribute('data-f', 'history-' + k + '.png'); im.src = 'data:orig-' + k; s.appendChild(im);
  } else {
    var ph = mkEl('div'); ph.className = 'info chart-pending'; ph.textContent = 'UPDATING'; s.appendChild(ph);
  }
  var tbls = mkEl('div'); tbls.className = 'tables';
  var t0 = mkEl('table'), tb0 = mkEl('tbody'), th0 = mkEl('tr'); tb0.appendChild(th0);
  var td0 = mkEl('tr'); td0.appendChild(mkEl('td')); tb0.appendChild(td0); t0.appendChild(tb0);
  var t1 = mkEl('table'), tb1 = mkEl('tbody'), th1 = mkEl('tr'); tb1.appendChild(th1); t1.appendChild(tb1);
  tbls.appendChild(t0); tbls.appendChild(t1); s.appendChild(tbls);
});

var document = {
  getElementById: function (id) { return els[id] || null; },
  createElement: mkEl,
  createTextNode: function (t) { return {_text: String(t)}; }
};
var location = {
  protocol: %(protocol)s,
  reloadCount: 0,
  reload: function () { this.reloadCount++; }
};
var hookCalls = {wkSync: 0, selSync: 0, gauge: 0, palSync: 0, palRefresh: 0, tipSync: 0, subSync: 0, ledger: 0};
var window = {
  usageWkSync: function () { hookCalls.wkSync++; },
  usageSelSync: function () { hookCalls.selSync++; },
  usageGaugeUpdate: function (m) { hookCalls.gauge++; hookCalls.gaugeMeta = m; },
  usagePaletteSync: function () { hookCalls.palSync++; },
  usagePaletteState: function () { return {isDefaultPal: %(is_default_pal)s, isDefaultClock: %(is_default_clock)s}; },
  usagePaletteRefresh: function () { hookCalls.palRefresh++; },
  usageClockTipSync: function () { hookCalls.tipSync++; },
  usageClockSubSync: function () { hookCalls.subSync++; },
  usageLedgerRender: function () { hookCalls.ledger++; }
};

var preloadLog = [], manualImageGate = %(manual_image_gate)s, pendingImgs = [];
function Image() {
  var me = this;
  Object.defineProperty(this, 'src', {
    set: function (u) {
      preloadLog.push(u);
      var fire = function () { if (me.onload) me.onload(); };
      if (manualImageGate) pendingImgs.push(fire);
      else Promise.resolve().then(fire);
    }
  });
}

var nextTimerId = 1, activeTimers = {}, timerDelays = [];
var stepAdvanceMs = %(step_advance_ms)s;
function setTimeout(fn, ms) {
  var id = nextTimerId++;
  activeTimers[id] = ms;
  timerDelays.push(ms);
  Promise.resolve().then(function () {
    if (!(id in activeTimers)) return;
    delete activeTimers[id];
    nowMs += stepAdvanceMs;
    fn();
  });
  return id;
}
function clearTimeout(id) { delete activeTimers[id]; }

var responses = %(responses)s, pageDataBody = %(page_data)s, wkJsonBody = %(wk_json)s;
var fetches = 0, fetchUrls = [];
function fetch(url) {
  fetches++;
  fetchUrls.push(url);
  if (/^\/api\/page-data/.test(url)) {
    return Promise.resolve({ok: true, json: function () { return Promise.resolve(pageDataBody); }});
  }
  if (/^week-current\.json/.test(url)) {
    return Promise.resolve({ok: !!wkJsonBody, json: function () { return Promise.resolve(wkJsonBody); }});
  }
  var next = responses.length ? responses.shift() : {ok: true, body: {ok: true, charts_ready: true, charts_state: 'ready'}};
  if (next && next.reject) return Promise.reject(new Error('netfail'));
  return Promise.resolve({
    ok: !!next.httpOk,
    json: function () { return Promise.resolve(next.body); }
  });
}
%(js)s
%(post_script)s
"""


@unittest.skipUnless(NODE, "node not installed")
class StartupPollJsTests(unittest.TestCase):
    DEFAULT_PAGE_DATA = {
        "ok": True, "gen": "g1", "last_update": "Last update: 12:34 (UTC)", "last_update_short": "Last: 12:34",
        "clock_subs": {"24": "24h"}, "ledger": {"status": "ok"},
        "ranges": {
            "1m": {"warn": "Sparse!", "weeks": [["2026-12-01", "3/7", "▲ 80%", "42%", "yes", True]],
                   "empty": "Empty", "spend": [["2026-12", "$5.00"]], "no_spend": "None"},
            "3m": {"warn": "", "weeks": [], "empty": "Empty", "spend": [], "no_spend": "None"},
            "6m": {"warn": "", "weeks": [], "empty": "Empty", "spend": [], "no_spend": "None"},
            "1y": {"warn": "", "weeks": [], "empty": "Empty", "spend": [], "no_spend": "None"},
        },
    }
    DEFAULT_WK_JSON = {
        "pct": 42, "ring": {"cx": 100, "cy": 100, "u": 50},
        "have_inc": True, "have_new": True, "inc": {"rich": False, "hours": 3},
        "sel": {"daily": {"cols": [[0, 0, 10, 10]], "rows": [[50, 10, 20, 10]], "i": 0}},
    }

    def _run(self, responses, pending="1", protocol="http:", initial_gen="",
             page_data=None, wk_json=None, step_advance_ms=0, manual_image_gate=False,
             is_default_pal=True, is_default_clock=True, post_script=None):
        if post_script is None:
            post_script = r"""
setImmediate(function () { setImmediate(function () { setImmediate(function () {
  var imgs = {};
  ['1m', '3m', '6m', '1y'].forEach(function (k) {
    var im = els['p-' + k].querySelector("img[data-f='history-" + k + ".png']");
    imgs[k] = im ? im.src : null;
  });
  var wkIm = els['p-wk'].querySelector("img[data-f='week-current.png']");
  imgs.wk = wkIm ? wkIm.src : null;
  imgs.clk1 = els.clk1img ? els.clk1img.src : null;
  imgs.clk = els.clkimg ? els.clkimg.src : null;
  els['nav-wk'].listeners.click.forEach(function (f) { f(); });
  els['p-wk'].listeners.click.forEach(function (f) { f({}); });
  var t0 = els['p-1m'].querySelectorAll('.tables table')[0];
  var trs0 = t0.querySelectorAll('tr');
  var row1Cells = trs0[1] ? trs0[1].children.map(function (c) { return [c.textContent, c.className]; }) : [];
  console.log(JSON.stringify({
    reloads: location.reloadCount,
    fetches: fetches,
    fetchUrls: fetchUrls,
    activeTimers: Object.keys(activeTimers).length,
    timerDelays: timerDelays,
    text: els.chartstatus.textContent,
    hidden: els.chartstatus.hidden,
    last: els.last.textContent,
    imgs: imgs,
    preloadLog: preloadLog,
    hookCalls: hookCalls,
    navClicks: navClicks,
    pWkClicks: pWkClicks,
    pWkClass: els['p-wk'].className,
    p1mWarn: (els['p-1m'].querySelector('.warn') || {}).textContent || '',
    p1mRows: trs0.length,
    p1mTbodyRows: t0.children[0] ? t0.children[0].children.length : 0,
    row1Cells: row1Cells,
    clkbarHidden: els.clkbar ? els.clkbar.hidden : null
  }));
}); }); });
"""
        js = HARNESS % {
            "pending": json.dumps(pending),
            "initial_text": json.dumps("UPDATING" if pending == "1" else ""),
            "initial_hidden": "false" if pending == "1" else "true",
            "initial_gen": json.dumps(initial_gen),
            "protocol": json.dumps(protocol),
            "responses": json.dumps(responses),
            "page_data": json.dumps(self.DEFAULT_PAGE_DATA if page_data is None else page_data),
            "wk_json": json.dumps(self.DEFAULT_WK_JSON if wk_json is None else wk_json),
            "step_advance_ms": step_advance_ms,
            "manual_image_gate": "true" if manual_image_gate else "false",
            "is_default_pal": "true" if is_default_pal else "false",
            "is_default_clock": "true" if is_default_clock else "false",
            "js": uh.STARTUP_POLL_JS,
            "post_script": post_script,
        }
        p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_swaps_sections_without_reload_updates_text_and_preserves_listeners(self):
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "drawing", "sections": {"wk": "g1"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "drawing", "sections": {"wk": "g1", "clock": "g1", "1m": "g1"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 1, "gen": "g1",
                                      "sections": {"wk": "g1", "clock": "g1", "1m": "g1", "3m": "g1", "6m": "g1", "1y": "g1"}}},
        ], pending="1")
        self.assertEqual(r["reloads"], 0)
        self.assertEqual(r["activeTimers"], 0)
        self.assertTrue(r["hidden"])
        self.assertFalse(r["clkbarHidden"])
        self.assertEqual(r["imgs"]["wk"], "week-current.png?v=g1")
        self.assertEqual(r["imgs"]["clk1"], "clock-1d.png?v=g1")
        self.assertEqual(r["imgs"]["1m"], "history-1m.png?v=g1")
        self.assertEqual(r["imgs"]["1y"], "history-1y.png?v=g1")
        self.assertEqual(r["last"], "Last: 12:34")
        self.assertEqual(r["p1mWarn"], "Sparse!")
        self.assertEqual(r["p1mRows"], 2)  # header + 1 updated row
        self.assertEqual(r["p1mTbodyRows"], 2)  # appended inside tbody, not outside
        self.assertEqual(r["row1Cells"], [
            ["2026-12-01", ""], ["3/7", ""], ["▲ 80%", "over"], ["42%", ""], ["yes", ""],
        ])
        # Existing listeners and active tab remain intact after DOM updates.
        self.assertEqual((r["navClicks"], r["pWkClicks"], r["pWkClass"]), (1, 1, "on"))
        self.assertGreaterEqual(r["hookCalls"]["wkSync"], 1)
        self.assertGreaterEqual(r["hookCalls"]["gauge"], 1)
        self.assertEqual(r["hookCalls"]["ledger"], 1)

    def test_manual_refresh_usage_start_poll_flow_and_error(self):
        post_ok = r"""
setImmediate(function () {
  var phases = [], doneCount = 0, errors = [];
  window.usageStartPoll({
    targetRound: 2,
    onPhase: function (p) { phases.push(p); },
    onDone: function () { doneCount++; },
    onError: function (e) { errors.push(e); }
  });
  setImmediate(function () { setImmediate(function () { setImmediate(function () {
    console.log(JSON.stringify({
      phases: phases, doneCount: doneCount, errors: errors,
      reloads: location.reloadCount,
      activeTimers: Object.keys(activeTimers).length,
      hidden: els.chartstatus.hidden,
      im1m: els['p-1m'].querySelector("img[data-f='history-1m.png']").src,
      last: els.last.textContent
    }));
  }); }); });
});
"""
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 1, "gen": "g1",
                                      "sections": {"1m": "g1"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "drawing", "phase": "read",
                                      "round": 2, "completed_round": 1, "round_state": "reading", "sections": {"1m": "g1"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "drawing", "phase": "draw",
                                      "round": 2, "completed_round": 1, "round_state": "drawing", "sections": {"1m": "g2"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "phase": None,
                                      "round": 2, "completed_round": 2, "round_state": "ready", "gen": "g2", "sections": {"1m": "g2"}}},
        ], pending="0", initial_gen="g1", post_script=post_ok)
        self.assertEqual(r["reloads"], 0)
        self.assertEqual(r["activeTimers"], 0)
        self.assertEqual(r["phases"], ["read", "draw", None])
        self.assertEqual(r["doneCount"], 1)
        self.assertEqual(r["errors"], [])
        self.assertTrue(r["hidden"])
        self.assertEqual(r["im1m"], "history-1m.png?v=g2")
        self.assertEqual(r["last"], "Last: 12:34")

        post_err = r"""
setImmediate(function () {
  var errors = [], doneCount = 0;
  window.usageStartPoll({
    targetRound: 2,
    onDone: function () { doneCount++; },
    onError: function (e) { errors.push(e); }
  });
  setImmediate(function () { setImmediate(function () {
    console.log(JSON.stringify({
      errors: errors, doneCount: doneCount,
      activeTimers: Object.keys(activeTimers).length,
      hidden: els.chartstatus.hidden
    }));
  }); });
});
"""
        r_err = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 1, "gen": "g1",
                                      "sections": {"1m": "g1"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "round": 2,
                                      "completed_round": 1, "pending_round": None, "round_state": "error", "round_error": "boom"}},
        ], pending="0", initial_gen="g1", post_script=post_err)
        self.assertEqual(r_err["errors"], ["boom"])
        self.assertEqual(r_err["doneCount"], 0)
        self.assertEqual(r_err["activeTimers"], 0)
        self.assertTrue(r_err["hidden"])

    def test_pending_with_non_default_palette_populates_imgs_and_refreshes_palette(self):
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 1, "gen": "g1",
                                      "sections": {"wk": "g1", "clock": "g1", "1m": "g1", "3m": "g1", "6m": "g1", "1y": "g1"}}},
        ], pending="1", is_default_pal=False, is_default_clock=False)
        self.assertEqual(r["activeTimers"], 0)
        self.assertIsNotNone(r["imgs"]["wk"])
        self.assertIsNotNone(r["imgs"]["clk1"])
        self.assertIsNotNone(r["imgs"]["1m"])
        self.assertEqual(r["hookCalls"]["palRefresh"], 1)

    def test_only_changed_section_swaps_and_preloads_before_swapping(self):
        # Gate Image onload so we can verify old src stays until preload finishes, and unchanged sections never preload.
        post = r"""
setImmediate(function () { setImmediate(function () {
  var im1mBefore = els['p-1m'].querySelector("img[data-f='history-1m.png']").src;
  var im3mBefore = els['p-3m'].querySelector("img[data-f='history-3m.png']").src;
  var preloadedBefore = preloadLog.slice();
  while (pendingImgs.length) pendingImgs.shift()();
  setImmediate(function () { setImmediate(function () {
    console.log(JSON.stringify({
      im1mBefore: im1mBefore,
      im3mBefore: im3mBefore,
      preloadedBefore: preloadedBefore,
      im1mAfter: els['p-1m'].querySelector("img[data-f='history-1m.png']").src,
      im3mAfter: els['p-3m'].querySelector("img[data-f='history-3m.png']").src,
      reloads: location.reloadCount,
      activeTimers: Object.keys(activeTimers).length
    }));
  }); });
}); });
"""
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 2, "gen": "g2",
                                      "sections": {"1m": "g2"}}},
        ], pending="0", initial_gen="g1", manual_image_gate=True, post_script=post)
        self.assertEqual(r["reloads"], 0)
        self.assertEqual(r["preloadedBefore"], ["history-1m.png?v=g2"])
        self.assertEqual(r["im1mBefore"], "data:orig-1m")
        self.assertEqual(r["im1mAfter"], "history-1m.png?v=g2")
        self.assertEqual(r["im3mAfter"], "data:orig-3m")  # unchanged section stayed untouched

    def test_stops_without_reload_when_non_pending_page_is_ready(self):
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "gen": "g1",
                                      "sections": {"wk": "g1", "clock": "g1", "1m": "g1", "3m": "g1", "6m": "g1", "1y": "g1"}}},
        ], pending="0", initial_gen="g1")
        self.assertEqual((r["reloads"], r["fetches"], r["activeTimers"]), (0, 1, 0))
        self.assertEqual(r["imgs"]["1m"], "data:orig-1m")

    def test_pending_page_updates_without_reload_if_already_ready_on_first_poll(self):
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 1, "gen": "g1",
                                      "sections": {"1m": "g1"}}},
        ], pending="1")
        self.assertEqual((r["reloads"], r["activeTimers"]), (0, 0))
        self.assertIn("/api/page-data", r["fetchUrls"])
        self.assertEqual(r["imgs"]["1m"], "history-1m.png?v=g1")

    def test_timeout_past_5_min_slows_polling_and_still_updates_when_ready(self):
        # 4 polls advancing 160s per timer -> crosses 300,000 ms after timer #2 (320s), slows timer #3 to 5000 ms, succeeds on poll 4.
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "drawing", "sections": {}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "drawing", "sections": {}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "drawing", "sections": {"1m": "g1"}}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready", "completed_round": 1, "gen": "g1",
                                      "sections": {"wk": "g1", "clock": "g1", "1m": "g1", "3m": "g1", "6m": "g1", "1y": "g1"}}},
        ], pending="1", step_advance_ms=160000)
        self.assertEqual(r["reloads"], 0)
        self.assertEqual(r["activeTimers"], 0)
        self.assertTrue(r["hidden"])
        self.assertNotEqual(r["text"], "FAILED")
        self.assertEqual(r["timerDelays"], [1500, 1500, 5000])
        self.assertEqual(r["imgs"]["1y"], "history-1y.png?v=g1")

    def test_stops_and_shows_error_when_chart_draw_fails(self):
        r = self._run([
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "drawing"}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": False, "charts_state": "error"}},
            {"httpOk": True, "body": {"ok": True, "charts_ready": True, "charts_state": "ready"}},
        ], pending="1")
        self.assertEqual((r["reloads"], r["fetches"], r["activeTimers"], r["text"], r["hidden"]), (0, 2, 0, "FAILED", False))

    def test_stops_on_network_or_http_failure(self):
        r1 = self._run([{"reject": True}], pending="1")
        self.assertEqual((r1["reloads"], r1["fetches"], r1["activeTimers"], r1["text"], r1["hidden"]), (0, 1, 0, "FAILED", False))
        r2 = self._run([{"httpOk": False, "body": None}], pending="1")
        self.assertEqual((r2["reloads"], r2["fetches"], r2["activeTimers"], r2["text"], r2["hidden"]), (0, 1, 0, "FAILED", False))

    def test_does_nothing_on_file_protocol(self):
        r = self._run([], pending="1", protocol="file:")
        self.assertEqual((r["reloads"], r["fetches"], r["activeTimers"]), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
