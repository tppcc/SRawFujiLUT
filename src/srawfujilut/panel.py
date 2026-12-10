"""Local HTML control panel: a browser front end for :mod:`srawfujilut.bridge`.

``srawfujilut panel [RAW ...]`` starts a small HTTP server on 127.0.0.1 (random port),
opens ``panel.html`` in the default browser and answers the page's requests with the bridge
protocol (the same ops and the same newline-delimited JSON events as
``srawfujilut bridge serve``; ``process`` streams progress while it runs). The page itself
contains no knowledge of the pipeline's options: it draws whatever ``layout`` returns.

Live view: the page asks the bridge's ``live_view`` op for a 1:10 frame whenever the settings
change and shows it from ``/live/<name>?t=<token>``; frames live in ``/tmp`` and are removed
when the server exits.

The Capture One integration (``capture_one/``) is an AppleScript that collects the selected
images' raw files and launches this command, so the panel works with any Capture One version
and needs no Plugin SDK.

Safety: the server binds to 127.0.0.1 only, checks the Host header (DNS rebinding) and
requires a per-launch random token on every API call (other web pages cannot drive it).
It exits on its own when the page has not been seen for ``--idle-timeout`` seconds and no
run is in progress, so closing the tab leaves no process behind.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote

from . import bridge

log = logging.getLogger(__name__)

HTML = Path(__file__).with_name("panel.html")
STATE_FILE = "panel_state.json"
RUN_OPS = bridge.RUN_OPS
MAX_BODY = 4 * 1024 * 1024


def config_dir() -> Path:
    env = os.environ.get("SRAWFUJILUT_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "SRawFujiLUT"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "SRawFujiLUT"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "srawfujilut"


def _unique(paths) -> list:
    out, seen = [], set()
    for p in paths:
        p = str(Path(str(p)).expanduser().absolute())
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


class PanelApp:
    """Session state shared by all request threads."""

    def __init__(self, inputs=(), state_path: Optional[Path] = None, idle_timeout: float = 120.0):
        self.token = secrets.token_urlsafe(24)
        self.inputs = _unique(inputs)
        self.state_path = Path(state_path) if state_path else config_dir() / STATE_FILE
        self.idle_timeout = idle_timeout
        self.run_lock = threading.Lock()
        self.cancel = threading.Event()
        self.last_seen = time.monotonic()
        self._state_lock = threading.Lock()

    # ---------------------------------------------------------------- persisted settings
    def load_state(self) -> dict:
        state = bridge.default_state()
        try:
            saved = json.loads(self.state_path.read_text())
            if isinstance(saved, dict):
                state.update(saved)
        except (OSError, ValueError):
            pass
        return state

    def save_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise bridge.BridgeError("state must be an object")
        with self._state_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
            os.replace(tmp, self.state_path)

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def idle(self) -> bool:
        return (not self.run_lock.locked()
                and time.monotonic() - self.last_seen > self.idle_timeout)


def reveal(path: str) -> None:
    p = Path(path)
    if not p.exists():
        raise bridge.BridgeError(f"no such file: {p}")
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", str(p)], check=False)
    elif os.name == "nt":
        subprocess.run(["explorer", "/select,", str(p)], check=False)
    else:
        subprocess.run(["xdg-open", str(p.parent)], check=False)


def make_handler(app: PanelApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SRawFujiLUT-panel"

        def log_message(self, fmt, *args):  # keep the terminal quiet
            log.debug("%s " + fmt, self.address_string(), *args)

        # ---------------------------------------------------------- helpers
        def _host_ok(self) -> bool:
            port = self.server.server_address[1]
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _send(self, status, body: bytes, ctype="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status=HTTPStatus.OK):
            self._send(status, json.dumps(obj, default=bridge._json_default).encode())

        def _error(self, status, message, key=None):
            self._json(dict(ok=False, error=dict(type="PanelError", message=message, key=key)),
                       status)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise bridge.BridgeError("request too large")
            raw = self.rfile.read(n) if n else b"{}"
            obj = json.loads(raw or b"{}")
            if not isinstance(obj, dict):
                raise bridge.BridgeError("request body must be a JSON object")
            return obj

        # ---------------------------------------------------------- GET
        def do_GET(self):
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "bad host")
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                app.touch()
                return self._send(HTTPStatus.OK, HTML.read_bytes(), "text/html; charset=utf-8")
            if path.startswith("/live/"):
                # <img> cannot send headers: the token comes as ?t=; only current frames
                query = parse_qs(self.path.partition("?")[2])
                if not secrets.compare_digest((query.get("t") or [""])[0], app.token):
                    return self._error(HTTPStatus.FORBIDDEN, "missing or wrong token")
                frame = bridge.live_frame(unquote(path[len("/live/"):]))
                if frame is None:
                    return self._error(HTTPStatus.NOT_FOUND, "no such live frame")
                app.touch()
                return self._send(HTTPStatus.OK, frame.read_bytes(), "image/jpeg")
            if path == "/favicon.ico":
                return self._send(HTTPStatus.NO_CONTENT, b"", "image/x-icon")
            return self._error(HTTPStatus.NOT_FOUND, "not found")

        # ---------------------------------------------------------- POST /api/*
        def do_POST(self):
            if not self._host_ok():
                return self._error(HTTPStatus.FORBIDDEN, "bad host")
            if not secrets.compare_digest(self.headers.get("X-Panel-Token", ""), app.token):
                return self._error(HTTPStatus.FORBIDDEN, "missing or wrong token")
            app.touch()
            route = self.path.split("?", 1)[0]
            try:
                body = self._body()
                if route == "/api/session":
                    return self._json(dict(ok=True, data=dict(
                        inputs=app.inputs, state=app.load_state(), hello=bridge.hello(),
                        state_path=str(app.state_path))))
                if route == "/api/heartbeat":
                    return self._json(dict(ok=True, data=dict(busy=app.run_lock.locked())))
                if route == "/api/state":
                    app.save_state(body.get("state"))
                    return self._json(dict(ok=True, data=None))
                if route == "/api/inputs":
                    app.inputs = _unique(body.get("inputs") or [])
                    return self._json(dict(ok=True, data=app.inputs))
                if route == "/api/cancel":
                    app.cancel.set()
                    return self._json(dict(ok=True, data=None))
                if route == "/api/reveal":
                    reveal(str(body.get("path", "")))
                    return self._json(dict(ok=True, data=None))
                if route == "/api/call":
                    return self._call(body)
            except bridge.BridgeError as e:
                return self._error(HTTPStatus.BAD_REQUEST, str(e), e.key)
            except ValueError as e:
                return self._error(HTTPStatus.BAD_REQUEST, f"bad JSON: {e}")
            return self._error(HTTPStatus.NOT_FOUND, "not found")

        def _call(self, body: dict):
            op = body.get("op")
            params = dict(body.get("params") or {})
            if op in RUN_OPS:
                params.setdefault("inputs", app.inputs)
                if not app.run_lock.acquire(blocking=False):
                    return self._error(HTTPStatus.CONFLICT, "a run is already in progress")
                app.cancel.clear()
            try:
                # stream the bridge protocol: one JSON object per line, flushed per event
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()

                def write(obj):
                    app.touch()
                    try:
                        self.wfile.write((json.dumps(obj, default=bridge._json_default) + "\n")
                                         .encode())
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        app.cancel.set()  # page went away: stop after the current file

                bridge.handle(dict(id=body.get("id"), op=op, params=params), write,
                              app.cancel.is_set)
            finally:
                if op in RUN_OPS:
                    app.run_lock.release()
            self.close_connection = True

    return Handler


def serve_panel(app: PanelApp, port: int = 0, open_browser: bool = True,
                ready: Optional[threading.Event] = None, url_out: Optional[list] = None) -> str:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{httpd.server_address[1]}/#token={app.token}"
    if url_out is not None:
        url_out.append(url)

    def watchdog():
        while True:
            time.sleep(min(5.0, max(0.05, app.idle_timeout / 4)))
            if app.idle():
                log.info("panel idle for %.0f s - exiting", app.idle_timeout)
                httpd.shutdown()
                return

    threading.Thread(target=watchdog, daemon=True).start()
    print(f"SRawFujiLUT panel: {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    if ready is not None:
        ready.set()
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        httpd.server_close()
        bridge.close_live()  # live-view frames in /tmp go with the panel
    return url


def add_parser(sub) -> None:
    p = sub.add_parser("panel", help="open the HTML control panel in the browser",
                       description="Local HTML control panel (front end of the JSON bridge).")
    p.add_argument("inputs", nargs="*", help="raw files to work on (e.g. Capture One selection)")
    p.add_argument("--inputs-file", metavar="FILE",
                   help="text file with one raw path per line (appended to INPUTS)")
    p.add_argument("--port", type=int, default=0, help="TCP port (default: any free port)")
    p.add_argument("--no-browser", action="store_true", help="only print the URL")
    p.add_argument("--idle-timeout", type=float, default=120.0,
                   help="exit after this many seconds without the page (default 120)")


def main_panel(a) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    inputs = list(a.inputs)
    if a.inputs_file:
        inputs += [ln.strip() for ln in Path(a.inputs_file).read_text().splitlines() if ln.strip()]
    serve_panel(PanelApp(inputs, idle_timeout=a.idle_timeout), a.port, not a.no_browser)
    return 0
