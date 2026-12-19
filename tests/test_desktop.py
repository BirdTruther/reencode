"""Desktop worker tests. No GUI, network downloads or real media required."""
import io
import json
import tempfile
import runpy
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "worker"))
import dashboard
import worker

desktop_module = runpy.run_path(str(ROOT / "worker" / "Reencode.pyw"))
Desktop = desktop_module["Desktop"]
DesktopSession = desktop_module["DesktopSession"]


class DesktopTests(unittest.TestCase):
    def test_desktop_job_with_windows_legacy_stdout(self):
        # WebView can supply a strict cp1252 stream even under pythonw.exe.
        # Run the actual job path including progress, with only I/O mocked.
        session = DesktopSession({})
        job = dict(job_id="file1", claim_token="sample", filename="雪.mkv",
                   size=100, out_w=1280, out_h=720, duration=10,
                   argv=["ffmpeg", "__INPUT__", "__OUTPUT__"])
        proc = SimpleNamespace(stderr=io.StringIO("time=00:00:05.00 speed=2x\n"),
                               wait=lambda: 0)

        def upload(jid, path, token, on_progress):
            on_progress(50, 50)
            return {"ok": True}

        server = SimpleNamespace(download=lambda jid, dest, total, on_progress:
                                 on_progress(total, total), upload=upload)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(worker, "WORK_DIR", tmp), \
                patch.object(worker.subprocess, "Popen", return_value=proc), \
                io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as output, \
                patch.object(sys, "stdout", output):
            (Path(tmp) / "file1_out.mkv").write_bytes(b"x" * 50)
            self.assertTrue(worker.run_job("ffmpeg", server, job, session,
                                           session.totals, "nvenc"))
            self.assertEqual(output.tell(), 0)
            self.assertEqual(session.totals, {"done": 1, "failed": 0})
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_session_limits_and_timeout(self):
        registry = dashboard.DesktopRegistry()
        key = "a" * 32
        report = dict(id=key, name="pc", running=1)
        self.assertEqual(registry.report(report), (200, {"target": 1}))
        self.assertEqual(registry.report(dict(report, id="b"*32))[0], 409)
        for n in (0, -1, True, 1.5, "3", 9):
            self.assertEqual(registry.set_target(dict(id=key, count=n))[0], 400)
        self.assertEqual(registry.set_target(dict(id=key, count=4))[0], 200)
        self.assertEqual(registry.report(report)[1]["target"], 4)
        with patch.object(dashboard, "DESKTOP_TIMEOUT", -1):
            self.assertEqual(registry.status(), [])
            self.assertEqual(registry.set_target(dict(id=key, count=2))[0], 409)
        self.assertEqual(registry.report(report)[1]["target"], 1)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 6
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("Timed out waiting for desktop state")
            time.sleep(.02)

    def test_dashboard_scale_drain_stop_and_restart(self):
        registry = dashboard.DesktopRegistry()

        class Handler(dashboard.Handler):
            app = SimpleNamespace(desktops=registry, password="", worker_status=lambda: {})
            def log_message(self, *args):
                pass

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        cfg = dict(host="127.0.0.1", port=http.server_port, name="test")
        server = worker.Server(cfg)
        finish = threading.Event()
        claimed, released = [], []

        def next_job(srv, caps):
            if srv.name in claimed:
                return None
            claimed.append(srv.name)
            return dict(job_id=srv.name, claim_token="sample", filename="test.mkv",
                        size=50, out_w=1280, out_h=720)

        def encode(ff, srv, job, st, session, caps):
            st.encoding(25, 2, 1, 3)
            while not finish.wait(.02) or srv.name == "test":
                st.checkpoint()
            session["done"] += 1
            return True

        def count(n):
            key = registry.status()[0]["id"]
            return server._req("POST", "/api/desktops/count", json.dumps(
                dict(id=key, count=n)).encode(), "application/json")[0]

        app = Desktop()
        app._config = cfg
        with patch.object(worker, "check_ffmpeg", return_value=("ff", "PATH")), \
                patch.object(worker, "detect_caps", return_value="nvenc"), \
                patch.object(worker.Server, "next_job", next_job), \
                patch.object(worker.Server, "release", lambda srv, jid, token: released.append(jid) or True), \
                patch.object(worker, "run_job", encode):
            try:
                app.toggle()
                self.wait_for(lambda: claimed == ["test"])
                Handler.app.password = "test-only"
                self.assertEqual(count(3), 401)
                Handler.app.password = ""
                self.assertEqual(count(3), 200)
                app._wake.set()
                self.wait_for(lambda: len(claimed) == 3)
                self.assertEqual(set(claimed), {"test", "test #2", "test #3"})
                self.assertEqual(count(1), 200)
                app._wake.set()
                self.wait_for(lambda: sum(s["retiring"] for s in app.snapshot()["workers"]) == 2)
                self.assertFalse(released)
                finish.set()
                self.wait_for(lambda: len(app.snapshot()["workers"]) == 1)
                self.assertEqual(app.snapshot()["done"], 2)
                app.stop()
                self.wait_for(lambda: not app.snapshot()["running"])
                self.assertEqual(released, ["test"])
                self.assertFalse(registry.status())
                app.toggle()
                self.wait_for(lambda: len(app.snapshot()["workers"]) == 1)
                self.assertEqual(registry.status()[0]["target"], 1)
            finally:
                app.stop()
                app._thread.join(6)


if __name__ == "__main__":
    unittest.main()
