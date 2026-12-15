#!/usr/bin/env python3
"""Bluetooth bridge for the headless piano.

Runs as a root system service (see deploy/piano-bt.service).  When the
pad's flag file (~/.config/piano-pad/bt-enabled, toggled by position 23)
appears, it powers the adapter, makes it discoverable as "Piano" and
listens for SPP connections on RFCOMM channel 22 — registering a proper
SDP service record via BlueZ's D-Bus ProfileManager1 when available
(so Android's createRfcommSocketToServiceRecord(SPP_UUID) works), and
falling back to a plain RFCOMM listen socket otherwise.  The Android
app (android/) sends one JSON object per line; each request is forwarded
to the local piano web API and the JSON reply is sent back.  When the
flag disappears it stops listening and makes the adapter
undiscoverable again.

Standard library only, plus python3-dbus/gi when present (Pi OS default).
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
SPP_UUID = "00001101-0000-1000-8000-00805f9b34fb"
PROFILE_PATH = "/be/finn/piano/profile"
FLAG_NAME = "bt-enabled"
POLL_MS = 500
PIANO_URL = os.environ.get("PIANO_URL", "http://127.0.0.1").rstrip("/")
MAX_LINE = 64 * 1024

try:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib
    HAVE_DBUS = True
except Exception:                                        # noqa: BLE001
    HAVE_DBUS = False


def app_home():
    user = os.environ.get("PIANO_APP_USER", "finn")
    try:
        return pwd.getpwnam(user).pw_dir
    except KeyError:
        return os.path.expanduser("~finn")


def flag_path():
    return os.path.join(app_home(), ".config/piano-pad", FLAG_NAME)


def web_pin():
    env = os.environ.get("PIANO_WEB_PIN", "").strip()
    if env:
        return env
    try:
        with open(os.path.join(app_home(), ".config/piano/web-pin"),
                  encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError):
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


def adapter_off():
    run_cmd(["bluetoothctl", "discoverable", "off"])
    run_cmd(["bluetoothctl", "pairable", "off"])
    run_cmd(["bluetoothctl", "power", "off"])


def api_call(path, body=None, timeout=5):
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return {"error": payload.get("error", f"HTTP {exc.code}"),
                "status": exc.code}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"error": str(exc), "status": 0}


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
        snap = api_call("/api/music")
        if req.get("light") and isinstance(snap, dict):
            # Auto-refresh path: skip the (large) track list over BT.
            snap = dict(snap)
            snap["track_count"] = len(snap.pop("tracks", []) or [])
        return snap
    if cmd == "health":
        return api_call("/api/health")
    if cmd == "pad":
        return api_call("/api/pad")
    if cmd == "music":
        body = {"action": req.get("action", "")}
        for key in ("id", "value"):
            if key in req:
                body[key] = req[key]
        return api_call("/api/music", body, timeout=30)
    if cmd == "config":
        body = {k: v for k, v in req.items() if k != "cmd"}
        return api_call("/api/config", body, timeout=95)
    if cmd == "instrument":
        body = {}
        for key in ("preset", "program"):
            if key in req:
                body[key] = req[key]
        return api_call("/api/instrument", body)
    if cmd == "service":
        return api_call("/api/service", {"action": req.get("action", "")},
                        timeout=95)
    if cmd == "soundfonts":
        return api_call("/api/soundfonts", timeout=10)
    if cmd == "midi":
        return api_call("/api/midi", {k: v for k, v in req.items() if k != "cmd"})
    if cmd in ("pad_keymap", "pad_code", "web_pin", "pad_lights_set"):
        path = {"pad_keymap": "/api/pad/keymap", "pad_code": "/api/pad/code",
                "web_pin": "/api/web-pin",
                "pad_lights_set": "/api/pad/lights"}[cmd]
        timeout = 65 if cmd in ("pad_keymap", "pad_code") else 30
        return api_call(path, {k: v for k, v in req.items() if k != "cmd"},
                        timeout=timeout)
    if cmd == "pad_lights":
        return api_call("/api/pad/lights")
    if cmd == "volume_mode":
        if "volume_mode" in req:
            reply = api_call("/api/config",
                             {"volume_mode": req["volume_mode"]}, timeout=95)
            if isinstance(reply, dict):
                cfg = reply.get("config") or {}
                if cfg.get("volume_mode"):
                    reply["volume_mode"] = cfg["volume_mode"]
            return reply
        return api_call("/api/volume-mode",
                        {"action": req.get("action", "switch")})
    if cmd == "wifi":
        return api_call("/api/wifi", {}, timeout=10)
    if cmd == "update":
        return api_call("/api/update", {}, timeout=10)
    if cmd == "library_health":
        if req.get("action") == "start":
            return api_call("/api/library-health", {}, timeout=10)
        return api_call("/api/library-health", timeout=10)
    if cmd == "power":
        return api_call("/api/power", {"action": req.get("action", "toggle")},
                        timeout=65)
    return {"error": f"unknown cmd: {cmd!r}"}


def handle_client(conn):
    log("bluetooth: client connected")
    buf = b""
    try:
        conn.settimeout(120)
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_LINE and b"\n" not in buf:
                try:
                    conn.sendall(b'{"error": "request too large"}\n')
                except OSError:
                    pass
                break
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
                    except Exception as exc:  # noqa: BLE001 - keep client alive
                        log(f"request handling failed: {exc!r}")
                        reply = {"error": "internal error"}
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
    srv.settimeout(0.05)
    return srv


if HAVE_DBUS:
    _DBUS_BUS = None
    _PROFILE_OBJ = None
    _MANAGER = None
    _AGENT_OBJ = None

    class _Agent(dbus.service.Object):
        """Auto-accept pairing agent (Just Works).

        Registered only as a server object; bluetoothd calls these while
        Bluetooth is enabled from the pad, so a phone can pair without a
        desktop agent on the headless Pi.
        """

        @dbus.service.method("org.bluez.Agent1", in_signature="",
                             out_signature="")
        def Release(self):
            log("bluetooth: agent released")

        @dbus.service.method("org.bluez.Agent1", in_signature="o",
                             out_signature="s")
        def RequestPinCode(self, device):
            return "0000"

        @dbus.service.method("org.bluez.Agent1", in_signature="o",
                             out_signature="u")
        def RequestPasskey(self, device):
            return dbus.UInt32(0)

        @dbus.service.method("org.bluez.Agent1", in_signature="ou",
                             out_signature="")
        def DisplayPasskey(self, device, passkey):
            pass

        @dbus.service.method("org.bluez.Agent1", in_signature="ou",
                             out_signature="")
        def RequestConfirmation(self, device, passkey):
            pass  # auto-accept

        @dbus.service.method("org.bluez.Agent1", in_signature="o",
                             out_signature="")
        def RequestAuthorization(self, device):
            pass  # auto-accept

        @dbus.service.method("org.bluez.Agent1", in_signature="",
                             out_signature="")
        def Cancel(self):
            pass

    class _Profile(dbus.service.Object):
        """BlueZ server profile: bluetoothd hands us accepted sockets."""

        @dbus.service.method("org.bluez.Profile1", in_signature="",
                             out_signature="")
        def Release(self):
            log("bluetooth: profile released by bluetoothd")

        @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}",
                             out_signature="")
        def NewConnection(self, device, fd, _props):
            try:
                raw_fd = fd.take() if hasattr(fd, "take") else int(fd)
                conn = socket.fromfd(raw_fd, socket.AF_BLUETOOTH,
                                     socket.SOCK_STREAM,
                                     socket.BTPROTO_RFCOMM)
                os.close(raw_fd)   # fromfd() duplicated it
            except Exception as exc:                 # noqa: BLE001
                log(f"bluetooth: bad passed fd ({exc})")
                return
            threading.Thread(target=handle_client, args=(conn,),
                             daemon=True).start()
else:
    _Profile = None


def register_profile():
    """Register the SPP profile; returns (bus, manager, profile_obj).

    The D-Bus service object is created once per process and reused —
    creating a second handler for the same path raises, which broke
    re-enabling Bluetooth after the first toggle-off.
    """
    global _DBUS_BUS, _PROFILE_OBJ, _MANAGER, _AGENT_OBJ
    if _DBUS_BUS is None:
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        _DBUS_BUS = dbus.SystemBus()
        _PROFILE_OBJ = _Profile(_DBUS_BUS, PROFILE_PATH)
        manager_obj = _DBUS_BUS.get_object("org.bluez", "/org/bluez")
        _MANAGER = dbus.Interface(manager_obj, "org.bluez.ProfileManager1")
        _AGENT_OBJ = _Agent(_DBUS_BUS, "/be/finn/piano/agent")
        agent_manager = dbus.Interface(manager_obj, "org.bluez.AgentManager1")
        try:
            agent_manager.RegisterAgent("/be/finn/piano/agent",
                                        "NoInputNoOutput")
            agent_manager.RequestDefaultAgent("/be/finn/piano/agent")
        except Exception as exc:                         # noqa: BLE001
            log(f"bluetooth: agent registration failed ({exc})")
    bus, manager, profile = _DBUS_BUS, _MANAGER, _PROFILE_OBJ
    try:
        manager.UnregisterProfile(PROFILE_PATH)
    except Exception:                                    # noqa: BLE001
        pass
    options = {
        "Channel": dbus.UInt16(CHANNEL),
        "Role": "server",
        "RequireAuthentication": dbus.Boolean(False),
        "RequireAuthorization": dbus.Boolean(False),
        "AutoConnect": dbus.Boolean(False),
    }
    manager.RegisterProfile(PROFILE_PATH, SPP_UUID, options)
    return bus, manager, profile


def main():
    stop = {"flag": False}
    state = {"mode": "off", "server": None, "manager": None, "loop": None}

    def teardown():
        if state["mode"] == "profile" and state["manager"] is not None:
            try:
                state["manager"].UnregisterProfile(PROFILE_PATH)
            except Exception:                            # noqa: BLE001
                pass
        if state["server"] is not None:
            try:
                state["server"].close()
            except OSError:
                pass
            state["server"] = None
        state["mode"] = "off"
        adapter_off()
        log("bluetooth: disabled")

    def poll():
        """GLib timeout (main loop thread): track the enable flag."""
        if stop["flag"]:
            loop.quit()
            return False
        enabled = os.path.exists(flag_path())
        if enabled and state["mode"] == "off":
            adapter_on()
            if HAVE_DBUS:
                try:
                    _bus, manager, _profile = register_profile()
                    state["manager"] = manager
                    state["mode"] = "profile"
                    log(f"bluetooth: SPP profile registered on channel "
                        f"{CHANNEL} as '{SERVICE_NAME}'")
                except Exception as exc:                 # noqa: BLE001
                    log(f"bluetooth: profile registration failed ({exc}); "
                        "falling back to raw RFCOMM listen")
                    state["mode"] = "off"
            if state["mode"] == "off":
                try:
                    state["server"] = make_server()
                    state["mode"] = "socket"
                    log(f"bluetooth: listening on RFCOMM channel {CHANNEL}")
                except (OSError, subprocess.SubprocessError) as exc:
                    log(f"bluetooth: could not start listener ({exc})")
        elif not enabled and state["mode"] != "off":
            teardown()
        if state["mode"] == "socket" and state["server"] is not None:
            try:
                conn, _addr = state["server"].accept()
                threading.Thread(target=handle_client, args=(conn,),
                                 daemon=True).start()
            except socket.timeout:
                pass
            except OSError as exc:
                log(f"bluetooth: accept failed ({exc}); restarting listener")
                try:
                    state["server"].close()
                except OSError:
                    pass
                state["server"] = None
                state["mode"] = "off"
        return True

    def on_signal(signum, _frame):
        stop["flag"] = True
        if state["loop"] is not None:
            state["loop"].quit()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    log(f"piano-bt started (flag: {flag_path()}, dbus={'yes' if HAVE_DBUS else 'no'})")
    if HAVE_DBUS:
        loop = GLib.MainLoop()
        state["loop"] = loop
        GLib.timeout_add(POLL_MS, poll)
        try:
            loop.run()
        except KeyboardInterrupt:
            pass
    else:
        # Plain polling fallback (no D-Bus profile support installed).
        while not stop["flag"]:
            poll()
            time.sleep(POLL_MS / 1000.0)

    if state["mode"] != "off":
        teardown()
    log("piano-bt exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
