#!/usr/bin/env python3
"""Black-box connection-fault tests for a PlayTak game server.

Speaks only the public WebSocket protocol, so the same script runs against the
Java server, the Go server, or anything else. Python 3.9+, no dependencies.
Uses guest logins only, so no accounts need to be set up.

    python3 connection_faults.py                          # localhost:9999
    python3 connection_faults.py --addr localhost:9999 silent-drop

Scenarios (all by default; about 4 minutes):

  silent-drop  A player's network dies without closing the socket, and they
               play a move. Reports whether the move survives, how long the
               server takes to notice, and whether resending it would work.
  slow-ping    Clients whose PINGs arrive a little over 60s apart, as in a
               browser tab whose timers are throttled to once a minute.
  stalled-peer One client stops reading. Checks whether OTHER players are
               affected, and whether a player who logs in again meanwhile can
               still be reached afterwards.

stalled-peer can hang a vulnerable server for everybody, so the script refuses
to run against anything but this machine.

Exit status: 0 if every check passed, 1 if any failed, 2 on a setup error.
"""
import argparse
import base64
import os
import random
import re
import socket
import string
import struct
import sys
import threading
import time

LOCAL = {"localhost", "127.0.0.1", "::1"}


class Client:
    """A minimal WebSocket client which timestamps every line it receives."""

    def __init__(self, addr, rcvbuf=None):
        self.sock = socket.socket()
        if rcvbuf:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self.sock.settimeout(10)
        self.sock.connect(addr)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET /ws HTTP/1.1\r\nHost: {addr[0]}:{addr[1]}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: binary\r\n\r\n").encode())
        self.file = self.sock.makefile("rb")
        if b" 101 " not in self.file.readline():
            raise RuntimeError("WebSocket upgrade refused")
        while self.file.readline() not in (b"\r\n", b""):
            pass
        self.sock.settimeout(None)
        self.lines = []  # (time, text)
        self.closed_at = None
        self.cond = threading.Condition()
        self.reading = threading.Event()
        self.reading.set()
        self.name = None
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while True:
                self.reading.wait()
                b0, b1 = self.file.read(2)
                n = b1 & 127
                if n == 126:
                    n = struct.unpack(">H", self.file.read(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", self.file.read(8))[0]
                data = self.file.read(n)
                if b0 & 15 == 8:
                    break
                if b0 & 15 == 9:
                    self._frame(data, 10)
                    continue
                with self.cond:
                    for line in data.decode("latin-1").splitlines():
                        self.lines.append((time.time(), line))
                    self.cond.notify_all()
        except (OSError, ValueError):
            pass
        with self.cond:
            self.closed_at = time.time()
            self.cond.notify_all()

    def _frame(self, data, opcode=2):
        mask = os.urandom(4)
        head = bytes([128 | opcode])
        head += bytes([128 | len(data)]) if len(data) < 126 else struct.pack(">BH", 254, len(data))
        self.sock.sendall(head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(data)))

    def send(self, line):
        self._frame((line + "\n").encode())

    def wait(self, pattern, timeout=5, since=0):
        """Return (time, match) for the first line from index `since` on, or None."""
        deadline = time.time() + timeout
        i = since
        with self.cond:
            while True:
                while i < len(self.lines):
                    m = re.search(pattern, self.lines[i][1])
                    if m:
                        return self.lines[i][0], m
                    i += 1
                left = deadline - time.time()
                if left <= 0 or self.closed_at:
                    return None
                self.cond.wait(left)

    def need(self, pattern, timeout=5, since=0):
        found = self.wait(pattern, timeout, since)
        if not found:
            raise RuntimeError(f"setup: never received /{pattern}/; last lines: {[l for _, l in self.lines[-4:]]}")
        return found[1]

    def login(self, token=None, wait=True):
        self.need("^Login or Register")
        self.send("Protocol 2")
        self.send(f"Login Guest {token or new_token()}")
        if wait:
            self.name = self.need(r"^Welcome (\w+)!").group(1)
        return self

    def ping_every(self, seconds):
        def loop():
            while not self.closed_at:
                time.sleep(seconds)
                try:
                    self.send("PING")
                except OSError:
                    return
        threading.Thread(target=loop, daemon=True).start()

    def reset(self):
        """Drop the connection at once with a TCP reset, discarding unread data."""
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.file.close()  # holds its own reference to the socket
        self.sock.close()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Proxy:
    """TCP relay. After freeze(), nothing gets through in either direction, not
    even a close: what a lost Wi-Fi link or dropped NAT entry looks like."""

    def __init__(self, target):
        self.target = target
        self.frozen = threading.Event()
        self.socks = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addr = self.listener.getsockname()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        near, _ = self.listener.accept()
        far = socket.create_connection(self.target)
        self.socks += [near, far]
        for a, b in ((near, far), (far, near)):
            threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    def _pump(self, src, dst):
        try:
            while True:
                data = src.recv(65536)
                if self.frozen.is_set():
                    return
                if not data:
                    dst.shutdown(socket.SHUT_WR)
                    return
                dst.sendall(data)
        except OSError:
            pass

    def freeze(self):
        self.frozen.set()


def new_token():
    return "".join(random.choices(string.ascii_lowercase, k=20))


failures = []


def check(ok, text):
    print(f"  {'PASS' if ok else 'FAIL'}  {text}", flush=True)
    if not ok:
        failures.append(text)


def info(text):
    print(f"        {text}", flush=True)


def silent_drop(addr):
    proxy = Proxy(addr)
    token = new_token()
    a = Client(proxy.addr).login(token)
    b = Client(addr).login()
    a.ping_every(10)  # what playtak-ui does
    b.ping_every(10)
    a.send("Seek 5 600 0 W 0 21 1 1 0 ")
    seek = b.need(rf"^Seek new (\d+) {a.name} ").group(1)
    b.send(f"Accept {seek}")
    game = a.need(r"^Game Start (\d+) ").group(1)
    b.need(rf"^Game Start {game} ")
    a.send(f"Game#{game} P A1")
    b.need(rf"^Game#{game} P A1")
    b.send(f"Game#{game} P E5")
    a.need(rf"^Game#{game} P E5")
    time.sleep(0.5)

    proxy.freeze()
    dropped = time.time()
    seen_a, seen_b = len(a.lines), len(b.lines)
    a.send(f"Game#{game} P C3")  # succeeds locally: the socket still looks open
    info("network frozen; player's client sent P C3 without any error")
    told = b.wait(r"has disconnected", 100, seen_b)
    delay = told[0] - dropped if told else None
    check(delay is not None and delay < 30,
          "server notices the dead connection within 30s "
          + (f"(opponent told after {delay:.0f}s)" if delay else "(not within 100s)"))
    info(f"player's own socket {'closed' if a.closed_at else 'still looks open'}, "
         f"{len(a.lines) - seen_a} lines received since the drop")

    a2 = Client(addr).login(token, wait=False)
    a2.need(r"Your game is resumed", 10)
    a2.ping_every(10)
    time.sleep(0.5)
    replay = [l for _, l in a2.lines]
    clock = [re.match(rf"Game#{game} Timems (\d+) (\d+)", l) for l in replay]
    white_ms = [int(m.group(1)) for m in clock if m][-1]
    check(f"Game#{game} P C3" in " ".join(replay), "move sent into the dead connection survives reconnecting")
    info(f"player was charged {600 - white_ms / 1000:.0f}s of clock")

    a2.send(f"Game#{game} P C3")
    check(b.wait(rf"^Game#{game} P C3", 5, seen_b) is not None, "resending the lost move after reconnecting works")
    b.send(f"Game#{game} P D4")
    check(a2.wait(rf"^Game#{game} P D4", 5) is not None, "opponent's next move reaches the new connection")
    a2.send(f"Game#{game} Resign")
    time.sleep(0.5)
    for c in (a, a2, b):
        c.close()


def slow_ping(addr):
    groups = {10: 5, 45: 5, 60.5: 60}
    clients = {}
    for period, count in groups.items():
        clients[period] = []
        for _ in range(count):
            c = Client(addr).login()
            clients[period].append(c)
            # Spread phases out relative to any periodic sweep in the server.
            threading.Timer(random.uniform(0, 30), lambda c=c, p=period: (c.send("PING"), c.ping_every(p))).start()
    time.sleep(30 + 60.5 + 5)  # every client gets at least one full gap
    for period, cs in clients.items():
        dropped = sum(1 for c in cs if c.closed_at)
        check(dropped == 0, f"PING every {period}s: {dropped} of {len(cs)} connections dropped")
        for c in cs:
            c.close()


def stalled_peer(addr):
    # Give List something to say, then have one client ask for it repeatedly
    # without reading the answers, until the server's writes to it back up.
    seekers = [Client(addr).login() for _ in range(20)]
    for c in seekers:
        c.send("Seek 5 600 0 A 0 21 1 1 0 ")
        c.ping_every(10)
    other = Client(addr).login()
    other.ping_every(10)
    token = new_token()
    a1 = Client(addr).login(token)
    time.sleep(1)

    stalled = Client(addr, rcvbuf=4096).login()
    stalled.reading.clear()
    stalled.sock.settimeout(3)
    try:
        for _ in range(20000):
            stalled.send("List")
    except OSError:
        pass
    time.sleep(1)

    seen = len(other.lines)
    other.send("Seek 5 600 0 A 0 21 1 1 0 ")
    check(other.wait(rf"^Seek new \d+ {other.name} ", 5, seen) is not None,
          "another player can still post a seek while one client is stalled")

    # Same account logs in again while its old session's cleanup is held up.
    a2 = Client(addr).login(token, wait=False)
    time.sleep(3)
    stalled.reset()  # stall ends; everything held up now completes
    logged_in = a2.wait(rf"^Welcome {a1.name}!", 10)
    check(logged_in is not None, "the second login completes")
    time.sleep(2)
    seen = len(a2.lines)
    a2.send("PING")
    check(a2.wait("^OK", 5, seen) is not None, "the new connection answers PING")
    seen = len(a2.lines)
    other.send(f"Tell {a1.name} hello")
    confirmed = other.wait(r"^Told ", 5)
    check(a2.wait(r"^Tell .*hello", 5, seen) is not None,
          "messages for the player reach their new connection"
          + (" (sender WAS told it was delivered)" if confirmed else ""))
    for c in seekers + [other, a1, a2]:
        c.close()


SCENARIOS = {"silent-drop": silent_drop, "slow-ping": slow_ping, "stalled-peer": stalled_peer}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenario", nargs="*", help=f"any of: {', '.join(SCENARIOS)}")
    p.add_argument("--addr", default="localhost:9999", help="WebSocket host:port (default %(default)s)")
    args = p.parse_args()
    unknown = set(args.scenario) - set(SCENARIOS)
    if unknown:
        p.error(f"unknown scenario: {', '.join(unknown)}")
    host, _, port = args.addr.rpartition(":")
    if host.strip("[]") not in LOCAL:
        p.error("only a server on this machine may be tested")
    for name in args.scenario or SCENARIOS:
        print(f"\n{name}", flush=True)
        try:
            SCENARIOS[name]((host.strip("[]"), int(port)))
        except (RuntimeError, OSError) as e:
            print(f"  ERROR {e}")
            sys.exit(2)
    print(f"\n{len(failures)} check(s) failed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
