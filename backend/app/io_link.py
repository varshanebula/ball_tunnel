"""IO link to one Kawasaki controller over its AS monitor terminal (telnet, TCP 23).

Ported from the robot GUI tool (`robot GUI/kawasaki_io_app.py`, class KawasakiAS), the method verified
live on robot 1 (RS007L, F controller, 192.168.0.1) on 2026-12-03/04:
  * connect :23 → banner + "login:" → send "as" → 'This is AS monitor terminal "AUXn"' and a ">" prompt
  * TYPE SIG(n)        reads any signal (0 = off, -1 = on)
  * TYPE BITS(lo,k)    reads up to 16 signals in one call (bit i = SIG(lo+i))
  * SIGNAL n / -n      sets outputs 1-960 and internals 2001+; inputs 1001+ are refused (E1078)

  * STATUS             mode (TEACH / REPEAT), "Motor power OFF", "Stepper status: Program running." and
                       "Now moving program = <name>" (seen live on robot 1)

It switches IO and, only when [io_trigger] program is set, starts that one program (EXECUTE name,cycles) and
can HOLD it. It never changes controller settings. EXECUTE needs the controller in REPEAT with motor power
ON; the trigger checks STATUS first and refuses otherwise.

AsTerminal is blocking (plain sockets). IoLink runs it on ONE dedicated worker thread, so every telnet
exchange is serialised and the asyncio loop never blocks; it reconnects with growing delays and reads the
output states back every poll_s.
"""
from __future__ import annotations

import asyncio
import contextlib
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Awaitable, Callable

from .config import IoTriggerSettings
from .events import EventLog

OUT_LO, OUT_HI = 1, 960
IN_LO, IN_HI = 1001, 1960
INT_LO, INT_HI = 2001, 2960


class AsError(Exception):
    """The controller answered with an AS error code, e.g. (E1078)."""


class IoUnavailable(Exception):
    """No live AS terminal session."""


def signal_kind(n: int) -> str:
    if OUT_LO <= n <= OUT_HI:
        return "output"
    if IN_LO <= n <= IN_HI:
        return "input"
    if INT_LO <= n <= INT_HI:
        return "internal"
    return "unknown"


def check_settable(n: int) -> None:
    kind = signal_kind(n)
    if kind == "input":
        raise ValueError(f"signal {n} is an INPUT (read-only; the controller refuses it with E1078)")
    if kind == "unknown":
        raise ValueError(f"signal {n} is out of the settable range (outputs 1-960, internals 2001-2960)")


def strip_telnet(data: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(data):
        if data[i] == 0xFF:          # telnet IAC: skip command + option byte
            i += 3
            continue
        out.append(data[i])
        i += 1
    return out.decode("ascii", "ignore")


def reply_value(command: str, reply: str) -> int | None:
    """The integer the controller printed for `command` (its echo line removed)."""
    lines = [ln.strip() for ln in reply.replace("\r", "\n").split("\n")]
    body = " ".join(ln for ln in lines if ln and ln != ">" and not ln.upper().startswith(command.upper()))
    ints = re.findall(r"-?\d+", body)
    return int(ints[-1]) if ints else None


AS_CODE = re.compile(r"\(([EPW])(\d{4})\)")


def as_error(reply: str) -> str | None:
    """The AS error/warning text in a reply, e.g. '(P1013) Already running', or None."""
    m = AS_CODE.search(reply)
    if not m:
        return None
    return " ".join(reply[m.start():].replace(">", " ").split())[:160]


def parse_status(text: str) -> dict:
    """Robot STATUS reply → {mode, motor_on, running, program, ready, why}. `ready` = EXECUTE may be sent."""
    mode = "REPEAT" if "REPEAT mode" in text else "TEACH" if "TEACH mode" in text else None
    motor_on = "Motor power OFF" not in text
    running = bool(re.search(r"Program running", text)) and "not running" not in text
    m = re.search(r"Now moving program\s*=\s*(\S+)", text)
    program = m.group(1) if m and running else None
    why = None
    if mode != "REPEAT":
        why = f"controller is in {mode or 'an unknown'} mode: switch it to REPEAT"
    elif not motor_on:
        why = "motor power is OFF: switch it ON"
    elif running:
        why = f"program {program or '?'} is already running: stop it on the teach pendant first"
    return {"mode": mode, "motor_on": motor_on, "running": running, "program": program,
            "ready": why is None, "why": why}


class AsTerminal:
    """One blocking AS monitor terminal session."""

    def __init__(self, host: str, port: int = 23, timeout: float = 3.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.name = "?"

    def connect(self) -> str:
        self.sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        text = self._read_until(lambda t: "login" in t.lower() or t.rstrip().endswith(">"), self.timeout)
        if "login" in text.lower():
            self._send("as")
            text = self._read_until(lambda t: t.rstrip().endswith(">"), self.timeout)
        m = re.search(r'terminal\s+"([^"]+)"', text)
        self.name = m.group(1) if m else "?"
        return self.name

    def close(self) -> None:
        s, self.sock = self.sock, None
        if s is not None:
            with contextlib.suppress(OSError):
                s.close()

    def _send(self, text: str) -> float:
        if self.sock is None:
            raise ConnectionError("not connected")
        sent_at = time.time()
        self.sock.sendall(text.encode("ascii") + b"\r\n")
        return sent_at

    def _read_until(self, done: Callable[[str], bool], timeout: float) -> str:
        if self.sock is None:
            raise ConnectionError("not connected")
        end = time.monotonic() + timeout
        buf = b""
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no AS prompt within {timeout:.1f}s")
            self.sock.settimeout(min(0.25, left))
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                raise ConnectionError("closed by the controller")
            buf += chunk
            text = strip_telnet(buf)
            if done(text):
                return text

    def command(self, text: str, timeout: float = 2.0) -> tuple[str, float]:
        """Send one monitor command; returns (reply text, time the line was sent)."""
        sent_at = self._send(text)
        reply = self._read_until(lambda t: t.rstrip().endswith(">"), timeout)
        return reply, sent_at

    def read_signal(self, n: int) -> bool | None:
        reply, _ = self.command(f"TYPE SIG({n})")
        if "(E" in reply:
            return None
        v = reply_value(f"TYPE SIG({n})", reply)
        return None if v is None else v == -1

    def read_block(self, lo: int, count: int) -> dict[int, bool | None]:
        out: dict[int, bool | None] = {}
        done = 0
        while done < count:
            chunk = min(16, count - done)
            start = lo + done
            cmd = f"TYPE BITS({start},{chunk})"
            reply, _ = self.command(cmd)
            v = None if "(E" in reply else reply_value(cmd, reply)
            for i in range(chunk):
                out[start + i] = None if v is None else bool((v >> i) & 1)
            done += chunk
        return out

    def status(self) -> str:
        reply, _ = self.command("STATUS", timeout=3.0)
        return reply

    def execute(self, program: str, cycles: int) -> float:
        """EXECUTE program,cycles. Answers a Yes/No confirmation with Yes. Raises AsError on an AS error."""
        sent_at = self._send(f"EXECUTE {program},{cycles}")
        done = lambda t: t.rstrip().endswith(">") or "Yes:1" in t or "(Yes" in t   # noqa: E731
        reply = self._read_until(done, 4.0)
        if ("Yes:1" in reply or "(Yes" in reply) and not reply.rstrip().endswith(">"):
            self._send("1")
            reply += self._read_until(lambda t: t.rstrip().endswith(">"), 4.0)
        err = as_error(reply)
        if err:
            raise AsError(err)
        return sent_at

    def hold(self) -> None:
        reply, _ = self.command("HOLD", timeout=3.0)
        err = as_error(reply)
        if err:
            raise AsError(err)

    def set_signal(self, n: int, on: bool) -> float:
        """SIGNAL n / SIGNAL -n. Returns the time the line was sent. Raises AsError on an AS error reply."""
        check_settable(n)
        reply, sent_at = self.command(f"SIGNAL {n if on else -n}")
        if "(E" in reply:
            raise AsError(" ".join(reply.split())[:120])
        return sent_at


TerminalFactory = Callable[[str, int, float], AsTerminal]
ConnectedHook = Callable[[], Awaitable[None]]
InputHook = Callable[[int, bool, float], Awaitable[None]]   # (input, new state, estimated change time)


class IoLink:
    """Keeps one AS terminal session open, reads output states back, switches outputs on request."""

    def __init__(self, settings: IoTriggerSettings, log: EventLog, on_change: Callable[[], None] = lambda: None,
                 terminal_factory: TerminalFactory = AsTerminal):
        self.settings = settings
        self.log = log
        self.on_change = on_change
        self.factory = terminal_factory
        self.robot = settings.robot
        self.endpoint = f"{settings.host}:{settings.port}"
        self._exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="as-io")
        self._task: asyncio.Task | None = None
        self._term: AsTerminal | None = None
        self.state = "DISCONNECTED"          # DISCONNECTED | CONNECTING | CONNECTED
        self.detail = "not started"
        self.terminal: str | None = None
        self.connected_since: float | None = None
        self.last_poll_at: float | None = None
        self.outputs: dict[int, bool | None] = {}
        self.hold_polling = False            # set by the trigger show so a poll never delays a timed write
        self.writes = 0
        self.robot_status: dict | None = None    # parse_status() of the last STATUS read (program mode only)
        self.inputs: dict[int, bool | None] = {}  # robot inputs 1001-1016 (only when [io_trigger] input is set)
        self.inputs_at: float | None = None      # when the last input read was sent
        self._edges_ok = {"out": False, "in": False}   # False until a fresh baseline read (connect / after a show)
        self.outputs_at: float | None = None     # when the last output read was sent
        self._input_hooks: list[InputHook] = []
        self.status_at: float | None = None
        self._connected_hooks: list[ConnectedHook] = []

    @property
    def connected(self) -> bool:
        return self.state == "CONNECTED" and self._term is not None

    def add_connected_hook(self, hook: ConnectedHook) -> None:
        self._connected_hooks.append(hook)

    def add_input_hook(self, hook: InputHook) -> None:
        self._input_hooks.append(hook)

    async def _call(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._exec, fn, *args)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="as-io-link")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        term, self._term = self._term, None
        if term:
            with contextlib.suppress(Exception):
                await self._call(term.close)
        self._exec.shutdown(wait=False)
        self.state, self.detail = "DISCONNECTED", "stopped"

    def _drop(self, reason: str) -> None:
        term, self._term = self._term, None
        if term:
            with contextlib.suppress(RuntimeError):   # executor already shut down
                self._exec.submit(term.close)
        was = self.state == "CONNECTED"
        self.state, self.detail = "DISCONNECTED", reason
        self.terminal = None
        self.connected_since = None
        self.outputs = {}
        self.robot_status = None
        self.inputs = {}
        self.inputs_at = None
        self.outputs_at = None
        self._edges_ok = {"out": False, "in": False}
        if was:
            self.log.add("io", f"AS terminal link to {self.endpoint} lost: {reason}", robot=self.robot, level="warn")
        self.on_change()

    async def _run(self) -> None:
        s = self.settings
        delay = s.reconnect_min_s
        last_fail = None
        while True:
            try:
                self.state, self.detail = "CONNECTING", f"connecting to {self.endpoint}"
                self.on_change()
                term = self.factory(s.host, s.port, s.connect_timeout_s)
                name = await self._call(term.connect)
                self._term = term
                self.state, self.terminal, self.connected_since = "CONNECTED", name, time.time()
                self.detail = f'AS monitor terminal "{name}"'
                self.log.add("io", f'AS terminal link to {self.endpoint} up (terminal "{name}")', robot=self.robot)
                delay, last_fail = s.reconnect_min_s, None
                # the block holding the trigger signal ([io_trigger] input) is read every input_poll_s, as fast
                # as the terminal answers, so a short pulse is not missed; the other block every poll_s
                watch_in = 1001 <= s.input <= 1960
                watch_out = bool(s.input) and not watch_in        # outputs 1-960 / internals 2001+
                self._edges_ok = {"out": False, "in": False}
                await self._poll()
                last_out = last_in = time.time()
                if s.input:
                    await self._poll_inputs()
                if s.program:
                    await self.status()
                for hook in self._connected_hooks:
                    await hook()
                tick = min(s.poll_s, s.input_poll_s) if s.input else s.poll_s
                while True:
                    await asyncio.sleep(tick)
                    if self.hold_polling:          # a show is timing its writes: no reads in between
                        self._edges_ok = {"out": False, "in": False}   # re-baseline afterwards
                        continue
                    if s.input and (watch_in or time.time() - last_in >= s.poll_s):
                        await self._poll_inputs()
                        last_in = time.time()
                    if watch_out or time.time() - last_out >= s.poll_s:
                        await self._poll()
                        last_out = time.time()
                    if s.program and time.time() - (self.status_at or 0) >= s.status_poll_s:
                        await self.status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any failure: drop the session and reconnect
                reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                if self.state == "CONNECTED" or reason != last_fail:
                    if self.state != "CONNECTED":
                        self.log.add("io", f"AS terminal {self.endpoint} not reachable: {reason} (retrying)",
                                     robot=self.robot, level="warn")
                    last_fail = reason
                self._drop(reason)
                await asyncio.sleep(delay)
                delay = min(delay * 2, s.reconnect_max_s)

    def _read_states(self) -> dict[int, bool | None]:
        term = self._term
        if term is None:
            raise ConnectionError("not connected")
        states = term.read_block(1, 16)
        for n in (self.settings.output, self.settings.input):
            if n and not 1001 <= n <= 1960 and n not in states:     # outside 1-16 (or an internal signal)
                states[n] = term.read_signal(n)
        return states

    def _read_inputs(self) -> tuple[dict[int, bool | None], float]:
        term = self._term
        if term is None:
            raise ConnectionError("not connected")
        sent = time.time()
        return term.read_block(1001, 16), sent

    async def _edges(self, block: str, old: dict, new: dict, prev_at: float | None, sent: float) -> None:
        """Pass every OFF→ON / ON→OFF change since the previous read to the signal hooks (after a baseline)."""
        edges_ok, self._edges_ok[block] = self._edges_ok[block], True
        if not edges_ok:
            return
        changed = {n: v for n, v in new.items() if v is not None and old.get(n) is not None and old.get(n) != v}
        at = (prev_at + sent) / 2 if prev_at else sent     # the change happened between the two reads
        for n, v in changed.items():
            for hook in self._input_hooks:
                await hook(n, v, at)

    async def _poll_inputs(self) -> None:
        """Read inputs 1001-1016 (plus the trigger input if outside that range)."""
        prev_at = self.inputs_at
        states, sent = await self._call(self._read_inputs)
        n = self.settings.input
        if 1001 <= n <= 1960 and n not in states:
            states[n] = await self._call(lambda: self._term.read_signal(n))
        old, self.inputs, self.inputs_at = self.inputs, states, sent
        if states != old:
            self.on_change()
        await self._edges("in", old, states, prev_at, sent)

    async def _poll(self) -> None:
        """Read outputs 1-16 (plus the trigger output / internal signal if outside that range)."""
        prev_at = self.outputs_at
        sent = time.time()
        states = await self._call(self._read_states)
        self.last_poll_at = time.time()
        old, self.outputs_at = self.outputs, sent
        if states != old:
            self.outputs = states
            self.on_change()
        await self._edges("out", old, states, prev_at, sent)

    def signal(self, n: int) -> bool | None:
        """Last read state of any polled signal (output, input or internal)."""
        return (self.inputs if 1001 <= n <= 1960 else self.outputs).get(n)

    def _write(self, n: int, on: bool) -> tuple[float, bool | None, float]:
        term = self._term
        if term is None:
            raise ConnectionError("not connected")
        sent_at = term.set_signal(n, on)
        readback = term.read_signal(n)
        return sent_at, readback, time.time()

    async def set_output(self, n: int, on: bool) -> dict:
        """Switch signal n; returns {sent_at, readback, confirmed_at}. Raises IoUnavailable / AsError / ValueError."""
        check_settable(n)
        if not self.connected:
            raise IoUnavailable(f"no AS terminal link to {self.endpoint}")
        try:
            sent_at, readback, confirmed_at = await self._call(self._write, n, on)
        except (AsError, ValueError):
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure: drop and let _run reconnect
            self._drop(f"{type(exc).__name__}: {exc}")
            raise IoUnavailable(f"write to {self.endpoint} failed: {exc}") from exc
        self.writes += 1
        self.outputs = {**self.outputs, n: readback}
        self.on_change()
        return {"sent_at": sent_at, "readback": readback, "confirmed_at": confirmed_at}

    async def _session(self, fn, *args):
        """Run fn(term, *args) on the worker; transport failures drop the link (it reconnects)."""
        if not self.connected:
            raise IoUnavailable(f"no AS terminal link to {self.endpoint}")

        def job():
            term = self._term
            if term is None:
                raise ConnectionError("not connected")
            return fn(term, *args)
        try:
            return await self._call(job)
        except (AsError, ValueError):
            raise
        except Exception as exc:  # noqa: BLE001
            self._drop(f"{type(exc).__name__}: {exc}")
            raise IoUnavailable(f"{self.endpoint}: {exc}") from exc

    async def status(self) -> dict:
        """Read and parse the robot STATUS (mode, motor power, running program)."""
        st = parse_status(await self._session(lambda t: t.status()))
        self.status_at = time.time()
        if st != self.robot_status:
            self.robot_status = st
            self.on_change()
        return st

    async def execute(self, program: str, cycles: int) -> float:
        """EXECUTE program,cycles; returns the time it was sent."""
        return await self._session(lambda t: t.execute(program, cycles))

    async def hold(self) -> None:
        await self._session(lambda t: t.hold())

    def snapshot(self) -> dict:
        return {
            "state": self.state, "detail": self.detail, "endpoint": self.endpoint, "terminal": self.terminal,
            "connected_since": self.connected_since, "last_poll_at": self.last_poll_at, "writes": self.writes,
            "outputs": {str(k): v for k, v in sorted(self.outputs.items())},
            "robot_status": self.robot_status, "status_at": self.status_at,
            "inputs": {str(k): v for k, v in sorted(self.inputs.items())}, "inputs_at": self.inputs_at,
        }
