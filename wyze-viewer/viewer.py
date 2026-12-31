#!/usr/bin/env python3
"""Password-protected, view-only camera page for other devices on the home network.

go2rtc and Wyze Watch stay reachable from this Mac only. This server passes along the live
video, the recordings and the list of sightings, and nothing else, so go2rtc's settings
(which hold the Wyze login) are never exposed.

    python3 viewer.py            start; other devices open http://camera.local
    python3 viewer.py --port N   use only port N instead of 80 and 8088

The password is in password.txt next to this file. Edit it to change the password;
that also signs every device out.
"""
import argparse
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import signal
import socket
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
PASSWORD_FILE = HERE / "password.txt"
SECRET_FILE = HERE / ".session-secret"
GO2RTC = ("127.0.0.1", 1984)
WATCH = ("127.0.0.1", 8090)  # Wyze Watch, which holds the recordings
STREAM = "wyze_cam"
NAME = "camera"  # the address other devices use: http://camera.local
SESSION_DAYS = 30
MAX_FAILS, FAIL_WINDOW = 5, 300
MAX_CONNECTIONS = 60
COOKIE = "camera_session"

# Home-network and loopback addresses. Everything else is refused, whatever the password.
ALLOWED = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]

HLS_PATH = re.compile(r"/api/hls/(playlist\.m3u8|init\.mp4|segment\.(ts|m4s))")
HLS_QUERY = re.compile(r"id=[A-Za-z0-9]{1,32}(&n=\d{1,9})?")
FOOTAGE = re.compile(r"/(video/\d{1,12}\.mp4|(strip|sightings)/\d{1,12}\.jpg)", re.ASCII)
TIMES = re.compile(r"from=\d{1,12}(\.\d{1,9})?&to=\d{1,12}(\.\d{1,9})?", re.ASCII)
BYTES = re.compile(r"bytes=\d{0,15}-\d{0,15}", re.ASCII)

failures: dict[str, list[float]] = {}
open_connections = 0


# ---- password and sessions -------------------------------------------------

def private_file(path: Path, make) -> str:
    """Read a secret, creating it readable only by this user if it does not exist."""
    if not path.exists():
        path.touch(mode=0o600)
        path.write_text(make() + "\n")
    path.chmod(0o600)
    return path.read_text().strip()


def new_password() -> str:
    letters = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes: 0/o, 1/l/i
    return "-".join("".join(secrets.choice(letters) for _ in range(4)) for _ in range(3))


def normalise(password: str) -> bytes:
    return re.sub(r"[\s-]", "", password).lower().encode()


def password() -> bytes:
    value = normalise(private_file(PASSWORD_FILE, new_password))
    if len(value) < 8:
        raise RuntimeError("password.txt needs at least 8 letters or numbers")
    return value


def sign(expires: str) -> str:
    # The password is part of the key, so changing it signs every device out.
    key = private_file(SECRET_FILE, lambda: secrets.token_hex(32)).encode() + password()
    return hmac.new(key, expires.encode(), hashlib.sha256).hexdigest()


def new_session() -> str:
    expires = str(int(time.time()) + SESSION_DAYS * 86400)
    return f"{expires}.{sign(expires)}"


def signed_in(headers: dict[str, str]) -> bool:
    for part in headers.get("cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        expires, _, mac = value.partition(".")
        if name == COOKIE and expires.isascii() and expires.isdigit() and mac.isascii():
            return hmac.compare_digest(mac, sign(expires)) and int(expires) > time.time()
    return False


def locked_out(ip: str) -> bool:
    now = time.time()
    for key in [k for k, v in failures.items() if v[-1] < now - FAIL_WINDOW]:
        del failures[key]
    return len([t for t in failures.get(ip, []) if t > now - FAIL_WINDOW]) >= MAX_FAILS


# ---- http ------------------------------------------------------------------

REASONS = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 429: "Too Many Requests", 502: "Bad Gateway"}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; media-src 'self' blob: data:; connect-src 'self' ws: wss:; "
                               "frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Connection": "close",
}


async def reply(w, status: int, body: bytes | str = b"", kind="text/html; charset=utf-8", **extra):
    body = body.encode() if isinstance(body, str) else body
    headers = {**SECURITY_HEADERS, "Content-Type": kind, "Content-Length": str(len(body)),
               **{k.replace("_", "-"): v for k, v in extra.items()}}
    head = f"HTTP/1.1 {status} {REASONS[status]}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    w.write(head.encode() + b"\r\n" + body)
    await w.drain()


async def pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        w.close()


async def forward(w, path: str):
    """Fetch one fixed path from go2rtc and pass the answer back."""
    try:
        ur, uw = await asyncio.wait_for(asyncio.open_connection(*GO2RTC), 5)
    except (OSError, asyncio.TimeoutError):
        return await reply(w, 502, "go2rtc is not running", "text/plain")
    uw.write(f"GET {path} HTTP/1.0\r\nHost: {GO2RTC[0]}:{GO2RTC[1]}\r\n\r\n".encode())
    try:
        await pipe(ur, w)
    finally:
        uw.close()


async def ask_watch(path: str, wanted=""):
    """Fetch one read-only path from Wyze Watch. Returns the status line, headers and the two ends of the connection."""
    ur, uw = await asyncio.wait_for(asyncio.open_connection(*WATCH), 5)
    try:
        part = f"Range: {wanted}\r\n" if BYTES.fullmatch(wanted) else ""
        uw.write(f"GET {path} HTTP/1.0\r\nHost: {WATCH[0]}:{WATCH[1]}\r\n{part}\r\n".encode())
        status, *lines = (await asyncio.wait_for(ur.readuntil(b"\r\n\r\n"), 10)).decode("latin-1").split("\r\n")
    except BaseException:
        uw.close()
        raise
    return status, {k.lower(): v.strip() for k, _, v in (l.partition(":") for l in lines if l)}, ur, uw


async def from_watch(w, path: str, wanted=""):
    try:
        status, got, ur, uw = await ask_watch(path, wanted)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return await reply(w, 502, "Wyze Watch is not running", "text/plain")
    keep = {k: got[k] for k in ("content-type", "content-length", "content-range", "accept-ranges") if k in got}
    w.write((status + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in {**SECURITY_HEADERS, **keep}.items()) + "\r\n").encode())
    try:
        await pipe(ur, w)
    finally:
        uw.close()


async def playback_page(w):
    try:
        _, got, ur, uw = await ask_watch("/")
        try:
            page = await asyncio.wait_for(ur.readexactly(int(got["content-length"])), 10)
        finally:
            uw.close()
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return await reply(w, 502, "Playback isn't available, because Wyze Watch has stopped on the Mac.", "text/plain; charset=utf-8")
    # The page's own script is allowed by its fingerprint, so no other inline script can run.
    script = page.partition(b"<script>")[2].partition(b"</script>")[0]
    mark = base64.b64encode(hashlib.sha256(script).digest()).decode()
    policy = SECURITY_HEADERS["Content-Security-Policy"].replace("script-src 'self'", f"script-src 'self' 'sha256-{mark}'")
    await reply(w, 200, page, Content_Security_Policy=policy)


async def live_socket(r, w, headers):
    origin = urlsplit(headers.get("origin", "")).netloc
    if headers.get("upgrade", "").lower() != "websocket" or not origin or origin != headers.get("host"):
        return await reply(w, 403)
    try:
        ur, uw = await asyncio.wait_for(asyncio.open_connection(*GO2RTC), 5)
    except (OSError, asyncio.TimeoutError):
        return await reply(w, 502)
    keep = ("upgrade", "connection", "sec-websocket-key", "sec-websocket-version",
            "sec-websocket-extensions", "sec-websocket-protocol")
    # The stream name is set here, never taken from the visitor: go2rtc would open any address it is given.
    head = f"GET /api/ws?src={STREAM} HTTP/1.1\r\nHost: {GO2RTC[0]}:{GO2RTC[1]}\r\n"
    head += "".join(f"{k}: {headers[k]}\r\n" for k in keep if k in headers)
    uw.write(head.encode() + b"\r\n")
    await asyncio.gather(pipe(r, uw), pipe(ur, w))


async def sign_in(r, w, headers, ip: str):
    length = headers.get("content-length", "")
    if not length.isascii() or not length.isdigit() or int(length) > 1024:
        return await reply(w, 400)
    form = parse_qs((await asyncio.wait_for(r.readexactly(int(length)), 10)).decode("utf-8", "replace"))
    if locked_out(ip):
        return await reply(w, 429, login_page("Too many wrong passwords. Try again in 5 minutes."))
    if hmac.compare_digest(normalise(form.get("password", [""])[0]), password()):
        failures.pop(ip, None)
        cookie = f"{COOKIE}={new_session()}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Lax"
        return await reply(w, 303, Location="/", Set_Cookie=cookie)
    failures.setdefault(ip, []).append(time.time())
    await reply(w, 401, login_page("That password isn't right. Check it and try again."))


async def handle(r, w):
    global open_connections
    ip = w.get_extra_info("peername")[0]
    if open_connections >= MAX_CONNECTIONS or not any(ipaddress.ip_address(ip) in n for n in ALLOWED):
        w.close()
        return
    open_connections += 1
    try:
        head = (await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 10)).decode("latin-1")
        first, *lines = head.split("\r\n")
        try:
            method, target, _ = first.split(" ")
        except ValueError:
            return await reply(w, 400)
        headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines if l)}
        path, _, query = target.partition("?")

        if method == "POST":
            if path == "/login":
                return await sign_in(r, w, headers, ip)
            if path == "/logout":
                return await reply(w, 303, Location="/", Set_Cookie=f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            return await reply(w, 404)
        if method != "GET":
            return await reply(w, 405)

        if path == "/icon.svg":
            return await reply(w, 200, ICON, "image/svg+xml")
        if not signed_in(headers):
            if path == "/playback":
                return await reply(w, 303, Location="/")
            return await (reply(w, 200, login_page()) if path == "/" else reply(w, 401))
        if path == "/":     # the playback page shows this one inside itself
            policy = SECURITY_HEADERS["Content-Security-Policy"].replace("frame-ancestors 'none'", "frame-ancestors 'self'")
            return await reply(w, 200, (HERE / "live.html").read_bytes(), Content_Security_Policy=policy)
        if path == "/playback":
            return await playback_page(w)
        if path in ("/api/status", "/api/now") or FOOTAGE.fullmatch(path):
            return await from_watch(w, path, headers.get("range", ""))
        if path == "/api/range" and TIMES.fullmatch(query):
            return await from_watch(w, f"{path}?{query}")
        if path == "/live.js":
            return await reply(w, 200, (HERE / "live.js").read_bytes(), "text/javascript")
        if path == "/video-rtc.js":
            return await forward(w, "/video-rtc.js")
        if path == "/api/ws":
            return await live_socket(r, w, headers)
        if path == "/api/stream.m3u8":
            return await forward(w, f"/api/stream.m3u8?src={STREAM}&mp4")
        if HLS_PATH.fullmatch(path) and HLS_QUERY.fullmatch(query):
            return await forward(w, f"{path}?{query}")
        await reply(w, 404)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        pass
    finally:
        open_connections -= 1
        w.close()


# ---- sign-in page ----------------------------------------------------------

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#1d3b3a"/>
<circle cx="32" cy="32" r="18" fill="#e9f0ea"/><circle cx="32" cy="32" r="9" fill="#1d3b3a"/></svg>"""


def login_page(error="") -> str:
    note = f'<p role="alert">{error}</p>' if error else ""
    return (HERE / "login.html").read_text().replace("<!--error-->", note)


# ---- short name and startup --------------------------------------------------

def lan_ip() -> str | None:
    """This Mac's current address on the home network. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        except OSError:
            return None
    return ip if any(ipaddress.ip_address(ip) in n for n in ALLOWED[1:]) else None


async def announce(port: int):
    """Answer for NAME.local on the wifi, and follow along if this Mac's address changes."""
    shown, proc = None, None
    try:
        while True:
            ip = lan_ip()
            if ip != shown or (proc and proc.returncode is not None):
                if proc and proc.returncode is None:
                    proc.terminate()
                    await proc.wait()
                proc = ip and await asyncio.create_subprocess_exec(
                    "/usr/bin/dns-sd", "-P", "Camera", "_http._tcp", "local", str(port), f"{NAME}.local", ip,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                shown = ip
            await asyncio.sleep(15)
    finally:
        if proc and proc.returncode is None:
            proc.terminate()


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int)
    only = ap.parse_args().port
    password()  # create it, or stop now if it is too short
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)

    ports, servers = [], []
    for port in [only] if only else [80, 8088]:
        try:
            # IPv4 only: home routers often give devices public IPv6 addresses.
            servers.append(await asyncio.start_server(handle, "0.0.0.0", port, limit=16384))
            ports.append(port)
        except OSError as e:
            print(f"Port {port} is not available: {e.strerror}", flush=True)
    if not ports:
        raise SystemExit(1)
    address = f"http://{NAME}.local" + ("" if ports[0] == 80 else f":{ports[0]}")
    print(f"Camera viewer running at {address}. Password: {PASSWORD_FILE}", flush=True)
    await announce(ports[0])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
