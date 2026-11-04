#!/usr/bin/env python3
"""Blank the X displays until a keyboard key.

Pointer motion does not bring the panels back: physical pointer devices are
disabled, and DPMS off is held until a real key arrives. Mouse buttons on the
G502 and the Keychron's mouse interface are not treated as that key.

  blank-displays.py              blank until a key
  blank-displays.py --for 2      blank, then restore even with no key
  blank-displays.py listen       local + LAN "blank" line, and WoL resume
  blank-displays.py signal       ask a running listener to blank

Listen binds 127.0.0.1 and HOST_LAN_IP (BLANK_LISTEN_PORT, default 7423).
After resume, it blanks only when a NIC wakeup count increased (Wake-on-LAN),
not when a USB keyboard woke the machine.
"""

from __future__ import annotations

import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

DISPLAY = os.environ.setdefault("DISPLAY", ":0")
if "XAUTHORITY" not in os.environ:
    auth = Path.home() / ".Xauthority"
    if auth.exists():
        os.environ["XAUTHORITY"] = str(auth)

PORT = int(os.environ.get("BLANK_LISTEN_PORT", "7423"))
LAN_IP = os.environ.get("HOST_LAN_IP", "").strip()

POINTER_RE = re.compile(r"id=(\d+)\s+\[slave\s+pointer")
KEYBOARD_RE = re.compile(r"id=(\d+)\s+\[slave\s+keyboard")
SKIP_KEY_RE = re.compile(
    r"xtest|consumer control|system control|power button|video bus|led controller|g502|mouse",
    re.IGNORECASE,
)


def run(args: list[str], timeout: float = 5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
        env=os.environ.copy(),
    )


def xinput_lines() -> list[str]:
    result = run(["xinput", "list"])
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "xinput list failed")
    return result.stdout.splitlines()


def pointer_ids() -> list[str]:
    ids = []
    for line in xinput_lines():
        match = POINTER_RE.search(line)
        if match and "XTEST" not in line:
            ids.append(match.group(1))
    return ids


def keyboard_ids() -> set[str]:
    ids = set()
    for line in xinput_lines():
        match = KEYBOARD_RE.search(line)
        if match and not SKIP_KEY_RE.search(line):
            ids.add(match.group(1))
    return ids


def set_pointers(ids: list[str], enabled: bool) -> None:
    verb = "enable" if enabled else "disable"
    for device in ids:
        run(["xinput", verb, device])


def dpms(state: str) -> None:
    run(["xset", "dpms", "force", state])


def hold_off(stop: threading.Event) -> None:
    while not stop.is_set():
        dpms("off")
        stop.wait(0.25)


def wait_for_key(allow: set[str], stop: threading.Event) -> str:
    """Return 'key', 'timeout', or 'closed'."""
    proc = subprocess.Popen(
        ["stdbuf", "-oL", "xinput", "test-xi2", "--root"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env=os.environ.copy(),
    )

    def stop_proc() -> None:
        stop.wait()
        proc.terminate()

    watcher = threading.Thread(target=stop_proc, daemon=True)
    watcher.start()
    pending = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.strip()
            if text.startswith("EVENT type 2 "):
                pending = True
                continue
            if not pending:
                continue
            pending = False
            if not text.startswith("device:"):
                continue
            device = text.split()[1]
            if device in allow:
                return "key"
        return "timeout" if stop.is_set() else "closed"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def blank_until_key(timeout: float | None = None) -> str:
    keys = keyboard_ids()
    if not keys:
        raise RuntimeError("no keyboard to wake the displays")
    pointers = pointer_ids()
    stop = threading.Event()
    reason = "closed"
    holder: threading.Thread | None = None
    try:
        set_pointers(pointers, False)
        holder = threading.Thread(target=hold_off, args=(stop,), daemon=True)
        holder.start()
        if timeout is not None:

            def arm() -> None:
                if not stop.wait(timeout):
                    stop.set()

            threading.Thread(target=arm, daemon=True).start()
        reason = wait_for_key(keys, stop)
        return reason
    finally:
        stop.set()
        if holder is not None:
            holder.join(timeout=2)
        dpms("on")
        set_pointers(pointers, True)
        print(f"displays on ({reason})", flush=True)


def nic_wakeup_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    root = Path("/sys/class/net")
    if not root.exists():
        return counts
    for dev in root.iterdir():
        wakeup = dev / "device" / "power" / "wakeup"
        count = dev / "device" / "power" / "wakeup_count"
        try:
            if wakeup.read_text().strip() != "enabled":
                continue
            raw = count.read_text().strip()
            if raw:
                counts[dev.name] = int(raw)
        except (OSError, ValueError):
            continue
    return counts


class Listener:
    def __init__(self) -> None:
        self.blanking = threading.Lock()
        self.before_sleep = nic_wakeup_counts()

    def request_blank(self, why: str) -> str:
        if not self.blanking.acquire(blocking=False):
            print(f"blank ignored ({why}): already off", flush=True)
            return "already\n"
        def run_blank() -> None:
            try:
                print(f"blanking ({why})", flush=True)
                blank_until_key()
            except Exception as err:
                print(f"blank failed: {err}", flush=True)
                dpms("on")
            finally:
                self.blanking.release()

        threading.Thread(target=run_blank, daemon=True).start()
        return "ok\n"

    def open_socket(self, host: str) -> socket.socket | None:
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, PORT))
        except OSError as err:
            print(f"not listening on {host}:{PORT}: {err}", flush=True)
            sock.close()
            return None
        sock.listen(4)
        sock.setblocking(False)
        print(f"listening on {host}:{PORT}", flush=True)
        return sock

    def serve(self, sockets: list[socket.socket]) -> None:
        while True:
            readable, _, _ = select.select(sockets, [], [], 5)
            for sock in readable:
                try:
                    conn, _addr = sock.accept()
                except OSError:
                    continue
                threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(3)
            data = b""
            while b"\n" not in data and len(data) < 64:
                chunk = conn.recv(64)
                if not chunk:
                    break
                data += chunk
            word = data.decode("utf-8", "replace").strip().lower()
            if word in {"blank", "off", "1"}:
                reply = self.request_blank("signal")
            else:
                reply = "unknown\n"
            conn.sendall(reply.encode())
        except OSError as err:
            print(f"signal connection failed: {err}", flush=True)
        finally:
            conn.close()

    def watch_sleep(self) -> None:
        while True:
            proc = subprocess.Popen(
                ["stdbuf", "-oL", "gdbus", "monitor", "--system", "--dest", "org.freedesktop.login1"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                if "PrepareForSleep (true)" in line:
                    self.before_sleep = nic_wakeup_counts()
                    print(f"sleeping; nic wakeup counts {self.before_sleep}", flush=True)
                elif "PrepareForSleep (false)" in line:
                    self.on_resume()
            code = proc.wait()
            print(f"logind monitor exited {code}; restarting", flush=True)
            time.sleep(2)

    def on_resume(self) -> None:
        # The session needs a moment before DPMS and xinput answer again.
        time.sleep(1.5)
        after = nic_wakeup_counts()
        woke = [
            name
            for name, count in after.items()
            if count > self.before_sleep.get(name, 0)
        ]
        self.before_sleep = after
        if woke:
            print(f"resume via {', '.join(woke)}", flush=True)
            self.request_blank("wol")
        else:
            print(f"resume without nic wakeup {after}", flush=True)


def local_ipv4s() -> set[str]:
    listed = run(["ip", "-4", "-o", "addr", "show"], timeout=3)
    found = set()
    for line in listed.stdout.splitlines():
        parts = line.split()
        if "inet" in parts:
            found.add(parts[parts.index("inet") + 1].split("/")[0])
    return found


def lan_ipv4() -> str | None:
    route = run(["ip", "-4", "route", "show", "default"], timeout=3)
    match = re.search(r"\bsrc (\d+\.\d+\.\d+\.\d+)", route.stdout)
    if match:
        return match.group(1)
    return None


def bind_hosts() -> list[str]:
    hosts = ["127.0.0.1"]
    local = local_ipv4s()
    if LAN_IP and LAN_IP in local:
        hosts.append(LAN_IP)
    elif LAN_IP:
        print(
            f"HOST_LAN_IP {LAN_IP} is not on this machine; the Yun blank packet will miss",
            flush=True,
        )
    here = lan_ipv4()
    if here and here not in hosts:
        hosts.append(here)
    return hosts


def send_signal() -> int:
    with socket.create_connection(("127.0.0.1", PORT), timeout=3) as conn:
        conn.sendall(b"blank\n")
        reply = conn.recv(64).decode().strip()
    print(reply or "ok")
    return 0 if reply in {"ok", "already"} else 1


def main() -> int:
    args = sys.argv[1:]
    timeout: float | None = None
    if args[:1] == ["--for"] and len(args) == 2:
        timeout = float(args[1])
        args = []
    if args[:1] == ["signal"]:
        return send_signal()
    if args[:1] == ["listen"]:
        listener = Listener()
        threading.Thread(target=listener.watch_sleep, daemon=True).start()
        sockets = [sock for host in bind_hosts() if (sock := listener.open_socket(host))]
        if not sockets:
            raise RuntimeError("nowhere to listen")
        listener.serve(sockets)
        return 0
    if args:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    print("blanking until a key", flush=True)
    blank_until_key(timeout)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        dpms("on")
        raise SystemExit(130)
    except Exception as err:
        print(f"blank-displays: {err}", file=sys.stderr)
        dpms("on")
        raise SystemExit(1)
