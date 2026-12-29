#!/usr/bin/env python3
"""fvtt.py — command line for working with a live Foundry VTT world.

Talks to the "Foundry Agent Bridge" module inside the Gamemaster's game client.
Nothing has to run in the background: every command briefly starts a local
bridge on 127.0.0.1, signals the module through bridge/beacon.json and waits for
it to connect. Needs Python 3.8+ and nothing else.

Grid positions are x = column, y = row, both 0-based.

  fvtt.py status                          world, users, open scene, connection
  fvtt.py scene                           the open scene with its tokens
  fvtt.py tokens [SCENE] [FILTER]         compact token list
  fvtt.py find actors goblin              search actors, items, scenes, journal, ...
  fvtt.py find spells fireball --pack dnd5e.spells
  fvtt.py get actors "Goblin"             full document data
  fvtt.py chat "Hello adventurers"        post to the chat log
  fvtt.py roll "1d20+5" --flavor Attack   roll and post to the chat log
  fvtt.py move "Goblin" 12 7              move a token to column 12, row 7
  fvtt.py draw rect --x 3 --y 4 --w 2 --h 2 --stroke "#ff0000"
  fvtt.py combat --op next                advance the combat tracker
  fvtt.py events --since 120              what changed since event 120
  fvtt.py wait --for chat,roll --timeout 300
  fvtt.py screenshot                      what the GM sees, saved as a JPEG
  fvtt.py eval "return game.actors.size"
  fvtt.py call <operation> '{json}'       any operation (fvtt.py call help)
  fvtt.py doctor                          why is it not connecting?
  fvtt.py mcp                             stdio MCP server
  fvtt.py tools                           the tools that MCP server offers

Exit codes: 0 ok, 1 operation failed, 2 no GM client connected,
            3 timed out, 4 no matching event.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import parse_qs, urlsplit

MODULE_ID = "foundry-agent-bridge"
PROTOCOL = 1
IDLE_BEACON = {"v": PROTOCOL, "nonce": None}
LONG_POLL_SECONDS = 20            # one /next request from the module lasts this long
SILENT_SECONDS = 25               # a connected client that stays silent this long is gone
BEACON_RENEW_SECONDS = 5          # nobody answered the beacon for this long: offer a new one
BEACON_REFRESH_SECONDS = 30       # the module ignores beacons older than 90 s: keep ours younger
RESULT_TTL_SECONDS = 120
MAX_BODY_BYTES = 96 * 1024 * 1024
DEFAULT_TIMEOUT = 60.0            # seconds an operation may take
EXIT_FAILED, EXIT_NOT_CONNECTED, EXIT_TIMEOUT, EXIT_NO_MATCH = 1, 2, 3, 4
MCP_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")
GRID_NOTE = " Grid positions are x = column, y = row, both 0-based."

NOT_CONNECTED_HINT = ("No Gamemaster client answered the beacon. Check that Foundry is running, a world "
                      "is loaded, you are signed in as GM, and 'Foundry Agent Bridge' is ticked in "
                      "Manage Modules. Run 'fvtt.py doctor' for details.")

OPENER = urlrequest.build_opener(urlrequest.ProxyHandler({}))   # never go through a proxy for 127.0.0.1


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #

class BridgeError(Exception):
    exit_code = EXIT_FAILED


class NotConnected(BridgeError):
    exit_code = EXIT_NOT_CONNECTED


class TimedOut(BridgeError):
    exit_code = EXIT_TIMEOUT


class OperationFailed(BridgeError):
    """The module ran the operation and it raised."""

    def __init__(self, result):
        error = result.get("error") or {}
        super().__init__(error.get("message") or "the operation failed")
        self.detail = result


# --------------------------------------------------------------------------- #
# Paths and small helpers
# --------------------------------------------------------------------------- #

def module_version() -> str:
    """The version from module.json, so the MCP server reports the module's real version."""
    try:
        with open(os.path.join(module_directory(), "module.json"), encoding="utf-8") as handle:
            return str(json.load(handle).get("version") or "0")
    except (OSError, ValueError):
        return "0"


def module_directory() -> str:
    env = os.environ.get("FVTT_BRIDGE_DIR")
    if env:
        return os.path.abspath(env)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def data_directory() -> str:
    return os.path.dirname(os.path.dirname(module_directory()))


def beacon_path() -> str:
    return os.path.join(module_directory(), "bridge", "beacon.json")


def lock_path() -> str:
    """A lock shared by every process that uses this module directory, kept outside the module."""
    tag = hashlib.sha1(os.path.normcase(module_directory()).encode("utf-8")).hexdigest()[:12]
    return os.path.join(tempfile.gettempdir(), f"foundry-agent-bridge-{tag}.lock")


def use_utf8() -> None:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError):
            pass


def dumps(value, compact=True) -> str:
    if compact:
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=False, default=str, indent=2)


def emit(value, compact=False) -> None:
    sys.stdout.write(dumps(value, compact) + "\n")
    sys.stdout.flush()


def fail(message, code=EXIT_FAILED, detail=None) -> int:
    payload = {"ok": False, "error": str(message)}
    if detail is not None:
        payload["detail"] = detail
    sys.stderr.write(dumps(payload) + "\n")
    sys.stderr.flush()
    return code


def write_json(path: str, value) -> None:
    """Replace a file atomically so Foundry never serves a half-written beacon."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle)
        handle.flush()
        os.fsync(handle.fileno())
    for _ in range(200):               # Foundry may hold the old file open for a moment
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(temporary, path)


def read_beacon():
    try:
        with open(beacon_path(), encoding="utf-8") as handle:
            beacon = json.load(handle)
    except (OSError, ValueError):
        return None
    return beacon if isinstance(beacon, dict) else None


def hold_lock(path: str):
    """Take an exclusive lock that lives exactly as long as this process, or return None."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def origin_allowed(origin: str) -> bool:
    """Accept Foundry's own origin (loopback or a LAN address) and reject web pages."""
    if os.environ.get("FVTT_ALLOW_ANY_ORIGIN"):
        return True
    try:
        host = urlsplit(origin).hostname
    except ValueError:
        return False
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def parse_value(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def set_path(target: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    node = target
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value


def collect_args(json_text, pairs) -> dict:
    arguments = {}
    if json_text:
        try:
            parsed = json.loads(json_text)
        except ValueError as exc:
            raise BridgeError(f"Arguments are not valid JSON: {exc}")
        if not isinstance(parsed, dict):
            raise BridgeError("Arguments must be a JSON object.")
        arguments.update(parsed)
    for pair in pairs or []:
        key, separator, raw = pair.partition("=")
        if not separator:
            raise BridgeError(f'Expected key=value, got "{pair}"')
        set_path(arguments, key.strip(), parse_value(raw))
    return arguments


def split_list(text):
    return [part.strip() for part in text.split(",") if part.strip()] if text else None


def require(result) -> dict:
    if not result.get("ok"):
        raise OperationFailed(result)
    return result.get("data")


# --------------------------------------------------------------------------- #
# The bridge: a short-lived HTTP server on 127.0.0.1 that the GM client dials back
# --------------------------------------------------------------------------- #

class Bridge:
    def __init__(self, directory: str, connect_timeout: float):
        self.directory = directory
        self.connect_timeout = connect_timeout
        self.nonce = uuid.uuid4().hex
        self.port = None
        self.client = None                 # what the GM client reported in /hello
        self.cond = threading.Condition()
        self.pending = queue.Queue()       # commands waiting for the module's next long-poll
        self.results = {}                  # command id -> (result, expiry)
        self.inflight = set()              # commands submitted but not yet answered
        self.cancelled = set()             # commands whose caller gave up: they must not run later
        self.hello = threading.Event()
        self.last_poll = time.monotonic()
        self.published_at = 0.0            # when the beacon was last written
        self._server = None
        self._lock = None
        self._stopping = threading.Event()
        self._beacon_lock = threading.Lock()

    # -- life cycle -----------------------------------------------------------
    def start(self, lock) -> None:
        self._lock = lock
        self._server = _Server(("127.0.0.1", 0), make_handler(self))
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        # A short serve loop makes shutdown() quick, so back-to-back commands stay snappy.
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                         name="foundry-bridge", daemon=True).start()
        self.publish(renew=True)
        threading.Thread(target=self._supervise, name="foundry-bridge-watch", daemon=True).start()

    def stop(self) -> None:
        self._stopping.set()
        self.pending.put({"id": None, "op": "__bye__"})
        time.sleep(0.02)                 # let the waiting long-poll carry the goodbye to the module
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        with self._beacon_lock:
            beacon = read_beacon()
            if beacon and beacon.get("nonce") == self.nonce:
                try:
                    write_json(beacon_path(), IDLE_BEACON)
                except OSError:
                    pass
        if self._lock:
            self._lock.close()

    def publish(self, renew=False) -> None:
        with self._beacon_lock:
            if self._stopping.is_set():
                return
            if renew:
                self.nonce = uuid.uuid4().hex
            write_json(beacon_path(), {"v": PROTOCOL, "nonce": self.nonce, "port": self.port,
                                       "ts": int(time.time() * 1000), "pid": os.getpid()})
            self.published_at = time.monotonic()

    # -- staying reachable: runs for as long as the bridge does -------------------
    def invite(self) -> None:
        """Nobody is connected. A beacon nobody answered for a while is replaced by a fresh one:
        the page may have written its nonce off after a failed try, or seen it too late."""
        if time.monotonic() - self.published_at > BEACON_RENEW_SECONDS:
            try:
                self.publish(renew=True)
            except OSError:
                pass

    def forget_client(self) -> None:
        with self.cond:
            self.client = None
            self.hello.clear()
        self.publish(renew=True)          # invite the next page in right away

    def supervise(self) -> None:
        """A connected client long-polls without a gap. Silence means it went away without
        saying goodbye (browser closed, machine asleep): forget it and invite it back."""
        if self.hello.is_set():
            if time.monotonic() - self.last_poll > SILENT_SECONDS:
                self.forget_client()
        elif time.monotonic() - self.published_at > BEACON_REFRESH_SECONDS:
            self.publish()                # nobody here yet: keep the beacon young

    def _supervise(self) -> None:
        while not self._stopping.wait(1.0):
            try:
                self.supervise()
            except OSError:
                pass                      # beacon not writable this second; the next round retries

    # -- called from the HTTP handlers ----------------------------------------
    def hand_out(self) -> dict:
        self.last_poll = time.monotonic()
        deadline = time.monotonic() + LONG_POLL_SECONDS
        while True:
            try:
                command = self.pending.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return {"op": "ping"}
            with self.cond:
                dropped = command.get("id") in self.cancelled
                if dropped:
                    self.cancelled.discard(command.get("id"))
            if not dropped:
                return command               # a command its caller gave up on is skipped, never run

    def accept_hello(self, payload: dict):
        if payload.get("session") != self.nonce:
            return 403, {"error": "unknown session"}
        with self.cond:
            if self.client is not None:
                return 403, {"error": "a GM client is already connected"}
            self.client = payload.get("info") or {}
            self.last_poll = time.monotonic()
            self.hello.set()
        return 200, {"ok": True}

    def accept_bye(self, payload: dict) -> None:
        """The GM client's page is going away (world reload, browser closed)."""
        if payload.get("session") != self.nonce or not self.hello.is_set():
            return
        self.forget_client()

    def accept_result(self, payload: dict) -> None:
        with self.cond:
            now = time.monotonic()
            self.results[payload.get("id")] = (payload, now + RESULT_TTL_SECONDS)
            self.inflight.discard(payload.get("id"))
            self.cancelled.discard(payload.get("id"))
            for key in [k for k, (_, expiry) in self.results.items() if expiry < now]:
                del self.results[key]
            self.cond.notify_all()

    def cancel(self, command_id) -> None:
        """The caller stopped waiting. The command must not run later, out of the blue."""
        with self.cond:
            self.inflight.discard(command_id)
            self.cancelled.add(command_id)

    # -- used by the command line ---------------------------------------------
    def wait_for_client(self, timeout=None) -> dict:
        deadline = time.monotonic() + (self.connect_timeout if timeout is None else timeout)
        while not self.hello.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NotConnected(NOT_CONNECTED_HINT)
            self.invite()
            self.hello.wait(min(1.0, remaining))
        return self.client or {}

    def submit(self, op: str, args=None) -> str:
        command_id = uuid.uuid4().hex
        with self.cond:
            self.inflight.add(command_id)
        self.pending.put({"id": command_id, "op": op, "args": args if args is not None else {}})
        return command_id

    def wait_result(self, command_id: str, timeout: float):
        deadline = time.monotonic() + timeout
        with self.cond:
            while command_id not in self.results:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.cond.wait(min(remaining, 1.0))
            return self.results.pop(command_id)[0]

    def call(self, op: str, args=None, timeout=DEFAULT_TIMEOUT):
        # Wait for a GM client (one may be coming back after a world reload), but never longer than the call may take
        self.wait_for_client(min(self.connect_timeout, timeout))
        command_id = self.submit(op, args)
        deadline = time.monotonic() + timeout
        while True:
            result = self.wait_result(command_id, min(1.0, max(0.0, deadline - time.monotonic())))
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                self.cancel(command_id)
                raise TimedOut(f'"{op}" returned nothing within {timeout:g} seconds.')


class _Server(ThreadingHTTPServer):
    """The bridge's own HTTP server. A long-poll whose page goes away mid-request is normal."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def make_handler(bridge: Bridge):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "FoundryAgentBridge/1.0"

        def log_message(self, *args):
            pass

        # -- plumbing ---------------------------------------------------------
        def _origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            return origin is None or origin_allowed(origin)

        def _reply(self, status: int, payload=None) -> None:
            body = b"" if payload is None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin") or "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Cache-Control", "no-store")
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                self.close_connection = True
                raise ValueError("request body too large")
            raw = self.rfile.read(length) if length else b""
            try:
                return json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                raise ValueError("request body is not JSON")

        # -- routes -------------------------------------------------------------
        def do_OPTIONS(self):
            if self._origin_ok():
                self._reply(204)
            else:
                self._reply(403, {"error": "origin not allowed"})

        def do_GET(self):
            if not self._origin_ok():
                return self._reply(403, {"error": "origin not allowed"})
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == "/ping":
                connected = bridge.hello.is_set()
                if not connected:
                    bridge.invite()         # another process is waiting on us: make sure the page finds us
                return self._reply(200, {"ok": True, "bridge": MODULE_ID, "connected": connected,
                                         "world": (bridge.client or {}).get("world")})
            if url.path == "/next":
                if query.get("session", [""])[0] != bridge.nonce:
                    return self._reply(403, {"error": "unknown session"})
                command = bridge.hand_out()
                return self._reply(410 if command.get("op") == "__bye__" else 200, command)
            if url.path == "/fetch":
                result = bridge.wait_result(query.get("id", [""])[0],
                                            max(0.0, min(float(query.get("wait", ["25"])[0]), 25.0)))
                return self._reply(200, result if result is not None else {"pending": True})
            self._reply(404, {"error": "not found"})

        def do_POST(self):
            if not self._origin_ok():
                return self._reply(403, {"error": "origin not allowed"})
            try:
                payload = self._read_json()
            except ValueError as exc:
                return self._reply(400, {"error": str(exc)})
            path = urlsplit(self.path).path
            if path == "/hello":
                status, body = bridge.accept_hello(payload)
                return self._reply(status, body)
            if path == "/bye":
                bridge.accept_bye(payload)
                return self._reply(200, {"ok": True})
            if path == "/result":
                if payload.get("id") is None:
                    return self._reply(400, {"error": "id is required"})
                bridge.accept_result(payload)
                return self._reply(200, {"ok": True})
            if path == "/submit":
                if not payload.get("op"):
                    return self._reply(400, {"error": "op is required"})
                return self._reply(200, {"id": bridge.submit(payload["op"], payload.get("args") or {})})
            if path == "/cancel":
                if payload.get("id") is None:
                    return self._reply(400, {"error": "id is required"})
                bridge.cancel(payload["id"])
                return self._reply(200, {"ok": True})
            self._reply(404, {"error": "not found"})

    return Handler


class RemoteBridge:
    """Reuse the bridge that another fvtt command (or the MCP server) already has running."""

    def __init__(self, port: int, connect_timeout: float):
        self.port = port
        self.connect_timeout = connect_timeout

    def _request(self, path: str, payload=None, timeout=30.0):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urlrequest.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                      headers={"Content-Type": "application/json"} if data else {},
                                      method="POST" if data else "GET")
        try:
            with OPENER.open(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise BridgeError(f"The bridge on port {self.port} stopped answering ({exc}). "
                              "The process that owns it has probably ended; run the command again.") from exc

    def call(self, op: str, args=None, timeout=DEFAULT_TIMEOUT):
        deadline = time.monotonic() + self.connect_timeout
        while not self._request("/ping", timeout=5).get("connected"):
            if time.monotonic() >= deadline:
                raise NotConnected(NOT_CONNECTED_HINT)
            time.sleep(0.5)
        command_id = self._request("/submit", {"op": op, "args": args or {}}, timeout=10)["id"]
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            result = self._request(f"/fetch?id={command_id}&wait={min(25.0, remaining):.2f}", timeout=30)
            if not result.get("pending"):
                return result
        try:
            self._request("/cancel", {"id": command_id}, timeout=5)
        except BridgeError:
            pass                              # the owner is gone; nothing left to cancel
        raise TimedOut(f'"{op}" returned nothing within {timeout:g} seconds.')


def probe():
    """Port of a bridge that is running right now, or None."""
    beacon = read_beacon()
    if not beacon or beacon.get("v") != PROTOCOL:
        return None
    port = beacon.get("port")
    if not beacon.get("nonce") or not isinstance(port, int):
        return None
    try:
        with OPENER.open(f"http://127.0.0.1:{port}/ping", timeout=1.0) as response:
            if response.status != 200:
                return None
            json.loads(response.read().decode("utf-8"))
    except (urlerror.URLError, OSError, ValueError, http.client.HTTPException):
        return None
    return port


def connect(connect_timeout: float):
    """Return (bridge, owns_it), reusing a bridge that is already running when there is one."""
    port = probe()
    if port:
        return RemoteBridge(port, connect_timeout), False
    lock = hold_lock(lock_path())
    if lock is None:                        # another command is starting a bridge right now
        for _ in range(100):
            time.sleep(0.2)
            port = probe()
            if port:
                return RemoteBridge(port, connect_timeout), False
        raise NotConnected("Another fvtt command holds the bridge lock but does not answer.")
    try:
        bridge = Bridge(module_directory(), connect_timeout)
        bridge.start(lock)
    except BaseException:
        lock.close()
        raise
    return bridge, True


@contextlib.contextmanager
def session(args):
    bridge, owns = connect(args.wait)
    try:
        yield bridge
    finally:
        if owns:
            bridge.stop()


# --------------------------------------------------------------------------- #
# World events: what "wait" and "events" can select
# --------------------------------------------------------------------------- #

def _is_chat(event):
    return event.get("kind") == "chatmessage" and (event.get("event") == "create" or "content" in (event.get("change") or {}))


def _is_roll(event):
    return event.get("kind") == "chatmessage" and bool((event.get("chat") or {}).get("rolls"))


CATEGORIES = {
    "chat": _is_chat,
    "roll": _is_roll,
    "message": _is_chat,
    "token": lambda e: e.get("kind") == "token",
    "actor": lambda e: e.get("kind") == "actor",
    "item": lambda e: e.get("kind") == "item",
    "journal": lambda e: e.get("kind") in ("journalentry", "journalentrypage"),
    "combat": lambda e: e.get("kind") in ("combat", "combatant"),
    "scene": lambda e: e.get("kind") == "scene",
    "user": lambda e: e.get("kind") == "user",
    "game": lambda e: e.get("kind") == "game",
    "any": lambda e: True,
}


def predicates_for(spec: str):
    """A category list ("chat,roll") or document kinds ("chatmessage,token") becomes a list of tests."""
    wanted = [part for part in (piece.strip().lower() for piece in (spec or "").split(",")) if part]
    return [(CATEGORIES[name] if name in CATEGORIES else (lambda event, kind=name: event.get("kind") == kind))
            for name in wanted]


def follow_events(bridge, since: int, predicates, count: int, duration: float, poll: float, print_them=True):
    """Watch for events newer than `since`. Returns how many matching events were seen."""
    deadline = time.monotonic() + duration
    last = since
    found = 0
    while True:
        data = require(bridge.call("getEvents", {"since": last, "limit": 500}, 30.0))
        for event in data.get("events", []):
            last = max(last, int(event.get("seq", 0)))
            if not predicates or any(check(event) for check in predicates):
                if print_them:
                    emit(event, compact=True)
                found += 1
                if found >= count:
                    return found
        if time.monotonic() >= deadline:
            return found
        time.sleep(poll)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def finish(result, envelope=False) -> int:
    if not result.get("ok"):
        raise OperationFailed(result)
    emit(result if envelope else result.get("data"), compact=False)
    return 0


def cmd_status(bridge, args) -> int:
    return finish(bridge.call("status", timeout=args.timeout), envelope=args.envelope)


def cmd_help(bridge, args) -> int:
    return finish(bridge.call("help", timeout=args.timeout))


def cmd_call(bridge, args) -> int:
    return finish(bridge.call(args.op, collect_args(args.json, args.set), args.timeout), envelope=args.envelope)


def cmd_eval(bridge, args) -> int:
    code = args.code
    if args.file:
        with open(args.file, encoding="utf-8") as handle:
            code = handle.read()
    return finish(bridge.call("eval", {"code": code, "arg": parse_value(args.arg) if args.arg else None}, args.timeout),
                  envelope=args.envelope)


def cmd_chat(bridge, args) -> int:
    return finish(bridge.call("sendChat", {
        "content": args.text,
        "speaker": {"actor": args.speaker} if args.speaker else None,
        "type": "ooc" if args.ooc else "emote" if args.emote else "ic",
        "whisper": args.whisper,
        "flavor": args.flavor,
        "html": True if args.html else None,
    }, args.timeout))


def cmd_roll(bridge, args) -> int:
    return finish(bridge.call("roll", {
        "formula": args.formula,
        "speaker": {"actor": args.speaker} if args.speaker else None,
        "mode": "dis" if args.dis else "adv" if args.adv else None,
        "flavor": args.flavor,
        "sendToChat": not args.no_send,
        "rollMode": args.mode,
        "data": parse_value(args.data) if args.data else None,
    }, args.timeout))


def cmd_move(bridge, args) -> int:
    return finish(bridge.call("moveToken", {
        "token": args.token, "scene": args.scene, "elevation": args.elev,
        ("dx" if args.by else "x"): parse_value(args.x), ("dy" if args.by else "y"): parse_value(args.y),
    }, args.timeout))


DRAW_KEYS = ("shape", "x", "y", "w", "h", "points", "text", "stroke", "strokeWidth", "fontSize", "fill",
             "fillAlpha", "scene", "hidden")


def cmd_draw(bridge, args) -> int:
    given = {"strokeWidth": args.stroke_width, "fontSize": args.font_size, "fillAlpha": args.fill_alpha}
    given.update({key: getattr(args, key) for key in DRAW_KEYS if hasattr(args, key)})
    payload = {key: parse_value(value) if key == "points" else value
               for key, value in given.items()
               if key in DRAW_KEYS and value is not None and value is not False}
    return finish(bridge.call("draw", payload, args.timeout))


COMBAT_OPS = ("create", "add", "start", "end", "next", "prev", "nextround", "prevround", "initiative",
              "set", "remove", "activate", "delete")


def cmd_combat(bridge, args) -> int:
    keys = ("op", "combat", "scene", "token", "actor", "initiative", "formula", "hidden", "defeated", "name")
    payload = {key: getattr(args, key) for key in keys
               if getattr(args, key) is not None and getattr(args, key) is not False}
    return finish(bridge.call("combat", payload, args.timeout))


def cmd_scene(bridge, args) -> int:
    flags = {name: False for name in ("tokens", "lights", "notes", "drawings", "tiles") if getattr(args, "no_" + name)}
    if args.walls:
        flags["walls"] = True
    return finish(bridge.call("getScene", {"id": args.scene, **flags}, args.timeout), envelope=args.envelope)


def cmd_tokens(bridge, args) -> int:
    scene = require(bridge.call("getScene", {"id": args.scene, "lights": False, "notes": False, "drawings": False,
                                             "tiles": False}, args.timeout))
    needle = (args.filter or "").lower()
    tokens = []
    for token in scene.get("tokens", []):
        if needle and needle not in token.get("name", "").lower():
            continue
        tokens.append({
            "name": token.get("name"), "x": token.get("x"), "y": token.get("y"), "elevation": token.get("elevation"),
            "disposition": token.get("disposition"), "hidden": token.get("hidden"),
            "hp": f"{token['hp']['value']}/{token['hp']['max']}" if token.get("hp") else None,
            "ac": token.get("ac"),
        })
    emit({"scene": scene.get("name"), "viewed": scene.get("viewed"), "grid": scene.get("grid"),
          "count": len(tokens), "tokens": tokens})
    return 0


def cmd_find(bridge, args) -> int:
    return finish(bridge.call("find", {
        "collection": args.collection, "name": args.query, "compendium": args.pack,
        "limit": args.limit, "type": args.type, "sort": "name",
    }, args.timeout))


def cmd_get(bridge, args) -> int:
    return finish(bridge.call("get", {
        "collection": args.collection, "id": args.ident, "compendium": args.pack,
        "fields": split_list(args.fields), "omit": split_list(args.omit), "embeds": not args.no_embeds,
    }, args.timeout))


def cmd_events(bridge, args) -> int:
    follow_events(bridge, args.since if args.since is not None else -1, predicates_for(args.kinds),
                  args.limit, args.duration if args.follow else 0.0, args.poll)
    return 0


def cmd_wait(bridge, args) -> int:
    since = args.since
    if since is None:
        since = require(bridge.call("status", timeout=args.timeout))["events"]["lastSeq"]
    found = follow_events(bridge, since, predicates_for(args.for_), args.count, args.timeout, args.poll)
    if not found:
        return fail(f"No matching event within {args.timeout:g} seconds (watching since event {since}).", EXIT_NO_MATCH)
    return 0


def cmd_screenshot(bridge, args) -> int:
    data = require(bridge.call("screenshot", {"width": args.width, "format": args.format, "quality": args.quality},
                               args.timeout))
    header, _, encoded = data["image"].partition(",")
    extension = "png" if data["mime"] == "image/png" else "webp" if data["mime"] == "image/webp" else "jpg"
    target = args.file or os.path.join(tempfile.gettempdir(), f"foundry-{time.strftime('%Y%m%d-%H%M%S')}.{extension}")
    with open(target, "wb") as handle:
        handle.write(base64.b64decode(encoded))
    emit({"file": os.path.abspath(target), "mime": data["mime"], "width": data["width"],
          "height": data["height"], "scene": data.get("scene")})
    return 0


def cmd_doctor(args) -> int:
    report = {"python": sys.version.split()[0], "module_dir": module_directory()}
    try:
        with open(os.path.join(module_directory(), "module.json"), encoding="utf-8") as handle:
            manifest = json.load(handle)
        report["module"] = {key: manifest.get(key) for key in ("id", "title", "version")}
        report["module_folder_ok"] = os.path.basename(module_directory()) == manifest.get("id")
    except (OSError, ValueError) as exc:
        report["module"] = f"unreadable: {exc}"
        report["module_folder_ok"] = False
    try:
        probe_file = os.path.join(module_directory(), "bridge", ".write-test")
        os.makedirs(os.path.dirname(probe_file), exist_ok=True)
        with open(probe_file, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.remove(probe_file)
        report["bridge_folder_writable"] = True
    except OSError as exc:
        report["bridge_folder_writable"] = f"no: {exc}"
    beacon = read_beacon()
    if beacon:
        report["beacon_file_ok"] = beacon.get("v") == PROTOCOL
    elif report["bridge_folder_writable"] is True:
        report["beacon_file_ok"] = True
        report["beacon_file"] = "not there yet: the first command creates it"
    port = 30000
    try:
        with open(os.path.join(data_directory(), "..", "Config", "options.json"), encoding="utf-8") as handle:
            port = json.load(handle).get("port") or port
    except (OSError, ValueError):
        pass
    try:
        with OPENER.open(f"http://127.0.0.1:{port}/", timeout=3.0) as response:
            report["foundry_server"] = f"reachable on port {port} (HTTP {response.status})"
    except (urlerror.URLError, OSError, http.client.HTTPException):
        report["foundry_server"] = f"not reachable on port {port}"
    try:
        with session(args) as bridge:
            status = require(bridge.call("status", timeout=args.timeout))
        report["gm_client"] = {key: status.get(key) for key in ("world", "user", "core", "scene", "users", "settings")}
    except BridgeError as exc:
        report["gm_client"] = None
        report["problem"] = str(exc)
    emit(report, compact=args.compact)
    return 0 if report.get("gm_client") else EXIT_NOT_CONNECTED


# --------------------------------------------------------------------------- #
# MCP server (stdio) — exposes the operations as tools for ZCode
# --------------------------------------------------------------------------- #

def tool_specs():
    s, b, n, a, o = ({"type": "string"}, {"type": "boolean"}, {"type": "number"}, {"type": "array"}, {"type": "object"})
    document = {"collection": s, "id": s, "name": s, "uuid": s, "parent": o, "compendium": s}
    voice = {"speaker": o}
    return [
        ("foundry_status", "status", "Describe the live world: system, signed-in users, the scene open on the GM's canvas, active combat, counters and bridge settings. Call this first.", {}),
        ("foundry_find", "find", "Search a world collection (actors, items, scenes, journal, macros, tables, playlists, folders, compendium) or a compendium pack such as dnd5e.spells. Returns id, name and uuid summaries.", {"collection": s, "compendium": s, "name": s, "type": s, "folder": s, "limit": n, "sort": s}),
        ("foundry_get", "get", "Return the full data of one document. Use fields, omit or embeds=false to keep the result small.", {**document, "fields": a, "omit": a, "embeds": b}),
        ("foundry_create", "create", "Create one or more documents in a world collection, inside a parent document (pass parent) or in a compendium pack.", {"collection": s, "data": o, "parent": o, "compendium": s, "options": o}),
        ("foundry_update", "update", "Change one document. Dotted paths are allowed in changes.", {**document, "changes": o, "options": o}),
        ("foundry_delete", "delete", "Delete one document.", document),
        ("foundry_get_scene", "getScene", "Describe a scene: grid, tokens (grid x/y, elevation, hp, ac, effects), lights, notes, drawings and tiles. Defaults to the scene open on the GM's canvas." + GRID_NOTE, {"id": s, "tokens": b, "walls": b, "lights": b, "sounds": b, "notes": b, "drawings": b, "tiles": b, "maxTokens": n}),
        ("foundry_get_chat_log", "getChatLog", "Return recent chat messages with speaker, text and roll results, oldest first.", {"limit": n, "after": s}),
        ("foundry_get_combat", "getCombat", "Describe the active combat: round, turn and the initiative order with hp and ac.", {"id": s}),
        ("foundry_get_events", "getEvents", "Return recorded world events (document creates/updates/deletes, user connect, pause, combat turns) after a sequence number.", {"since": n, "limit": n, "kinds": a}),
        ("foundry_send_chat", "sendChat", "Post a message to the chat log as the GM, or in the voice of an actor or token (speaker: {actor: name}).", {"content": s, **voice, "type": s, "whisper": a, "flavor": s, "rollMode": s, "html": b}),
        ("foundry_roll", "roll", "Roll a dice formula and post it to the chat log, optionally in an actor's voice and with advantage or disadvantage.", {"formula": s, "flavor": s, **voice, "mode": s, "sendToChat": b, "rollMode": s, "data": o}),
        ("foundry_move_token", "moveToken", "Move a token to a grid cell, or by dx/dy cells. Animates for everyone." + GRID_NOTE, {"token": s, "scene": s, "x": n, "y": n, "dx": n, "dy": n, "units": s, "elevation": n, "rotation": n, "hidden": b}),
        ("foundry_create_token", "createToken", "Place a token for an actor on a scene." + GRID_NOTE, {"actor": s, "scene": s, "x": n, "y": n, "units": s, "name": s, "hidden": b, "disposition": s, "elevation": n, "data": o}),
        ("foundry_draw", "draw", "Draw a rectangle, ellipse, polygon, line or text label on a scene. Sizes are in grid cells." + GRID_NOTE, {"shape": s, "scene": s, "x": n, "y": n, "w": n, "h": n, "points": a, "text": s, "stroke": s, "strokeWidth": n, "fill": s, "fillAlpha": n, "color": s, "fontSize": n, "alpha": n, "hidden": b}),
        ("foundry_create_tile", "createTile", "Place an image tile on a scene. Sizes are in grid cells.", {"src": s, "scene": s, "x": n, "y": n, "units": s, "w": n, "h": n, "elevation": n, "hidden": b, "overhead": b, "alpha": n}),
        ("foundry_create_note", "createNote", "Pin a journal entry page to a spot on a scene, creating the journal entry when none is given." + GRID_NOTE, {"x": n, "y": n, "scene": s, "text": s, "journal": s, "page": s, "uuid": s, "icon": s, "label": s, "units": s}),
        ("foundry_combat", "combat", "Manage the combat tracker. op: create, add, start, end, next, prev, nextround, prevround, initiative, set, remove, activate, delete.", {"op": s, "combat": s, "scene": s, "token": s, "actor": s, "initiative": n, "formula": s, "hidden": b, "defeated": b, "name": s, "flavor": s}),
        ("foundry_activate_scene", "activateScene", "Open a scene on the GM's canvas. Set active to also move the players there.", {"id": s, "active": b}),
        ("foundry_nav", "nav", "Pan or zoom the GM's view of the open scene." + GRID_NOTE, {"x": n, "y": n, "zoom": n, "units": s}),
        ("foundry_pause", "pause", "Pause or unpause the game for everyone.", {"paused": b}),
        ("foundry_notify", "notify", "Show a message to the GM in the Foundry interface.", {"message": s, "type": s}),
        ("foundry_run_macro", "runMacro", "Run a world macro by id, name or uuid.", {"id": s, "name": s, "uuid": s, "args": {}}),
        ("foundry_call_method", "call", "Call a method on a document or game object, e.g. system-specific rolls such as target {collection: 'actors', name: 'Gandalf'}, method rollSkill. The arguments depend on the system's version; anything that opens a dialog waits for a click nobody gives.", {"target": o, "method": s, "args": a}),
        ("foundry_eval", "eval", "Run JavaScript inside the GM client: full access to the Foundry API of the running core (11 or 14) including the game system. game, canvas, ui, Hooks, foundry, CONST and arg are in scope and await works. Use for anything the other tools do not cover.", {"code": s, "arg": {}}),
        ("foundry_screenshot", "screenshot", "Capture what the GM currently sees on the canvas as an image.", {"width": n, "format": s, "quality": n}),
        ("foundry_wait_event", None, "Block until the next matching world event and return it, to react to the game in real time. Returns [] when nothing matching happens within timeout seconds (default 25); call again to keep waiting. for: comma separated chat, roll, token, actor, item, journal, combat, scene, user, game, any or a document kind.", {"for": s, "since": n, "timeout": n}),
    ]


TOOLS = {spec[0]: spec for spec in tool_specs()}


def cmd_tools(args) -> int:
    """The MCP server's tools, listed without starting it and without a game."""
    if args.markdown:
        rows = ["| Tool | What it does | Parameters |", "| --- | --- | --- |"]
        for name, _, description, schema in TOOLS.values():
            parameters = ", ".join(f"`{key}`" for key in (schema or {}))
            rows.append(f"| `{name}` | {description} | {parameters or '—'} |")
        sys.stdout.write("\n".join(rows) + "\n")
        return 0
    emit([{"name": name, "description": description, "parameters": schema}
          for name, _, description, schema in TOOLS.values()], compact=args.compact)
    return 0


def serve_mcp() -> int:
    keep = None

    def bridge():
        nonlocal keep
        if keep is None:
            # shorter than the command line: an MCP client gives each call a limited time
            keep = connect(float(os.environ.get("FVTT_CONNECT_WAIT", "20")))
        return keep[0]

    def reply(message_id, result=None, error=None) -> None:
        response = {"jsonrpc": "2.0", "id": message_id}
        if error is not None:
            response["error"] = error
        else:
            response["result"] = result
        sys.stdout.write(dumps(response) + "\n")
        sys.stdout.flush()

    def wait_event(arguments) -> dict:
        wanted = predicates_for(str(arguments.get("for") or ""))
        since = arguments.get("since")
        if since is None:
            since = require(bridge().call("status"))["events"]["lastSeq"]
        deadline = time.monotonic() + float(arguments.get("timeout") or 25)
        events = []
        while time.monotonic() < deadline:
            for event in require(bridge().call("getEvents", {"since": since, "limit": 500}, 30.0)).get("events", []):
                since = max(since, int(event.get("seq", 0)))
                if not wanted or any(check(event) for check in wanted):
                    events.append(event)
            if events:
                break
            time.sleep(0.5)
        return {"content": [{"type": "text", "text": dumps(events)}]}

    def run_tool(name, arguments) -> dict:
        try:
            if name == "foundry_wait_event":
                return wait_event(arguments)
            result = bridge().call(TOOLS[name][1], {k: v for k, v in arguments.items() if not k.startswith("_")},
                                   float(arguments.get("_timeout", DEFAULT_TIMEOUT)))
            if not result.get("ok"):
                message = (result.get("error") or {}).get("message") or "the operation failed"
                return {"content": [{"type": "text", "text": f"{name} failed: {message}"}], "isError": True}
            data = result.get("data")
            if name == "foundry_screenshot":
                _, _, encoded = data["image"].partition(",")
                return {"content": [{"type": "image", "data": encoded, "mimeType": data["mime"]},
                                    {"type": "text", "text": dumps({k: data[k] for k in ("scene", "width", "height")})}]}
            return {"content": [{"type": "text", "text": dumps(data)}]}
        except BridgeError as exc:
            return {"content": [{"type": "text", "text": f"{name} failed: {exc}"}], "isError": True}

    while True:
        line = sys.stdin.readline()
        if not line:
            break
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "method" not in message:
            continue
        method, message_id = message["method"], message.get("id")
        if method == "initialize":
            requested = (message.get("params") or {}).get("protocolVersion")
            reply(message_id, {
                "protocolVersion": requested if requested in MCP_PROTOCOLS else MCP_PROTOCOLS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "foundry-bridge", "version": module_version()},
                "instructions": "These tools drive a live Foundry VTT world through the Gamemaster's client. "
                                "Start with foundry_status." + GRID_NOTE,
            })
        elif method.startswith("notifications/"):
            pass
        elif method == "ping":
            reply(message_id, {})
        elif method == "tools/list":
            reply(message_id, {"tools": [{"name": spec[0], "description": spec[2],
                                          "inputSchema": {"type": "object", "properties": spec[3]}}
                                         for spec in TOOLS.values()]})
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            if name not in TOOLS:
                reply(message_id, error={"code": -32602, "message": f"Unknown tool {name}"})
                continue
            reply(message_id, run_tool(name, params.get("arguments") or {}))
        elif message_id is not None:
            reply(message_id, error={"code": -32601, "message": f"Method not found: {method}"})
    if keep and keep[1]:
        keep[0].stop()
    return 0


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fvtt.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", help="module directory (default: the one this script lives in)")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name, func, help_text, uses_bridge=True, timeout=DEFAULT_TIMEOUT):
        command = sub.add_parser(name, help=help_text, description=help_text)
        command.set_defaults(func=func, uses_bridge=uses_bridge)
        if uses_bridge:
            command.add_argument("--wait", type=float, default=float(os.environ.get("FVTT_CONNECT_WAIT", "25")),
                                 help="seconds to wait for a GM client to answer (default 25)")
            command.add_argument("--timeout", type=float, default=timeout,
                                 help="seconds an operation may take (default %(default)g)")
        return command

    status = add("status", cmd_status, "Describe the live world and the connection")
    status.add_argument("--envelope", action="store_true", help="include ok, ms and the event sequence number")

    call = add("call", cmd_call, "Run any operation: call <operation> ['{json arguments}'] [-d key=value]")
    call.add_argument("op", help="operation name, e.g. getScene ('call help' lists them all)")
    call.add_argument("json", nargs="?", help="arguments as a JSON object")
    call.add_argument("-d", "--set", dest="set", action="append", metavar="KEY=VALUE", help="set one argument (JSON or text)")
    call.add_argument("--envelope", action="store_true")

    evaluate = add("eval", cmd_eval, "Run JavaScript inside the GM client")
    evaluate.add_argument("code", nargs="?", help="code; the body of an async function")
    evaluate.add_argument("--file", help="read the code from a file instead")
    evaluate.add_argument("--arg", help="JSON passed into the code as arg")
    evaluate.add_argument("--envelope", action="store_true")

    chat = add("chat", cmd_chat, "Post a message to the chat log")
    chat.add_argument("text")
    chat.add_argument("--as", dest="speaker", metavar="NAME", help="actor, token or alias to speak as")
    chat.add_argument("--ooc", action="store_true", help="out of character")
    chat.add_argument("--emote", action="store_true")
    chat.add_argument("--whisper", nargs="+", metavar="USER", help="whisper to these users (or gm)")
    chat.add_argument("--flavor")
    chat.add_argument("--html", action="store_true", help="the text is HTML")

    roll = add("roll", cmd_roll, "Roll dice and post the result to the chat log")
    roll.add_argument("formula")
    roll.add_argument("--as", dest="speaker", metavar="NAME", help="actor, token or alias rolling")
    roll.add_argument("--adv", action="store_true", help="a leading 1d20 becomes 2d20kh")
    roll.add_argument("--dis", action="store_true", help="a leading 1d20 becomes 2d20kl")
    roll.add_argument("--flavor")
    roll.add_argument("--mode", help="publicroll, gmroll, blindroll or selfroll")
    roll.add_argument("--data", help="JSON roll data")
    roll.add_argument("--no-send", action="store_true", help="roll without posting")

    move = add("move", cmd_move, "Move a token: move <token> <column> <row>")
    move.add_argument("token")
    move.add_argument("x", help="target column, or cells to the right with --by")
    move.add_argument("y", help="target row, or cells down with --by")
    move.add_argument("--by", action="store_true", help="move by a number of cells instead of to a position")
    move.add_argument("--scene", help="scene id or name (default: the open scene)")
    move.add_argument("--elev", type=float, help="new elevation")

    draw = add("draw", cmd_draw, "Draw on a scene: draw rect --x 3 --y 4 --w 2 --h 2 --stroke \"#ff0000\"")
    draw.add_argument("shape", choices=("rect", "ellipse", "polygon", "line", "text"))
    for name in ("x", "y", "w", "h", "stroke-width", "font-size", "fill-alpha"):
        draw.add_argument(f"--{name}", type=float, dest=name.replace("-", "_"),
                          help={"w": "width in cells", "h": "height in cells"}.get(name, None))
    draw.add_argument("--points", help='JSON list for polygon and line, e.g. "[[3,4],[5,4],[5,7]]"')
    draw.add_argument("--text", help="for text")
    draw.add_argument("--stroke", help="hex colour")
    draw.add_argument("--fill", help="hex colour")
    draw.add_argument("--scene", help="scene id or name (default: the open scene)")
    draw.add_argument("--hidden", action="store_true")

    combat = add("combat", cmd_combat, "Run the combat tracker: combat --op add --token Goblin")
    combat.add_argument("--op", required=True, choices=COMBAT_OPS)
    combat.add_argument("--combat", help="combat id or name (default: the active one)")
    combat.add_argument("--scene", help="scene for create and add")
    combat.add_argument("--token", help="for add, set, remove, initiative")
    combat.add_argument("--actor", help="for add")
    combat.add_argument("--initiative", type=float)
    combat.add_argument("--formula", help="initiative formula")
    combat.add_argument("--hidden", action="store_true")
    combat.add_argument("--defeated", dest="defeated", action="store_true", default=None, help="for set")
    combat.add_argument("--no-defeated", dest="defeated", action="store_false", help="for set")
    combat.add_argument("--name", help="name of a new combatant")

    scene = add("scene", cmd_scene, "Describe the open scene with its tokens")
    scene.add_argument("scene", nargs="?", help="scene id or name (default: the open scene)")
    scene.add_argument("--walls", action="store_true")
    for name in ("tokens", "lights", "notes", "drawings", "tiles"):
        scene.add_argument(f"--no-{name}", action="store_true")
    scene.add_argument("--envelope", action="store_true")

    tokens = add("tokens", cmd_tokens, "List tokens of the open scene as a compact table")
    tokens.add_argument("scene", nargs="?", help="scene id or name (default: the open scene)")
    tokens.add_argument("filter", nargs="?", help="only tokens whose name contains this text")
    tokens.add_argument("--compact", action="store_true", help="(kept for compatibility; the output is already compact)")

    find = add("find", cmd_find, "Search a collection: find <collection> [text] [--pack dnd5e.spells]")
    find.add_argument("collection", help="actors, items, scenes, journal, macros, compendium, ...")
    find.add_argument("query", nargs="?", help="text or /regex/")
    find.add_argument("--pack", help="search inside a compendium pack")
    find.add_argument("--type", help="document type filter")
    find.add_argument("--limit", type=int, default=25)

    get = add("get", cmd_get, "Show a document's data: get <collection> <id or name>")
    get.add_argument("collection")
    get.add_argument("ident")
    get.add_argument("--pack", help="read from a compendium pack")
    get.add_argument("--fields", help="comma separated dot paths to keep")
    get.add_argument("--omit", help="comma separated dot paths to drop")
    get.add_argument("--no-embeds", action="store_true", help="omit embedded documents")

    events = add("events", cmd_events, "Show recorded world events, oldest first")
    events.add_argument("--since", type=int, help="only events after this sequence number")
    events.add_argument("--kinds", help="comma separated document kinds, e.g. chatmessage,token")
    events.add_argument("--limit", type=int, default=10 ** 9, help="stop after this many matching events")
    events.add_argument("--follow", action="store_true", help="keep printing new events")
    events.add_argument("--duration", type=float, default=3600.0, help="with --follow: seconds to watch")
    events.add_argument("--poll", type=float, default=0.5, help="with --follow: seconds between checks")

    wait = add("wait", cmd_wait, "Block until a matching event happens: wait --for chat,roll --timeout 300", timeout=300.0)
    wait.add_argument("--for", dest="for_", metavar="LIST", help="chat, roll, token, actor, item, journal, combat, scene, user, game or a document kind")
    wait.add_argument("--since", type=int, help="ignore events up to this sequence number (default: now)")
    wait.add_argument("--count", type=int, default=1, help="how many matching events to wait for")
    wait.add_argument("--poll", type=float, default=0.5, help="seconds between checks")

    screenshot = add("screenshot", cmd_screenshot, "Capture what the GM sees and save it as an image")
    screenshot.add_argument("file", nargs="?", help="where to save (default: a file in the temp folder)")
    screenshot.add_argument("--width", type=int, default=1280, help="longest side in pixels")
    screenshot.add_argument("--format", choices=("jpeg", "png", "webp"), default="jpeg")
    screenshot.add_argument("--quality", type=float, default=0.8)
    screenshot.add_argument("--compact", action="store_true")

    doctor = add("doctor", cmd_doctor, "Check the pieces and explain why it is not connecting", uses_bridge=False)
    doctor.add_argument("--wait", type=float, default=10.0, help="seconds to wait for a GM client to answer (default 10)")
    doctor.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    doctor.add_argument("--compact", action="store_true")

    add("help", cmd_help, "List every operation the module offers")

    listing = add("tools", cmd_tools, "List the tools the MCP server offers (no game needed)", uses_bridge=False)
    listing.add_argument("--compact", action="store_true")
    listing.add_argument("--markdown", action="store_true", help="print a Markdown table for the documentation")

    serve = sub.add_parser("mcp", help="Run as a stdio MCP server (for ZCode, Claude, Cursor and other MCP clients)")
    serve.set_defaults(func=lambda args: serve_mcp(), uses_bridge=False)
    return parser


def main(argv=None) -> int:
    use_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "dir", None):
        os.environ["FVTT_BRIDGE_DIR"] = args.dir
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 0
    try:
        if not getattr(args, "uses_bridge", False):
            return func(args)
        with session(args) as bridge:
            return func(bridge, args)
    except BridgeError as exc:
        return fail(exc, exc.exit_code, getattr(exc, "detail", None))
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        return fail(exc)


if __name__ == "__main__":
    sys.exit(main())
