#!/usr/bin/env python3
"""Wyze Watch: records the camera, notes when bears, people or other animals appear, and
serves a playback page that only this Mac can open. Standard library only."""
import argparse
import json
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

from alerts import Alerts

HERE = Path(__file__).resolve().parent
STREAM = "rtsp://127.0.0.1:8554/wyze_cam"
GO2RTC = Path.home() / "go2rtc"
SEGMENT_SECONDS = 60
DISK_FLOOR = 5_000_000_000          # always leave this much of the disk free
WILDLIFE = Path.home() / "Library" / "Application Support" / "Wyze Watch" / "env" / "bin" / "python"
stop = threading.Event()


class Store:
    """The recordings folder and its index."""

    def __init__(self, folder: Path, cap_bytes: int):
        self.folder, self.cap = folder, cap_bytes
        self.video, self.strip, self.snaps = folder / "video", folder / "strip", folder / "sightings"
        self.incoming = folder / "incoming"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for d in (self.video, self.strip, self.snaps, self.incoming):
            d.mkdir(exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(folder / "index.db", check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS segments(start INTEGER PRIMARY KEY, dur REAL, bytes INTEGER);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, kind TEXT, start REAL, end REAL,
                                              score REAL, box TEXT, name TEXT DEFAULT '');
            CREATE INDEX IF NOT EXISTS events_start ON events(start);""")
        if "name" not in [c[1] for c in self.query("PRAGMA table_info(events)")]:
            self.run("ALTER TABLE events ADD COLUMN name TEXT DEFAULT ''")
        for (s,) in self.query("SELECT start FROM segments"):
            if not self.file(s).exists():
                self.run("DELETE FROM segments WHERE start=?", s)

    def query(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def run(self, sql, *args):
        with self.lock, self.db:
            return self.db.execute(sql, args).lastrowid

    def file(self, start):
        return self.video / f"{start}.mp4"

    def used(self):
        return self.query("SELECT COALESCE(SUM(bytes),0) FROM segments")[0][0]

    def free(self):
        return shutil.disk_usage(self.folder).free

    def index(self, recording: bool):
        """Add finished files. The newest one is still being written while the recorder runs."""
        files = sorted((p for p in self.video.glob("*.mp4") if p.stem.isdigit()), key=lambda p: int(p.stem))
        known = {s for (s,) in self.query("SELECT start FROM segments")}
        for f in files[:-1] if recording else files:
            start = int(f.stem)
            if start in known:
                continue
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f],
                                   capture_output=True, text=True)
            try:
                dur = float(probe.stdout.strip())
            except ValueError:
                dur = 0
            if dur < 0.5:           # cut off before any video arrived
                f.unlink(missing_ok=True)
                continue
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", f, "-frames:v", "1",
                            "-vf", "scale=192:-2", "-q:v", "5", self.strip / f"{start}.jpg"], capture_output=True)
            self.run("INSERT OR REPLACE INTO segments VALUES(?,?,?)", start, dur, f.stat().st_size)

    def prune(self):
        """Stay under the limit. Empty footage goes first, then footage without bears, then the oldest."""
        used, free = self.used(), self.free()
        limit = min(self.cap, used + free - DISK_FLOOR)
        while used > limit:
            without = """SELECT start, bytes FROM segments s WHERE start < ? AND NOT EXISTS(
                           SELECT 1 FROM events e WHERE e.start < s.start + s.dur + 5 AND e.end > s.start - 5 %s)
                         ORDER BY start LIMIT 1"""
            hour_ago = time.time() - 3600
            row = self.query(without % "", hour_ago) or self.query(without % "AND e.kind = 'bear'", hour_ago) \
                or self.query("SELECT start, bytes FROM segments ORDER BY start LIMIT 1")
            if not row:
                break
            start, size = row[0]
            self.file(start).unlink(missing_ok=True)
            (self.strip / f"{start}.jpg").unlink(missing_ok=True)
            self.run("DELETE FROM segments WHERE start=?", start)
            used -= size
        oldest = self.query("SELECT MIN(start) FROM segments")[0][0]
        if oldest:
            for (i,) in self.query("SELECT id FROM events WHERE end < ?", oldest - 5):
                (self.snaps / f"{i}.jpg").unlink(missing_ok=True)
                self.run("DELETE FROM events WHERE id=?", i)


class Sightings:
    """Turns looks at single frames into events."""
    WITHIN, GAP = 8.0, 10.0     # a second look must agree this soon; quiet seconds that end an event
    SURE = 0.8                  # a bear this certain counts from one look

    def __init__(self, store, alerts=None):
        self.store, self.alerts, self.open, self.recent = store, alerts, {}, {}

    @staticmethod
    def rank(h):
        return not h.get("doubt"), h["score"]

    def feed(self, t, hits, snap=None, took=0):
        """took is how many seconds the look needed. Slow Macs get longer between looks, or they'd never agree in time."""
        within, gap = max(self.WITHIN, 2 * took + 1), max(self.GAP, 2 * took + 3)
        best = {}
        for h in hits:
            if h["kind"] not in best or self.rank(h) > self.rank(best[h["kind"]]):
                best[h["kind"]] = h
        named = [k for k in ("bear", "dog", "cat") if k in best or k in self.open]
        if "animal" in best and named:      # the same animal, not recognized in this frame
            del best["animal"]
            if named[0] in self.open:
                self.open[named[0]]["end"] = t
        for k, h in best.items():
            ev = self.open.get(k)
            if ev is None:
                first = self.recent.get(k, -99)
                self.recent[k] = t
                if t - first > within and not (k == "bear" and h["score"] >= self.SURE):
                    continue
                ev = self.open.pop("animal", None) if k in named else None      # now we know what it was
                if ev is None:
                    start = first if t - first <= within else t
                    ev = {"id": self.store.run("INSERT INTO events(kind,start,end,score,box) VALUES(?,?,?,0,'[]')", k, start, t)}
                ev["rank"], self.open[k] = (False, -1), ev
            ev["end"] = t
            level = self.alerts.level(t, h, ev.get("told", -1)) if snap and self.alerts else None
            if snap and (self.rank(h) > ev["rank"] or level is not None):
                photo = self.store.snaps / f"{ev['id']}.jpg"
                shutil.copyfile(snap, photo)
                ev["rank"] = self.rank(h)
                self.store.run("UPDATE events SET kind=?, name=?, score=?, box=? WHERE id=?",
                               k, h["name"], h["score"], json.dumps(h["box"]), ev["id"])
                if level is not None:
                    ev["told"] = level
                    self.alerts.tell(t, h, level, photo)
        for k, ev in list(self.open.items()):
            self.store.run("UPDATE events SET end=? WHERE id=?", ev["end"], ev["id"])
            if t - ev["end"] > gap:
                del self.open[k]
        if snap:
            Path(snap).unlink(missing_ok=True)


class Camera:
    """Keeps the stream, the recorder and the detector running, restarting any that stop."""

    def __init__(self, source, store, audio, alerts):
        self.source, self.store, self.audio, self.alerts = source, store, audio, alerts
        self.recorder = self.detector = self.stream = None
        self.low_disk, self.started = False, time.time()
        self.hits, self.hits_at, self.alive = [], 0, 0     # what the last look found, and when frames last arrived
        self.took = 0                                      # seconds the last look needed

    def input(self):
        if self.source.startswith("rtsp://"):
            return ["-rtsp_transport", "tcp", "-timeout", "10000000", "-analyzeduration", "500000", "-i", self.source]
        return ["-re", "-stream_loop", "-1", "-i", self.source]     # a video file, for testing

    def recording(self):
        return bool(self.recorder and self.recorder.poll() is None)

    def stream_forever(self):
        """Run go2rtc unless it's already running. Version 1.11.0 can crash when the camera drops off the wifi."""
        apps = [GO2RTC / "go2rtc_darwin_arm64", GO2RTC / "go2rtc_darwin_amd64"]      # for Apple silicon and Intel Macs
        app = next((a for a in apps if a.exists()), apps[0])
        while self.source == STREAM and not stop.is_set():
            try:
                urlopen("http://127.0.0.1:1984/api", timeout=5).close()
            except OSError as e:
                if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
                    self.stream = subprocess.Popen([app, "-config", GO2RTC / "go2rtc.yaml"],
                                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.stream.wait()
            stop.wait(2)

    def record_forever(self):
        pidfile = self.store.folder / "recorder.pid"
        self.end_leftover(pidfile)
        while not stop.is_set():
            if self.low_disk:
                stop.wait(5)
                continue
            sound = ["-map", "0:a:0?", "-c:a", "aac"] if self.audio else ["-an"]
            self.recorder = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *self.input(), "-map", "0:v:0", "-c:v", "copy",
                 *sound, "-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-segment_atclocktime", "1",
                 "-reset_timestamps", "1", "-strftime", "1", "-segment_format", "mp4",
                 "-segment_format_options", "movflags=+hybrid_fragmented", str(self.store.video / "%s.mp4")],
                stderr=subprocess.DEVNULL)
            pidfile.write_text(str(self.recorder.pid))
            self.recorder.wait()
            stop.wait(3)
        pidfile.unlink(missing_ok=True)

    def end_leftover(self, pidfile):
        """If Wyze Watch was force-quit, its recorder may still be running. Stop that one and no other."""
        try:
            pid = int(pidfile.read_text())
        except (OSError, ValueError):
            return
        cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
        if "ffmpeg" in cmd and str(self.store.video) in cmd:
            subprocess.run(["kill", str(pid)])

    def detect_forever(self):
        if not WILDLIFE.exists():
            return print("Animal detection isn't installed, so this will only record.", file=sys.stderr)
        sightings = Sightings(self.store, self.alerts)
        while not stop.is_set():
            for f in self.store.incoming.glob("*.jpg"):
                f.unlink(missing_ok=True)
            with open(self.store.folder / "detector.log", "w") as log:
                self.detector = subprocess.Popen(
                    [str(WILDLIFE), "-B", str(HERE / "wildlife.py"), "--watch", str(self.store.incoming), *self.input()],
                    stdout=subprocess.PIPE, stderr=log, text=True)
            for line in self.detector.stdout:
                d = json.loads(line)
                self.alive = d["t"]
                if "hits" in d:
                    self.hits, self.hits_at, self.took = d["hits"], time.time(), d["took"]
                    sightings.feed(d["t"], d["hits"], d.get("snap"), self.took)
            self.detector.wait()
            stop.wait(3)

    def tidy_forever(self):
        while not stop.wait(2):
            try:
                self.store.index(self.recording())
                self.store.prune()
                self.low_disk = self.store.free() < DISK_FLOOR - 1_000_000_000
                if self.low_disk and self.recording():
                    self.recorder.terminate()
            except Exception as e:      # keep recording even if one tidy-up pass fails
                print("tidy-up failed:", e, file=sys.stderr)

    def end(self):
        for p in (self.recorder, self.detector, self.stream):
            if p and p.poll() is None:
                p.terminate()

    def status(self):
        now, newest = time.time(), max((f.stat().st_mtime for f in self.store.video.glob("*.mp4")), default=0)
        writing, problem = now - newest < 12, ""
        if self.low_disk:
            problem = "Recording is paused because this Mac's disk is nearly full."
        elif not writing and now - self.started > 20:
            since = time.strftime(" since %-I:%M %p", time.localtime(newest)) if now - newest < 43200 else ""
            problem = f"No video from the camera{since}. Recording resumes by itself when it's back."
        return {"recording": self.recording() and writing, "detecting": now - self.alive < 5 + 2 * self.took,
                "problem": problem, "used": self.store.used(), "cap": self.store.cap,
                "texts": bool(self.alerts and self.alerts.to), "texts_problem": self.alerts.problem if self.alerts else ""}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):       # browsers hang up mid-video all the time
            super().handle_error(request, client_address)


def make_handler(store, camera, port):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def reply(self, code, body, ctype="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_file(self, path, ctype):
            try:
                f = open(path, "rb")
            except OSError:
                return self.reply(404, {"error": "not found"})
            with f:
                size = path.stat().st_size
                first, last, code = 0, size - 1, 200
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
                if m and any(m.groups()):
                    if m[1]:
                        first, last = int(m[1]), min(int(m[2] or last), last)
                    else:
                        first = max(0, size - int(m[2]))
                    code = 206
                    if first > last:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        return self.end_headers()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(last - first + 1))
                if code == 206:
                    self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
                self.end_headers()
                f.seek(first)
                left = last - first + 1
                while left > 0 and (chunk := f.read(min(262144, left))):
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def do_GET(self):
            # Refuse other host names, so a website can't reach the footage by pointing its own name at this Mac.
            if self.headers.get("Host") not in hosts:
                return self.reply(403, {"error": "forbidden"})
            url = urlparse(self.path)
            try:
                if url.path == "/":
                    return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
                if url.path == "/api/status":
                    return self.reply(200, camera.status())
                if url.path == "/api/now":
                    return self.reply(200, camera.hits if time.time() - camera.hits_at < 2.5 else [])
                if url.path == "/api/range":
                    q = parse_qs(url.query)
                    a, b = float(q["from"][0]), float(q["to"][0])
                    segs = store.query("SELECT start,dur FROM segments WHERE start<? AND start+dur>? ORDER BY start", b, a)
                    evs = store.query("SELECT id,kind,start,end,box,name FROM events WHERE start<? AND end>? ORDER BY start", b, a)
                    return self.reply(200, {"segments": segs, "events": [
                        {"id": i, "kind": k, "start": s, "end": e, "box": json.loads(x), "name": n} for i, k, s, e, x, n in evs]})
                if m := re.fullmatch(r"/video/(\d+)\.mp4", url.path):
                    return self.send_file(store.file(int(m[1])), "video/mp4")
                if m := re.fullmatch(r"/(strip|sightings)/(\d+)\.jpg", url.path):
                    return self.send_file(store.folder / m[1] / f"{int(m[2])}.jpg", "image/jpeg")
                self.reply(404, {"error": "not found"})
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except (KeyError, ValueError):
                self.reply(400, {"error": "bad request"})

    return Handler


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", default=STREAM, help="stream address, or a video file for testing")
    p.add_argument("--folder", type=Path, default=Path.home() / "Movies" / "Wyze Watch", help="where recordings are kept")
    p.add_argument("--limit-gb", type=float, default=8, help="most space recordings may use (default 8)")
    p.add_argument("--audio", action="store_true", help="record sound too (off by default)")
    p.add_argument("--port", type=int, default=8090)
    a = p.parse_args()

    store = Store(a.folder.expanduser().resolve(), int(a.limit_gb * 1e9))
    camera = Camera(a.source, store, a.audio, Alerts() if a.source == STREAM else None)     # never text about a test file
    try:
        server = Server(("127.0.0.1", a.port), make_handler(store, camera, a.port))
    except OSError:
        sys.exit(f"Port {a.port} is in use. Wyze Watch may already be running at http://127.0.0.1:{a.port}")

    workers = [threading.Thread(target=f) for f in (camera.stream_forever, camera.record_forever, camera.detect_forever, camera.tidy_forever)]
    for w in workers:
        w.start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, lambda *_: stop.set())
    print(f"Wyze Watch is running at http://127.0.0.1:{a.port}  (Control-C to stop)", flush=True)
    while not stop.wait(1):
        pass
    camera.end()
    for w in workers:
        w.join(timeout=10)
    store.index(recording=False)
    print("Stopped.")


if __name__ == "__main__":
    main()
