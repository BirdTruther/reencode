#!/usr/bin/env python3
"""Web dashboard for reencode.sh.

Browse your libraries, queue shows/movies, and watch encodes live from a
browser. Python 3.8+ standard library only; encoding is still done by
reencode.sh, one title at a time.

    ./dashboard.py                      # http://<this machine>:8686
    ./dashboard.py --port 9000 --host 127.0.0.1
    REENCODE_DASHBOARD_PASSWORD=secret ./dashboard.py

When listening beyond this machine, a password is required: one is generated
on first run, printed, and saved as .dashboard_password next to reencode.conf.
"""

import argparse
import base64
import collections
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "reencode.sh"
COMMON = ROOT / "common.sh"
INDEX_HTML = ROOT / "web" / "index.html"
# State lives next to reencode.conf (set in App.__init__), so a Docker /config
# volume keeps it.
PROBE_CACHE = HISTORY_FILE = PASSWORD_FILE = QUEUE_FILE = None

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts"}
ENCODERS = ("vaapi", "nvenc", "software")
HW_DECODE_MODES = ("auto", "no")
KEEP_4K_MODES = ("no", "if-other-version", "yes", "copy")
PROFILES = ("tv", "movies")
HOURS_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
AUTH_MAX_FAILS = 10       # wrong passwords per IP ...
AUTH_WINDOW = 10 * 60     # ... within this many seconds before we stop answering
SESSION_TTL = 30 * 24 * 3600  # login cookie lifetime
SESSION_COOKIE = "reencode_session"

# Login page: a plain HTML form (not the browser's HTTP Basic popup) so
# password managers can see it, fill it and submit it. Kept deliberately
# simple: this dashboard is meant for a local network, not the web.
LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Log in &mdash; Reencode</title>
<style>
  :root { color-scheme: dark; }
  body { background: #14161c; color: #e8eaf0; font: 15px/1.5 system-ui, sans-serif;
         display: flex; min-height: 100vh; align-items: center; justify-content: center; margin: 0; }
  form { background: #1d2029; border: 1px solid #2c313d; border-radius: 12px;
         padding: 28px; width: min(340px, 90vw); }
  h1 { font-size: 18px; margin: 0 0 4px; }
  p.sub { color: #9aa0b0; margin: 0 0 8px; font-size: 13px; }
  p.err { color: #ff7a7a; font-size: 13px; margin: 8px 0 0; }
  label { display: block; font-size: 13px; color: #9aa0b0; margin: 12px 0 4px; }
  input { width: 100%; box-sizing: border-box; padding: 10px; font-size: 15px;
          background: #14161c; color: #e8eaf0; border: 1px solid #2c313d; border-radius: 8px; }
  button { width: 100%; margin-top: 18px; padding: 10px; font-size: 15px; font-weight: 600;
           background: #4c8dff; color: #fff; border: 0; border-radius: 8px; cursor: pointer; }
</style>
</head>
<body>
  <form method="post" action="/login">
    <h1>Reencode</h1>
    <p class="sub">Log in to the dashboard</p>
    <!--ERR-->
    <label for="username">Username</label>
    <input id="username" name="username" type="text" autocomplete="username" placeholder="anything">
    <label for="password">Password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    <button type="submit">Log in</button>
  </form>
</body>
</html>
"""
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Characters that would break out of a double-quoted value in reencode.conf.
UNSAFE_PATH = re.compile(r'["$`\\\x00-\x1f]')
DEFAULT_SIZE_RATIO = 0.6  # new/original size guess until real results come in
RESCAN_EVERY = 15 * 60    # pick up changes made outside the dashboard (seconds)


def now():
    return time.time()


# ── Config ─────────────────────────────────────────────────────────────────

def load_config():
    """Read reencode.conf through common.sh so bash and Python agree on it."""
    script = (
        'source "$1"; load_config >/dev/null 2>&1; '
        'printf "%s\\0" "$CONFIG_PATH" "$LOG_DIR" "$TEMP_DIR" '
        '"$ENCODER" "$VAAPI_DEVICE" "$HW_DECODE" "$ENCODE_HOURS" "$OVERRIDES_FILE" '
        '"$OVERRIDES_4K_FILE" '
        '"$TV_HEIGHT" "$TV_QUALITY" "$TV_KEEP_4K" "$MOVIES_HEIGHT" "$MOVIES_QUALITY" "$MOVIES_KEEP_4K"; '
        'for l in "${LIBRARIES[@]}"; do printf "%s\\0%s\\0" "$l" "$(library_profile "$l")"; done'
    )
    out = subprocess.run(
        ["bash", "-c", script, "_", str(COMMON)],
        capture_output=True, check=True, stdin=subprocess.DEVNULL,
    ).stdout.decode("utf-8", "replace")
    parts = out.split("\0")[:-1]
    keys = ["config_path", "log_dir", "temp_dir", "encoder", "vaapi_device", "hw_decode",
            "encode_hours", "overrides_file", "overrides_4k_file"]
    prof_keys = ["tv_height", "tv_quality", "tv_keep_4k", "movies_height", "movies_quality",
                 "movies_keep_4k"]
    n = len(keys) + len(prof_keys)
    cfg = dict(zip(keys, parts[:len(keys)]))
    raw = dict(zip(prof_keys, parts[len(keys):n]))
    cfg["profiles"] = {}
    for p in PROFILES:
        try:
            height = int(raw.get(f"{p}_height"))
        except (TypeError, ValueError):
            height = 720
        try:
            quality = int(raw.get(f"{p}_quality"))
        except (TypeError, ValueError):
            quality = 32
        keep = raw.get(f"{p}_keep_4k")
        cfg["profiles"][p] = {"height": height, "quality": quality,
                              "keep_4k": keep if keep in KEEP_4K_MODES else "no"}
    rest = parts[n:]
    cfg["libraries"] = [rest[i] for i in range(0, len(rest) - 1, 2) if rest[i]]
    cfg["library_profiles"] = [rest[i + 1] for i in range(0, len(rest) - 1, 2) if rest[i]]
    if cfg.get("hw_decode") not in HW_DECODE_MODES:
        cfg["hw_decode"] = "auto"
    if not HOURS_RE.match(cfg.get("encode_hours", "")):
        cfg["encode_hours"] = ""
    return cfg


def validate_settings(data):
    """Return (clean_settings, errors)."""
    errors = {}
    clean = {}

    def path(key, required=True, must_exist=False):
        v = data.get(key, "")
        if not isinstance(v, str):
            errors[key] = "Must be text"
            return None
        v = v.strip()
        if not v:
            if required:
                errors[key] = "Required"
            return v
        if not v.startswith("/"):
            errors[key] = "Use an absolute path (starting with /)"
        elif UNSAFE_PATH.search(v):
            errors[key] = 'Paths can\'t contain " $ ` \\ or control characters'
        elif must_exist and not os.path.isdir(v):
            errors[key] = f"Folder not found: {v}"
        return v.rstrip("/") or "/"

    # Libraries: [{"path": "/media/TV", "profile": "tv"}, ...] (plain paths also accepted).
    libs = data.get("libraries", [])
    if isinstance(libs, str):
        libs = libs.splitlines()
    if not isinstance(libs, list):
        libs = []
    clean_libs, clean_profiles = [], []
    for lib in libs:
        prof = "auto"
        if isinstance(lib, dict):
            prof = lib.get("profile", "auto")
            lib = lib.get("path", "")
        if not isinstance(lib, str) or not lib.strip():
            continue
        lib = lib.strip()
        if not lib.startswith("/") or UNSAFE_PATH.search(lib):
            errors["libraries"] = f"Invalid path: {lib}"
        elif not os.path.isdir(lib):
            errors["libraries"] = f"Folder not found: {lib}"
        if prof not in PROFILES + ("auto",):
            errors["libraries"] = "Each library must be TV or Movies"
        clean_libs.append(lib.rstrip("/") or "/")
        clean_profiles.append(prof)
    if not clean_libs:
        errors.setdefault("libraries", "Add at least one library folder")
    clean["libraries"] = clean_libs
    clean["library_profiles"] = clean_profiles

    clean["log_dir"] = path("log_dir")
    clean["temp_dir"] = path("temp_dir")
    dev = path("vaapi_device", required=False)
    clean["vaapi_device"] = dev or ""

    profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
    clean["profiles"] = {}
    for p in PROFILES:
        src = profiles.get(p) if isinstance(profiles.get(p), dict) else {}
        out = {}
        for key, lo, hi in (("height", 144, 4320), ("quality", 0, 51)):
            try:
                n = int(src.get(key))
                if not lo <= n <= hi:
                    raise ValueError
                out[key] = n
            except (TypeError, ValueError):
                errors[f"{p}_{key}"] = f"Whole number between {lo} and {hi}"
        keep = src.get("keep_4k", "no")
        if keep not in KEEP_4K_MODES:
            errors[f"{p}_keep_4k"] = "Pick one of: " + ", ".join(KEEP_4K_MODES)
        out["keep_4k"] = keep
        clean["profiles"][p] = out

    enc = data.get("encoder")
    if enc not in ENCODERS:
        errors["encoder"] = "Pick one of: " + ", ".join(ENCODERS)
    clean["encoder"] = enc

    hw = data.get("hw_decode", "auto")
    if hw not in HW_DECODE_MODES:
        errors["hw_decode"] = "Pick one of: " + ", ".join(HW_DECODE_MODES)
    clean["hw_decode"] = hw

    hours = data.get("encode_hours") or ""
    if not isinstance(hours, str):
        hours = ""
    hours = hours.replace(" ", "").replace("–", "-")
    if hours and not HOURS_RE.match(hours):
        errors["encode_hours"] = "Use HH:MM-HH:MM (24h), e.g. 01:00-08:00, or leave empty"
    clean["encode_hours"] = hours
    return clean, errors


def save_config(s):
    # Values travel as env vars/arguments, never spliced into the script.
    script = (
        'source "$1"; load_config >/dev/null 2>&1; shift; '
        'LIBRARIES=(); LIBRARY_PROFILES=(); '
        'while [ $# -gt 0 ]; do LIBRARIES+=("$1"); LIBRARY_PROFILES+=("$2"); shift 2; done; '
        'LOG_DIR=$R_LOG_DIR; TEMP_DIR=$R_TEMP_DIR; ENCODER=$R_ENCODER; '
        'VAAPI_DEVICE=$R_VAAPI_DEVICE; HW_DECODE=$R_HW_DECODE; ENCODE_HOURS=$R_ENCODE_HOURS; '
        'TV_HEIGHT=$R_TV_HEIGHT; TV_QUALITY=$R_TV_QUALITY; TV_KEEP_4K=$R_TV_KEEP_4K; '
        'MOVIES_HEIGHT=$R_MOVIES_HEIGHT; MOVIES_QUALITY=$R_MOVIES_QUALITY; MOVIES_KEEP_4K=$R_MOVIES_KEEP_4K; '
        'write_config'
    )
    env = dict(os.environ)
    env.update({
        "R_LOG_DIR": s["log_dir"], "R_TEMP_DIR": s["temp_dir"],
        "R_ENCODER": s["encoder"], "R_VAAPI_DEVICE": s["vaapi_device"],
        "R_HW_DECODE": s["hw_decode"], "R_ENCODE_HOURS": s["encode_hours"],
    })
    for p in PROFILES:
        env[f"R_{p.upper()}_HEIGHT"] = str(s["profiles"][p]["height"])
        env[f"R_{p.upper()}_QUALITY"] = str(s["profiles"][p]["quality"])
        env[f"R_{p.upper()}_KEEP_4K"] = s["profiles"][p]["keep_4k"]
    args = []
    for lib, prof in zip(s["libraries"], s["library_profiles"]):
        args += [lib, prof]
    subprocess.run(
        ["bash", "-c", script, "_", str(COMMON), *args],
        env=env, check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )


# ── Profiles and per-file plan (mirror of common.sh) ─────────────────────

# ASCII-only, like `LC_ALL=C sed` in common.sh, so both sides always agree.
MARKER_RE = re.compile(r"\b([0-9]{3,4}[pi]|[0-9]{3,4}x[0-9]{3,4}|4K|UHD)\b", re.I | re.ASCII)
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def group_key(base):
    """Same as group_key() in common.sh: names that differ only by a resolution
    marker are versions of the same video."""
    s = MARKER_RE.sub("", base)
    s = re.sub(r"[ ._-]{2,}", " ", s)
    return s.strip(" ._-").translate(ASCII_LOWER)


def plan_files(files, target, keep_4k, skip, profile="tv"):
    """Same rules as plan_title() in common.sh. files: dicts with "name",
    "height" and "cls". Returns [(action, reason)] in the same order.

    Movies are one title per folder, so for a movie folder "another version"
    and "a small version already exists" are judged folder-wide, not just
    by name group: a 1080p BluRay copy is another version of the 2160p
    WEB-DL copy in the same folder, even though their names differ beyond
    the resolution marker. TV shows keep per-episode grouping, so one
    episode's 4K copy is not kept just because other episodes exist."""
    is_movies = profile == "movies"
    keys = [group_key(os.path.splitext(f["name"])[0]) for f in files]
    versions, small = collections.Counter(keys), {}
    for f, k in zip(files, keys):
        # Stored height, not class: files already shrunk by height count as done.
        if f["height"] and f["height"] <= target:
            small[k] = res_label(f.get("cls"))
    small_any = bool(small)
    out, best = [], {}
    best_any = None
    for i, (f, k) in enumerate(zip(files, keys)):
        h, cls = f["height"], f.get("cls") or 0
        if not h:
            out.append(("unknown", "can't read the video"))
        elif h <= target:
            out.append(("ok", f"already {res_label(cls)}"))
        elif skip:
            out.append(("skip", "set to never shrink"))
        elif cls >= 1800 and keep_4k == "yes":
            out.append(("keep4k", "keeping 4K"))
        elif cls >= 1800 and keep_4k == "if-other-version" and (versions[k] > 1 or (is_movies and len(files) > 1)):
            out.append(("keep4k", "keeping 4K, another version exists"))
        elif cls >= 1800 and keep_4k == "copy" and (versions[k] > 1 or (is_movies and len(files) > 1)):
            out.append(("keep4k", "keeping 4K, another version exists"))
        elif cls >= 1800 and keep_4k == "copy":
            out.append(("makecopy", f"keep 4K, make {target}p copy"))
            if k not in best or cls > (files[best[k]].get("cls") or 0):
                best[k] = i
            if best_any is None or cls > (files[best_any].get("cls") or 0):
                best_any = i
        elif k in small or (is_movies and small_any):
            out.append(("extra", f"a {small[k] if k in small else next(iter(small.values()))} version already exists"))
        else:
            out.append(("encode", f"shrink to {target}p"))
            if k not in best or cls > (files[best[k]].get("cls") or 0):
                best[k] = i
            if best_any is None or cls > (files[best_any].get("cls") or 0):
                best_any = i
    for i, k in enumerate(keys):
        if out[i][0] in ("encode", "makecopy") and best[k] != i:
            out[i] = ("extra", "another version of this is being shrunk")
        if is_movies and out[i][0] in ("encode", "makecopy") and best_any is not None and best_any != i:
            out[i] = ("extra", "another version of this is being shrunk")
    return out


def guess_profile(lib):
    name = os.path.basename(lib.rstrip("/")).lower()
    return "movies" if "movie" in name or "film" in name else "tv"


KEEP_4K_OVERRIDES = ("keep", "shrink", "copy")


def title_settings(cfg, overrides, library, path, keep4k_overrides=None):
    """Profile settings for a title, with its per-title overrides applied
    (same as apply_profile() in common.sh).

    A per-title 4K setting beats the profile: "keep" keeps this title's
    4K files whatever the profile says, "shrink" shrinks them whatever
    the profile says. Without one, the profile's keep_4k applies. This
    is what makes a per-title resolution actually take effect on a 4K
    file: previously the profile's keep rule silently vetoed it."""
    try:
        prof = cfg["library_profiles"][cfg["libraries"].index(library)]
    except (ValueError, IndexError):
        prof = guess_profile(library)
    if prof not in PROFILES:
        prof = guess_profile(library)
    p = cfg["profiles"][prof]
    ov = overrides.get(path, "")
    ov4k = (keep4k_overrides or {}).get(path, "")
    if ov4k == "keep":
        keep_4k = "yes"
    elif ov4k == "shrink":
        keep_4k = "no"
    elif ov4k == "copy":
        keep_4k = "copy"
    else:
        keep_4k = p["keep_4k"]
    return {
        "profile": prof, "height": int(ov) if ov.isdigit() else p["height"],
        "default_height": p["height"], "quality": p["quality"], "keep_4k": keep_4k,
        "profile_keep_4k": p["keep_4k"], "keep_4k_override": ov4k,
        "override": ov, "skip": ov == "skip",
    }


def read_overrides(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                val, _, title = line.rstrip("\n").partition("\t")
                if title and (val == "skip" or val.isdigit()):
                    out[title] = val
    except OSError:
        pass
    return out


def write_overrides(path, overrides):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for title, val in sorted(overrides.items()):
            f.write(f"{val}\t{title}\n")
    os.replace(tmp, path)


def read_4k_overrides(path):
    """Per-title 4K settings: lines "<keep|shrink|copy><TAB><title path>"."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                val, _, title = line.rstrip("\n").partition("\t")
                if title and val in KEEP_4K_OVERRIDES:
                    out[title] = val
    except OSError:
        pass
    return out


def write_4k_overrides(path, overrides):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for title, val in sorted(overrides.items()):
            f.write(f"{val}\t{title}\n")
    os.replace(tmp, path)


def parse_hours(spec):
    m = HOURS_RE.match(spec or "")
    if not m:
        return None
    h1, m1, h2, m2 = map(int, m.groups())
    return h1 * 60 + m1, h2 * 60 + m2


def in_window(spec, t=None):
    """True if encoding is allowed now. Windows may wrap midnight (22:00-06:00)."""
    w = parse_hours(spec)
    if not w or w[0] == w[1]:
        return True
    lt = time.localtime(t)
    cur = lt.tm_hour * 60 + lt.tm_min
    start, end = w
    return start <= cur < end if start < end else (cur >= start or cur < end)


# ── Library scanning ───────────────────────────────────────────────────────

PROBE_VERSION = 2  # bump when ffprobe() starts returning new fields


def res_class(width, height, sar):
    """(display width, resolution class). Same as probe_video() in common.sh:
    the class is the 16:9-equivalent height, so 3840x1600 is 2160 (4K)."""
    dw = width
    num, _, den = str(sar or "").partition(":")
    if num.isdigit() and den.isdigit() and int(num) > 0 and int(den) > 0:
        dw = (width * int(num) + int(den) // 2) // int(den)
    return dw, max(height, (dw * 9 + 8) // 16)


def res_label(cls):
    if not cls:
        return "?"
    if cls >= 1800:
        return "4K"
    if cls >= 1300:
        return "1440p"
    if cls >= 900:
        return "1080p"
    if cls >= 650:
        return "720p"
    return f"{cls}p"


def ffprobe(path):
    """Main video stream: the largest one that isn't cover art (the first video
    stream can be cover art or a Dolby Vision 1080p layer)."""
    empty = {"height": None, "width": None, "cls": None, "codec": None, "duration": None,
             "v": PROBE_VERSION}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v",
             "-show_entries", "stream=index,codec_name,width,height,sample_aspect_ratio"
             ":stream_disposition=attached_pic:format=duration",
             "-of", "json", path],
            capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
        ).stdout
        data = json.loads(out or b"{}")
    except (subprocess.SubprocessError, ValueError, OSError):
        return empty
    best = None
    for st in data.get("streams") or []:
        w, h = st.get("width") or 0, st.get("height") or 0
        if w <= 0 or h <= 0 or (st.get("disposition") or {}).get("attached_pic"):
            continue
        if best is None or w * h > best["width"] * best["height"]:
            best = st
    try:
        duration = float(data.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    if not best:
        return dict(empty, duration=duration)
    dw, cls = res_class(best["width"], best["height"], best.get("sample_aspect_ratio"))
    return {"height": best["height"], "width": best["width"], "cls": cls,
            "codec": best.get("codec_name"), "duration": duration, "v": PROBE_VERSION}


class Library:
    """Probes every video once and caches height/codec/duration by path+size+mtime."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.titles = {}  # title path -> {name, library, path, files: [...]}
        self.scanning = False
        self.scan_done = 0
        self.scan_total = 0
        self.last_scan = None
        self.pending = None  # None, or set of title paths (empty = full)
        try:
            self.cache = json.loads(PROBE_CACHE.read_text())
        except (OSError, ValueError):
            self.cache = {}
        threading.Thread(target=self._periodic, daemon=True).start()

    def _periodic(self):
        while True:
            time.sleep(RESCAN_EVERY)
            self.request_scan()

    def request_scan(self, only=None):
        with self.lock:
            if self.pending is None:
                self.pending = set(only or [])
            elif not only or not self.pending:
                self.pending = set()
            else:
                self.pending |= set(only)
            if self.scanning:
                return
            self.scanning = True
        threading.Thread(target=self._scan_loop, daemon=True).start()

    def _scan_loop(self):
        while True:
            with self.lock:
                only, self.pending = self.pending, None
                if only is None:
                    self.scanning = False
                    return
            try:
                self._scan(only)
            except Exception as e:  # keep the dashboard alive on odd filesystems
                print(f"scan error: {e}", file=sys.stderr)

    def _list_titles(self):
        titles = []
        for lib in self.app.config["libraries"]:
            try:
                entries = sorted(os.scandir(lib), key=lambda e: e.name.lower())
            except OSError:
                continue
            for e in entries:
                if e.is_dir() and not e.name.startswith("."):
                    titles.append((lib, e.path))
        return titles

    def _scan(self, only):
        titles = self._list_titles()
        if only:
            titles = [t for t in titles if t[1] in only]
        found = {}
        for lib, tpath in titles:
            files = []
            for dirpath, dirnames, filenames in os.walk(tpath):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    if fn.startswith(".") or os.path.splitext(fn)[1].lower() not in VIDEO_EXTS:
                        continue
                    full = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    files.append((full, st.st_size, int(st.st_mtime)))
            found[tpath] = (lib, files)

        todo = []
        for lib, files in found.values():
            for full, size, mtime in files:
                c = self.cache.get(full)
                if (not c or c.get("size") != size or c.get("mtime") != mtime
                        or c.get("v") != PROBE_VERSION):
                    todo.append((full, size, mtime))

        with self.lock:
            self.scan_done, self.scan_total = 0, len(todo)

        def probe(item):
            full, size, mtime = item
            info = ffprobe(full)
            info.update(size=size, mtime=mtime)
            with self.lock:
                self.cache[full] = info
                self.scan_done += 1

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(probe, todo))

        with self.lock:
            if not only:
                self.titles = {}
                live = {f[0] for _, files in found.values() for f in files}
                self.cache = {k: v for k, v in self.cache.items() if k in live}
            for tpath, (lib, files) in found.items():
                entries = []
                for full, size, _ in sorted(files, key=lambda f: natural_key(f[0])):
                    c = self.cache.get(full, {})
                    entries.append({
                        "name": os.path.basename(full),
                        "rel": os.path.relpath(full, tpath),
                        "size": size,
                        "height": c.get("height"),
                        "width": c.get("width"),
                        "cls": c.get("cls"),
                        "res": res_label(c.get("cls")),
                        "codec": c.get("codec"),
                        "duration": c.get("duration"),
                    })
                self.titles[tpath] = {
                    "name": os.path.basename(tpath), "library": lib,
                    "path": tpath, "files": entries,
                }
            # Titles that vanished (e.g. renamed folder) during a partial rescan.
            if only:
                for tpath in only:
                    if tpath not in found:
                        self.titles.pop(tpath, None)
            self.last_scan = now()
            cache_copy = dict(self.cache)
        tmp = PROBE_CACHE.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(cache_copy))
            tmp.replace(PROBE_CACHE)
        except OSError:
            pass

    def summaries(self):
        out = []
        with self.lock:
            titles = list(self.titles.values())
        for t in titles:
            if not t["files"]:
                continue
            ts = self.app.title_settings(t)
            plan = plan_files(t["files"], ts["height"], ts["keep_4k"], ts["skip"], ts["profile"])
            todo = done = unknown = at = 0
            size = todo_size = 0
            todo_secs = 0.0
            for f, (action, _) in zip(t["files"], plan):
                size += f["size"]
                if action in ("encode", "makecopy"):
                    todo += 1
                    todo_size += f["size"]
                    todo_secs += f["duration"] or 0
                elif action == "unknown":
                    unknown += 1
                else:
                    done += 1
                if f.get("cls") == ts["height"]:
                    at += 1
            if ts["skip"]:
                status = "skipped"
            elif todo == 0:
                status = "done" if done else "n/a"
            else:
                status = "partial" if at else "ready"
            out.append({
                "name": t["name"], "path": t["path"], "library": t["library"],
                "files": len(t["files"]), "above": todo, "at": done, "unknown": unknown,
                "size": size, "above_size": todo_size, "above_secs": todo_secs,
                "status": status, "target": ts["height"], "profile": ts["profile"],
                "override": ts["override"], "keep_4k_override": ts["keep_4k_override"],
            })
        return out

    def title(self, path):
        with self.lock:
            return self.titles.get(path)


def natural_key(s):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s)]


# ── Jobs ───────────────────────────────────────────────────────────────────

RE_EPISODE = re.compile(r"\[(\d+)/(\d+)\] Processing: (.*)$")
RE_DURATION = re.compile(r"Duration: ([\d.]+)s")
RE_REPLACED = re.compile(r"Replaced: .* \((\d+)MB -> (\d+)MB")
RE_ENCODED = re.compile(r"OK Encoded: .* -> (\d+)MB")
RE_FAILED = re.compile(r"ERR FAILED: (.*?)(?: \(see|$)")


class Job:
    def __init__(self, title, dry_run, allow_failures=False):
        self.id = uuid.uuid4().hex[:10]
        self.path = title["path"]
        self.name = title["name"]
        self.library = title["library"]
        self.dry_run = dry_run
        self.allow_failures = bool(allow_failures)
        self.status = "queued"
        self.created = now()
        self.started = self.finished = None
        self.log = collections.deque(maxlen=3000)
        self.seq = 0
        self.proc = None
        self.cancel_requested = False
        self.episode = 0
        self.episodes = 0
        self.file = ""
        self.file_started = None
        self.duration = None
        self.out_time = 0.0
        self.fps = None
        self.speed = None
        self.replaced = 0
        self.orig_mb = 0
        self.new_mb = 0
        self.encoded = 0
        self.failures = []
        self.returncode = None
        self.paused = False
        self.paused_by = None        # "user" or "schedule"
        self.schedule_override = False
        # For whole-title ETA: seconds of video still to encode, by file name.
        self.todo = {}
        self.total_todo = 0.0
        self.speed_avg = None        # smoothed encode speed (x realtime)

    def log_name(self):
        """Unique per job, so two titles with the same name (TV vs Movies,
        or differing only by punctuation) never overwrite each other's log."""
        safe = self.name.replace(" ", "_").replace("!", "")
        return f"{self.id}_{safe}.log"

    def add_line(self, line):
        self.seq += 1
        self.log.append((self.seq, line))
        m = RE_EPISODE.search(line)
        if m:
            self.todo.pop(self.file, None)  # previous file is finished (or skipped)
            self.episode, self.episodes, self.file = int(m[1]), int(m[2]), m[3]
            self.duration, self.out_time, self.fps, self.speed = None, 0.0, None, None
            self.file_started = now()
            return
        m = RE_DURATION.search(line)
        if m:
            self.duration = float(m[1])
            return
        m = RE_REPLACED.search(line)
        if m:
            self.replaced += 1
            self.orig_mb += int(m[1])
            self.new_mb += int(m[2])
            return
        if RE_ENCODED.search(line):
            self.encoded += 1
            return
        m = RE_FAILED.search(line)
        if m:
            self.failures.append(m[1])

    def update_speed(self, sample):
        """Smooth ffmpeg's speed; ignore the first seconds of a file, which are noisy."""
        if not sample or sample <= 0 or self.paused or self.out_time < 5:
            return
        self.speed_avg = sample if self.speed_avg is None else 0.85 * self.speed_avg + 0.15 * sample

    def remaining_secs(self):
        """Seconds of video left to encode in this title."""
        left = sum(self.todo.values())
        if self.file in self.todo:
            left -= min(self.out_time, self.todo[self.file])
        return max(0.0, left)

    def public(self):
        pct = None
        if self.duration and self.status == "running":
            pct = max(0.0, min(1.0, self.out_time / self.duration))
        eta = None
        if pct is not None and self.speed and self.duration:
            eta = max(0.0, self.duration - self.out_time) / self.speed
        left = self.remaining_secs()
        title_pct = title_eta = None
        if self.status == "running" and not self.dry_run and self.total_todo:
            title_pct = max(0.0, min(1.0, 1 - left / self.total_todo))
            if self.speed_avg:
                title_eta = left / self.speed_avg
        return {
            "id": self.id, "path": self.path, "name": self.name, "library": self.library,
            "dry_run": self.dry_run, "allow_failures": self.allow_failures,
            "status": self.status, "created": self.created,
            "started": self.started, "finished": self.finished, "episode": self.episode,
            "episodes": self.episodes, "file": self.file, "file_pct": pct, "file_eta": eta,
            "fps": self.fps, "speed": self.speed, "replaced": self.replaced,
            "saved_mb": self.orig_mb - self.new_mb, "orig_mb": self.orig_mb,
            "new_mb": self.new_mb, "encoded": self.encoded, "failures": self.failures[-20:],
            "returncode": self.returncode, "log_seq": self.seq,
            "paused": self.paused, "paused_by": self.paused_by,
            "title_pct": title_pct, "title_eta": title_eta, "remaining_secs": left,
            "speed_avg": self.speed_avg,
        }

    def history_record(self):
        rec = self.public()
        rec.pop("log_seq", None)
        rec["log_tail"] = [l for _, l in list(self.log)[-400:]]
        return rec


def save_queue(jobs, path):
    """Persist queued (not running) jobs as plain dicts, so a dashboard
    restart doesn't lose them. The running job is not persisted: its
    process is gone on restart, and re-running it unasked would be a surprise."""
    if path is None:
        return
    tmp = Path(str(path) + ".tmp")
    try:
        tmp.write_text(json.dumps([{
            "path": j.path, "dry_run": j.dry_run,
            "allow_failures": j.allow_failures, "created": j.created,
        } for j in jobs]))
        tmp.replace(path)
    except OSError:
        pass


def load_queue(path):
    """Return saved queued-job dicts, or [] if there is nothing usable."""
    if path is None:
        return []
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return []
    out = []
    for q in data if isinstance(data, list) else []:
        if isinstance(q, dict) and isinstance(q.get("path"), str) and q["path"]:
            out.append(q)
    return out


class JobRunner:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.queue = []
        for q in load_queue(QUEUE_FILE):
            job = Job({"path": q["path"], "name": os.path.basename(q["path"]),
                       "library": os.path.dirname(q["path"])},
                      q.get("dry_run", False), q.get("allow_failures", False))
            job.created = q.get("created") or job.created
            self.queue.append(job)
        self.current = None
        self.waiting_external = False
        self.waiting_schedule = False
        self.paused = True  # queue Start/Pause: build the queue, then press
        # Start. While paused, neither the local runner nor workers pick up
        # new jobs; a running job finishes.
        self.started_at = time.time()
        try:
            self.history = json.loads(HISTORY_FILE.read_text())
        except (OSError, ValueError):
            self.history = []
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._scheduler, daemon=True).start()

    def set_paused(self, paused):
        with self.lock:
            self.paused = bool(paused)
        if not paused:
            self.wake.set()

    def _save_queue(self):
        # caller may or may not hold self.lock; queue list itself is only
        # mutated under it, and a slightly stale snapshot is harmless here.
        save_queue(list(self.queue), QUEUE_FILE)

    def enqueue(self, title, dry_run=False, allow_failures=False):
        with self.lock:
            for j in self.queue + ([self.current] if self.current else []):
                if j.path == title["path"] and j.dry_run == dry_run \
                        and j.allow_failures == bool(allow_failures):
                    return j, False
            job = Job(title, dry_run, allow_failures)
            self.queue.append(job)
            save_queue(list(self.queue), QUEUE_FILE)
        self.wake.set()
        return job, True

    def cancel(self, job_id):
        dropped_path = None
        with self.lock:
            for j in self.queue:
                if j.id == job_id:
                    self.queue.remove(j)
                    save_queue(list(self.queue), QUEUE_FILE)
                    j.status, j.finished = "cancelled", now()
                    self._record(j)
                    dropped_path = j.path
                    break
            else:
                j = self.current
                if j and j.id == job_id and j.proc:
                    j.cancel_requested = True
                    stop_job(j)
                    return True
                return False
        # Outside jobs.lock (lock order is worker_lock -> jobs.lock): void
        # any worker claim on the cancelled title. The worker's next
        # heartbeat then reports the job gone and it moves on.
        if dropped_path:
            self.app.worker_drop_title(dropped_path)
        return True

    def pause(self, job_id, by="user"):
        with self.lock:
            j = self.current
            if not j or j.id != job_id or not j.proc or j.paused:
                return False
            try:
                os.killpg(j.proc.pid, signal.SIGSTOP)
            except ProcessLookupError:
                return False
            j.paused, j.paused_by = True, by
            j.add_line(f"-- paused ({'encoding hours' if by == 'schedule' else 'by you'}) --")
            return True

    def resume(self, job_id, by="user"):
        with self.lock:
            j = self.current
            if not j or j.id != job_id or not j.proc or not j.paused:
                return False
            if by == "user" and not in_window(self.app.config["encode_hours"]):
                j.schedule_override = True  # you asked for it; don't re-pause this job
            try:
                os.killpg(j.proc.pid, signal.SIGCONT)
            except ProcessLookupError:
                return False
            j.paused, j.paused_by = False, None
            j.add_line("-- resumed --")
            return True

    def _scheduler(self):
        """Pause the running job outside ENCODE_HOURS and resume it inside."""
        while True:
            time.sleep(20)
            j = self.current
            if not j or not j.proc:
                continue
            ok = in_window(self.app.config["encode_hours"])
            if not ok and not j.paused and not j.schedule_override:
                self.pause(j.id, by="schedule")
            elif ok and j.paused and j.paused_by == "schedule":
                self.resume(j.id, by="schedule")

    def move(self, job_id, delta):
        with self.lock:
            for i, j in enumerate(self.queue):
                if j.id == job_id:
                    k = max(0, min(len(self.queue) - 1, i + delta))
                    self.queue.insert(k, self.queue.pop(i))
                    save_queue(list(self.queue), QUEUE_FILE)
                    return True
        return False

    def find(self, job_id):
        with self.lock:
            if self.current and self.current.id == job_id:
                return self.current
            for j in self.queue:
                if j.id == job_id:
                    return j
        return None

    def history_entry(self, job_id):
        with self.lock:
            for h in self.history:
                if h["id"] == job_id:
                    return h
        return None

    def _record(self, job):
        # caller holds self.lock
        self.history.insert(0, job.history_record())
        del self.history[200:]
        tmp = HISTORY_FILE.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.history))
            tmp.replace(HISTORY_FILE)
        except OSError:
            pass

    def size_ratio(self):
        with self.lock:
            orig = sum(h.get("orig_mb", 0) for h in self.history if not h.get("dry_run"))
            new = sum(h.get("new_mb", 0) for h in self.history if not h.get("dry_run"))
        if orig >= 1024:  # need a GB of real results before trusting it
            return new / orig
        return DEFAULT_SIZE_RATIO

    def _worker(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            while True:
                with self.lock:
                    if not self.queue:
                        break
                # Don't fight a terminal-started encode for the GPU.
                if external_encodes():
                    self.waiting_external = True
                    time.sleep(5)
                    continue
                self.waiting_external = False
                if not in_window(self.app.config["encode_hours"]):
                    self.waiting_schedule = True
                    time.sleep(20)
                    continue
                self.waiting_schedule = False
                job = self.app._local_next_title()
                if job is None:
                    with self.lock:
                        empty = not self.queue
                    if empty:
                        break  # outer loop waits on wake
                    time.sleep(10)  # yielded to a worker or paused; recheck
                    continue
                try:
                    self._run(job)
                except Exception as e:
                    job.add_line(f"dashboard error: {e}")
                    job.status = "failed"
                with self.lock:
                    job.finished = job.finished or now()
                    self.current = None
                    self._record(job)
                self.app.library.request_scan([job.path])

    def _run(self, job):
        cfg = self.app.config
        job.status, job.started = "running", now()
        os.makedirs(cfg["temp_dir"], exist_ok=True)
        os.makedirs(cfg["log_dir"], exist_ok=True)
        progress = os.path.join(cfg["temp_dir"], f".progress-{job.id}")
        logname = job.log_name()
        env = dict(os.environ, REENCODE_PROGRESS=progress)
        cmd = ["bash", str(SCRIPT), "--dir", job.path] + (["--dry-run"] if job.dry_run else []) \
            + (["--allow-failures"] if job.allow_failures else [])

        title = self.app.title_detail(job.path)
        if title:
            job.todo = {os.path.basename(f["rel"]): f["duration"] or 0.0
                        for f in title["files"] if f["action"] in ("encode", "makecopy")}
            job.total_todo = sum(job.todo.values())

        job.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, env=env,
        )
        stop = threading.Event()
        threading.Thread(target=self._poll_progress, args=(job, progress, stop), daemon=True).start()
        try:
            with open(os.path.join(cfg["log_dir"], logname), "w", encoding="utf-8") as lf:
                for raw in job.proc.stdout:
                    line = ANSI.sub("", raw.decode("utf-8", "replace")).rstrip("\n")
                    lf.write(line + "\n")
                    lf.flush()
                    job.add_line(line)
            job.returncode = job.proc.wait()
        finally:
            stop.set()
            try:
                os.remove(progress)
            except OSError:
                pass
        if job.cancel_requested:
            job.status = "cancelled"
        elif job.returncode == 0:
            job.status = "done"
        else:
            job.status = "failed"
        job.finished = now()

    @staticmethod
    def _poll_progress(job, path, stop):
        while not stop.wait(1):
            try:
                with open(path, "rb") as f:
                    f.seek(max(0, os.path.getsize(path) - 4096))
                    tail = f.read().decode("utf-8", "replace")
            except OSError:
                continue
            block = tail.rsplit("progress=", 2)
            vals = {}
            for line in (block[-2] if len(block) > 1 else tail).splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    vals[k.strip()] = v.strip()
            try:
                if vals.get("out_time_us", "N/A") != "N/A":
                    job.out_time = int(vals["out_time_us"]) / 1e6
                job.fps = float(vals["fps"]) if vals.get("fps") else None
                sp = vals.get("speed", "").rstrip("x")
                job.speed = float(sp) if sp and sp != "N/A" else None
                job.update_speed(job.speed)
            except ValueError:
                pass

    def state(self):
        with self.lock:
            return {
                "current": self.current.public() if self.current else None,
                "queue": [j.public() for j in self.queue],
                "history": [{k: v for k, v in h.items() if k != "log_tail"} for h in self.history[:50]],
                "waiting_external": self.waiting_external,
                "waiting_schedule": self.waiting_schedule and bool(self.queue),
                "paused": self.paused,
            }

    def last_speed(self):
        """Most recent smoothed speed, for estimating before a job has warmed up."""
        with self.lock:
            for h in self.history:
                if h.get("speed_avg") and not h.get("dry_run"):
                    return h["speed_avg"]
        return None

    def saved_total_mb(self):
        with self.lock:
            return sum(h.get("saved_mb", 0) for h in self.history if not h.get("dry_run"))


def stop_job(job):
    """SIGTERM the job's process group; a paused (SIGSTOPped) job must be
    continued too or it would never see the signal."""
    try:
        os.killpg(job.proc.pid, signal.SIGTERM)
        os.killpg(job.proc.pid, signal.SIGCONT)
    except ProcessLookupError:
        pass


def external_encodes():
    """reencode.sh runs not started by this dashboard (e.g. from encodetv)."""
    job = _APP.jobs.current if _APP else None
    own = job.proc.pid if job and job.proc else None
    found = {}
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
            if len(argv) < 2 or not argv[1].endswith(b"reencode.sh"):
                continue
            with open(f"/proc/{pid}/stat", "rb") as f:
                stat = f.read()
            sid = int(stat[stat.rindex(b")") + 2:].split()[3])
        except (OSError, ValueError, IndexError):
            continue
        if sid == own:
            continue
        found.setdefault(sid, " ".join(a.decode("utf-8", "replace") for a in argv[1:] if a))
    return list(found.values())


_APP = None


# ── App / HTTP ─────────────────────────────────────────────────────────────

def set_state_dir(d):
    global PROBE_CACHE, HISTORY_FILE, PASSWORD_FILE, QUEUE_FILE, WORKER_JOBS_FILE
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    PROBE_CACHE = d / ".dashboard_cache.json"
    HISTORY_FILE = d / ".dashboard_history.json"
    PASSWORD_FILE = d / ".dashboard_password"
    QUEUE_FILE = d / ".dashboard_queue.json"
    WORKER_JOBS_FILE = d / ".worker_jobs.json"


# Remote workers (v0): a claimed job must be heartbeated or completed
# within this long, or it goes back in the queue. This is what makes
# killing the worker (to go game) safe.
WORKER_LEASE_SECS = 600
# Workers heartbeat every 60s. Past this much silence, a claim is shown as
# lost contact (the lease still decides when the file really goes back).
WORKER_STALL_SECS = 180


# Desktop controls are session-scoped. The LAN worker endpoint reports state
# and reads its target. Only a dashboard request can change that target.
MAX_DESKTOP_WORKERS = 8
DESKTOP_TIMEOUT = 20


class DesktopRegistry:
    def __init__(self):
        self.lock = threading.Lock()
        self.clients = {}

    def _expire(self):
        now = time.monotonic()
        for key, client in list(self.clients.items()):
            if now - client["seen"] > DESKTOP_TIMEOUT:
                del self.clients[key]

    def report(self, data):
        key, name = data.get("id"), data.get("name")
        count = data.get("running")
        if (not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key)
                or not isinstance(name, str) or not 1 <= len(name) <= 60
                or type(count) is not int or not 0 <= count <= MAX_DESKTOP_WORKERS):
            return 400, {"error": "Invalid desktop report"}
        with self.lock:
            self._expire()
            if not count:
                self.clients.pop(key, None)
                return 200, {"target": 0}
            for other, client in self.clients.items():
                if key != other and client["name"] == name:
                    return 409, {"error": "A desktop with this name is already connected"}
            client = self.clients.setdefault(key, {"id": key, "name": name, "target": 1})
            client.update(running=count, paused=data.get("paused") is True, seen=time.monotonic())
            return 200, {"target": client["target"]}

    def set_target(self, data):
        key, count = data.get("id"), data.get("count")
        if (not isinstance(key, str) or type(count) is not int
                or not 1 <= count <= MAX_DESKTOP_WORKERS):
            return 400, {"error": f"Choose 1 to {MAX_DESKTOP_WORKERS} workers"}
        with self.lock:
            self._expire()
            if key not in self.clients:
                return 409, {"error": "Desktop disconnected. Reopen the app to reconnect."}
            self.clients[key]["target"] = count
            return 200, {"target": count}

    def status(self):
        with self.lock:
            self._expire()
            return [{k: v for k, v in c.items() if k != "seen"} for c in self.clients.values()]



class App:
    def __init__(self):
        self.password = ""
        self.config = load_config()
        self.overrides = read_overrides(self.config["overrides_file"])
        self.keep4k_overrides = read_4k_overrides(self.config["overrides_4k_file"])
        set_state_dir(Path(self.config["config_path"]).parent)
        self.library = Library(self)
        self.jobs = JobRunner(self)
        self.worker_lock = threading.Lock()
        self.desktops = DesktopRegistry()
        self.workers_seen = {}
        self.worker_preparing = {}  # file path -> worker, while building its command

    def reload_config(self):
        self.config = load_config()
        self.overrides = read_overrides(self.config["overrides_file"])
        self.keep4k_overrides = read_4k_overrides(self.config["overrides_4k_file"])

    def title_settings(self, title):
        return title_settings(self.config, self.overrides, title["library"], title["path"],
                              self.keep4k_overrides)

    def title_detail(self, path):
        t = self.library.title(path)
        if not t:
            return None
        ts = self.title_settings(t)
        plan = plan_files(t["files"], ts["height"], ts["keep_4k"], ts["skip"], ts["profile"])
        files = [dict(f, action=a, why=w) for f, (a, w) in zip(t["files"], plan)]
        return dict(t, files=files, settings=ts)

    def set_override(self, path, value):
        if value:
            self.overrides[path] = value
        else:
            self.overrides.pop(path, None)
        write_overrides(self.config["overrides_file"], self.overrides)

    def set_keep4k_override(self, path, value):
        if value:
            self.keep4k_overrides[path] = value
        else:
            self.keep4k_overrides.pop(path, None)
        write_4k_overrides(self.config["overrides_4k_file"], self.keep4k_overrides)

    # ---- remote workers (v0) ----
    def _load_worker_jobs(self):
        try:
            with open(WORKER_JOBS_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_worker_jobs(self, jobs):
        tmp = str(WORKER_JOBS_FILE) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(jobs, f)
        os.replace(tmp, WORKER_JOBS_FILE)

    def worker_job(self, job_id):
        with self.worker_lock:
            return self._load_worker_jobs().get(job_id)

    # ---- remote workers (v1) ----
    # v1 rule: a worker NEVER scans the library. It only encodes files
    # from titles the user explicitly queued in the dashboard. The queue
    # (JobRunner) is the single source of work for workers and the local
    # runner alike.
    def _worker_actionable(self, title_path):
        """Files planned as encode/makecopy for one title path.

        Returns [(file_dict, action, full_path)] or None when the title
        isn't plannable right now. Takes library.lock (innermost lock)."""
        with self.library.lock:
            t = self.library.titles.get(title_path)
            if not t or not t["files"]:
                return None
            ts = self.title_settings(t)
            if ts["skip"]:
                return None
            plan = plan_files(t["files"], ts["height"], ts["keep_4k"],
                              ts["skip"], ts["profile"])
            return [(f, action, os.path.join(t["path"], f["rel"]))
                    for f, (action, _why) in zip(t["files"], plan)
                    if action in ("encode", "makecopy")]

    @staticmethod
    def _worker_failure_counts(jobs):
        return collections.Counter(j["file"] for j in jobs.values()
                                   if j["status"] == "failed" and not j.get("retry_reset"))

    def _worker_pending_files(self, qpaths, claimed, done):
        return {full for path in qpaths
                for _, _, full in (self._worker_actionable(path) or [])
                if full not in claimed and full not in done}

    def retry_failed_workers(self):
        """Restore worker eligibility without changing queue order or deleting history."""
        # Same lock order as local dispatch. Recheck the complete queue on click,
        # including failures beyond the 50 most recent rows returned to the UI.
        with self.worker_lock, self.jobs.lock:
            jobs = self._load_worker_jobs()
            failed = self._worker_failure_counts(jobs)
            paths = {j.path for j in self.jobs.queue if not j.dry_run}
            if self.jobs.current:
                paths.discard(self.jobs.current.path)
            done = {j["file"] for j in jobs.values() if j["status"] == "done"}
            pending = self._worker_pending_files(paths, self._worker_claimed_files(jobs), done)
            retry = pending.intersection(failed)
            if retry:
                for j in jobs.values():
                    if j["status"] == "failed" and j["file"] in retry:
                        j["retry_reset"] = True
                self._save_worker_jobs(jobs)
            return {"retried": len(retry), "paused": self.jobs.paused}

    def _worker_claimed_files(self, jobs):
        """Files nobody else may take. Caller holds worker_lock."""
        return {j["file"] for j in jobs.values() if j["status"] == "claimed"} \
            | set(self.worker_preparing)

    @staticmethod
    def _worker_last_contact(j):
        """Last heartbeat, or the claim itself if there hasn't been one."""
        return j.get("lease_expires", 0) - WORKER_LEASE_SECS

    @staticmethod
    def _worker_offer(j):
        """What a worker needs to run a claimed job."""
        return {"job_id": j["id"], "claim_token": j["claim_token"],
                "filename": j["filename"], "size": j["size"],
                "action": j["action"], "argv": j["argv"], "out_w": j["out_w"],
                "out_h": j["out_h"], "duration": j["duration"],
                "lease_secs": WORKER_LEASE_SECS}

    def _worker_cmd(self, title_dir, path, caps):
        """Build the worker's ffmpeg command via reencode.sh --worker-cmd."""
        if "nvenc" in caps:
            enc, dec = "nvenc", "gpu" if "cuda" in caps else "cpu"
        elif "vaapi" in caps:
            enc, dec = "vaapi", "gpu"
        else:
            enc, dec = "software", "cpu"
        try:
            r = subprocess.run(
                ["bash", str(SCRIPT), "--worker-cmd", "--dir", title_dir,
                 "--file", path, "--worker-encoder", enc, "--worker-decode", dec],
                capture_output=True, text=True, timeout=120,
                env=dict(os.environ, REENCODE_CONFIG=self.config["config_path"]))
            data = json.loads(r.stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        return data if isinstance(data, dict) and "argv" in data else None

    def worker_next(self, worker, caps):
        """Claim the next file for a worker, or None.

        v1: only files from titles the user queued in the dashboard are
        eligible -- never a library scan. While the queue is paused,
        workers get nothing (same as the local runner).

        Safe to repeat: building the command can take longer than the
        worker waits for a reply. So it runs outside worker_lock with the
        file reserved, and a worker asking again is handed the claim it
        never started rather than a second file."""
        caps = {c.strip().lower() for c in caps if c.strip()}
        failed_cmd = set()
        while True:
            picked = self._worker_reserve(worker, caps, failed_cmd)
            if not isinstance(picked, tuple):
                return picked  # an offer to re-send, or None
            qj, f, action, full = picked
            try:
                cmd = self._worker_cmd(qj.path, full, caps)
            except Exception:
                cmd = None
            with self.worker_lock:
                self.worker_preparing.pop(full, None)
                if not cmd:
                    failed_cmd.add(full)
                    continue
                with self.jobs.lock:
                    if qj not in self.jobs.queue:
                        return None  # title removed while we were building
                now = time.time()
                jobs = self._load_worker_jobs()
                jid = uuid.uuid4().hex[:12]
                jobs[jid] = {
                    "id": jid, "title": qj.path, "file": full,
                    "filename": f["name"], "size": f["size"],
                    "worker": worker, "caps": sorted(caps),
                    "needs": ["av1d"] if f.get("codec") == "av1" else [],
                    "action": action, "argv": cmd["argv"], "out_w": cmd["out_w"],
                    "out_h": cmd["out_h"], "duration": cmd["duration"],
                    "newbase": cmd["newbase"], "status": "claimed",
                    "claim_token": uuid.uuid4().hex, "progress": None,
                    "claimed_at": now, "lease_expires": now + WORKER_LEASE_SECS,
                    "attempts": sum(1 for j in jobs.values()
                                    if j["file"] == full) + 1,
                }
                self._save_worker_jobs(jobs)
                return self._worker_offer(jobs[jid])

    def _worker_reserve(self, worker, caps, failed_cmd):
        """Decide what a polling worker gets. Returns an offer dict for a
        claim it never started, None for nothing, or (queued job, file dict,
        action, full path) for a file now reserved for it."""
        now = time.time()
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            for j in jobs.values():
                if j["status"] == "claimed" and j["lease_expires"] < now:
                    j["status"] = "failed"
                    j["error"] = "lease expired (worker went away)"
            self._save_worker_jobs(jobs)
            self.workers_seen[worker] = {"caps": sorted(caps), "last_seen": now}
            with self.jobs.lock:
                paused = self.jobs.paused
                queue = [j for j in self.jobs.queue if not j.dry_run]
            if paused:
                self._worker_idle(worker, "paused")
                return None
            if not queue:
                self._worker_idle(worker, "empty")
                return None
            # A worker runs one job at a time, so if it's asking for work
            # and holds a claim with no heartbeat, it never got the reply.
            for j in jobs.values():
                if j["status"] == "claimed" and j["worker"] == worker \
                        and j.get("caps") == sorted(caps) \
                        and self._worker_last_contact(j) <= j.get("claimed_at", 0) + 1:
                    j["claimed_at"] = now
                    j["lease_expires"] = now + WORKER_LEASE_SECS
                    self._save_worker_jobs(jobs)
                    return self._worker_offer(j)
            if worker in self.worker_preparing.values():
                self._worker_idle(worker, "preparing")
                return None
            claimed = self._worker_claimed_files(jobs)
            done = {j["file"] for j in jobs.values() if j["status"] == "done"}
            # A file that keeps failing (bad source, worker can't handle
            # it) must not be re-downloaded forever: park it after 3
            # failed attempts so someone can look at it.
            failed_counts = self._worker_failure_counts(jobs)
            for qj in queue:
                actionable = self._worker_actionable(qj.path)
                if actionable is None:
                    continue
                if not actionable or all(full in done
                                         for _f, _a, full in actionable):
                    # Nothing left to do (scan agrees, or every file was
                    # worker-completed): retire the title like the local
                    # runner would. Parked (3x-failed) files are NOT a
                    # reason to retire -- the local runner is their fallback.
                    self._finish_queued_title(qj, by="worker")
                    continue
                for f, action, full in actionable:
                    if full in claimed or full in done or full in failed_cmd:
                        continue
                    if failed_counts[full] >= 3:
                        continue
                    needs = {"av1d"} if f.get("codec") == "av1" else set()
                    if not needs <= caps:
                        continue
                    self.worker_preparing[full] = worker
                    return qj, f, action, full
            self._worker_idle(worker, "nothing")
            return None

    def _worker_idle(self, worker, reason):
        """Why a worker got no job (shown in its console so waiting isn't
        a mystery): paused / empty / nothing / preparing."""
        if not hasattr(self, "worker_idle"):
            self.worker_idle = {}
        self.worker_idle[worker] = reason

    def _finish_queued_title(self, qj, by="worker"):
        """Retire a queued title with nothing left to encode.

        Caller holds worker_lock; takes jobs.lock (lock order holds)."""
        jr = self.jobs
        with jr.lock:
            if qj in jr.queue:
                jr.queue.remove(qj)
            qj.status = "done"
            qj.finished = now()
            qj.add_line("-- no files left to encode "
                        f"({'worker did them' if by == 'worker' else by}) --")
            jr._record(qj)
            save_queue(list(jr.queue), QUEUE_FILE)
        self.library.request_scan([qj.path])

    def worker_drop_title(self, title_path):
        """A queued title was cancelled: void its worker claims.

        The worker's next heartbeat then reports the job gone and it
        moves on. Never called with jobs.lock held (lock order)."""
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            dropped = [jid for jid, j in jobs.items()
                       if j["title"] == title_path and j["status"] == "claimed"]
            for jid in dropped:
                del jobs[jid]
            if dropped:
                self._save_worker_jobs(jobs)

    def _local_next_title(self):
        """Next queued title the LOCAL runner may encode, or None to wait.

        Skips titles with outstanding worker claims (the worker owns them
        for now), never re-takes files a worker already finished, and
        yields to an idle worker that could take the title -- it claims on
        its ~15s poll. Titles with nothing left to encode are retired from
        the queue. Dry runs are local-only: take at once.
        Lock order: worker_lock -> jobs.lock -> library.lock."""
        with self.worker_lock:
            # After a dashboard restart, give a worker one poll interval
            # to check in before the local runner grabs queued work --
            # otherwise the 5s startup pop always beats the 15s worker poll.
            if not self.workers_seen \
                    and time.time() - self.jobs.started_at < 20:
                return None
            wjobs = self._load_worker_jobs()
            claimed_files = self._worker_claimed_files(wjobs)
            done_files = {j["file"] for j in wjobs.values()
                          if j["status"] == "done"}
            busy = {j["worker"] for j in wjobs.values()
                    if j["status"] == "claimed"}
            failed_counts = self._worker_failure_counts(wjobs)
            now = time.time()
            idle = [(n, w["caps"]) for n, w in self.workers_seen.items()
                    if now - w["last_seen"] < 45 and n not in busy]
            retire, pick, yield_wait = [], None, False
            with self.jobs.lock:
                if not self.jobs.paused:
                    with self.library.lock:
                        titles = dict(self.library.titles)
                    for j in list(self.jobs.queue):
                        if j.dry_run:
                            pick = j
                            break
                        t = titles.get(j.path)
                        if not t or not t["files"]:
                            continue
                        ts = self.title_settings(t)
                        if ts["skip"]:
                            continue
                        plan = plan_files(t["files"], ts["height"], ts["keep_4k"],
                                          ts["skip"], ts["profile"])
                        actionable = [(f, a, os.path.join(t["path"], f["rel"]))
                                      for f, (a, _w) in zip(t["files"], plan)
                                      if a in ("encode", "makecopy")
                                      and os.path.join(t["path"], f["rel"])
                                      not in done_files]
                        if not actionable:
                            retire.append(j)
                            continue
                        if any(full in claimed_files
                               for _f, _a, full in actionable):
                            continue  # a worker owns this title for now
                        # Files a worker gave up on (3 failures) are the
                        # local runner's job; only yield for a file an idle
                        # worker can actually still claim.
                        takeable = [f for f, _a, full in actionable
                                    if failed_counts[full] < 3]
                        if any(({"av1d"} if f.get("codec") == "av1" else set())
                               <= set(caps)
                               for f in takeable for _n, caps in idle):
                            yield_wait = True  # an idle worker claims shortly
                            break
                        pick = j
                        break
                    if pick is not None:
                        self._pop_local(pick)
            # Retire outside jobs.lock (lock order); _finish_queued_title
            # takes it again itself.
            for j in retire:
                self._finish_queued_title(j, by="worker")
            if yield_wait:
                return None
            return pick

    def _pop_local(self, j):
        """Pop a queued title for local encoding. Caller holds worker_lock
        and jobs.lock."""
        self.jobs.queue.remove(j)
        save_queue(list(self.jobs.queue), QUEUE_FILE)
        self.jobs.current = j
        return j

    def _worker_claim_ok(self, j, token):
        return bool(j) and j["status"] == "claimed" and \
            j.get("claim_token") == token

    def worker_heartbeat(self, job_id, token, progress=None):
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            j = jobs.get(job_id)
            if not self._worker_claim_ok(j, token):
                return False
            j["lease_expires"] = time.time() + WORKER_LEASE_SECS
            if progress is not None:
                try:
                    j["progress"] = max(0.0, min(100.0, float(progress)))
                except (TypeError, ValueError):
                    pass
            self._save_worker_jobs(jobs)
            # A busy worker still counts as connected (for the local
            # runner's yield decision).
            w = self.workers_seen.get(j["worker"])
            if w:
                w["last_seen"] = time.time()
            return True

    def worker_release(self, job_id, token):
        """Ctrl+C / clean shutdown: hand the claim back WITHOUT counting
        a failure. The file is immediately claimable again (by a worker
        or the local runner)."""
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            j = jobs.get(job_id)
            if not self._worker_claim_ok(j, token):
                return False
            del jobs[job_id]
            self._save_worker_jobs(jobs)
            return True

    def worker_fail(self, job_id, error, token):
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            j = jobs.get(job_id)
            if not self._worker_claim_ok(j, token):
                return False
            j["status"] = "failed"
            j["error"] = error[:500]
            self._save_worker_jobs(jobs)
            return True

    def worker_finish(self, job_id, data_path, token):
        """Verify a worker upload and place it in the library.

        The --worker-place subprocess can take many minutes (big file
        copy + verify), so it runs OUTSIDE worker_lock: holding the lock
        would stall next/heartbeat/status and freeze the dashboard UI.
        The claim token re-check after the run makes sure the job didn't
        change hands (lease expiry + reclaim) while we were busy.
        """
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            j = jobs.get(job_id)
            if not self._worker_claim_ok(j, token):
                return {"ok": False, "error": "unknown job, not claimed, or token mismatch"}
            title, path = j["title"], j["file"]
        try:
            r = subprocess.run(
                ["bash", str(SCRIPT), "--worker-place", "--dir", title,
                 "--file", path, "--result", data_path],
                capture_output=True, text=True, timeout=900,
                env=dict(os.environ, REENCODE_CONFIG=self.config["config_path"]))
            lines = (r.stdout or "").strip().splitlines()
            data = json.loads(lines[-1]) if lines else {}
        except (OSError, ValueError, subprocess.TimeoutExpired, IndexError):
            data = {"ok": False, "error": "worker-place failed to run"}
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            j = jobs.get(job_id)
            if not self._worker_claim_ok(j, token):
                return {"ok": False,
                        "error": "job changed while placing; not marking done"}
            if data.get("ok"):
                j["status"] = "done"
            else:
                j["status"] = "failed"
                j["error"] = str(data.get("error") or "place failed")[:500]
            self._save_worker_jobs(jobs)
            ok = bool(data.get("ok"))
            if ok:
                # Refresh the scan so the next plan sees the replaced file
                # (request_scan coalesces when a scan is already running).
                self.library.request_scan([j["title"]])
            return {"ok": ok, "error": data.get("error")}

    @staticmethod
    def _worker_active(jobs, now):
        """Claims a worker is still reporting on. A silent claim stays
        "claimed" until its lease runs out and a worker next polls, but
        nothing says anyone is encoding it."""
        return [j for j in jobs.values() if j["status"] == "claimed"
                and now - App._worker_last_contact(j) < WORKER_STALL_SECS]

    @staticmethod
    def _worker_failure_outcome(j, done, active, failed_counts, queued):
        """What became of a failed attempt: the same file may have been
        retried successfully since, so a failure isn't always still a problem."""
        if j["file"] in done:
            return "fixed"
        if j["file"] in active:
            return "retrying"
        if j["title"] not in queued:
            return "not_queued"
        if j.get("retry_reset"):
            return "reset"
        return "parked" if failed_counts[j["file"]] >= 3 else "waiting"

    def worker_status(self):
        with self.worker_lock:
            jobs = self._load_worker_jobs()
            claimed = self._worker_claimed_files(jobs)
            seen = {n: dict(w) for n, w in self.workers_seen.items()}
            idle_reasons = dict(getattr(self, "worker_idle", {}))
        now = time.time()
        # v1: pending counts actionable files in explicitly queued titles.
        with self.jobs.lock:
            qpaths = {j.path for j in self.jobs.queue if not j.dry_run}
            if self.jobs.current:
                qpaths.discard(self.jobs.current.path)
        done = {j["file"] for j in jobs.values() if j["status"] == "done"}
        pending = self._worker_pending_files(qpaths, claimed, done)

        active = self._worker_active(jobs, now)
        active_files = {j["file"] for j in active}
        active_ids = {j["id"] for j in active}
        queued = set(qpaths)
        failed_jobs = [j for j in jobs.values() if j["status"] == "failed"]
        failed_counts = self._worker_failure_counts(jobs)
        outcomes = [self._worker_failure_outcome(j, done, active_files, failed_counts, queued)
                    for j in failed_jobs]
        failures = [{"id": j["id"], "filename": j["filename"],
                     "title": os.path.basename(j["title"]), "worker": j["worker"],
                     "error": j.get("error", ""), "attempts": j.get("attempts"),
                     "claimed_at": j.get("claimed_at"),
                     "outcome": outcome}
                    for j, outcome in zip(failed_jobs, outcomes)]
        open_outcomes = {"waiting", "parked"}
        # Newest first, but what's still a problem never falls off the list.
        failures.sort(key=lambda f: f["claimed_at"] or 0, reverse=True)
        failures.sort(key=lambda f: f["outcome"] not in open_outcomes)

        # workers_seen is memory-only: after a dashboard restart, the job
        # file is the only record of a worker until its next poll.
        history = {}
        for j in sorted(jobs.values(), key=lambda j: j.get("claimed_at", 0)):
            history.setdefault(j["worker"], []).append(j)
        workers = []
        for name in sorted(set(seen) | set(history)):
            mine = history.get(name, [])
            w = seen.get(name, {})
            last_seen = max([w.get("last_seen", 0)]
                            + [self._worker_last_contact(j) for j in mine])
            current = [j for j in active if j["worker"] == name]
            if current:
                state = "encoding"
            elif any(j["status"] == "claimed" for j in mine):
                state = "lost"
            else:
                state = "idle" if now - last_seen < 45 else "offline"
            workers.append({
                "name": name,
                "caps": w.get("caps") or (mine[-1].get("caps", []) if mine else []),
                "last_seen_secs_ago": max(0, int(now - last_seen)),
                "state": state,
                "idle_reason": idle_reasons.get(name, "") if state == "idle" else "",
                "jobs": [{"filename": j["filename"],
                          "title": os.path.basename(j["title"]),
                          "progress": j.get("progress")} for j in current],
                "done": sum(1 for j in mine if j["status"] == "done"),
                "failed": sum(1 for j in mine if j["status"] == "failed"),
                "failing": len({j["file"] for j, outcome in zip(failed_jobs, outcomes)
                                if j["worker"] == name and outcome in open_outcomes}),
            })

        recent = sorted(jobs.values(), key=lambda j: j.get("claimed_at", 0), reverse=True)[:15]
        return {
            "workers": workers,
            "pending": len(pending),
            "retryable": len(pending.intersection(failed_counts)),
            "claimed": len(active),
            "done": sum(1 for j in jobs.values() if j["status"] == "done"),
            "failed": len(failed_jobs),
            "failing": len({j["file"] for j, f in zip(failed_jobs, outcomes)
                            if f in open_outcomes}),
            "failures": failures[:50],
            "recent": [{"id": j["id"], "filename": j["filename"], "worker": j["worker"],
                        "action": j["action"], "status": j["status"],
                        "stale": j["status"] == "claimed"
                        and j["id"] not in active_ids,
                        "progress": j.get("progress"),
                        "error": j.get("error", "")} for j in recent],
        }

    def _merge_worker_info(self, jobs_state):
        """Add active worker claims to the job state (for the UI): all of
        them under "remote", and per title on its queue row.

        Called after jobs.state() -- sequential locking, never nested."""
        with self.worker_lock:
            wjobs = self._load_worker_jobs()
        active = sorted(self._worker_active(wjobs, time.time()),
                        key=lambda j: (j["title"], j["worker"], j["filename"]))
        remote = [{"worker": j["worker"], "progress": j.get("progress"),
                   "filename": j["filename"], "path": j["title"],
                   "title": os.path.basename(j["title"])} for j in active]
        jobs_state["remote"] = remote
        for q in jobs_state.get("queue", []):
            q["workers"] = [] if q.get("dry_run") else \
                [r for r in remote if r["path"] == q["path"]]

    def queue_eta(self, jobs, titles):
        """Estimate encoding time for the running title plus everything queued."""
        cur = jobs["current"]
        speed = (cur and cur["speed_avg"]) or self.jobs.last_speed()
        by_path = {t["path"]: t for t in titles}
        per_job = {}
        for j in jobs["queue"]:
            t = by_path.get(j["path"])
            secs = 0.0 if j["dry_run"] or not t else t["above_secs"]
            per_job[j["id"]] = secs / speed if speed else None
        cur_secs = cur["remaining_secs"] if cur and not cur["dry_run"] else 0.0
        total_secs = cur_secs + sum((by_path.get(j["path"]) or {}).get("above_secs", 0)
                                    for j in jobs["queue"] if not j["dry_run"])
        return {
            "speed": speed,
            # Current title, using the last known speed while this one warms up.
            "current_eta": cur_secs / speed if speed and cur and not cur["dry_run"] else None,
            "per_job": per_job,
            "queue_eta": sum(v for v in per_job.values() if v) if speed else None,
            "total_eta": total_secs / speed if speed and total_secs else None,
        }

    def state(self):
        cfg = self.config
        titles = self.library.summaries()
        jobs = self.jobs.state()
        self._merge_worker_info(jobs)
        ratio = self.jobs.size_ratio()
        to_encode = sum(t["above_size"] for t in titles)
        lib = self.library
        with lib.lock:
            scan = {"running": lib.scanning, "done": lib.scan_done, "total": lib.scan_total,
                    "last": lib.last_scan}
        return {
            "config": cfg,
            "auth_required": bool(self.password),
            "scan": scan,
            "titles": titles,
            "stats": {
                "library_bytes": sum(t["size"] for t in titles),
                "files": sum(t["files"] for t in titles),
                "to_encode_files": sum(t["above"] for t in titles),
                "to_encode_bytes": to_encode,
                "est_savings_bytes": int(to_encode * (1 - ratio)),
                "size_ratio": ratio,
                "saved_mb": self.jobs.saved_total_mb(),
            },
            "jobs": jobs,
            "eta": self.queue_eta(jobs, titles),
            "external": external_encodes(),
            "schedule": {"hours": cfg["encode_hours"], "open": in_window(cfg["encode_hours"]),
                         "server_time": time.strftime("%H:%M")},
            "time": now(),
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "reencode-dashboard"
    app = None

    def log_message(self, fmt, *args):
        pass

    # helpers
    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    fails = {}
    fails_lock = threading.Lock()
    sessions = {}
    sessions_lock = threading.Lock()

    def _rate_limited(self):
        """True (after sending 429) if this IP burned through its password guesses."""
        ip = self.client_address[0]
        with self.fails_lock:
            recent = [t for t in self.fails.get(ip, []) if t > now() - AUTH_WINDOW]
            self.fails[ip] = recent
        if len(recent) >= AUTH_MAX_FAILS:
            self._send(429, {"error": "Too many wrong passwords. Try again in a few minutes."})
            return True
        return False

    def _record_fail(self):
        with self.fails_lock:
            self.fails.setdefault(self.client_address[0], []).append(now())
        time.sleep(0.5)

    def _session_token(self):
        m = re.search(r"(?:^|;\s*)" + SESSION_COOKIE + r"=([A-Za-z0-9_-]{20,})",
                      self.headers.get("Cookie", ""))
        return m.group(1) if m else None

    def _session_valid(self):
        tok = self._session_token()
        if not tok:
            return False
        with self.sessions_lock:
            exp = self.sessions.get(tok)
            if exp and exp > now():
                return True
            self.sessions.pop(tok, None)
        return False

    def _authed(self):
        pw = self.app.password
        if not pw:
            return True
        if self._session_valid():
            return True
        # Proactive Basic credentials (curl -u etc.) still work, but the
        # server never issues a Basic challenge, so browsers never show
        # their native login popup.
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(h[6:]).decode().partition(":")
                if hmac.compare_digest(given.encode(), pw.encode()):
                    return True
            except ValueError:
                pass
            self._record_fail()
        return False

    def _deny(self):
        # No WWW-Authenticate header anywhere: the browser must never pop
        # up its own login dialog. API callers get JSON; page loads get
        # the login form (a real <form>, so password managers can fill it).
        if urlparse(self.path).path.startswith("/api/"):
            return self._send(401, {"error": "Login required"})
        return self._send_login_page()

    def _redirect(self, path):
        self.send_response(303)
        self.send_header("Location", path)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_login_page(self, error="", status=200):
        err = f'<p class="err">{error}</p>' if error else ""
        return self._send(status, LOGIN_PAGE.replace("<!--ERR-->", err).encode("utf-8"),
                          "text/html; charset=utf-8")

    def _form_body(self):
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
            return None
        n = int(self.headers.get("Content-Length") or 0)
        if n > 10_000:
            return None
        return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}

    def _do_login(self):
        if self._rate_limited():
            return
        if self._authed():
            return self._redirect("/")
        data = self._form_body()
        pw = (data or {}).get("password", "")
        if pw and hmac.compare_digest(pw.encode(), self.app.password.encode()):
            tok = secrets.token_urlsafe(32)
            with self.sessions_lock:
                self.sessions[tok] = now() + SESSION_TTL
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie",
                             f"{SESSION_COOKIE}={tok}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._record_fail()
        self._send_login_page("Wrong password.", status=401)

    def _do_logout(self):
        tok = self._session_token()
        if tok:
            with self.sessions_lock:
                self.sessions.pop(tok, None)
        self.send_response(303)
        self.send_header("Location", "/login")
        self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json_body(self):
        # Requiring a JSON content type plus a same-origin check stops other
        # websites from driving the dashboard through your browser.
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return None
        origin = self.headers.get("Origin")
        if origin:
            # Behind a reverse proxy (Cosmos, Caddy, nginx...) Host may be the
            # container's address; the public one is in X-Forwarded-Host.
            hosts = {self.headers.get("Host")}
            hosts.update(h.strip() for h in self.headers.get("X-Forwarded-Host", "").split(","))
            if urlparse(origin).netloc not in hosts:
                return None
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            return None
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/login":
            if self.app.password and self._authed():
                return self._redirect("/")
            return self._send_login_page()
        if url.path == "/logout":
            return self._do_logout()
        if self._rate_limited():
            return
        # Remote-worker API (v0): LAN-only, no login. The dashboard isn't
        # exposed to the web; workers on the local network are trusted.
        if url.path.startswith("/api/worker/"):
            return self._worker_api(url)
        if not self._authed():
            return self._deny()
        q = parse_qs(url.query)
        parts = url.path.strip("/").split("/")
        app = self.app

        if url.path in ("/", "/index.html"):
            try:
                return self._send(200, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                return self._send(500, {"error": "web/index.html missing"})
        if url.path == "/api/state":
            return self._send(200, app.state())
        if url.path == "/api/title":
            t = app.title_detail(q.get("path", [""])[0])
            if not t:
                return self._send(404, {"error": "Not found"})
            return self._send(200, t)
        if url.path == "/api/settings":
            return self._send(200, app.config)
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "log":
            since = int((q.get("since") or ["0"])[0] or 0)
            job = app.jobs.find(parts[2])
            if job:
                lines = [(s, l) for s, l in list(job.log) if s > since]
                return self._send(200, {"seq": job.seq, "lines": [l for _, l in lines], "live": True})
            h = app.jobs.history_entry(parts[2])
            if h:
                return self._send(200, {"seq": 0, "lines": h.get("log_tail", []), "live": False})
            return self._send(404, {"error": "Not found"})
        return self._send(404, {"error": "Not found"})

    def _worker_api(self, url):
        """Remote-worker endpoints (v1). No login: LAN-only by design."""
        q = parse_qs(url.query)
        parts = url.path.strip("/").split("/")
        app = self.app
        if self.command == "GET" and parts == ["api", "worker", "next"]:
            worker = (q.get("worker") or ["anonymous"])[0][:64] or "anonymous"
            caps = [c for c in (q.get("caps") or [""])[0].split(",") if c.strip()]
            job = app.worker_next(worker, caps)
            if not job:
                self.send_response(204)
                self.send_header("X-Idle-Reason",
                                 getattr(app, "worker_idle", {}).get(worker, ""))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self._send(200, job)
        if self.command == "GET" and parts == ["api", "worker", "status"]:
            data = app.worker_status()
            data.update(desktops=app.desktops.status(), max_workers=MAX_DESKTOP_WORKERS)
            return self._send(200, data)
        if self.command == "POST" and parts == ["api", "worker", "desktop"]:
            data = self._json_body()
            return self._send(*app.desktops.report(data if isinstance(data, dict) else {}))
        if self.command == "GET" and len(parts) == 4 and parts[:3] == ["api", "worker", "file"]:
            return self._worker_send_file(parts[3])
        if self.command == "POST" and len(parts) == 4 and parts[:2] == ["api", "worker"] \
                and parts[2] == "heartbeat":
            data = self._json_body() or {}
            ok = app.worker_heartbeat(parts[3], data.get("token", ""),
                                      data.get("progress"))
            return self._send(200, {"ok": ok, "lease_secs": WORKER_LEASE_SECS})
        if self.command == "POST" and len(parts) == 4 and parts[:2] == ["api", "worker"] \
                and parts[2] == "fail":
            data = self._json_body() or {}
            app.worker_fail(parts[3], str(data.get("error", "")), data.get("token", ""))
            return self._send(200, {"ok": True})
        if self.command == "POST" and len(parts) == 4 and parts[:2] == ["api", "worker"] \
                and parts[2] == "release":
            # Ctrl+C / clean shutdown: the job goes back in the queue,
            # NOT counted as a failure.
            data = self._json_body() or {}
            ok = app.worker_release(parts[3], data.get("token", ""))
            return self._send(200, {"ok": ok})
        if self.command == "POST" and len(parts) == 4 and parts[:2] == ["api", "worker"] \
                and parts[2] == "result":
            token = (q.get("token") or [""])[0]
            return self._worker_receive_result(parts[3], token)
        return self._send(404, {"error": "Not found"})

    def _worker_send_file(self, job_id):
        j = self.app.worker_job(job_id)
        if not j or j["status"] != "claimed" or not os.path.isfile(j["file"]):
            return self._send(404, {"error": "job not found"})
        try:
            size = os.path.getsize(j["file"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             "attachment; filename=\"%s\"" % os.path.basename(j["file"]))
            self.end_headers()
            with open(j["file"], "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1024 * 1024)
        except (OSError, BrokenPipeError):
            pass

    def _worker_receive_result(self, job_id, token):
        # Validate the claim BEFORE touching the body: no point writing
        # up to 200GB to temp_dir for a job that doesn't exist, isn't
        # claimed, or belongs to a different claim. close_connection so
        # the unread body can't poison a keep-alive connection.
        j = self.app.worker_job(job_id)
        if not self.app._worker_claim_ok(j, token):
            self.close_connection = True
            return self._send(404, {"error": "unknown job, not claimed, or token mismatch"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 200 * 1024 * 1024 * 1024:
            return self._send(400, {"error": "bad Content-Length"})
        tmp = os.path.join(self.app.config["temp_dir"], f".worker-{job_id}.mkv")
        try:
            with open(tmp, "wb") as f:
                remaining = n
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                raise OSError("short read")
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return self._send(400, {"error": "upload failed"})
        result = self.app.worker_finish(job_id, tmp, token)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return self._send(200, result)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/login":
            return self._do_login()
        if self._rate_limited():
            return
        if url.path.startswith("/api/worker/"):
            return self._worker_api(url)
        if not self._authed():
            return self._deny()
        data = self._json_body()
        if data is None:
            return self._send(400, {"error": "Bad request"})
        parts = url.path.strip("/").split("/")
        app = self.app

        if url.path == "/api/workers/retry-failed":
            try:
                return self._send(200, app.retry_failed_workers())
            except OSError:
                return self._send(500, {"error": "Could not save worker retry state"})
        if url.path == "/api/desktops/count":
            return self._send(*app.desktops.set_target(data))
        if url.path == "/api/jobs":
            titles = data.get("paths") or [data.get("path")]
            dry = bool(data.get("dry_run"))
            allow = bool(data.get("allow_failures"))
            added = 0
            for p in titles:
                t = app.library.title(p) if isinstance(p, str) else None
                if not t:
                    return self._send(404, {"error": f"Unknown title: {p}"})
                _, new = app.jobs.enqueue(t, dry, allow)
                added += new
            return self._send(200, {"added": added})
        if url.path == "/api/no-savings/clear":
            # Files that once didn't save space are skipped by reencode.sh
            # until encoder/quality/target changes (see common.sh), or
            # until this list is cleared on purpose.
            try:
                os.remove(os.path.join(app.config["log_dir"], ".no_savings"))
                return self._send(200, {"ok": True, "cleared": True})
            except FileNotFoundError:
                return self._send(200, {"ok": True, "cleared": False})
            except OSError as e:
                return self._send(500, {"error": f"Couldn't clear: {e}"})
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel":
            ok = app.jobs.cancel(parts[2])
            return self._send(200 if ok else 404, {"ok": ok})
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] in ("pause", "resume"):
            fn = app.jobs.pause if parts[3] == "pause" else app.jobs.resume
            ok = fn(parts[2])
            return self._send(200 if ok else 409, {"ok": ok})
        if len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] in ("up", "down"):
            ok = app.jobs.move(parts[2], -1 if parts[3] == "up" else 1)
            return self._send(200 if ok else 404, {"ok": ok})
        if url.path == "/api/queue/pause":
            app.jobs.set_paused(True)
            return self._send(200, {"ok": True, "paused": True})
        if url.path == "/api/queue/resume":
            app.jobs.set_paused(False)
            return self._send(200, {"ok": True, "paused": False})
        if url.path == "/api/scan":
            app.library.request_scan()
            return self._send(200, {"ok": True})
        if url.path == "/api/title/override":
            path = data.get("path")
            if not isinstance(path, str) or not app.library.title(path) or re.search(r"[\t\n\r]", path):
                return self._send(404, {"error": "Unknown title"})
            # "value" (resolution/skip) and "keep_4k" are independent: sending
            # only one must not clear the other.
            value = keep4k = None
            if "value" in data:
                value = str(data.get("value") or "").strip().lower()
                if value not in ("", "skip") and not (value.isdigit() and 144 <= int(value) <= 4320):
                    return self._send(422, {"error": "Use a resolution (e.g. 1080), 'skip', or nothing"})
            if "keep_4k" in data:
                keep4k = str(data.get("keep_4k") or "").strip().lower()
                if keep4k not in ("",) + KEEP_4K_OVERRIDES:
                    return self._send(422, {"error": "Use 'keep', 'shrink', or nothing (use profile)"})
            if value is None and keep4k is None:
                return self._send(422, {"error": "Nothing to change"})
            try:
                if value is not None:
                    app.set_override(path, value)
                if keep4k is not None:
                    app.set_keep4k_override(path, keep4k)
            except OSError as e:
                return self._send(500, {"error": f"Couldn't save: {e}"})
            return self._send(200, {"ok": True, "detail": app.title_detail(path)})
        if url.path == "/api/settings":
            clean, errors = validate_settings(data)
            if errors:
                return self._send(422, {"errors": errors})
            try:
                save_config(clean)
                app.reload_config()
            except subprocess.CalledProcessError as e:
                return self._send(500, {"error": e.stderr.decode("utf-8", "replace")})
            app.jobs.wake.set()
            app.library.request_scan()
            return self._send(200, app.config)
        return self._send(404, {"error": "Not found"})


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Dropped connections and plain-HTTP requests to an HTTPS port are normal.
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def is_loopback(host):
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith("127.")


def resolve_password(args):
    """Explicit password > saved file > generated (only when reachable from other machines)."""
    if args.no_password:
        return ""
    if args.password:
        return args.password
    try:
        pw = PASSWORD_FILE.read_text().strip()
        if pw:
            print(f"  Password: saved in {PASSWORD_FILE}")
            return pw
    except OSError:
        pass
    if is_loopback(args.host):
        return ""
    pw = secrets.token_urlsafe(12)
    fd = os.open(PASSWORD_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pw + "\n")
    print(f"  Generated a password: {pw}")
    print(f"  (any username; saved in {PASSWORD_FILE}. Set REENCODE_DASHBOARD_PASSWORD to choose your own.)")
    return pw


def main():
    global _APP
    sys.stdout.reconfigure(line_buffering=True)  # show up promptly in journald / docker logs
    env = os.environ.get
    ap = argparse.ArgumentParser(description="Web dashboard for reencode.sh")
    ap.add_argument("--host", default=env("REENCODE_DASHBOARD_HOST", "0.0.0.0"),
                    help="address to listen on (default 0.0.0.0 = whole network; 127.0.0.1 = this machine only)")
    ap.add_argument("--port", type=int, default=int(env("REENCODE_DASHBOARD_PORT", 8686)))
    ap.add_argument("--password", default=env("REENCODE_DASHBOARD_PASSWORD", ""),
                    help="password to require (any username). Default: generated on first run")
    ap.add_argument("--no-password", action="store_true",
                    default=env("REENCODE_DASHBOARD_NO_PASSWORD", "") not in ("", "0", "false"),
                    help="disable the password, e.g. behind a reverse proxy that does its own login")
    ap.add_argument("--tls-cert", default=env("REENCODE_DASHBOARD_TLS_CERT", ""),
                    help="serve HTTPS with this certificate (PEM)")
    ap.add_argument("--tls-key", default=env("REENCODE_DASHBOARD_TLS_KEY", ""),
                    help="private key for --tls-cert (PEM)")
    args = ap.parse_args()

    _APP = App()
    Handler.app = _APP

    server = Server((args.host, args.port), Handler)
    scheme = "http"
    if args.tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(args.tls_cert, args.tls_key or None)
        # Handshake lazily in the request thread so a slow client can't stall accept().
        server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        scheme = "https"

    shown = "localhost" if args.host in ("0.0.0.0", "", "::") else args.host
    print(f"reencode dashboard on {scheme}://{shown}:{args.port}  (config: {_APP.config['config_path']})")
    _APP.password = resolve_password(args)
    if not _APP.password and not is_loopback(args.host):
        print("  WARNING: no password and reachable from other machines (--no-password).")
    if scheme == "http" and _APP.password and not is_loopback(args.host):
        print("  Tip: use --tls-cert/--tls-key or a reverse proxy for HTTPS if you reach this from outside your home network.")
    if not _APP.config["libraries"]:
        print("  No libraries configured yet - open the dashboard and use Settings.")
    _APP.library.request_scan()

    def shutdown(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Stop a running encode cleanly; reencode.sh removes its partial output.
        job = _APP.jobs.current
        if job and job.proc and job.proc.poll() is None:
            print("Stopping current encode...")
            job.cancel_requested = True
            stop_job(job)
            try:
                job.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass


if __name__ == "__main__":
    main()
