"""Test-only AS monitor terminal peer (telnet-like), modelled on what robot 1 (F controller) answered live:

    << IAC bytes + " Connecting to Kawasaki F Controller \r\n \r\nlogin: "
    >> as
    << 'This is AS monitor terminal "AUX3" \r\n>'
    >> TYPE SIG(n)      << 'TYPE SIG(n) \r\n 0 \r\n>'       (0 = off, -1 = on; echo first)
    >> TYPE BITS(lo,k)  << 'TYPE BITS(lo,k) \r\n 10 \r\n>'  (bit i = SIG(lo+i))
    >> SIGNAL n / -n    << 'SIGNAL n \r\n>'  for outputs 1-960 / internals 2001+
    >> SIGNAL 1001      << 'SIGNAL 1001 \r\n(E1078)Illegal signal number. \r\n>'
    >> STATUS           << 'Robot status:' + mode / motor / 'Stepper status: Program running.' (format seen live)
    >> EXECUTE p,n      starts a simulated program run of program_run_s (REPEAT + motor ON + idle only;
                        the error texts here are stand-ins, the real codes were not observed)
    >> HOLD             stops the simulated program

Not part of the application.
"""
from __future__ import annotations

import re
import socket
import threading
import time


class FakeAsTerminal:
    def __init__(self, on_at_start: set[int] | None = None):
        self.signals: dict[int, bool] = {n: True for n in (on_at_start or set())}
        self.history: list[tuple[float, str]] = []    # (time received, command)
        self.lock = threading.Lock()
        self.reply_delay_s = 0.0
        self.refuse: set[int] = set()                  # signals that answer with an AS error
        self.held: set[int] = set()                    # accepted but not changed (a running program owns them)
        self.mode = "REPEAT"
        self.motor_on = True
        self.program_run_s = 0.5                       # how long an EXECUTEd program runs
        self.running_program: str | None = None
        self.program_until = 0.0
        self.programs = {"expo"}
        # robot cycle: (start output, busy signal, run s): start output ON → busy signal ON for run s, then OFF
        self.cycle: tuple[int, int, float] | None = None
        self.cycles = 0
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.port = self._srv.getsockname()[1]
        self._conns: list[socket.socket] = []
        self._running = True
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._running = False
        self.drop_clients()
        try:
            self._srv.close()
        except OSError:
            pass

    def drop_clients(self) -> None:
        for c in list(self._conns):
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass
        self._conns.clear()

    def _run_cycle(self) -> None:
        _, busy, run_s = self.cycle
        self.cycles += 1
        time.sleep(0.05)
        with self.lock:
            self.signals[busy] = True
        time.sleep(run_s)
        with self.lock:
            self.signals[busy] = False

    def sig(self, n: int) -> bool:
        with self.lock:
            return self.signals.get(n, False)

    def writes(self, n: int) -> list[tuple[float, bool]]:
        out = []
        for t, cmd in self.history:
            m = re.fullmatch(r"SIGNAL (-?\d+)", cmd)
            if m and abs(int(m.group(1))) == n:
                out.append((t, int(m.group(1)) > 0))
        return out

    def _accept(self) -> None:
        while self._running:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.sendall(b"\xff\xfb\x01\xff\xfb\x03 Connecting to Kawasaki F Controller \r\n \r\nlogin: ")
            buf = b""
            logged_in = False
            while True:
                data = conn.recv(1024)
                if not data:
                    return
                buf += data
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    cmd = line.decode("ascii", "ignore").strip()
                    if not logged_in:
                        if cmd == "as":
                            logged_in = True
                            conn.sendall(b'as \r\nThis is AS monitor terminal "AUX3" \r\n>')
                        continue
                    self.history.append((time.time(), cmd))
                    if self.reply_delay_s:
                        time.sleep(self.reply_delay_s)
                    conn.sendall((cmd + " \r\n" + self._answer(cmd) + ">").encode("ascii"))
        except OSError:
            return

    def program_running(self) -> bool:
        if self.running_program and time.time() >= self.program_until:
            self.running_program = None
        return self.running_program is not None

    def _status(self) -> str:
        lines = ["Robot status:"]
        if not self.motor_on:
            lines.append("Motor power OFF")
        running = self.program_running()
        lines.append(f"{self.mode} mode" + (" CYCLE START ON " if running else ""))
        if running:
            lines += ["", f" Now moving program = {self.running_program}", " Now moving step    = 1"]
        lines += ["", "Stepper status:   " + ("Program running." if running else "Program is not running.")]
        return "\r\n".join(lines) + "\r\n"

    def _answer(self, cmd: str) -> str:
        if cmd == "STATUS":
            return self._status()
        m = re.fullmatch(r"EXECUTE (\w+),(\d+)", cmd)
        if m:
            if m.group(1) not in self.programs:
                return "(P1001) Program does not exist. \r\n"
            if self.mode != "REPEAT":
                return "(P1002) Cannot execute in TEACH mode. \r\n"
            if not self.motor_on:
                return "(P1003) Motor power is OFF. \r\n"
            if self.program_running():
                return "(P1013) Program is already running. \r\n"
            self.running_program, self.program_until = m.group(1), time.time() + self.program_run_s
            return ""
        if cmd == "HOLD":
            self.running_program = None
            return ""
        m = re.fullmatch(r"TYPE SIG\((\d+)\)", cmd)
        if m:
            return f" {-1 if self.sig(int(m.group(1))) else 0} \r\n"
        m = re.fullmatch(r"TYPE BITS\((\d+),(\d+)\)", cmd)
        if m:
            lo, k = int(m.group(1)), int(m.group(2))
            v = sum(1 << i for i in range(k) if self.sig(lo + i))
            return f" {v} \r\n"
        m = re.fullmatch(r"SIGNAL (-?\d+)", cmd)
        if m:
            n = int(m.group(1))
            a = abs(n)
            if 1001 <= a <= 1960 or a in self.refuse or not (1 <= a <= 960 or 2001 <= a <= 2960):
                return "(E1078)Illegal signal number. \r\n"
            if a in self.held:
                return ""
            with self.lock:
                was = self.signals.get(a, False)
                self.signals[a] = n > 0
            if self.cycle and a == self.cycle[0] and n > 0 and not was and not self.sig(self.cycle[1]):
                threading.Thread(target=self._run_cycle, daemon=True).start()
            return ""
        return "(E0102)Unknown command. \r\n"
