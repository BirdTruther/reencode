"""Reencode desktop worker. Run alongside worker.py with Python 3.9+ and pywebview."""
import json
import os
import queue
import uuid
import threading
import time
import webbrowser

import worker


IDLE = {"empty": "The queue is empty.", "paused": "Queue paused on the server.",
        "nothing": "No compatible jobs are ready.", "preparing": "Preparing the next file."}


class DesktopSession:
    """One independent download, FFmpeg process, upload and heartbeat at a time."""

    def __init__(self, config):
        self.config = config
        self.events = queue.Queue()
        self.retire = threading.Event()
        self.stop = threading.Event()
        self.resume = threading.Event()
        self.resume.set()
        self.wake = threading.Event()
        self.last_update = 0
        self.totals = {"done": 0, "failed": 0}

    def post(self, *event):
        self.events.put(event)

    def checkpoint(self):
        if self.stop.is_set():
            # Use the same cleanup and release path as Ctrl+C in the CLI.
            raise KeyboardInterrupt

    def notice(self, message):
        self.post("note", message)

    def stage(self, label, message):
        self.checkpoint()
        self.last_update = 0
        self.post("progress", label, None, "—", "—")

    def end(self):
        pass

    def encoding(self, pct, speed, elapsed, eta):
        self.post("progress", "Encoding", pct, f"{speed:.1f}×" if speed else "—",
                  worker.fmt_eta(eta) if eta is not None else "—")

    def transfer(self, label, n, total, started):
        if label == "Uploading" and total and n == total:
            self.post("progress", "Verifying", 100, "—", "—")
            return
        self.checkpoint()
        now = time.monotonic()
        if now - self.last_update < .2 and n != total:
            return
        self.last_update = now
        rate = n / max(.001, time.time() - started)
        eta = worker.fmt_eta((total - n) / rate) if total and rate else "—"
        self.post("progress", label, 100 * n / total if total else None,
                  f"{rate / 1048576:.1f} MB/s", eta)

    def set_paused(self, paused):
        if paused:
            self.resume.clear()
        else:
            self.resume.set()
        self.wake.set()

    def request_stop(self):
        self.stop.set()
        self.wake.set()

    def run(self, ff, caps):
        try:
            self.poll(ff, worker.Server(self.config), caps)
        except Exception as exc:
            self.notice(f"Worker stopped: {exc}")

    def poll(self, ff, server, caps):
        while not self.stop.is_set():
            self.wake.clear()
            if self.retire.is_set() or self.stop.is_set():
                return
            if not self.resume.is_set():
                self.post("idle", "Paused", "Resume to accept another job.")
                self.wake.wait()
                continue
            try:
                job = server.next_job(caps)
            except IOError as exc:
                self.post("idle", "Reconnecting", f"{exc} · Retrying in {worker.POLL_IDLE_SECS}s")
                self.wake.wait(worker.POLL_IDLE_SECS)
                continue
            if not job:
                self.post("idle", "Idle", IDLE.get(server.idle_reason, "Waiting for a queued file."))
                self.wake.wait(worker.POLL_IDLE_SECS)
                continue
            jid, token = job["job_id"], job["claim_token"]
            try:
                if self.stop.is_set() or self.retire.is_set() or not self.resume.is_set():
                    raise KeyboardInterrupt
                self.post("job", job["filename"], job["size"], job["out_w"], job["out_h"],
                          job.get("duration"))
                outcome = worker.run_job(ff, server, job, self, self.totals, caps)
            except (KeyboardInterrupt, Exception) as exc:
                if isinstance(exc, KeyboardInterrupt) or self.stop.is_set():
                    released = server.release(jid, token)
                    self.notice("Job returned to the queue." if released else
                                "Release unconfirmed. Check the dashboard for this job.")
                    continue
                self.totals["failed"] += 1
                self.notice(f"Job failed: {exc}")
                server.fail(jid, f"worker error: {exc}", token)
                outcome = False
            if outcome == "gone":
                self.notice("Job cancelled by the server.")
            elif outcome:
                self.notice(f"Uploaded {job['filename']}")
            self.post("idle", "Ready", "Checking the queue…")

    def apply(self, event, *args):
        if event == "job":
            name, size, w, h, duration = args
            self.started = time.monotonic()
            info = f"{worker.fmt_mb(size)}   ·   {w} × {h} HEVC"
            if isinstance(duration, (int, float)) and duration > 0:
                info += f"   ·   {worker.fmt_eta(duration)}"
            self.view.update(active=True, title=name, info=info)
        elif event == "idle":
            self.view.update(state=args[0], title=args[1], active=False, percent=None,
                             info="Only jobs queued in the dashboard will run.")
        elif event == "progress":
            self.view.update(state=args[0], percent=args[1], speed=args[2], eta=args[3])


class Desktop:
    """One window manages a pool. Each slot has its own claim and heartbeat."""

    def __init__(self):
        self._lock = threading.RLock()
        self._config = None
        self._slots = {}
        self._running = self._paused = self._stopping = self._closing = False
        self._note = ""
        self._caps = ""
        self._done = self._failed = 0

    def _start(self):
        self._running = True
        self._paused = self._stopping = False
        self._done = self._failed = 0
        self._note = "Checking FFmpeg…"
        self._caps = ""
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._manage, daemon=True)
        self._thread.start()

    def _report(self, server, key, count):
        body = json.dumps({"id": key, "name": self._config["name"][:60],
                           "running": count, "paused": self._paused}).encode()
        status, reply = server._req("POST", "/api/worker/desktop", data=body,
                                    ctype="application/json", timeout=5)
        if status == 404:  # Earlier dashboards support one worker.
            return 1
        if status == 409:
            raise RuntimeError("Another desktop uses this name. Close it before restarting.")
        if status != 200:
            raise IOError(f"Desktop status HTTP {status}")
        target = json.loads(reply).get("target")
        if type(target) is not int or not (1 <= target <= 8 or count == target == 0):
            raise IOError("Invalid worker count")
        return target

    def _manage(self):
        key = uuid.uuid4().hex
        server = worker.Server(self._config)
        registered = False
        try:
            ff, _ = worker.check_ffmpeg(self._install)
            caps = worker.detect_caps(ff)
            with self._lock:
                self._caps = " · ".join(caps.upper().split(","))
                self._note = ""
            while not self._stopping:
                self._wake.clear()
                with self._lock:
                    self._collect()
                    count = len(self._slots) or 1
                try:
                    target = self._report(server, key, count)
                    registered = True
                except (IOError, ValueError):
                    # Keep local jobs alive if the control connection drops.
                    target = None
                with self._lock:
                    if not self._stopping:
                        if target is not None:
                            self._resize(target, ff, caps)
                        elif not self._slots:
                            self._resize(1, ff, caps)
                self._wake.wait(3)
        except (Exception, SystemExit) as exc:
            self._note = f"Worker stopped: {exc}"
        finally:
            with self._lock:
                self._stopping = True
                for slot in self._slots.values():
                    slot.request_stop()
            for slot in list(self._slots.values()):
                slot.thread.join()
            if registered:
                try:
                    self._report(server, key, 0)
                except (IOError, ValueError, RuntimeError):
                    pass
            with self._lock:
                self._collect()
                self._running = self._stopping = False

    def _install(self, pct):
        if self._stopping:
            raise SystemExit("FFmpeg setup cancelled")
        self._note = f"Downloading FFmpeg · {pct}%"

    def _resize(self, target, ff, caps):
        for i, slot in self._slots.items():
            if i > target and not slot.retire.is_set():
                slot.retire.set()
                slot.wake.set()
            elif i <= target and slot.retire.is_set():
                slot.retire.clear()
                slot.wake.set()
        for i in range(1, target + 1):
            if i in self._slots:
                continue
            name = self._config["name"][:60] + (f" #{i}" if i > 1 else "")
            slot = DesktopSession(dict(self._config, name=name))
            slot.view = dict(name=name, title="Checking the queue…", state="Ready",
                             active=False, percent=None, info="", speed="", eta="", elapsed="")
            slot.set_paused(self._paused)
            slot.thread = threading.Thread(target=slot.run, args=(ff, caps), daemon=True)
            self._slots[i] = slot
            slot.thread.start()

    def _collect(self):
        for i, slot in list(self._slots.items()):
            ended = not slot.thread.is_alive()
            while True:
                try:
                    event, *args = slot.events.get_nowait()
                except queue.Empty:
                    break
                if event == "note":
                    self._note = f"{slot.config['name']} · {args[0][:240]}"
                else:
                    slot.apply(event, *args)
            if ended:
                self._done += slot.totals["done"]
                self._failed += slot.totals["failed"]
                del self._slots[i]

    def snapshot(self):
        with self._lock:
            if not self._config:
                return {}
            self._collect()
            rows = []
            for i in sorted(self._slots):
                slot = self._slots[i]
                row = slot.view.copy()
                if row["active"]:
                    row["elapsed"] = worker.fmt_eta(time.monotonic() - slot.started)
                row["retiring"] = slot.retire.is_set()
                rows.append(row)
            return dict(name=self._config["name"], host=f"{self._config['host']}:{self._config['port']}",
                        caps=self._caps, running=self._running, stopping=self._stopping,
                        paused=self._paused, note=self._note, workers=rows,
                        done=self._done + sum(s.totals["done"] for s in self._slots.values()),
                        failed=self._failed + sum(s.totals["failed"] for s in self._slots.values()))

    def toggle(self):
        with self._lock:
            if self._closing or not self._config or self._stopping:
                return
            if not self._running:
                self._start()
                return
            self._paused = not self._paused
            for slot in self._slots.values():
                slot.set_paused(self._paused)
            self._wake.set()

    def stop(self):
        with self._lock:
            if self._running:
                self._stopping = True
                self._wake.set()
                for slot in self._slots.values():
                    slot.request_stop()

    def _closing_window(self):
        with self._lock:
            if not self._running:
                self._closing = True
                return True
            if not self._closing:
                self._closing = True
                self.stop()
                threading.Thread(target=self._wait_close, daemon=True).start()
            return False

    def _wait_close(self):
        self._thread.join()
        self._window.destroy()


    def connect(self, values):
        with self._lock:
            if self._config or self._closing:
                return
            host, name = values["host"].strip(), values["name"].strip()
            if not host or any(c in host for c in " /:?#@") or not name:
                return "Enter a hostname or IPv4 address without http:// and a worker name."
            try:
                port = int(values["port"])
                if not 0 < port < 65536:
                    raise ValueError
            except ValueError:
                return "Enter a port between 1 and 65535."
            config = {"host": host, "name": name, "port": port}
            try:
                worker.write_config(config)
            except OSError as exc:
                return str(exc)
            self._config = config
            self._start()

    def dashboard(self):
        if self._config:
            webbrowser.open(worker.Server(self._config).base)


def main():
    import webview
    from pathlib import Path
    html = Path(__file__).with_name("desktop.html").read_text(encoding="utf-8")
    api = Desktop()
    window = webview.create_window("Reencode Worker", html=html, js_api=api, width=780,
                                   height=580, min_size=(560, 450), background_color="#090a0e")
    api._window = window
    window.events.closing += api._closing_window

    def ready():
        with api._lock:
            if not api._config and not api._closing:
                api._config = worker.read_config()
                if api._config:
                    api._start()

    window.events.loaded += ready
    webview.start(gui="edgechromium" if os.name == "nt" else None)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        if os.name != "nt":
            raise
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"{exc}\n\nRun Start Worker.cmd to check dependencies.",
                                       "Reencode Worker", 16)
