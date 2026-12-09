#!/usr/bin/env python3
"""PC Switch proxy: sits between the pc_switch app and the relay boards.

It listens on one TCP port per mapping and forwards every connection byte for
byte to a relay on a board, so the app only ever needs the proxy's address.
It serves a status page whose buttons send commands to the boards directly,
and it follows a board to a new address when the board announces itself
there by name (firmware from 2026-12-09 broadcasts on UDP 7770).

Standard library only, Python 3.11 or newer. Run it with a config file:

    python3 pc_switch_proxy.py --config config.toml

See config.example.toml for the settings and the README for a systemd unit.

Board protocol, from this repository's README: open a connection to a relay's
port, send one request line, read response lines:

    -> {"request": "turn_pc_on" | "force_shutdown_pc" | "reboot_board"}
    <- {"response": "ack" | "queued" | "full" | "error"}

ack means the relay is about to move. queued is waiting behind the running
command and is followed by {"response": "running"} when its turn comes. Every
command that runs ends with {"response": "done"} when the relay lets go, then
the board closes. full means dropped, and error means the request was not one
of the three. The board answers error from a branch that never touches a
relay and never queues, which is what makes an unknown request, "status", a
safe probe.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import http
import json
import logging
import os
import re
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

log = logging.getLogger("pc_switch_proxy")


# ==================== settings ====================


@dataclass(frozen=True)
class Target:
    """Where a local port forwards to, and which PC that is.

    The name belongs to the (ip, port) pair rather than to the board: one
    board hosts several relays on different ports, each wired to a different
    machine. It is carried alongside the address, never instead of it; the
    address is what you need the moment something is broken.
    """

    ip: str
    port: int
    name: str = ""

    @property
    def label(self) -> str:
        addr = f"{self.ip}:{self.port}"
        return f"{self.name} ({addr})" if self.name else addr


@dataclass
class Config:
    bind: str = "0.0.0.0"
    web_port: int = 8082
    state_dir: Path = Path("state")
    templates: Path = Path(__file__).resolve().parent / "templates"
    time_zone: tzinfo | None = None
    # the mappings used while the state directory has no mappings.json yet
    mappings: dict[int, Target] = field(default_factory=dict)
    # UDP port boards announce themselves on; 0 turns following off
    beacon_port: int = 7770
    beacon_bind: str = "0.0.0.0"
    # only announcements from addresses starting with one of these are
    # followed; an empty string matches every address
    lan_prefixes: tuple[str, ...] = ("192.168.1.",)
    # a board's old address counts as gone after this long without an
    # announcement from it
    quiet_after: float = 150.0


def _port(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError(f"{what} must be a port number (1-65535), not {value!r}")
    return value


def load_config(path: str | None) -> Config:
    """Read a TOML (or .json) config file; every setting has a default."""
    cfg = Config()
    if not path:
        return cfg
    p = Path(path)
    raw = p.read_bytes()
    data = json.loads(raw) if p.suffix == ".json" else tomllib.loads(raw.decode())
    base = p.resolve().parent

    def rel(v: str) -> Path:
        q = Path(v).expanduser()
        return q if q.is_absolute() else base / q

    cfg.bind = str(data.get("bind", cfg.bind))
    cfg.web_port = _port(data.get("web_port", cfg.web_port), "web_port")
    cfg.state_dir = rel(data["state_dir"]) if "state_dir" in data else base / "state"
    if "templates" in data:
        cfg.templates = rel(data["templates"])
    if data.get("time_zone"):
        cfg.time_zone = ZoneInfo(data["time_zone"])

    ann = data.get("announcements", {})
    port = ann.get("port", cfg.beacon_port)
    cfg.beacon_port = 0 if port == 0 else _port(port, "announcements.port")
    cfg.beacon_bind = str(ann.get("bind", cfg.beacon_bind))
    prefix = ann.get("lan_prefix", list(cfg.lan_prefixes))
    cfg.lan_prefixes = (prefix,) if isinstance(prefix, str) else tuple(str(x) for x in prefix)
    cfg.quiet_after = float(ann.get("quiet_after", cfg.quiet_after))

    for m in data.get("mappings", []):
        local = _port(m["local_port"], "mappings.local_port")
        if local in cfg.mappings:
            raise ValueError(f"local port {local} is mapped twice")
        cfg.mappings[local] = Target(
            str(m["target_ip"]),
            _port(m["target_port"], "mappings.target_port"),
            str(m.get("name", "")).strip(),
        )
    return cfg


class _Formatter(logging.Formatter):
    """`2026-12-09T08:00:04 - message`, in the configured time zone."""

    def __init__(self, tz: tzinfo | None):
        super().__init__("%(asctime)s - %(message)s")
        self.tz = tz

    def formatTime(self, record, datefmt=None):  # noqa: N802 (logging's name)
        return datetime.fromtimestamp(record.created, self.tz).strftime("%Y-%m-%dT%H:%M:%S")


# ==================== small text helpers ====================

_INT = re.compile(r"\s*\+?(\d+)\s*")


def parse_int(s: str) -> int | None:
    """An integer the way a form or path field is read: digits, an optional +."""
    m = _INT.fullmatch(s)
    return int(m.group(1)) if m else None


def js_str(value: str) -> str:
    """A value for a single quoted JS string inside a double quoted attribute.

    Names are typed into the form, so `Sam's PC` must not end the string or
    the attribute.
    """
    return (
        value.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
    )


_MARKER = re.compile(r"\{\{(\w+)\}\}")


def fill(template: str, values: dict[str, str]) -> str:
    """Replace every {{name}} in one pass; unknown markers stay as they are."""
    return _MARKER.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def head60(line: bytes) -> str:
    """The start of a reply line, as Python's repr of bytes, for a log or toast."""
    return repr(line.rstrip(b"\n")[:60])


def compact(v) -> str:
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False)


# ==================== the mappings file ====================
#
# {"<local port>": [ip, port, name], ...}, indented two spaces. A row of two,
# from before names, is still read; its name comes from a configured mapping
# with the same address, if there is one.


def read_mappings(text: str, known: dict[tuple[str, int], str]) -> dict[int, Target] | None:
    """A state file's mappings, or None when it is not one (every row must read)."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    out: dict[int, Target] = {}
    for key, row in data.items():
        local = parse_int(key)
        if local is None or not isinstance(row, list) or len(row) < 2:
            return None
        ip, port = row[0], row[1]
        if isinstance(port, str):
            port = parse_int(port)
        if not isinstance(ip, str) or isinstance(port, bool) or not isinstance(port, int):
            return None
        name = row[2] if len(row) > 2 and isinstance(row[2], str) else known.get((ip, port), "")
        out[local] = Target(ip, port, name)
    return out


def mappings_text(maps: dict[int, Target]) -> str:
    return json.dumps({str(k): [t.ip, t.port, t.name] for k, t in maps.items()}, indent=2)


def write_file(path: Path, text: str) -> None:
    """Write a file whole: a crash mid-write leaves the old one in place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


# ==================== talking to a board ====================

COMMANDS = ("turn_pc_on", "force_shutdown_pc", "reboot_board")
# a force shutdown with a turn on queued straight behind it
FORCE_RESTART = "force_restart"
VERBS = {"turn_pc_on": "power on", "force_shutdown_pc": "force shutdown", "reboot_board": "reboot board"}
PROBE_REQUEST = "status"

CONNECT_TIMEOUT = 3.0
# the first reply to a command; the board answers at once
ACK_TIMEOUT = 3.0
# a probe's reply; split from the connect, which is what a waking link slows
PROBE_READ_TIMEOUT = 2.0
# replies after the first wait on the relay: 7 s for a force shutdown, plus
# the command queued ahead and the gap after a force shutdown
FOLLOW_TIMEOUT = 30.0
FOLLOW_MAX_REPLIES = 16


def request_line(request: str) -> bytes:
    return (json.dumps({"request": request}) + "\n").encode()


def parse_reply(line: bytes):
    """json.loads(line)["response"]; Ellipsis when the line is not UTF-8 JSON."""
    try:
        v = json.loads(line.decode("utf-8").strip())
    except (ValueError, UnicodeDecodeError):
        return ...
    return v.get("response") if isinstance(v, dict) else None


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:  # noqa: BLE001 (closing a broken socket)
        pass


@dataclass
class Probe:
    """One reading of a board: whether it answered, when (monotonic seconds,
    for ages; local HH:MM:SS, for the page), how long it took, its reply as
    Python's repr, and why it did not answer."""

    reachable: bool
    mono: float
    at: str
    latency_ms: int = 0
    response: str = ""
    error: str = ""


# ==================== following boards by name: deciding ====================
#
# Boards on firmware from 2026-12-09 broadcast {"board": BOARD_NAME, "ports":
# [...], "firmware": ...} on UDP 7770 every minute. The proxy learns which
# name owns the address its mappings point at, and when that name turns up
# at another address, moves those mappings there. The app only ever talks to
# the proxy, so this is all it takes for a board's new address to stop
# mattering.
#
# Two boards left on the same name would drag the mappings between them, so a
# name is only followed to a new address once its old address has gone
# quiet: no announcement from it for quiet_after seconds (150 by default).
# This part has no IO, so it can be tested on its own.


@dataclass(frozen=True)
class Act:
    """What one announcement calls for: stay, adopt, moved (from other) or
    twin (other is still announcing the same name)."""

    kind: str
    other: str = ""


def decide(owners: dict[str, str], heard: dict[tuple[str, str], float],
           maps: dict[int, Target], name: str, ip: str, now: float, quiet_after: float) -> Act:
    """What an announcement of name from ip calls for, given what is known.

    owners maps a board name to the address the mappings know it by; heard
    maps (name, ip) to when that pair was last announced, not counting this
    announcement. A name not known yet is learned only when a mapping points
    at its address, so a board the proxy does not forward to is left alone.
    """
    known = owners.get(name)
    if known is None:
        return Act("adopt") if any(t.ip == ip for t in maps.values()) else Act("stay")
    if known == ip:
        return Act("stay")
    last = heard.get((name, known))
    if last is not None and now - last < quiet_after:
        return Act("twin", known)
    return Act("moved", known)


def board_name(data: bytes) -> str | None:
    """The board's name, when the datagram is an announcement."""
    try:
        v = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    name = v.get("board") if isinstance(v, dict) else None
    return name if isinstance(name, str) and name else None


def on_lan(ip: str, prefixes: tuple[str, ...]) -> bool:
    """Only an address on the LAN is followed: anything else on the network
    could otherwise announce a name and take its mappings."""
    return any(ip.startswith(p) for p in prefixes)


def move_maps(maps: dict[int, Target], old: str, new: str) -> dict[int, Target]:
    """Every mapping that pointed at old, pointing at new instead, in place."""
    return {k: (Target(new, t.port, t.name) if t.ip == old else t) for k, t in maps.items()}


# the owners file, boards.json: {"<board name>": "<ip>", ...}


def read_owners(text: str) -> dict[str, str]:
    try:
        v = json.loads(text)
    except ValueError:
        return {}
    return {k: ip for k, ip in v.items() if isinstance(ip, str)} if isinstance(v, dict) else {}


def owners_text(owners: dict[str, str]) -> str:
    return json.dumps(owners, indent=2)


class _Announcements(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue):
        self.queue = queue

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait((data, addr[0]))


# ==================== the proxy ====================


class Proxy:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.mappings_file = cfg.state_dir / "mappings.json"
        self.maps: dict[int, Target] = {}
        self.servers: dict[int, asyncio.base_events.Server] = {}
        self.probes: dict[int, Probe] = {}
        self.total = 0
        self.active = 0
        self.start = time.monotonic()
        self.viewed: float | None = None
        # held by every change to the mappings, from its check to its save, so
        # two edits (or an edit and a board move) never interleave
        self.edit = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()
        self.page_tpl = ""
        self.row_tpl = ""
        # board name -> the address the mappings know it by, and when each
        # (name, address) pair was last announced
        self.owners: dict[str, str] = {}
        self.heard: dict[tuple[str, str], float] = {}

    def spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    def hms(self) -> str:
        return datetime.now(self.cfg.time_zone).strftime("%H:%M:%S")

    # ---------- the mappings file ----------

    def load_mappings(self) -> dict[int, Target]:
        """The saved mappings; the configured ones when there is no file (a
        fresh state directory) or when it does not read."""
        defaults = dict(self.cfg.mappings)
        known = {(t.ip, t.port): t.name for t in defaults.values()}
        try:
            text = self.mappings_file.read_text()
        except FileNotFoundError:
            return defaults
        except OSError as e:
            log.info(f"Failed to load mappings from {self.mappings_file}: {e}")
            return defaults
        maps = read_mappings(text, known)
        if maps is None:
            log.info(f"Failed to load mappings from {self.mappings_file}: not a mappings file")
            return defaults
        return maps

    def save_mappings(self) -> None:
        try:
            write_file(self.mappings_file, mappings_text(self.maps))
            log.info(f"Saved mappings to {self.mappings_file}")
        except OSError as e:
            log.info(f"Failed to save mappings to {self.mappings_file}: {e}")

    # ---------- forwarding ----------
    #
    # A forwarded connection waits for the client's first bytes before it
    # opens a connection to the board: the board serves one connection at a
    # time per port and gives each up to 3 s to send a request, so a client
    # that connects and stalls (a phone that lost signal mid-tap, a port
    # scanner) must never reach it. Past the first chunk it is a byte pipe
    # with no timeout of its own until the board closes: a queued command is
    # answered "queued" at once and "running" when its turn comes, 7 s or
    # more later, then "done", and the app needs those later objects.

    FIRST_CHUNK_TIMEOUT = 3.0

    async def session(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter, target: Target):
        peer = cw.get_extra_info("peername")
        who = f"('{peer[0]}', {peer[1]})" if peer else "(unknown)"
        log.info(f"New connection from {who} -> {target.label}")
        self.total += 1
        self.active += 1
        try:
            try:
                first = await asyncio.wait_for(cr.read(4096), self.FIRST_CHUNK_TIMEOUT)
            except TimeoutError:
                log.info(
                    f"Client {who} sent nothing within {self.FIRST_CHUNK_TIMEOUT:.0f}s, "
                    f"dropped without contacting {target.label}"
                )
                return
            except OSError as e:
                log.info(f"Client {who} went away before sending - {e}")
                return
            if not first:
                log.info(f"Client {who} closed without sending, no connection made to {target.label}")
                return
            try:
                br, bw = await asyncio.open_connection(target.ip, target.port)
            except OSError as e:
                log.info(f"Failed to connect to target {target.label} - {e}")
                return
            try:
                bw.write(first)
                await bw.drain()
            except OSError as e:
                log.info(f"Failed to send first chunk to {target.label} - {e}")
                await _close(bw)
                return
            await self.pipe(cr, cw, br, bw)
            log.info(f"Connection closed: {who} -> {target.label}")
        finally:
            self.active -= 1
            await _close(cw)

    @staticmethod
    async def pipe(cr, cw, br, bw) -> None:
        """Copy both ways until the board closes or either side fails.

        A client that half-closes after its request still gets every reply:
        its end of file is passed on to the board, which keeps sending.
        """

        async def copy(r, w, half_close: bool):
            try:
                while data := await r.read(4096):
                    w.write(data)
                    await w.drain()
                if half_close and w.can_write_eof():
                    w.write_eof()
                    return False
            except (OSError, RuntimeError):
                pass
            return True

        up = asyncio.create_task(copy(cr, bw, True))
        down = asyncio.create_task(copy(br, cw, False))
        try:
            pending = {up, down}
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if down in done or any(t.result() for t in done):
                    break
        finally:
            for t in (up, down):
                t.cancel()
            await _close(bw)
            await _close(cw)

    # ---------- listeners ----------

    async def listen(self, local: int, target: Target) -> None:
        """Bind a mapping's listener; one that cannot bind is logged and left
        down, and the page shows it as down."""
        try:
            server = await asyncio.start_server(
                lambda r, w: self.session(r, w, target), self.cfg.bind, local
            )
        except OSError as e:
            log.info(f"Failed to listen on {self.cfg.bind}:{local} - {e}")
            return
        self.servers[local] = server
        log.info(f"Listening on {self.cfg.bind}:{local} -> {target.label}")

    def unlisten(self, local: int) -> None:
        """Stop accepting on a port at once, so it can be bound again;
        connections already forwarded run on."""
        server = self.servers.pop(local, None)
        if server is not None:
            server.close()
        log.info(f"Stopped server on port {local}")

    # ---------- the board probe ----------
    #
    # Probing only happens while someone is watching: every probe is a
    # connection the board handles on its single event loop. The page reloads
    # itself every 10 s while its tab is visible, so a load (or a GET /status)
    # within the last 90 s counts as a viewer. Every 5 s, when there is one
    # and any reading is missing or 30 s old, every board is probed at once.

    PROBE_INTERVAL = 30.0
    VIEWER_WINDOW = 90.0
    PROBE_TICK = 5.0

    async def probe(self, target: Target) -> Probe:
        """Ask the board behind a target to answer, and read whether it did.

        A bare connect proves nothing about these boards: TCP accept is lwIP,
        in C, under MicroPython, so a board whose asyncio loop has hung still
        completes the handshake. So the probe sends "status" and requires a
        reply; any {"response": ...} means the board is alive.
        """
        started = time.monotonic()

        def down(error: str) -> Probe:
            return Probe(False, time.monotonic(), self.hms(), error=error)

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target.ip, target.port), CONNECT_TIMEOUT
            )
        except TimeoutError:
            return down(f"no connection within {CONNECT_TIMEOUT:.0f}s")
        except OSError as e:
            return down(str(e))
        try:
            writer.write(request_line(PROBE_REQUEST))
            await writer.drain()
            try:
                line = await asyncio.wait_for(reader.readline(), PROBE_READ_TIMEOUT)
            except TimeoutError:
                return down(
                    f"connected but no reply within {PROBE_READ_TIMEOUT:.0f}s"
                    " - board accepting, asyncio loop not running"
                )
            if not line:
                return down("connected but closed without replying")
            response = parse_reply(line)
            if response is ...:
                return down(f"unreadable reply: {head60(line)}")
            if response is None:
                return down(f"reply had no 'response': {head60(line)}")
        except OSError as e:
            return down(str(e))
        finally:
            await _close(writer)
        now = time.monotonic()
        return Probe(True, now, self.hms(), int((now - started) * 1000), repr(response))

    def probes_due(self, now: float) -> bool:
        if self.viewed is None or now - self.viewed >= self.VIEWER_WINDOW:
            return False
        return any(
            (p := self.probes.get(local)) is None or now - p.mono >= self.PROBE_INTERVAL
            for local in self.maps
        )

    async def probe_round(self) -> None:
        maps = dict(self.maps)
        results = await asyncio.gather(*(self.probe(t) for t in maps.values()))
        for (local, target), p in zip(maps.items(), results):
            prev = self.probes.get(local)
            self.probes[local] = p
            if prev is not None and prev.reachable != p.reachable:
                detail = (
                    f"answered {p.response} in {p.latency_ms} ms" if p.reachable else p.error
                )
                state = "answering" if p.reachable else "not answering"
                log.info(f"board for :{local} {target.label} is now {state} - {detail}")
        # Drop readings for mappings that are gone, so a deleted mapping
        # cannot come back as a stale pill if its port is reused.
        for gone in set(self.probes) - set(maps):
            del self.probes[gone]

    async def probe_forever(self) -> None:
        while True:
            if self.probes_due(time.monotonic()):
                try:
                    await self.probe_round()
                except Exception:  # noqa: BLE001 (keep probing whatever one round did)
                    log.exception("Board probe round failed")
            await asyncio.sleep(self.PROBE_TICK)

    # ---------- a command from the page ----------

    async def command(self, target: Target, request: str) -> dict | None:
        """Send a request to the board behind a target and wait for its first
        response. None is a failure answered 500."""
        started = time.monotonic()

        def res(ok: bool, status, detail: str) -> dict:
            return {"ok": ok, "status": status, "detail": detail,
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target.ip, target.port), CONNECT_TIMEOUT
            )
        except TimeoutError:
            return res(False, "timeout", f"No response from {target.label} within {CONNECT_TIMEOUT:.0f}s")
        except OSError as e:
            return res(False, "refused", f"Could not reach {target.label} - {e}")
        try:
            writer.write(request_line(request))
            await writer.drain()
            # A silent board counts as sent, not as a failure: older firmware
            # runs the relay and closes without answering.
            try:
                line = await asyncio.wait_for(reader.readline(), ACK_TIMEOUT)
            except TimeoutError:
                return res(True, "noack",
                           f"Sent, but the board did not answer within {ACK_TIMEOUT:.0f}s - likely "
                           "older firmware, or a relay still running. Treat as sent.")
        except OSError:
            return None
        finally:
            await _close(writer)
        if not line:
            return res(True, "noack",
                       "Sent, but the board closed without answering - likely older firmware. Treat as sent.")
        status = parse_reply(line)
        if status is ...:
            return res(False, "bad_response", f"Unreadable reply: {head60(line)}")
        if status == "ack":
            return res(True, "ack", f"Accepted by the board in {int((time.monotonic() - started) * 1000)} ms")
        if status == "queued":
            return res(True, "queued", "Queued behind the command already running on this relay "
                                       "- it will fire when that one releases.")
        if status == "full":
            return res(False, "full", "Board queue is full - the command was dropped, not queued. "
                                      "Try again once the running command finishes.")
        if status == "error":
            return res(False, "error", f"Board rejected {request!r} as unrecognised - it is probably "
                                       "on firmware older than the request/response rename "
                                       "(pc_switch 817d833e)")
        return res(False, status or "unknown", f"Unexpected status: {status!r}")

    # ---------- following a command to its end ----------
    #
    # Firmware from 2026-12-09 keeps a command's connection open while it
    # runs: ack (or queued, then running) as the relay starts moving, then
    # done when it lets go. Older firmware closes after ack or running. A
    # follow reports every reply as one event {"step", "response", "detail"}
    # for the page to show while the relay is held.

    async def follow_one(self, emit, target: Target, request: str, until_started: bool) -> bool:
        """Send one request and report its replies; whether the relay started.

        With until_started, stop reading as soon as the relay starts.
        """
        log.info(f"Sending {request} to {target.label}")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target.ip, target.port), CONNECT_TIMEOUT
            )
        except TimeoutError:
            emit(request, "timeout", f"No response from {target.label} within {CONNECT_TIMEOUT:.0f}s")
            return False
        except OSError as e:
            emit(request, "refused", f"Could not reach {target.label} - {e}")
            return False
        try:
            try:
                writer.write(request_line(request))
                await writer.drain()
            except OSError as e:
                emit(request, "error", f"Could not send - {e}")
                return False
            answered = started = False
            wait = ACK_TIMEOUT
            how = "too many replies"
            for _ in range(FOLLOW_MAX_REPLIES):
                try:
                    line = await asyncio.wait_for(reader.readuntil(b"\n"), wait)
                except TimeoutError:
                    how = "no reply in time"
                    break
                except asyncio.IncompleteReadError:
                    how = "the board closed the connection"
                    break
                except asyncio.LimitOverrunError:
                    how = "reply too long"
                    break
                except OSError as e:
                    how = str(e)
                    break
                resp = parse_reply(line)
                if resp is ...:
                    emit(request, "bad_response", f"Unreadable reply: {head60(line)}")
                    return started
                resp = resp if isinstance(resp, str) else "unknown"
                emit(request, resp, "")
                answered, wait = True, FOLLOW_TIMEOUT
                if resp in ("ack", "running"):
                    started = True
                    if until_started:
                        return True
                elif resp == "queued":
                    continue
                elif resp == "done":
                    return True
                else:
                    return started
            # The board went quiet or closed. Before any answer that is a
            # command that did not land; after the relay started it is the
            # end of a command on older firmware (reported as done, so a
            # client needs one rule); after queued alone it is a queued
            # command lost.
            if not answered:
                emit(request, "noack", how)
                return False
            if started:
                emit(request, "done", how)
                return True
            emit(request, "lost", how)
            return False
        finally:
            await _close(writer)

    async def follow(self, queue: asyncio.Queue, target: Target, action: str) -> None:
        """Follow an action (a board request or force_restart) to its end,
        putting one NDJSON line per event on the queue, then None."""

        def emit(step: str, response: str, detail: str) -> None:
            log.info(f"{target.label}: {step} -> {response}")
            queue.put_nowait(compact({"step": step, "response": response, "detail": detail}) + "\n")

        try:
            if action == FORCE_RESTART:
                # A force restart is a force shutdown and, the moment it
                # starts, a turn on, which the board queues behind it and runs
                # once the relay is free again and its gap after a force
                # shutdown is over.
                if await self.follow_one(emit, target, "force_shutdown_pc", True):
                    await self.follow_one(emit, target, "turn_pc_on", False)
            else:
                await self.follow_one(emit, target, action, False)
        except Exception:  # noqa: BLE001
            log.exception(f"Following {action} on {target.label} failed")
        finally:
            queue.put_nowait(None)

    # ---------- the page ----------

    BANNER = (
        '<div class="bg-{c}-950 border border-{c}-700 text-{c}-200 px-4 py-3 rounded relative" role="alert">\n'
        '                <strong class="font-bold">{title}</strong>\n'
        '                <span class="block sm:inline"> - {text}</span>\n'
        "            </div>"
    )

    def banner(self) -> str:
        # Listeners and boards are counted separately: every listener can be
        # up while every board is unplugged, and that is not a green state.
        expected = len(self.maps)
        running = sum(1 for p in self.maps if p in self.servers)
        up = sum(1 for p in self.maps if (r := self.probes.get(p)) and r.reachable)
        known = sum(1 for p in self.maps if p in self.probes)
        note = f"{up}/{expected} boards answering" if known else "boards not probed yet"
        if running == expected and up == expected:
            return self.BANNER.format(c="emerald", title="Running", text=f"all {expected} listeners up, {note}")
        if running > 0:
            return self.BANNER.format(c="amber", title="Partial", text=f"{running}/{expected} listeners running, {note}")
        return self.BANNER.format(c="red", title="Down", text="No proxy servers are running")

    # a reading is shown as current for two probe intervals; past that the
    # page says it is old rather than showing a stale pill
    def pill(self, p: Probe | None, now: float) -> tuple[str, str, str]:
        if p is None:
            return "bg-slate-800 text-slate-400", "Board ?", "checking..."
        if now - p.mono >= 2 * self.PROBE_INTERVAL:
            return ("bg-slate-800 text-slate-400", "Board ?",
                    f"last seen {'up' if p.reachable else 'down'} at {p.at}, rechecking")
        if p.reachable:
            return ("bg-emerald-900 text-emerald-200", f"Board {p.latency_ms} ms",
                    f"answered {PROBE_REQUEST!r} with {p.response} at {p.at}")
        return "bg-red-900 text-red-200", "Board down", f"{p.error} (checked {p.at})"

    def page(self) -> str:
        now = time.monotonic()
        rows = []
        for local, t in self.maps.items():
            up = local in self.servers
            bcls, btext, btitle = self.pill(self.probes.get(local), now)
            rows.append(fill(self.row_tpl, {
                "local_port": str(local),
                "bind": html.escape(self.cfg.bind),
                "name_html": (
                    f'<span class="font-semibold text-slate-100 text-sm truncate">{html.escape(t.name)}</span>'
                    if t.name else ""
                ),
                "target_ip_html": html.escape(t.ip),
                "target_ip_js": js_str(t.ip),
                "target_port": str(t.port),
                "proxy_class": "bg-emerald-900 text-emerald-200" if up else "bg-red-900 text-red-200",
                "proxy_text": "Proxy up" if up else "Proxy down",
                "board_class": bcls,
                "board_title": html.escape(btitle),
                "board_text": btext,
                "label": js_str(t.label),
                "name_js": js_str(t.name),
            }))
        secs = int(now - self.start)
        return fill(self.page_tpl, {
            "status_banner": self.banner(),
            "total_connections": str(self.total),
            "active_connections": str(self.active),
            "uptime": f"{secs // 3600}h {secs % 3600 // 60}m {secs % 60}s",
            "mappings_html": "".join(rows),
        })

    def status(self) -> dict:
        now = time.monotonic()

        def probe(p: Probe | None):
            if p is None:
                return None
            return {"reachable": p.reachable, "at": p.at, "age_s": int(now - p.mono),
                    "latency_ms": p.latency_ms, "response": p.response, "error": p.error}

        return {"mappings": [
            {"local_port": local, "ip": t.ip, "port": t.port, "name": t.name,
             "listening": local in self.servers, "probe": probe(self.probes.get(local))}
            for local, t in self.maps.items()
        ]}

    # ---------- mapping edits ----------

    async def add(self, local: int, target: Target) -> Reply:
        async with self.edit:
            if local in self.maps:
                return error_page(400, f"Port {local} already exists.")
            self.maps[local] = target
            self.save_mappings()
            log.info(f"Added mapping: {local} -> {target.label}")
            await self.listen(local, target)
        return Reply(303, [("Location", "/")], b"")

    async def update(self, old: int, local: int, target: Target) -> Reply:
        async with self.edit:
            if old not in self.maps:
                return error_page(404, f"Port {old} not found.")
            if local != old and local in self.maps:
                return error_page(400, f"Port {local} already exists.")
            self.unlisten(old)
            # a dict assignment: an edit that keeps its port keeps its place
            self.maps = {(local if k == old else k): (target if k == old else t) for k, t in self.maps.items()}
            self.save_mappings()
            log.info(f"Updated mapping: {old} -> {local} -> {target.label}")
            await self.listen(local, target)
        return Reply(303, [("Location", "/")], b"")

    async def delete(self, local: int) -> Reply:
        async with self.edit:
            if local not in self.maps:
                return error_page(404, f"Port {local} not found.")
            self.unlisten(local)
            del self.maps[local]
            self.save_mappings()
            log.info(f"Deleted mapping for port {local}")
        return Reply(303, [("Location", "/")], b"")

    # ---------- the web server ----------

    async def route(self, method: str, segs: list[str], body: bytes) -> Reply | Stream:
        def only(want: str, act):
            return act() if method == want else _ready(detail(405, "Method Not Allowed"))

        match segs:
            case [""]:
                return await only("GET", self.route_page)
            case ["health"]:
                return await only("GET", lambda: _ready(json_reply(
                    200, {"status": "healthy", "servers": len(self.servers)})))
            case ["status"]:
                return await only("GET", self.route_status)
            case ["mappings"]:
                return await only("POST", lambda: self.route_add(body))
            case ["mappings", raw] if raw:
                return await only("POST", lambda: self.route_update(raw, body))
            case ["mappings", raw, "delete"]:
                return await only("POST", lambda: self.route_delete(raw))
            case ["switch", raw, action]:
                return await only("POST", lambda: self.route_switch(raw, action))
            case ["follow", raw, action]:
                return await only("POST", lambda: self.route_follow(raw, action))
        return detail(404, "Not Found")

    async def route_page(self) -> Reply:
        self.viewed = time.monotonic()
        return Reply(200, [("Content-Type", "text/html; charset=utf-8")], self.page().encode())

    async def route_status(self) -> Reply:
        # Asking counts as looking at the page, so the boards keep being
        # probed every 30 s while something (a dashboard) polls this.
        self.viewed = time.monotonic()
        return json_reply(200, self.status())

    async def route_add(self, body: bytes) -> Reply:
        form = check_form(body)
        if isinstance(form, Reply):
            return form
        local, target = form
        return await self.add(local, target)

    async def route_update(self, raw: str, body: bytes) -> Reply:
        old = parse_int(raw)
        if old is None:
            return invalid("path", "local_port", raw)
        form = check_form(body)
        if isinstance(form, Reply):
            return form
        local, target = form
        return await self.update(old, local, target)

    async def route_delete(self, raw: str) -> Reply:
        local = parse_int(raw)
        if local is None:
            return invalid("path", "local_port", raw)
        return await self.delete(local)

    def lookup(self, raw: str, action: str, allowed) -> tuple[int, Target] | Reply:
        local = parse_int(raw)
        if local is None:
            return invalid("path", "local_port", raw)
        if action not in allowed:
            return json_reply(200, {"ok": False, "status": "bad_request",
                                    "detail": f"Unknown action {action!r}"})
        target = self.maps.get(local)
        if target is None:
            return json_reply(200, {"ok": False, "status": "no_mapping",
                                    "detail": f"No mapping for port {local}"})
        return local, target

    # Both command routes talk to the board directly rather than looping
    # through the proxy's own listener: the listener is for the app, and
    # going through it would make a proxy fault look like a dead board.

    async def route_switch(self, raw: str, action: str) -> Reply:
        found = self.lookup(raw, action, COMMANDS)
        if isinstance(found, Reply):
            return found
        _, target = found
        what = f"{VERBS[action]} {target.label}"
        log.info(f"Sending {VERBS[action]} to {target.label}")
        result = await self.command(target, action)
        if result is None:
            log.info(f"{what} -> crashed (500)")
            return Reply(500, [("Content-Type", "text/plain; charset=utf-8")], b"Internal Server Error")
        log.info(f"{what} -> {result['status']} ({result['detail']})")
        return json_reply(200, result)

    async def route_follow(self, raw: str, action: str) -> Reply | Stream:
        found = self.lookup(raw, action, COMMANDS + (FORCE_RESTART,))
        if isinstance(found, Reply):
            return found
        _, target = found
        queue: asyncio.Queue = asyncio.Queue()
        # its own task: a client that goes away mid-command does not stop it,
        # so a force restart's turn on is still sent
        self.spawn(self.follow(queue, target, action))
        return Stream(200, [("Content-Type", "application/x-ndjson"), ("Cache-Control", "no-store")], queue)

    async def http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
                lines = head.decode("latin-1").split("\r\n")
                method, target, _version = lines[0].split(" ", 2)
                headers = {}
                for h in lines[1:]:
                    if ":" in h:
                        k, v = h.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                length = int(headers.get("content-length") or 0)
                if not 0 <= length <= 65536:
                    raise ValueError("body too large")
                body = await asyncio.wait_for(reader.readexactly(length), 30) if length else b""
            except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                await self.send(writer, Reply(400, [("Content-Type", "text/plain")], b"Bad Request"))
                return
            segs = target.split("?", 1)[0].split("/")[1:]
            try:
                reply = await self.route(method, segs, body)
            except Exception:  # noqa: BLE001
                log.exception(f"{method} {target} failed")
                reply = Reply(500, [("Content-Type", "text/plain; charset=utf-8")], b"Internal Server Error")
            await self.send(writer, reply)
        except (OSError, RuntimeError):
            pass
        finally:
            await _close(writer)

    @staticmethod
    async def send(writer: asyncio.StreamWriter, reply: Reply | Stream) -> None:
        phrase = http.HTTPStatus(reply.status).phrase
        head = [f"HTTP/1.1 {reply.status} {phrase}", *(f"{k}: {v}" for k, v in reply.headers)]
        if isinstance(reply, Reply):
            head.append(f"Content-Length: {len(reply.body)}")
        else:
            head.append("Transfer-Encoding: chunked")
        head.append("Connection: close")
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode())
        if isinstance(reply, Reply):
            writer.write(reply.body)
            await writer.drain()
            return
        await writer.drain()
        while (line := await reply.queue.get()) is not None:
            data = line.encode()
            writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    # ---------- following boards by name ----------
    #
    # decide() above decides; this listens for announcements, keeps what it
    # learned in boards.json, and moves mappings the way a page edit does:
    # stop the listeners, save the moved mappings, start them again.

    async def announcements(self) -> None:
        owners_file = self.cfg.state_dir / "boards.json"
        try:
            self.owners = read_owners(owners_file.read_text())
        except OSError:
            self.owners = {}
        self.heard = {}
        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Announcements(queue), local_addr=(self.cfg.beacon_bind, self.cfg.beacon_port)
            )
        except OSError as e:
            log.info(f"Not following boards by name: cannot listen on UDP {self.cfg.beacon_port} - {e}")
            return
        log.info(f"Listening for board announcements on UDP {self.cfg.beacon_port}")
        try:
            # one at a time, so a move finishes before the next announcement
            # is weighed
            while True:
                data, ip = await queue.get()
                name = board_name(data)
                if name is None or not on_lan(ip, self.cfg.lan_prefixes):
                    continue
                try:
                    await self.announced(owners_file, name, ip)
                except Exception:  # noqa: BLE001
                    log.exception(f"Handling an announcement of {name!r} from {ip} failed")
        finally:
            transport.close()

    def save_owners(self, owners_file: Path) -> None:
        try:
            write_file(owners_file, owners_text(self.owners))
        except OSError as e:
            log.info(f"Failed to save board names to {owners_file}: {e}")

    async def announced(self, owners_file: Path, name: str, ip: str) -> None:
        now = time.monotonic()
        fresh = (name, ip) not in self.heard
        act = decide(self.owners, self.heard, self.maps, name, ip, now, self.cfg.quiet_after)
        self.heard[(name, ip)] = now
        if act.kind == "adopt":
            self.owners[name] = ip
            self.save_owners(owners_file)
            log.info(f"Board {name!r} announces from {ip}; its mappings now follow it by name")
        elif act.kind == "twin":
            if fresh:
                log.info(
                    f"Board {name!r} announces from both {act.other} and {ip}; not moving anything "
                    f"until {act.other} goes quiet - give each board its own BOARD_NAME"
                )
        elif act.kind == "moved":
            self.owners[name] = ip
            self.save_owners(owners_file)
            await self.move(name, act.other, ip)

    async def move(self, name: str, old: str, new: str) -> None:
        """Point every mapping at old to new instead, restarting their listeners."""
        async with self.edit:
            moving = [local for local, t in self.maps.items() if t.ip == old]
            for local in moving:
                self.unlisten(local)
            self.maps = move_maps(self.maps, old, new)
            self.save_mappings()
            names = ", ".join(f"{self.maps[local].label} on :{local}" for local in moving)
            log.info(f"Board {name!r} moved from {old} to {new}; following it: {names}")
            for local in moving:
                await self.listen(local, self.maps[local])

    # ---------- startup ----------

    async def run(self) -> None:
        self.page_tpl = (self.cfg.templates / "page.html").read_text()
        self.row_tpl = (self.cfg.templates / "row.html").read_text()
        self.maps = self.load_mappings()
        log.info(f"Loaded {len(self.maps)} mappings from {self.mappings_file}")
        self.start = time.monotonic()
        for local, target in list(self.maps.items()):
            await self.listen(local, target)
        self.spawn(self.probe_forever())
        if self.cfg.beacon_port:
            self.spawn(self.announcements())
        web = await asyncio.start_server(self.http, self.cfg.bind, self.cfg.web_port)
        log.info(f"Status page on http://{self.cfg.bind}:{self.cfg.web_port}")
        async with web:
            await web.serve_forever()


# ==================== replies ====================


@dataclass
class Reply:
    status: int
    headers: list[tuple[str, str]]
    body: bytes


@dataclass
class Stream:
    status: int
    headers: list[tuple[str, str]]
    queue: asyncio.Queue


async def _ready(reply):
    return reply


def json_reply(status: int, value) -> Reply:
    return Reply(status, [("Content-Type", "application/json")], compact(value).encode())


def detail(status: int, text: str) -> Reply:
    return json_reply(status, {"detail": text})


def error_page(status: int, text: str) -> Reply:
    body = f'<html><body><h1>Error</h1><p>{html.escape(text)}</p><a href="/">Go back</a></body></html>'
    return Reply(status, [("Content-Type", "text/html; charset=utf-8")], body.encode())


def invalid(place: str, name: str, raw: str | None, kind: str = "int") -> Reply:
    """A 422 in FastAPI's shape, for a field that is missing or not a port."""
    if raw is None:
        err = {"type": "missing", "loc": [place, name], "msg": "Field required", "input": None}
    elif kind == "int":
        err = {"type": "int_parsing", "loc": [place, name],
               "msg": "Input should be a valid integer, unable to parse string as an integer",
               "input": raw}
    else:
        err = {"type": "port_range", "loc": [place, name],
               "msg": "Input should be a port number from 1 to 65535", "input": raw}
    return json_reply(422, {"detail": [err]})


def check_form(body: bytes) -> tuple[int, Target] | Reply:
    """A mapping form's fields, or the reply that refuses it. Empty counts as
    missing."""
    fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)

    def get(name: str) -> str | None:
        v = fields.get(name, [""])[0]
        return v if v else None

    def port(name: str) -> int | Reply:
        raw = get(name)
        if raw is None:
            return invalid("body", name, None)
        n = parse_int(raw)
        if n is None:
            return invalid("body", name, raw)
        if not 1 <= n <= 65535:
            return invalid("body", name, raw, "range")
        return n

    local = port("local_port")
    if isinstance(local, Reply):
        return local
    ip = get("target_ip")
    if ip is None:
        return invalid("body", "target_ip", None)
    tport = port("target_port")
    if isinstance(tport, Reply):
        return tport
    return local, Target(ip.strip(), tport, fields.get("name", [""])[0].strip())


# ==================== main ====================


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Forward pc_switch relay ports and serve a status page.")
    ap.add_argument("-c", "--config", default=os.environ.get("PC_SWITCH_PROXY_CONFIG"),
                    help="TOML or JSON config file (default: $PC_SWITCH_PROXY_CONFIG)")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_Formatter(cfg.time_zone))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        asyncio.run(Proxy(cfg).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
