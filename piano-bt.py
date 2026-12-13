#!/usr/bin/env python3
"""Bluetooth bridge for the headless piano.

Runs as a root system service (see deploy/piano-bt.service).  When the
pad's flag file (~/.config/piano-pad/bt-enabled, toggled by position 23)
appears, it powers the adapter, makes it discoverable as "Piano",
registers an SPP service record and listens on RFCOMM channel 22.  The
Android app (android/) connects over SPP and sends one JSON object per
line; each request is forwarded to the local piano web API and the JSON
reply is sent back.  When the flag disappears it stops listening and
makes the adapter undiscoverable again.

Standard library only (AF_BLUETOOTH sockets + bluetoothctl/sdptool).
"""

import json
import os
import pwd
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

CHANNEL = 22
SERVICE_NAME = "Piano"
FLAG_NAME = "bt-enabled"
POLL_SECONDS = 0.5
PIANO_URL = os.environ.get("PIANO_URL", "http://127.0.0.1").rstrip("/")
MAX_LINE = 64 * 1024


def app_home():
    user = os.environ.get("PIANO_APP_USER", "finn")
    try:
        return pwd.getpwnam(user).pw_dir
    except KeyError:
        return os.path.expanduser("~finn")


def flag_path():
    return os.path.join(app_home(), ".config/piano-pad", FLAG_NAME)


def web_pin():
    try:
        with open(os.path.join(app_home(), ".config/piano/web-pin"),
                  encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def run_cmd(args, timeout=10):
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"command {args[0]} failed: {exc}")
        return None


def adapter_on():
    run_cmd(["rfkill", "unblock", "bluetooth"])
    run_cmd(["bluetoothctl", "power", "on"])
    # bluetoothctl set-alias wants a selected device on this BlueZ build;
    # set the Adapter1 Alias property over D-Bus instead.
    run_cmd(["busctl", "set-property", "org.bluez", "/org/bluez/hci0",
             "org.bluez.Adapter1", "Alias", "s", SERVICE_NAME])
    run_cmd(["bluetoothctl", "pairable", "on"])
    run_cmd(["bluetoothctl", "discoverable-timeout", "0"])
    run_cmd(["bluetoothctl", "discoverable", "on"])
    # Standard Serial Port Profile record so Android's
    # createRfcommSocketToServiceRecord(SPP_UUID) can find channel 22.
    proc = run_cmd(["sdptool", "add", "--channel", str(CHANNEL), "sp"])
    if proc is not None and proc.returncode != 0:
        log(f"sdptool add sp rc={proc.returncode} (record may already exist)")


def adapter_off():
    run_cmd(["bluetoothctl", "discoverable", "off"])
    run_cmd(["bluetoothctl", "pairable", "off"])
    run_cmd(["bluetoothctl", "power", "off"])


def api_call(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    pin = web_pin()
    if pin:
        headers["X-Piano-Pin"] = pin
    req = urllib.request.Request(PIANO_URL + path, data=data, headers=headers,
                                 method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return {"error": payload.get("error", f"HTTP {exc.code}"),
                "status": exc.code}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"error": str(exc)}


def handle_request(req):
    """Map one phone request object to a local piano API call."""
    if not isinstance(req, dict):
        return {"error": "request must be a JSON object"}
    cmd = str(req.get("cmd", ""))
    if cmd == "ping":
        return {"ok": True, "device": "piano", "version": 1}
    if cmd == "state":
        return api_call("/api/state")
    if cmd == "music_state":
        return api_call("/api/music")
    if cmd == "health":
        return api_call("/api/health")
    if cmd == "pad":
        return api_call("/api/pad")
    if cmd == "music":
        body = {"action": req.get("action", "")}
        for key in ("id", "value"):
            if key in req:
                body[key] = req[key]
        return api_call("/api/music", body)
    if cmd == "config":
        body = {k: v for k, v in req.items() if k != "cmd"}
        return api_call("/api/config", body)
    if cmd == "service":
        return api_call("/api/service", {"action": req.get("action", "")})
    if cmd == "power":
        return api_call("/api/power", {"action": req.get("action", "toggle")})
    return {"error": f"unknown cmd: {cmd!r}"}


def handle_client(conn):
    peer = conn.getpeername() if hasattr(conn, "getpeername") else "?"
    log(f"bluetooth: client connected ({peer})")
    buf = b""
    try:
        conn.settimeout(120)
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                if len(line) > MAX_LINE:
                    reply = {"error": "request too large"}
                else:
                    try:
                        reply = handle_request(json.loads(line))
                    except ValueError:
                        reply = {"error": "bad JSON"}
                try:
                    conn.sendall((json.dumps(reply) + "\n").encode())
                except OSError:
                    return
    except (OSError, socket.timeout):
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass
        log("bluetooth: client disconnected")


def make_server():
    srv = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM,
                        socket.BTPROTO_RFCOMM)
    srv.bind(("00:00:00:00:00:00", CHANNEL))
    srv.listen(1)
    srv.settimeout(POLL_SECONDS)
    return srv


def main():
    stop = {"flag": False}

    def on_signal(signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    log(f"piano-bt started (flag: {flag_path()})")
    server = None
    while not stop["flag"]:
        enabled = os.path.exists(flag_path())
        if enabled and server is None:
            try:
                adapter_on()
                server = make_server()
                log(f"bluetooth: listening on RFCOMM channel {CHANNEL} "
                    f"as '{SERVICE_NAME}' — pair from the phone app")
            except (OSError, subprocess.SubprocessError) as exc:
                log(f"bluetooth: could not start listener ({exc})")
                server = None
                time.sleep(3)
                continue
        elif not enabled and server is not None:
            try:
                server.close()
            except OSError:
                pass
            server = None
            adapter_off()
            log("bluetooth: disabled (flag cleared)")

        if server is not None:
            try:
                conn, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                log(f"bluetooth: accept failed ({exc}); restarting listener")
                try:
                    server.close()
                except OSError:
                    pass
                server = None
                continue
            handle_client(conn)
            if stop["flag"]:
                break
        else:
            time.sleep(POLL_SECONDS)

    if server is not None:
        try:
            server.close()
        except OSError:
            pass
    adapter_off()
    log("piano-bt exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
