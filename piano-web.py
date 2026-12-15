#!/usr/bin/env python3
"""Web control panel for the headless piano (served at http://piano.local).

Standard library only.  Talks to the piano user service, PipeWire and
FluidSynth through the regular CLI tools, and edits ~/.config/piano/config.json.
"""

import base64
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import mido

from music_player import MAX_UPLOAD as MUSIC_MAX_UPLOAD, MusicPlayer
import sayo_lights
from pad_config import (
    ACTIONS as PAD_ACTIONS,
    CODE_PATH as PAD_CODE_PATH,
    STATUS_PATH as PAD_STATUS_PATH,
    DEFAULT_KEYMAP as PAD_DEFAULT_KEYMAP,
    KEYMAP_PATH as PAD_KEYMAP_PATH,
    MAPPABLE_KEYS,
    MAX_CODE_LEN,
    MIN_CODE_LEN,
    POSITIONS as PAD_POSITIONS,
)

CONFIG_DIR = os.path.expanduser("~/.config/piano")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
WEB_PIN_PATH = os.path.join(CONFIG_DIR, "web-pin")
WEB_PIN_ENV = "PIANO_WEB_PIN"
_STARTED = time.time()
UPLOAD_DIR = os.path.expanduser("~/.local/share/sounds/sf3")
SOUNDFONT_DIRS = (
    "/usr/share/sounds/sf3",
    "/usr/share/sounds/sf2",
    "/usr/share/soundfonts",
    os.path.expanduser("~/.local/share/sounds/sf3"),
    os.path.expanduser("~/.local/share/sounds/sf2"),
)
SERVICE = "piano.service"
OUTPUT_MATCH = "Piano"
MAX_UPLOAD = 512 * 1024 * 1024
INSTRUMENT_PRESETS = [
    {"name": "Grand Piano", "program": 0, "volume": 100},
    {"name": "Bright Piano", "program": 1, "volume": 95},
    {"name": "Electric Piano", "program": 4, "volume": 90},
    {"name": "Harpsichord", "program": 6, "volume": 85},
    {"name": "Drawbar Organ", "program": 16, "volume": 85},
    {"name": "Church Organ", "program": 19, "volume": 80},
    {"name": "Strings", "program": 48, "volume": 95},
    {"name": "Choir", "program": 52, "volume": 90},
    {"name": "Flute", "program": 73, "volume": 115},
]


def _preset_by_name(name):
    if not isinstance(name, str):
        return None
    for preset in INSTRUMENT_PRESETS:
        if preset["name"] == name:
            return dict(preset)
    return None


def _preset_by_program(program):
    try:
        program = int(program)
    except (TypeError, ValueError):
        return None
    for preset in INSTRUMENT_PRESETS:
        if preset["program"] == program:
            return dict(preset)
    return None


def _instrument_state(cfg=None):
    """{"current", "program", "presets"} derived from the saved config."""
    if cfg is None:
        cfg = load_config()
    stored = cfg.get("instrument_preset", "Grand Piano")
    preset = _preset_by_name(stored)
    if preset is not None:
        current, program = preset["name"], preset["program"]
        volume = preset.get("volume", 100)
    else:
        match = (re.fullmatch(r"Program (\d{1,3})", stored.strip())
                 if isinstance(stored, str) else None)
        if match and 0 <= int(match.group(1)) <= 127:
            program = int(match.group(1))
            current = f"Program {program}"
            volume = 100          # raw program mode: no preset trim
        else:
            current, program, volume = "Grand Piano", 0, 100
    return {"current": current, "program": program, "volume": volume,
            "presets": [dict(p) for p in INSTRUMENT_PRESETS]}


DEFAULTS = {
    "soundfont": "/usr/share/sounds/sf3/MuseScore_General_Full.sf3",
    "gain": 0.7,
    "chime": True,
    "sink_volume": 80,
    "display": "song",        # A49 OLED: "song" (now playing) or "off"
    "volume_mode": "master",  # pad +5%/−5% keys steer: master | piano | music
    "music_volume": 100,      # persisted music (ffplay) volume %
    "crossfade_seconds": 5,   # track crossfade overlap seconds (0 = off)
    "piano_volume": 100,      # FluidSynth stream volume % (piano-only gain)
    "power": "on",            # whole appliance: "on" | "off" (synth stopped)
    "instrument_preset": "Grand Piano",
}

os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")

_lock = threading.Lock()
_midi_out = None
_midi_name = None
_player = MusicPlayer()
# Restore persisted music volume; player state file is the source of truth.
try:
    _player.set_volume(load_config().get("music_volume", _player.snapshot().get("volume", 100)))
except Exception:
    pass
# Music was playing when the appliance was last switched off (only then is
# it resumed on power-on).  Module global, set/cleared by api_power().
_power_was_playing = False
_health_job = {"status": "idle", "started_at": None, "finished_at": None}
_health_lock = threading.Lock()
_health_thread = None
_library_health_thread = None
SELFUPDATE_PATH = os.environ.get("PIANO_SELFUPDATE", "/usr/local/bin/piano-selfupdate")
WIFI_HELPER_PATH = os.environ.get("PIANO_WIFI_HELPER",
                                  "/usr/local/bin/piano-wifi-hotspot")
WIFI_HOTSPOT_ID = "PianoHotspot"
WIFI_HOTSPOT_ADDR = "10.42.0.1"
PAD_BT_FLAG_PATH = os.path.expanduser(
    "~/.config/piano-pad/bt-enabled")
# Built phone app, installed by piano-selfupdate; served by the panel so
# the phone can install/update it over WiFi (no USB cable).
APP_APK_PATH = os.environ.get(
    "PIANO_APP_APK", os.path.expanduser("~/.local/share/piano/piano.apk"))


def _spawn_detached(path):
    try:
        subprocess.Popen(
            ["sudo", "-n", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        return True
    except OSError:
        return False


def _spawn_selfupdate():
    """Launch the root self-update helper detached; True when started.

    The helper re-launches itself as a systemd transient service, pulls
    the latest git master and reinstalls/restarts everything, so the Pi
    updates itself without anyone SSH-ing in.
    """
    return _spawn_detached(SELFUPDATE_PATH)


def api_update():
    return {"ok": True, "started": _spawn_selfupdate()}


def _wifi_hotspot_active():
    rc, out, _ = run(["nmcli", "-t", "-f", "NAME", "connection", "show",
                      "--active"], timeout=3)
    return rc == 0 and WIFI_HOTSPOT_ID in (out or "").splitlines()


def _bluetooth_enabled():
    """Pad key 23 enables phone Bluetooth by creating this flag file."""
    return os.path.exists(PAD_BT_FLAG_PATH)


def api_wifi():
    """Toggle the local (internet-less) WiFi hotspot via the root helper."""
    if not os.path.isfile(WIFI_HELPER_PATH):
        return {"ok": False, "started": False,
                "error": "wifi hotspot helper not installed yet"}
    return {"ok": True, "started": _spawn_detached(WIFI_HELPER_PATH),
            "addr": WIFI_HOTSPOT_ADDR}


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def userctl(*args, timeout=60):
    return run(["systemctl", "--user", *args], timeout=timeout)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        pass
    # migrate the pre-master mode name
    if cfg.get("volume_mode") not in ("master", "piano", "music"):
        cfg["volume_mode"] = "master"
    if cfg.get("power") not in ("on", "off"):
        cfg["power"] = "on"
    stored = cfg.get("instrument_preset")
    if _preset_by_name(stored) is None:
        match = (re.fullmatch(r"Program (\d{1,3})", stored.strip())
                 if isinstance(stored, str) else None)
        if match and 0 <= int(match.group(1)) <= 127:
            cfg["instrument_preset"] = f"Program {int(match.group(1))}"
        else:
            cfg["instrument_preset"] = "Grand Piano"
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, CONFIG_PATH)


# Restore the persisted music volume into the player (survives web restarts).
_player.set_volume(load_config().get("music_volume", 100))
_player.set_crossfade_seconds(load_config().get("crossfade_seconds", 5))


def soundfonts():
    found, by_real = [], {}
    for directory in SOUNDFONT_DIRS:
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            if not name.lower().endswith((".sf2", ".sf3")):
                continue
            path = os.path.join(directory, name)
            try:
                real = os.path.realpath(path)
                size = os.path.getsize(real)
            except OSError:
                continue
            entry = {
                "name": name,
                "path": real,
                "size": size,
                "dir": directory,
                "link": os.path.islink(path),
            }
            previous = by_real.get(real)
            # prefer a real file, and the name that matches the real file
            entry_rank = (entry["link"], os.path.basename(real) != name)
            if previous is None:
                by_real[real] = entry
                found.append(entry)
            else:
                prev_rank = (previous["link"],
                             os.path.basename(real) != previous["name"])
                if entry_rank < prev_rank:
                    found.remove(previous)
                    by_real[real] = entry
                    found.append(entry)
    found.sort(key=lambda f: (-f["size"], f["name"].lower()))
    for entry in found:
        entry.pop("link", None)
    return found


def safe_soundfont_path(path):
    real = os.path.realpath(path)
    if not real.lower().endswith((".sf2", ".sf3")):
        return None
    for directory in SOUNDFONT_DIRS:
        root = os.path.realpath(directory)
        if real == root or real.startswith(root + os.sep):
            if os.path.isfile(real):
                return real
    return None


def alsa_ports():
    rc, out, _ = run(["aconnect", "-l"])
    return out if rc == 0 else ""


def _app_apk_size():
    try:
        return os.path.getsize(APP_APK_PATH)
    except OSError:
        return 0


def api_app_download(handler):
    """Serve the built phone app so it can be installed over WiFi."""
    if not os.path.isfile(APP_APK_PATH):
        handler._json({"error": "app not installed; run a self-update"}, 404)
        return
    try:
        fh = open(APP_APK_PATH, "rb")
    except OSError:
        handler._json({"error": "app not readable"}, 500)
        return
    handler.send_response(200)
    handler.send_header("Content-Type",
                        "application/vnd.android.package-archive")
    handler.send_header("Content-Length", str(os.path.getsize(APP_APK_PATH)))
    handler.send_header("Content-Disposition",
                        'attachment; filename="piano.apk"')
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        with fh:
            while True:
                chunk = fh.read(256 * 1024)
                if not chunk:
                    break
                handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass


_LOCAL_IP_CACHE = {"value": None, "expires": 0.0}


def _local_ip():
    """Primary LAN IPv4 of this host (for the phone app's HTTP uploads).

    Cached for 15s (status() is polled frequently); returns None when no
    non-loopback address can be determined.
    """
    now = time.monotonic()
    if now < _LOCAL_IP_CACHE["expires"]:
        return _LOCAL_IP_CACHE["value"]
    result = None
    for target in ("192.168.1.1", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((target, 80))
                ip = sock.getsockname()[0]
        except OSError:
            continue
        if ip and not ip.startswith("127.") and ip != "0.0.0.0":
            result = ip
            break
    _LOCAL_IP_CACHE.update(value=result, expires=now + 15.0)
    return result


def status():
    cfg = load_config()
    rc, out, _ = userctl("is-active", SERVICE)
    service = out.strip() or "unknown"

    ports = alsa_ports()
    keyboard = bool(re.search(r"KOMPLETE KONTROL|MIDI 1", ports))
    synth = "'Piano'" in ports

    volume, mute = None, None
    rc, out, _ = run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    if rc == 0:
        m = re.search(r"(\d+)%", out)
        if m:
            volume = int(m.group(1))
    rc, out, _ = run(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    if rc == 0:
        mute = "yes" in out.lower()

    rc, out, _ = run(["pactl", "get-default-sink"])
    sink = out.strip()

    rc, out, _ = run(["journalctl", "--user", "-u", SERVICE, "-n", "30",
                      "--no-pager", "-o", "short-iso"])
    log = out.splitlines() if rc == 0 else []

    return {
        "service": service,
        "keyboard": keyboard,
        "synth": synth,
        "sink": sink,
        "volume": volume,
        "mute": mute,
        "config": cfg,
        "instrument": _instrument_state(cfg),
        "soundfont_name": os.path.basename(cfg.get("soundfont", "")) or "?",
        "wifi_hotspot": _wifi_hotspot_active(),
        "bluetooth": _bluetooth_enabled(),
        "app_apk_size": _app_apk_size(),
        "local_ip": _local_ip(),
        "log": log,
    }


def midi_port():
    """Output to the FluidSynth ALSA port, reopened if its client changed."""
    global _midi_out, _midi_name
    current = next((n for n in mido.get_output_names()
                    if OUTPUT_MATCH.lower() in n.lower()), None)
    if current is None:
        _midi_out = None
        _midi_name = None
        return None
    if _midi_out is not None and current == _midi_name:
        return _midi_out
    try:
        if _midi_out is not None:
            _midi_out.close()
    except Exception:
        pass
    _midi_out = mido.open_output(current)
    _midi_name = current
    return _midi_out


def send_midi(msg):
    global _midi_out
    with _lock:
        try:
            port = midi_port()
        except Exception:
            _midi_out = None
            port = None
        if port is None:
            raise RuntimeError("synth port not available")
        try:
            port.send(msg)
        except Exception:
            _midi_out = None
            raise


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
def api_state():
    return status()


def _reapply_instrument_later():
    """Re-send the saved instrument program shortly after the synth
    (re)starts, so the preset survives service restarts. Best effort."""
    def _later():
        try:
            time.sleep(1.5)
            state = _instrument_state()
            program = state["program"]
            volume = state.get("volume", 100)
            send_midi(mido.Message("program_change", program=program,
                                   channel=0))
            send_midi(mido.Message("control_change", control=7,
                                   value=int(volume), channel=0))
        except Exception:                    # noqa: BLE001 - best effort
            pass
    threading.Thread(target=_later, daemon=True).start()


def api_service(action):
    if action not in ("start", "stop", "restart"):
        raise ValueError("action must be start, stop or restart")
    rc, out, err = userctl(action, SERVICE, timeout=90)
    time.sleep(0.5)
    if rc == 0 and action in ("start", "restart"):
        _reapply_instrument_later()
    return {"ok": rc == 0, "message": (out or err).strip() or action}


def _player_snapshot():
    try:
        snap = _player.snapshot()
    except Exception:                    # noqa: BLE001 - music is best effort
        return {}
    return snap if isinstance(snap, dict) else {}


def _player_play_toggle():
    # The player's "play" handle toggles play/pause (see api_music).
    try:
        _player.handle("play")
    except Exception:                    # noqa: BLE001 - music is best effort
        pass


def api_power(body=None):
    """Toggle (or explicitly set) the whole appliance power state.

    The Pi and this web daemon stay up; only the piano service is
    stopped/started.  Music is paused on the way off and resumed on the
    way on only when it was playing at switch-off (``_power_was_playing``).
    Accepts {"action": "toggle"} (default), {"action": "on"|"off"}, or an
    explicit {"power": "on"|"off"} target.
    """
    global _power_was_playing
    if isinstance(body, str):
        body = {"action": body}
    body = body or {}
    cfg = load_config()
    current = cfg.get("power") if cfg.get("power") in ("on", "off") else "on"
    action = str(body.get("action", "toggle") or "toggle").lower()
    if action in ("on", "off"):
        target = action
    elif action == "toggle":
        explicit = body.get("power", body.get("target", body.get("state")))
        if explicit is not None:
            target = str(explicit).lower()
            if target not in ("on", "off"):
                raise ValueError('power must be "on" or "off"')
        else:
            target = "off" if current == "on" else "on"
    else:
        raise ValueError('action must be "toggle", "on" or "off"')

    if target == "off":
        snap = _player_snapshot()
        if current != "off":
            # remember before pausing; only a real on->off transition sets it
            _power_was_playing = bool(snap.get("playing"))
        userctl("stop", SERVICE)
        if snap.get("playing"):
            _player_play_toggle()        # "play" toggles -> pause
        cfg["power"] = "off"
        save_config(cfg)
    else:
        userctl("start", SERVICE)
        _reapply_instrument_later()
        if _power_was_playing:
            _player_play_toggle()        # resume only if playing at off
        _power_was_playing = False
        cfg["power"] = "on"
        save_config(cfg)
    return {"ok": True, "power": target}


def _set_fluidsynth_volume(pct):
    """Set only FluidSynth's own stream volume (music stream unaffected).

    Returns True when a FluidSynth sink-input was found and set.  This is
    what the pad's piano volume steers — deliberately NOT the master sink,
    which would audibly move the music too.
    """
    try:
        rc, out, _ = run(["pactl", "-f", "json", "list", "sink-inputs"], timeout=3)
        if rc != 0:
            return False
        for entry in json.loads(out or "[]"):
            props = entry.get("properties") or {}
            ident = (str(props.get("media.name", "")) + " " +
                     str(props.get("node.name", "")) + " " +
                     str(props.get("application.name", ""))).lower()
            if "fluidsynth" in ident and entry.get("index") is not None:
                rc2, _, _ = run(
                    ["pactl", "set-sink-input-volume", str(entry["index"]),
                     f"{int(pct)}%"], timeout=3)
                return rc2 == 0
    except Exception:                    # noqa: BLE001 - stream may be absent
        return False
    return False


def api_config(body):
    cfg = load_config()
    changed = False
    piano_volume_applied = False

    if "gain" in body:
        gain = float(body["gain"])
        if not 0.0 <= gain <= 4.0:
            raise ValueError("gain must be between 0 and 4")
        cfg["gain"] = round(gain, 2)
        changed = True

    if "chime" in body:
        cfg["chime"] = bool(body["chime"])
        changed = True

    if "display" in body:
        if str(body["display"]) not in ("song", "off"):
            raise ValueError('display must be "song" or "off"')
        cfg["display"] = str(body["display"])
        changed = True

    if "volume_mode" in body:
        if str(body["volume_mode"]) not in ("master", "piano", "music"):
            raise ValueError('volume_mode must be "master", "piano" or "music"')
        cfg["volume_mode"] = str(body["volume_mode"])
        changed = True

    if "power" in body:
        if str(body["power"]) not in ("on", "off"):
            raise ValueError('power must be "on" or "off"')
        cfg["power"] = str(body["power"])
        changed = True

    if "sink_volume" in body:
        vol = int(body["sink_volume"])
        if not 0 <= vol <= 100:
            raise ValueError("volume must be 0..100")
        cfg["sink_volume"] = vol
        run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{vol}%"])
        changed = True

    if "crossfade_seconds" in body:
        try:
            secs = int(body["crossfade_seconds"])
        except (TypeError, ValueError):
            raise ValueError("crossfade_seconds must be a number") from None
        cfg["crossfade_seconds"] = max(0, min(30, secs))
        _player.set_crossfade_seconds(cfg["crossfade_seconds"])
        changed = True

    if "piano_volume" in body:
        vol = int(body["piano_volume"])
        if not 0 <= vol <= 100:
            raise ValueError("volume must be 0..100")
        cfg["piano_volume"] = vol
        applied = _set_fluidsynth_volume(vol)
        piano_volume_applied = applied
        changed = True

    if "soundfont" in body:
        path = safe_soundfont_path(str(body["soundfont"]))
        if not path:
            raise ValueError("soundfont must be an installed .sf2/.sf3 file")
        cfg["soundfont"] = path
        changed = True

    if changed:
        save_config(cfg)

    # a new soundfont or gain needs FluidSynth restarted
    restart = "soundfont" in body or "gain" in body
    if restart:
        userctl("restart", SERVICE, timeout=90)

    return {"ok": True, "config": cfg, "restarted": restart,
            "piano_volume_applied": piano_volume_applied}


def api_midi(body):
    kind = body.get("type", "note_on")
    note = int(body.get("note", 60))
    velocity = int(body.get("velocity", 90))
    channel = int(body.get("channel", 0))
    if not 0 <= note <= 127 or not 0 <= channel <= 15:
        raise ValueError("bad note/channel")
    velocity = max(0, min(127, velocity))

    if kind == "note_on":
        msg = mido.Message("note_on", note=note, velocity=velocity,
                           channel=channel)
    elif kind == "note_off":
        msg = mido.Message("note_off", note=note, velocity=0, channel=channel)
    elif kind == "control_change":
        control = int(body.get("control", 1))
        if not 0 <= control <= 127:
            raise ValueError("bad control")
        # CC value may be given as "value" (preferred) or legacy "velocity".
        cc_value = body.get("value", velocity)
        try:
            cc_value = int(cc_value)
        except (TypeError, ValueError):
            raise ValueError("bad control value") from None
        cc_value = max(0, min(127, cc_value))
        msg = mido.Message("control_change", control=control,
                           value=cc_value, channel=channel)
    elif kind == "program_change":
        program = int(body.get("program", 0))
        if not 0 <= program <= 127:
            raise ValueError("bad program")
        msg = mido.Message("program_change", program=program, channel=channel)
    elif kind == "pitchwheel":
        pitch = max(-8192, min(8191, int(body.get("pitch", 0))))
        msg = mido.Message("pitchwheel", pitch=pitch, channel=channel)
    elif kind == "all_notes_off":
        msg = mido.Message("control_change", control=123, value=0,
                           channel=channel)
    else:
        raise ValueError("unsupported message type")

    send_midi(msg)
    return {"ok": True}


def api_instrument(body=None):
    """Set the channel-0 instrument by preset name or raw GM program."""
    body = body or {}
    if body.get("preset") is not None:
        preset = _preset_by_name(str(body["preset"]).strip())
        if preset is None:
            raise ValueError(f"unknown preset: {body['preset']!r}")
        program = preset["program"]
        name = preset["name"]
        volume = preset.get("volume", 100)
    elif body.get("program") is not None:
        if isinstance(body["program"], bool):
            raise ValueError("program must be a number 0-127")
        try:
            program = int(body["program"])
        except (TypeError, ValueError):
            raise ValueError("program must be a number 0-127") from None
        if not 0 <= program <= 127:
            raise ValueError("program must be a number 0-127")
        matched = _preset_by_program(program)
        name = matched["name"] if matched else f"Program {program}"
        # A program matching a preset keeps that preset's trim; a truly
        # raw program uses volume 100.
        volume = matched.get("volume", 100) if matched else 100
    else:
        raise ValueError('preset or program required')
    api_midi({"type": "program_change", "program": program, "channel": 0})
    api_midi({"type": "control_change", "control": 7, "value": volume,
              "velocity": volume, "channel": 0})
    cfg = load_config()
    cfg["instrument_preset"] = name
    save_config(cfg)
    instrument = _instrument_state(cfg)
    return {"ok": True, "instrument": instrument,
            "presets": instrument["presets"]}


def api_upload(handler):
    name = os.path.basename(handler.headers.get("X-Filename", ""))
    if not name.lower().endswith((".sf2", ".sf3")):
        raise ValueError("file must end in .sf2 or .sf3")
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0 or length > MAX_UPLOAD:
        raise ValueError("bad upload size")

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    dest = os.path.join(UPLOAD_DIR, name)
    remaining = length
    with open(dest + ".part", "wb") as fh:
        while remaining > 0:
            chunk = handler.rfile.read(min(1 << 20, remaining))
            if not chunk:
                raise ValueError("upload truncated")
            fh.write(chunk)
            remaining -= len(chunk)
    os.replace(dest + ".part", dest)
    return {"ok": True, "name": name, "path": dest, "size": length}


def _schedule_restarts():
    """Restart piano + pad services shortly after a reset (off-thread)."""
    def _later():
        time.sleep(1.0)
        userctl("restart", SERVICE, timeout=90)
        userctl("restart", "piano-pad.service", timeout=90)
    threading.Thread(target=_later, daemon=True).start()


def api_reset_defaults():
    """Factory reset: piano config, key map, PINs and lights back to defaults.

    The web panel itself needs no restart (it reads config and PIN files per
    request); the piano and pad services are restarted so the defaults (and
    the pad's locked state) take effect.
    """
    save_config(dict(DEFAULTS))
    write_private(PAD_KEYMAP_PATH,
                  json.dumps(PAD_DEFAULT_KEYMAP, indent=2, sort_keys=True) + "\n")
    for path in (PAD_CODE_PATH, WEB_PIN_PATH):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    sayo_lights.save(sayo_lights.default_unlocked_colors())
    _schedule_restarts()
    return {"ok": True,
            "reset": ["piano config", "key map", "pad PIN 2327",
                      "panel PIN cleared", "lights default colours"],
            "web_pin_env": bool(os.environ.get(WEB_PIN_ENV, "").strip())}


def api_volume_mode(body):
    """SWITCH key on the numpad / panel: cycle what the pad's volume keys steer."""
    body = body or {}
    if str(body.get("action", "")) != "switch":
        raise ValueError('action must be "switch"')
    cfg = load_config()
    order = ["master", "piano", "music"]
    current = cfg.get("volume_mode") if cfg.get("volume_mode") in order else "master"
    cfg["volume_mode"] = order[(order.index(current) + 1) % len(order)]
    save_config(cfg)
    return {"ok": True, "volume_mode": cfg["volume_mode"]}


def api_music_state():
    return _player.snapshot()


def api_music(body):
    body = body or {}
    action = str(body.get("action", ""))
    if action in ("select", "delete"):
        return _player.handle(action, body.get("id"))
    if action in ("queue_add", "queue_insert"):
        return _player.handle(
            action, value=body.get("value", body.get("id")))
    if action in ("shuffle", "repeat", "volume", "playlist", "seek",
                  "queue_remove", "queue_move", "queue_save"):
        value = body.get("value")
        if action == "queue_save" and value is None and "name" in body:
            value = body.get("name")
        result = _player.handle(action, value=value)
        if action == "volume":
            cfg = load_config()
            cfg["music_volume"] = result.get("volume", cfg.get("music_volume", 100))
            save_config(cfg)
        return result
    return _player.handle(action)


def api_music_download(handler):
    if not require_pin(handler):
        return
    try:
        track_id = int(parse_qs(urlparse(handler.path).query).get("id", [""])[0])
    except ValueError:
        handler._json({"error": "bad track id"}, 400)
        return
    track = _player.track(track_id)
    if track is None:
        handler._json({"error": "track not found"}, 404)
        return
    path = track["path"]
    if not os.path.isfile(path):
        handler._json({"error": "file not found"}, 404)
        return
    try:
        fh = open(path, "rb")
    except OSError:
        handler._json({"error": "file not found"}, 404)
        return
    name = os.path.basename(path).replace("\r", " ").replace("\n", " ")
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    ascii_name = name.encode("ascii", "replace").decode("ascii").replace('"', "'")
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(os.path.getsize(path)))
    handler.send_header(
        "Content-Disposition",
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(name, safe='')}",
    )
    handler.end_headers()
    try:
        with fh:
            while True:
                chunk = fh.read(256 * 1024)
                if not chunk:
                    break
                handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass                        # client cancelled the download


def api_music_upload(handler):
    name = os.path.basename(handler.headers.get("X-Filename", ""))
    length = int(handler.headers.get("Content-Length", "0"))
    return _player.save_upload_stream(name, handler.rfile, length)


# --------------------------------------------------------------------------- #
# library health check
# --------------------------------------------------------------------------- #
def _library_health_report(entries):
    """Summarise probed library entries (pure helper).

    entries are dicts {path, name, size, duration, exists, probe_ok}.
    Missing files are not also corrupt; corrupt means the file exists but
    failed probing or has no positive duration.  Duplicates are grouped by
    (size, round(duration)) -- same size and (rounded) length -- with more
    than one path.
    """
    entries = list(entries or [])
    total_tracks = len(entries)
    total_duration = 0.0
    total_size = 0
    missing = []
    corrupt = []
    groups = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path") or ""
        size = entry.get("size")
        try:
            size_val = int(float(size)) if size is not None else 0
        except (TypeError, ValueError):
            size_val = 0
        if size_val < 0:
            size_val = 0
        duration = entry.get("duration")
        try:
            duration_val = float(duration) if duration is not None else None
        except (TypeError, ValueError):
            duration_val = None
        exists = entry.get("exists", True)
        if exists is None:
            exists = True
        # probe_ok defaults to True when absent (entries built by
        # _probe_track always carry it).
        probe_ok = entry.get("probe_ok", True)
        total_size += size_val
        if duration_val is not None and duration_val > 0:
            total_duration += duration_val
        if not exists:
            if path:
                missing.append(path)
            continue
        if not probe_ok or duration_val is None or duration_val <= 0:
            if path:
                corrupt.append(path)
            continue
        if size_val > 0 and path:
            key = (size_val, round(duration_val))
            groups.setdefault(key, []).append(path)
    duplicates = []
    for (size_val, duration_key), paths in groups.items():
        if len(paths) > 1 and size_val > 0:
            duplicates.append({
                "size": size_val,
                "duration_s": round(float(duration_key), 1),
                "paths": list(paths),
            })
    duplicates.sort(key=lambda d: (-d["size"], d["duration_s"]))
    duplicates = duplicates[:50]
    return {
        "total_tracks": total_tracks,
        "total_duration_s": round(total_duration, 1),
        "total_size_bytes": total_size,
        "missing": missing,
        "corrupt": corrupt,
        "duplicates": duplicates,
    }


def _probe_track(path):
    """Probe one file: (exists, size, duration, ok) via ffprobe."""
    if not path or not os.path.isfile(path):
        return (False, 0, None, False)
    try:
        size = int(os.path.getsize(path))
    except OSError:
        size = 0
    rc, out, _ = run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,size",
         "-of", "json", path], timeout=8)
    duration = None
    probed_size = size
    ok = False
    if rc == 0 and out:
        try:
            data = json.loads(out)
            fmt = data.get("format") or {}
            if fmt.get("size") is not None:
                probed_size = int(float(fmt["size"]))
            if fmt.get("duration") is not None:
                duration = float(fmt["duration"])
            ok = duration is not None and duration > 0
        except (TypeError, ValueError):
            duration = None
            ok = False
    return (True, probed_size, duration, ok)


def _health_job_snapshot():
    with _health_lock:
        job = dict(_health_job)
        if isinstance(job.get("report"), dict):
            job["report"] = dict(job["report"])
    return job


def _run_library_health_job():
    global _health_thread, _library_health_thread
    try:
        try:
            snap = _player.snapshot()
            tracks = snap.get("tracks", []) if isinstance(snap, dict) else []
        except Exception:                        # noqa: BLE001
            tracks = []
        if not isinstance(tracks, list):
            tracks = []

        def probe_one(track):
            path = track.get("path", "") if isinstance(track, dict) else ""
            exists, size, duration, ok = _probe_track(path)
            return {
                "path": path,
                "name": (track.get("name") if isinstance(track, dict) else None)
                        or os.path.basename(path or ""),
                "size": size,
                "duration": duration,
                "exists": exists,
                "probe_ok": ok,
            }

        if tracks:
            with ThreadPoolExecutor(max_workers=4) as pool:
                entries = list(pool.map(probe_one, tracks))
        else:
            entries = []
        report = _library_health_report(entries)
        with _health_lock:
            _health_job.update(report)
            _health_job["report"] = report
            _health_job["status"] = "done"
            _health_job["finished_at"] = time.time()
            _health_job["ok"] = True
    except Exception as exc:                    # noqa: BLE001
        with _health_lock:
            _health_job["status"] = "done"
            _health_job["finished_at"] = time.time()
            _health_job["error"] = str(exc)
    finally:
        _health_thread = None
        _library_health_thread = None


# Alias with a more explicit name.
_library_health_worker = _run_library_health_job


def api_library_health_start():
    """Start a library-health job (POST /api/library-health)."""
    global _health_thread, _library_health_thread
    with _health_lock:
        if _health_job.get("status") == "running":
            return _health_job_snapshot_inner()
        _health_job.update({
            "status": "running",
            "started_at": time.time(),
            "finished_at": None,
        })
        _health_job.pop("error", None)
    thread = threading.Thread(target=_run_library_health_job, daemon=True)
    _health_thread = thread
    _library_health_thread = thread
    thread.start()
    return _health_job_snapshot()


def _health_job_snapshot_inner():
    job = dict(_health_job)
    if isinstance(job.get("report"), dict):
        job["report"] = dict(job["report"])
    return job


def api_library_health_status():
    """Current library-health job (GET /api/library-health)."""
    return _health_job_snapshot()


def api_library_health():
    return api_library_health_status()


api_library_health_get = api_library_health_status
api_start_library_health = api_library_health_start


# --------------------------------------------------------------------------- #
# numpad configuration (key map + PIN code)
# --------------------------------------------------------------------------- #
def write_private(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load_pad_keymap():
    try:
        with open(PAD_KEYMAP_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if k in MAPPABLE_KEYS}
    except (OSError, ValueError):
        pass
    return {k: v for k, v in PAD_DEFAULT_KEYMAP.items()}


def load_pad_status():
    """{'locked': bool} written by piano-pad.py, or None if unavailable."""
    try:
        with open(PAD_STATUS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and "locked" in data:
            return {"locked": bool(data["locked"])}
    except (OSError, ValueError):
        pass
    return None


def api_pad():
    return {
        "keymap": load_pad_keymap(),
        "positions": PAD_POSITIONS,
        "actions": [{"id": k, "label": v} for k, v in PAD_ACTIONS.items()],
        "code": {"custom": os.path.exists(PAD_CODE_PATH)},
        "led_count": sayo_lights.LED_COUNT,
        "locked": (load_pad_status() or {}).get("locked"),
        "web_pin": {"set": web_pin_set(),
                    "env": bool(os.environ.get(WEB_PIN_ENV, "").strip())},
    }


def restart_pad():
    rc, out, err = userctl("restart", "piano-pad.service")
    if rc != 0:
        raise RuntimeError(
            "could not restart piano-pad.service: " + (err.strip() or out.strip())
        )


def api_pad_keymap(body):
    body = body or {}
    if body.get("reset"):
        mapping = dict(PAD_DEFAULT_KEYMAP)
    else:
        incoming = body.get("keymap")
        if not isinstance(incoming, dict):
            raise ValueError("keymap must be an object")
        mapping = {}
        for key, action in incoming.items():
            if key not in MAPPABLE_KEYS:
                raise ValueError(f"cannot remap {key}")
            action = str(action or "")
            if not action:
                continue
            if action not in PAD_ACTIONS:
                raise ValueError(f"unknown action: {action}")
            mapping[key] = action
    write_private(PAD_KEYMAP_PATH,
                  json.dumps(mapping, indent=2, sort_keys=True) + "\n")
    restart_pad()
    return api_pad()


def api_pad_code(body):
    body = body or {}
    if body.get("reset"):
        try:
            os.remove(PAD_CODE_PATH)
        except FileNotFoundError:
            pass
    else:
        code = str(body.get("code", "")).strip()
        if (not code.isdigit()
                or not MIN_CODE_LEN <= len(code) <= MAX_CODE_LEN):
            raise ValueError(
                f"code must be {MIN_CODE_LEN}-{MAX_CODE_LEN} digits")
        write_private(PAD_CODE_PATH, code + "\n", 0o600)
    restart_pad()
    return {"ok": True, "code": {"custom": os.path.exists(PAD_CODE_PATH)}}


# --------------------------------------------------------------------------- #
# optional panel PIN (protects state-changing requests and downloads)
# --------------------------------------------------------------------------- #
def web_pin_expected():
    env = os.environ.get(WEB_PIN_ENV, "").strip()
    if env:
        return env
    try:
        with open(WEB_PIN_PATH, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def web_pin_set():
    return bool(web_pin_expected())


def pin_matches(candidate):
    expected = web_pin_expected()
    if not expected:
        return True
    return bool(candidate) and hmac.compare_digest(str(candidate), expected)


def request_pin_ok(handler):
    """True when no PIN is configured or the request carries the right one.

    Accepts the panel's X-Piano-Pin header or HTTP Basic password (curl).
    """
    if not web_pin_expected():
        return True
    headers = handler.headers
    if pin_matches(headers.get("X-Piano-Pin", "")):
        return True
    auth = headers.get("Authorization", "")
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:]).decode("utf-8", "replace")
        except Exception:            # noqa: BLE001 - malformed header
            return False
        return pin_matches(decoded.split(":", 1)[-1])
    return False


def require_pin(handler):
    if request_pin_ok(handler):
        return True
    handler._json({"error": "panel PIN required", "pin_required": True}, 401)
    return False


def api_web_pin(body):
    body = body or {}
    if body.get("reset"):
        if os.environ.get(WEB_PIN_ENV, "").strip():
            raise ValueError(
                "panel PIN comes from the PIANO_WEB_PIN environment variable; "
                "remove it there to disable the panel PIN")
        try:
            os.remove(WEB_PIN_PATH)
        except FileNotFoundError:
            pass
    else:
        pin = str(body.get("pin", "")).strip()
        if not pin.isdigit() or not MIN_CODE_LEN <= len(pin) <= MAX_CODE_LEN:
            raise ValueError(
                f"panel PIN must be {MIN_CODE_LEN}-{MAX_CODE_LEN} digits")
        write_private(WEB_PIN_PATH, pin + "\n", 0o600)
    return {"ok": True,
            "web_pin": {"set": web_pin_set(),
                        "env": bool(os.environ.get(WEB_PIN_ENV, "").strip())}}


def api_pad_lights():
    node = sayo_lights.find_node()
    out = {
        "available": node is not None,
        "node": node,
        "count": sayo_lights.LED_COUNT,
        "leds": [],
        "saved": bool(sayo_lights.load_saved()),
    }
    if node is not None:
        try:
            out["leds"] = sayo_lights.read_all()
        except (OSError, RuntimeError) as exc:
            out["error"] = str(exc)
    return out


def api_pad_lights_set(body):
    body = body or {}
    count = sayo_lights.LED_COUNT
    if body.get("restore"):
        colors = sayo_lights.load_saved()
        if not colors:
            raise ValueError("no saved lighting yet — apply a colour first")
    elif "all" in body:
        rgb = sayo_lights.clamp_rgb(body["all"])
        colors = {i: rgb for i in range(count)}
        sayo_lights.save(colors)
    elif isinstance(body.get("leds"), dict):
        colors = {}
        for key, rgb in body["leds"].items():
            try:
                index = int(key)
            except (TypeError, ValueError):
                raise ValueError(f"bad LED index: {key}") from None
            if not 0 <= index < count:
                raise ValueError(f"bad LED index: {index}")
            colors[index] = sayo_lights.clamp_rgb(rgb)
        merged = sayo_lights.load_saved()
        merged.update(colors)
        sayo_lights.save(merged)
    else:
        raise ValueError("expected 'all', 'leds' or 'restore'")
    written = sayo_lights.apply(colors)
    result = api_pad_lights()
    result["written"] = written
    return result


# --------------------------------------------------------------------------- #
# health summary and configuration backup
# --------------------------------------------------------------------------- #
def _service_state(unit, user=True):
    cmd = ["systemctl"]
    if user:
        cmd.append("--user")
    cmd += ["is-active", unit]
    rc, out, _ = run(cmd, timeout=5)
    state = out.strip()
    return state if rc == 0 and state else (state or "unknown")


def api_health():
    cfg = load_config()
    try:
        disk = shutil.disk_usage(os.path.expanduser("~"))
        disk_free_mb, disk_total_mb = disk.free // 1048576, disk.total // 1048576
    except OSError:
        disk_free_mb = disk_total_mb = None
    temp_c = None
    try:
        with open("/sys/class/thermal/thermal_zone0/temp",
                  encoding="utf-8") as fh:
            temp_c = round(int(fh.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        pass
    snap = _player.snapshot()
    node = sayo_lights.find_node()
    return {
        "piano_service": _service_state(SERVICE, user=True),
        "pad_service": _service_state("piano-pad.service", user=True),
        "web_service": _service_state("piano-web.service", user=False),
        "soundfont": cfg.get("soundfont"),
        "gain": cfg.get("gain"),
        "sink_volume": cfg.get("sink_volume"),
        "chime": cfg.get("chime"),
        "pad_connected": node is not None,
        "pad_node": node,
        "pad_locked": (load_pad_status() or {}).get("locked"),
        "volume_mode": cfg.get("volume_mode", "master"),
        "power": cfg.get("power", "on"),
        "wifi_hotspot": _wifi_hotspot_active(),
        "pad_code_custom": os.path.exists(PAD_CODE_PATH),
        "web_pin_set": web_pin_set(),
        "lights_saved": bool(sayo_lights.load_saved()),
        "music_tracks": len(snap["tracks"]),
        "music_playing": snap["playing"],
        "disk_free_mb": disk_free_mb,
        "disk_total_mb": disk_total_mb,
        "cpu_temp_c": temp_c,
        "uptime_s": int(time.time() - _STARTED),
    }


def build_backup_zip():
    """Configuration backup (ZIP bytes).  PINs are deliberately excluded."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("piano-config.json",
                    json.dumps(load_config(), indent=2) + "\n")
        zf.writestr("piano-pad/keymap.json",
                    json.dumps(load_pad_keymap(), indent=2, sort_keys=True) + "\n")
        saved = sayo_lights.load_saved()
        if saved:
            zf.writestr("piano-pad/lights.json",
                        json.dumps({"leds": {str(k): v for k, v in
                                             sorted(saved.items())}},
                                   indent=2) + "\n")
        try:
            zf.writestr("health.json",
                        json.dumps(api_health(), indent=2) + "\n")
        except Exception:            # noqa: BLE001 - backup must not fail on health
            pass
        lines = ["name\tsource\tpath"]
        for t in _player.snapshot()["tracks"]:
            lines.append(f'{t["name"]}\t{t["source"]}\t{t["path"]}')
        zf.writestr("tracklist.tsv", "\n".join(lines) + "\n")
        zf.writestr(
            "README.txt",
            "Piano appliance configuration backup.\n"
            "Contains: piano config, numpad key map, saved lights, track list.\n"
            "Deliberately NOT included: the numpad PIN code and the panel PIN.\n")
    return buf.getvalue()


def api_backup(handler):
    data = build_backup_zip()
    handler.send_response(200)
    handler.send_header("Content-Type", "application/zip")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Content-Disposition",
                        'attachment; filename="piano-backup.zip"')
    handler.end_headers()
    try:
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        pass


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "piano-web/1.0"

    def log_message(self, fmt, *args):
        pass

    def _json(self, payload, code=200):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _html(self, text, code=200):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 1 << 20:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._html(PAGE)
        elif self.path == "/api/state":
            try:
                self._json(api_state())
            except Exception as exc:        # noqa: BLE001
                self._json({"error": str(exc)}, 500)
        elif self.path == "/api/soundfonts":
            cfg = load_config()
            self._json({"soundfonts": soundfonts(),
                        "current": cfg.get("soundfont")})
        elif self.path.startswith("/api/music/download"):
            api_music_download(self)
        elif self.path == "/api/music":
            try:
                self._json(api_music_state())
            except Exception as exc:        # noqa: BLE001
                self._json({"error": str(exc)}, 500)
        elif self.path == "/api/pad":
            try:
                self._json(api_pad())
            except Exception as exc:        # noqa: BLE001
                self._json({"error": str(exc)}, 500)
        elif self.path == "/api/pad/lights":
            try:
                self._json(api_pad_lights())
            except Exception as exc:        # noqa: BLE001
                self._json({"error": str(exc)}, 500)
        elif self.path == "/api/health":
            try:
                self._json(api_health())
            except Exception as exc:        # noqa: BLE001
                self._json({"error": str(exc)}, 500)
        elif self.path == "/api/library-health":
            try:
                self._json(api_library_health_status())
            except Exception as exc:        # noqa: BLE001
                self._json({"error": str(exc)}, 500)
        elif self.path.startswith("/api/backup"):
            if require_pin(self):
                api_backup(self)
        elif self.path == "/app/piano.apk":
            api_app_download(self)
        elif self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not require_pin(self):
            return
        try:
            if self.path == "/api/service":
                body = self._body()
                self._json(api_service(body.get("action", "")))
            elif self.path == "/api/config":
                self._json(api_config(self._body()))
            elif self.path == "/api/midi":
                self._json(api_midi(self._body()))
            elif self.path == "/api/instrument":
                self._json(api_instrument(self._body()))
            elif self.path == "/api/upload":
                self._json(api_upload(self))
            elif self.path == "/api/music":
                self._json(api_music(self._body()))
            elif self.path == "/api/music/upload":
                self._json(api_music_upload(self))
            elif self.path == "/api/pad/keymap":
                self._json(api_pad_keymap(self._body()))
            elif self.path == "/api/pad/code":
                self._json(api_pad_code(self._body()))
            elif self.path == "/api/pad/lights":
                self._json(api_pad_lights_set(self._body()))
            elif self.path == "/api/web-pin":
                self._json(api_web_pin(self._body()))
            elif self.path == "/api/volume-mode":
                self._json(api_volume_mode(self._body()))
            elif self.path == "/api/power":
                self._json(api_power(self._body()))
            elif self.path == "/api/update":
                self._json(api_update())
            elif self.path == "/api/wifi":
                self._json(api_wifi())
            elif self.path == "/api/reset":
                self._json(api_reset_defaults())
            elif self.path == "/api/library-health":
                self._json(api_library_health_start())
            else:
                self._json({"error": "not found"}, 404)
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
        except Exception as exc:            # noqa: BLE001
            self._json({"error": str(exc)}, 500)


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>piano.local</title>
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --panel2: #1e222b;
    --line: #2a2f3a; --text: #e8ecf3; --muted: #8e97a8;
    --accent: #7ad1a8; --accent2: #6aa9ff; --bad: #f0736a; --warn: #f0c46a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: radial-gradient(1200px 600px at 20% -10%, #1b2430, #0f1115 60%);
    color: var(--text); font: 15px/1.5 system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    padding: 28px 20px 60px;
  }
  h1 { font-size: 26px; margin: 0 0 2px; letter-spacing: .2px; }
  h1 span { color: var(--accent); }
  .sub { color: var(--muted); margin-bottom: 22px; font-size: 13.5px; }
  .wrap { max-width: 1060px; margin: 0 auto; }
  .grid { display: grid; gap: 16px; grid-template-columns: 1fr 1fr; }
  @media (max-width: 820px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 16px 18px; }
  .card h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .12em; color: var(--muted); margin: 0 0 14px; font-weight: 600; }
  .pills { display: flex; flex-wrap: wrap; gap: 8px; }
  .pill { display: inline-flex; align-items: center; gap: 7px; background: var(--panel2); border: 1px solid var(--line); border-radius: 999px; padding: 6px 12px; font-size: 13px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .dot.ok { background: var(--accent); box-shadow: 0 0 8px #7ad1a880; }
  .dot.bad { background: var(--bad); }
  .dot.warn { background: var(--warn); }
  .row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  button {
    font: inherit; font-size: 14px; cursor: pointer; color: var(--text);
    background: var(--panel2); border: 1px solid var(--line); border-radius: 10px;
    padding: 9px 14px; transition: .15s;
  }
  button:hover { background: #262b36; border-color: #3a4150; }
  button.primary { background: #1d3b30; border-color: #2c5a48; color: #b8f0d6; }
  button.primary:hover { background: #234a3b; }
  button.danger { background: #3a2020; border-color: #5a2c2c; color: #f4b3ad; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  label.slider { display: block; margin: 4px 0 16px; }
  label.slider .top { display: flex; justify-content: space-between; font-size: 13px; color: var(--muted); margin-bottom: 6px; }
  label.slider b { color: var(--text); font-variant-numeric: tabular-nums; }
  input[type=range] { width: 100%; accent-color: var(--accent); }
  .sf { display: flex; flex-direction: column; gap: 8px; max-height: 250px; overflow: auto; }
  .sf label { display: flex; gap: 10px; align-items: flex-start; background: var(--panel2); border: 1px solid var(--line); border-radius: 10px; padding: 9px 12px; cursor: pointer; }
  .sf label.current { border-color: #2c5a48; background: #182b24; }
  .sf small { color: var(--muted); display: block; font-size: 11.5px; word-break: break-all; }
  .sf input { margin-top: 4px; accent-color: var(--accent); }
  .keys { position: relative; height: 132px; margin: 6px 0 4px; user-select: none; touch-action: none; }
  .wh { position: absolute; bottom: 0; height: 100%; background: linear-gradient(#fbfcff, #d8dee9); border: 1px solid #aab3c2; border-radius: 0 0 7px 7px; width: calc(100% / 14); }
  .wh.down { background: linear-gradient(#bfe9d4, #86c9aa); }
  .bk { position: absolute; top: 0; height: 62%; background: linear-gradient(#22262e, #0c0e12); border: 1px solid #000; border-radius: 0 0 6px 6px; width: calc(100% / 14 * .62); z-index: 2; }
  .bk.down { background: linear-gradient(#3d5f51, #234034); }
  .wh span { position: absolute; bottom: 6px; left: 0; right: 0; text-align: center; font-size: 10.5px; color: #5d6878; }
  pre.log { margin: 0; font: 11.5px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; color: #9fb0c6; background: #0b0d11; border: 1px solid var(--line); border-radius: 10px; padding: 12px; max-height: 240px; overflow: auto; white-space: pre-wrap; }
  .toast { position: fixed; right: 18px; bottom: 18px; background: #1d3b30; border: 1px solid #2c5a48; color: #b8f0d6; padding: 11px 16px; border-radius: 10px; opacity: 0; transform: translateY(8px); transition: .25s; pointer-events: none; max-width: 60vw; }
  .toast.show { opacity: 1; transform: none; }
  .toast.err { background: #3a2020; border-color: #5a2c2c; color: #f4b3ad; }
  .hint { color: var(--muted); font-size: 12px; margin-top: 10px; }
  .flexline { display: flex; gap: 12px; align-items: center; justify-content: space-between; }
  input[type=file] { display: none; }
  select, input[type=text], input[type=password] {
    font: inherit; font-size: 13px; color: var(--text); background: var(--panel2);
    border: 1px solid var(--line); border-radius: 8px; padding: 7px 8px; max-width: 100%;
  }
  select:focus, input[type=text]:focus, input[type=password]:focus { outline: 1px solid var(--accent); }
  .pad-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; }
  @media (max-width: 560px) { .pad-grid { grid-template-columns: repeat(2, 1fr); } }
  .pad-cell { background: var(--panel2); border: 1px solid var(--line); border-radius: 10px; padding: 8px; display: flex; flex-direction: column; gap: 6px; min-width: 0; }
  .pad-cell.fixed { opacity: .72; }
  .pad-key { font: 600 12px/1.2 ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--accent); }
  .pad-cell small { color: var(--muted); font-size: 10.5px; line-height: 1.25; }
  .pad-code-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .pad-code-row input { width: 150px; }
  .pad-state { color: var(--muted); font-size: 12px; margin-top: 8px; }
  input[type=color] { width: 38px; height: 26px; padding: 0; border: 1px solid var(--line); border-radius: 6px; background: var(--panel2); }
  .pad-cell input[type=color] { width: 100%; height: 20px; }
  input[type=range] { accent-color: var(--accent); }
</style>
</head>
<body>
<div class="wrap">
  <h1>piano<span>.local</span></h1>
  <div class="sub">Komplete Kontrol A49 &rarr; FluidSynth &rarr; 3.5&nbsp;mm headphones</div>

  <div class="grid">
    <div class="card">
      <h2>Status</h2>
      <div class="pills" id="pills">
        <span class="pill"><i class="dot" id="d-service"></i><span id="t-service">service</span></span>
        <span class="pill"><i class="dot" id="d-kb"></i><span id="t-kb">keyboard</span></span>
        <span class="pill"><i class="dot" id="d-synth"></i><span id="t-synth">synth</span></span>
        <span class="pill"><i class="dot" id="d-sink"></i><span id="t-sink">output</span></span>
      </div>
      <div class="hint" id="sf-current"></div>
      <div class="row" style="margin-top:16px">
        <button class="primary" onclick="svc('start')">Start</button>
        <button onclick="svc('restart')">Restart</button>
        <button class="danger" onclick="svc('stop')">Stop</button>
      </div>
      <div class="hint">Restart reloads the soundfont and plays the ready chime.</div>
    </div>

    <div class="card">
      <h2>Volume</h2>
      <label class="slider">
        <span class="top"><span>Master gain (synth)</span><b id="v-gain">–</b></span>
        <input type="range" id="gain" min="0" max="3" step="0.05" value="0.7">
      </label>
      <label class="slider">
        <span class="top"><span>Headphone volume</span><b id="v-vol">–</b></span>
        <input type="range" id="vol" min="0" max="100" step="1" value="80">
      </label>
      <div class="row">
        <button onclick="applyGain()">Apply gain</button>
        <button onclick="applyVol()">Apply volume</button>
        <label class="pill" style="cursor:pointer;margin-left:auto">
          <input type="checkbox" id="chime" style="accent-color:var(--accent)"> ready chime
        </label>
      </div>
      <div class="hint">Gain restarts FluidSynth. Headphone volume applies instantly.</div>
    </div>

    <div class="card">
      <h2>Soundfonts</h2>
      <div class="sf" id="sf-list"></div>
      <div class="row" style="margin-top:12px">
        <button class="primary" onclick="applySf()">Use selected</button>
        <button onclick="document.getElementById('file').click()">Upload…</button>
        <input type="file" id="file" accept=".sf2,.sf3" onchange="upload(this)">
      </div>
      <div class="hint" id="up"></div>
    </div>

    <div class="card">
      <h2>Play</h2>
      <div class="keys" id="keys"></div>
      <div class="row" style="margin-top:12px">
        <button onclick="chord()">Test chord</button>
        <button onclick="panic()">All notes off</button>
      </div>
      <div class="row" style="margin-top:12px">
        <label class="hint" style="margin:0" for="instrument-preset">Instrument</label>
        <select id="instrument-preset" onchange="setInstrument(this.value)"></select>
        <span class="hint" id="instrument-current" style="margin:0"></span>
      </div>
      <div class="hint">Click/tap the keys. Computer keys: <b>A W S E D F T G Y H U J K</b>.</div>
    </div>
  </div>

  <div class="card" style="margin-top:16px">
    <h2>Music</h2>
    <div class="pills" style="margin-bottom:10px">
      <span class="pill"><i class="dot" id="d-music"></i><span id="t-music">stopped</span></span>
      <span class="pill" id="music-source-pill" style="display:none"><span id="t-music-source"></span></span>
    </div>
    <div id="music-now" style="font-size:15px; margin-bottom:10px; min-height:22px; color:var(--text)">No track selected.</div>
    <div style="margin-bottom:10px">
      <input type="range" id="music-seek" min="0" max="1000" value="0" style="width:100%" disabled
             oninput="musicSeekPreview(this.value)" onchange="musicSeekCommit(this.value)">
      <div class="row" style="justify-content:space-between; margin-top:4px">
        <span class="hint" id="music-elapsed" style="margin:0">0:00</span>
        <span class="hint" id="music-duration" style="margin:0">0:00</span>
      </div>
    </div>
    <div class="row" style="margin-bottom:12px">
      <button onclick="musicAction('start')">Restart</button>
      <button class="primary" id="music-play" onclick="musicAction('play')">Play</button>
      <button onclick="musicAction('next')">Next</button>
      <button class="danger" onclick="musicAction('stop')">Stop</button>
      <button id="music-shuffle" onclick="toggleShuffle()">Shuffle</button>
      <button id="music-repeat" onclick="cycleRepeat()">Repeat: off</button>
      <button onclick="musicAction('scan')" style="margin-left:auto">Rescan</button>
    </div>
    <div class="row" style="margin-bottom:12px">
      <button onclick="document.getElementById('music-file').click()">Upload music…</button>
      <input type="file" id="music-file" accept=".mp3,.flac,.wav,.ogg,.oga,.opus,.m4a,.aac,.wma,audio/*" multiple onchange="uploadMusic(this)">
      <span class="hint" id="music-up" style="margin:0"></span>
    </div>
    <div class="row" style="margin-bottom:12px">
      <label class="hint" style="margin:0">Playlist</label>
      <select id="music-playlist" onchange="setPlaylist(this.value)"></select>
      <label class="hint" style="margin:0">Music volume</label>
      <input type="range" id="music-vol" min="0" max="100" value="100" style="width:130px"
             oninput="$('music-vol-v').textContent=this.value+'%'"
             onchange="setMusicVolume(this.value)">
      <span class="hint" id="music-vol-v" style="margin:0">100%</span>
      <label class="hint" style="margin:0">Crossfade</label>
      <select id="music-crossfade" onchange="setCrossfade(this.value)">
        <option value="0">Off</option>
        <option value="2">2s</option>
        <option value="5">5s</option>
        <option value="10">10s</option>
        <option value="15">15s</option>
      </select>
    </div>
    <input type="text" id="music-search" placeholder="Search tracks…" style="width:100%; margin-bottom:10px"
           oninput="if (musicState) renderMusic(musicState)">
    <div class="hint" id="music-upnext" style="margin:0 0 8px"></div>
    <div class="sf" id="music-list" style="max-height:220px"></div>
    <div style="margin-top:14px">
      <div class="flexline" style="margin-bottom:8px">
        <div style="font-size:13px">Queue</div>
        <span>
          <button onclick="saveQueue()">Save queue</button>
          <button onclick="musicAction('queue_clear')">Clear queue</button>
        </span>
      </div>
      <div id="music-queue-list"></div>
      <div id="music-queue" style="display:none"></div>
    </div>
    <div style="margin-top:14px">
      <div style="font-size:13px; margin-bottom:8px">Recently played</div>
      <div id="music-history-list"></div>
      <div id="music-history" style="display:none"></div>
    </div>
    <div style="margin-top:14px">
      <div class="row">
        <button onclick="startLibraryHealth()">Check library</button>
        <span class="hint" id="library-health-status" style="margin:0"></span>
      </div>
      <div id="library-health" class="hint" style="margin:6px 0 0"></div>
      <pre class="log" id="library-health-details" style="display:none; margin-top:8px; max-height:180px"></pre>
    </div>
    <div class="hint">Click a track to jump to it, queue it, download it or delete it. Playback mixes with the piano; USB media are scanned on Rescan.</div>
  </div>

  <div class="card" style="margin-top:16px">
    <h2>Numpad</h2>
    <div class="hint" style="margin:0 0 12px">Pick an action for each key. Digit keys are fixed: they only feed the PIN. Music transport is on row 2: &gt; previous, / restart, b play/pause, x next.</div>
    <div class="pad-grid" id="pad-grid"></div>
    <div class="row" style="margin-top:12px">
      <button class="primary" onclick="savePad()">Save keys</button>
      <button onclick="resetPad()">Reset keys</button>
      <span class="hint" id="pad-saved" style="margin:0"></span>
    </div>
    <div style="border-top:1px solid var(--line); margin:16px 0"></div>
    <div class="flexline" style="margin-bottom:8px">
      <div style="font-size:13px">Lights</div>
      <span class="hint" id="pad-light-state" style="margin:0"></span>
    </div>
    <div class="pad-code-row">
      <label class="hint" style="margin:0">All keys</label>
      <input type="color" id="pad-light-colour" value="#ffffff">
      <label class="hint" style="margin:0">Brightness</label>
      <input type="range" id="pad-light-bright" min="5" max="100" value="100" style="width:130px" oninput="$('pad-light-bright-v').textContent=this.value+'%'">
      <span class="hint" id="pad-light-bright-v" style="margin:0">100%</span>
      <button class="primary" onclick="applyLightsAll()">Apply to all</button>
      <button onclick="applyLightsGrid()">Apply per-key colours</button>
      <button onclick="applyLightsOff()">All off</button>
      <button onclick="restoreLights()">Re-apply saved</button>
      <button onclick="loadLights()">Refresh</button>
    </div>
    <div class="hint">Colours under each key are sent to the pad's RAM only (no flash write). The pad daemon re-applies them on attach and on unlock; while locked, all keys show dim red.</div>
    <div style="border-top:1px solid var(--line); margin:16px 0"></div>
    <div style="font-size:13px; margin-bottom:8px">PIN code</div>
    <div class="pad-code-row">
      <input type="password" id="pad-code" inputmode="numeric" autocomplete="new-password" placeholder="new code" maxlength="12">
      <button class="primary" onclick="saveCode()">Save code</button>
      <button onclick="resetCode()">Use default</button>
    </div>
    <div class="pad-state" id="pad-code-state"></div>
    <div class="hint">Changes are written to ~/.config/piano-pad/ and the pad service restarts locked. The code itself is never shown again.</div>
    <div style="border-top:1px solid var(--line); margin:16px 0"></div>
    <div style="font-size:13px; margin-bottom:8px">Panel PIN (optional)</div>
    <div class="pad-code-row">
      <input type="password" id="web-pin" inputmode="numeric" autocomplete="new-password" placeholder="panel PIN" maxlength="12">
      <button class="primary" onclick="saveWebPin()">Save panel PIN</button>
      <button onclick="resetWebPin()">Disable</button>
      <button onclick="enterPin()">Enter PIN…</button>
    </div>
    <div class="pad-state" id="web-pin-state"></div>
    <div class="hint">When set, changing anything (and downloading songs/backups) needs this PIN; viewing is still open. Stored in ~/.config/piano/web-pin.</div>
  </div>

  <div class="card" style="margin-top:16px">
    <div class="flexline"><h2 style="margin:0">System</h2>
      <span>
        <button onclick="downloadBackup()">Download backup</button>
        <button onclick="loadHealth()">Refresh</button>
      </span>
    </div>
    <pre class="log" id="health" style="max-height:none">Loading…</pre>
    <div class="row" style="margin-top:12px">
      <label class="hint" style="margin:0">A49 display</label>
      <select id="display-mode" onchange="saveDisplay()">
        <option value="song">Now playing</option>
        <option value="off">Off (blank)</option>
      </select>
      <span class="hint" style="margin:0">Shows the song, progress, and brief volume/lock overlays on the keyboard screen.</span>
    </div>
    <div class="row" style="margin-top:12px">
      <label class="hint" style="margin:0">Pad +5%/−5% keys steer</label>
      <select id="volume-mode" onchange="saveVolumeMode()">
        <option value="master">Master volume (everything)</option>
        <option value="piano">Piano volume only</option>
        <option value="music">Music volume only</option>
      </select>
      <span class="hint" style="margin:0">The numpad SWITCH key (top row, 3rd) cycles this too.</span>
    </div>
    <div class="row" style="margin-top:12px">
      <label class="hint" style="margin:0">Appliance power</label>
      <span class="pill"><span class="dot ok" id="power-dot"></span><span id="power-state">on</span></span>
      <button id="power-toggle" onclick="togglePower()">Power off</button>
      <button onclick="checkUpdates()">Check for updates</button>
      <button onclick="toggleWifi()">WiFi hotspot</button>
      <span class="hint" style="margin:0">Stops/starts the piano (and pauses/resumes music); the Pi and panel stay up. The pad Enter key does the same.</span>
    </div>
    <div class="row" style="margin-top:12px">
      <label class="hint" style="margin:0">Phone app</label>
      <button id="app-download" onclick="location.href='/app/piano.apk'">Download APK</button>
      <span class="hint" id="app-apk-hint" style="margin:0"></span>
    </div>
    <div class="hint">Open this panel on the phone, download the APK and tap it to install (allow Chrome to install unknown apps once). Updates install over the previous version; Android asks to uninstall first only if the signing key changed.</div>
  </div>

  <div class="card" style="margin-top:16px">
    <div class="flexline"><h2 style="margin:0">Log</h2><button onclick="refreshAll()">Refresh</button></div>
    <pre class="log" id="log"></pre>
  </div>
</div>
<div class="toast" id="toast"></div>

<script>
const $ = id => document.getElementById(id);
let state = null, sfData = [], selSf = null, timer = null;

function toast(msg, err) {
  const t = $('toast');
  t.textContent = msg;
  t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(timer);
  timer = setTimeout(() => t.className = 'toast' + (err ? ' err' : ''), 3200);
}

async function api(path, body, raw) {
  const opts = { method: body === undefined ? 'GET' : 'POST',
                 headers: {} };
  if (body !== undefined && !raw) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  if (raw) opts.body = body;
  const r = await pinFetch(path, opts);
  const j = await r.json().catch(() => ({error: r.statusText}));
  if (!r.ok || j.error) throw new Error(j.error || r.statusText);
  return j;
}

// Fetch with the optional panel PIN: sends the stored PIN, and on a 401
// asks once and retries.  The PIN lives in sessionStorage only.
async function pinFetch(path, opts) {
  opts = opts || {};
  opts.headers = Object.assign({}, opts.headers);
  const send = () => {
    const pin = sessionStorage.getItem('pianoPin');
    if (pin) opts.headers['X-Piano-Pin'] = pin;
    return fetch(path, opts);
  };
  let r = await send();
  if (r.status === 401) {
    const pin = prompt('Enter the panel PIN:');
    if (pin) {
      sessionStorage.setItem('pianoPin', pin);
      r = await send();
    }
  }
  return r;
}

function enterPin() {
  const pin = prompt('Enter the panel PIN:');
  if (pin) {
    sessionStorage.setItem('pianoPin', pin);
    toast('Panel PIN stored for this tab');
  }
}

async function downloadWithPin(url, filename) {
  try {
    const r = await pinFetch(url);
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      throw new Error(j.error || r.statusText);
    }
    const blob = await r.blob();
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 4000);
  } catch (e) { toast(e.message, true); }
}

function dot(el, cls) { el.className = 'dot ' + cls; }

async function refreshAll() {
  try {
    const s = await api('/api/state');
    state = s;
    dot($('d-service'), s.service === 'active' ? 'ok' : 'bad');
    $('t-service').textContent = 'service: ' + s.service;
    dot($('d-kb'), s.keyboard ? 'ok' : 'warn');
    $('t-kb').textContent = s.keyboard ? 'keyboard: A49' : 'keyboard: none';
    dot($('d-synth'), s.synth ? 'ok' : 'bad');
    $('t-synth').textContent = s.synth ? 'synth: FluidSynth' : 'synth: off';
    const sinkOk = s.sink && s.sink.includes('mailbox') && !s.mute;
    dot($('d-sink'), sinkOk ? 'ok' : 'warn');
    $('t-sink').textContent = sinkOk ? 'output: headphones' : 'output: ' + (s.sink || '?');

    const apkSize = Number(s.app_apk_size || 0);
    const apkBtn = $('app-download');
    if (apkBtn) apkBtn.disabled = !apkSize;
    const apkHint = $('app-apk-hint');
    if (apkHint) apkHint.textContent = apkSize
      ? Math.max(1, Math.round(apkSize / 1024)) + ' KB · installs over WiFi'
      : 'not on the Pi yet (run a self-update)';

    $('sf-current').textContent = 'Soundfont: ' + s.soundfont_name;
    const inst = s.instrument || {};
    const instSel = $('instrument-preset');
    if (instSel && inst.presets) {
      const presets = inst.presets;
      const known = presets.some(p => p.name === inst.current);
      const sig = presets.map(p => p.name + ':' + p.program).join('|')
        + '|' + (known ? '' : (inst.current || ''));
      if (instSel.dataset.sig !== sig) {
        instSel.dataset.sig = sig;
        instSel.innerHTML = (known ? '' :
          `<option value="__current__">${esc(inst.current || 'Program')}</option>`)
          + presets.map(p => `<option value="${esc(p.name)}">${esc(p.name)}</option>`).join('');
      }
      if (document.activeElement !== instSel) {
        instSel.value = known ? inst.current : '__current__';
      }
    }
    const instCur = $('instrument-current');
    if (instCur) {
      instCur.textContent = inst.current
        ? 'Current: ' + inst.current + ' (program ' + inst.program + ')' : '';
    }
    $('gain').value = s.config.gain;
    $('v-gain').textContent = Number(s.config.gain).toFixed(2);
    $('vol').value = s.config.sink_volume;
    $('v-vol').textContent = s.config.sink_volume + '%';
    $('chime').checked = !!s.config.chime;
    const dm = $('display-mode');
    if (dm && document.activeElement !== dm) dm.value = s.config.display || 'song';
    const km = $('volume-mode');
    if (km && document.activeElement !== km) km.value = s.config.volume_mode || 'master';
    $('log').textContent = (s.log || []).join('\n');
    $('log').scrollTop = $('log').scrollHeight;
  } catch (e) { /* keep last state */ }
}

async function loadSf() {
  try {
    const r = await api('/api/soundfonts');
    sfData = r.soundfonts; selSf = r.current;
    $('sf-list').innerHTML = sfData.map(f => `
      <label class="${f.path === selSf ? 'current' : ''}" data-path="${f.path}">
        <input type="radio" name="sf" value="${f.path}" ${f.path === selSf ? 'checked' : ''}>
        <span style="flex:1"><b>${f.name}</b>
        <small>${(f.size/1048576).toFixed(1)} MB &middot; ${f.dir}</small></span>
      </label>`).join('') || '<div class="hint">No soundfonts found.</div>';
    document.querySelectorAll('#sf-list label').forEach(l => {
      l.onclick = () => { selSf = l.dataset.path; };
    });
  } catch (e) { /* ignore */ }
}

function numbered(v){ return Number(v).toFixed(2); }

async function svc(action) {
  const names = {start:'Start', stop:'Stop', restart:'Restart'};
  try {
    await api('/api/service', {action});
    toast(names[action] + ' requested');
    setTimeout(refreshAll, 800);
    setTimeout(refreshAll, 6000);
  } catch (e) { toast(e.message, true); }
}

async function setInstrument(name) {
  if (!name || name === '__current__') return;
  try {
    const r = await api('/api/instrument', {preset: name});
    const cur = (r.instrument && r.instrument.current) || name;
    toast('Instrument: ' + cur);
    refreshAll();
  } catch (e) { toast(e.message, true); refreshAll(); }
}

async function applyGain() {
  try {
    await api('/api/config', {gain: parseFloat($('gain').value)});
    toast('Gain saved, synth restarting…');
    setTimeout(refreshAll, 1500); setTimeout(refreshAll, 14000);
  } catch (e) { toast(e.message, true); }
}

async function applyVol() {
  try {
    await api('/api/config', {sink_volume: parseInt($('vol').value)});
    toast('Volume applied');
    refreshAll();
  } catch (e) { toast(e.message, true); }
}

async function applySf() {
  if (!selSf) return;
  try {
    await api('/api/config', {soundfont: selSf});
    toast('Soundfont set, synth restarting…');
    setTimeout(refreshAll, 1500); setTimeout(refreshAll, 16000);
    loadSf();
  } catch (e) { toast(e.message, true); }
}

async function upload(input) {
  const f = input.files[0];
  if (!f) return;
  $('up').textContent = 'Uploading ' + f.name + '…';
  try {
    await api('/api/upload', f, true);
    $('up').textContent = 'Uploaded. Select it and press “Use selected”.';
    input.value = '';
    loadSf();
  } catch (e) {
    $('up').textContent = e.message;
    input.value = '';
  }
}

$('chime').addEventListener('change', async e => {
  try { await api('/api/config', {chime: e.target.checked}); toast('Chime ' + (e.target.checked ? 'on' : 'off')); }
  catch (err) { toast(err.message, true); }
});

$('gain').addEventListener('input', e => $('v-gain').textContent = numbered(e.target.value));
$('vol').addEventListener('input', e => $('v-vol').textContent = e.target.value + '%');

// ---- on-screen keyboard ----
const NAMES = ['C','C#','D','D#','E','F','F#','G','G#','A','A#','B'];
const WHITE = [0,2,4,5,7,9,11], BLACK = [1,3,6,8,10];
const OCT = 2, BASE = 48;      // C3..B4
const keysEl = $('keys');
const pressed = new Set();

for (let o = 0; o < OCT; o++) {
  WHITE.forEach((semi, i) => {
    const idx = o*7 + i, note = BASE + o*12 + semi;
    const d = document.createElement('div');
    d.className = 'wh'; d.style.left = (idx * (100/14)) + '%';
    d.dataset.note = note;
    d.innerHTML = '<span>' + NAMES[semi] + (Math.floor(note/12)-1) + '</span>';
    keysEl.appendChild(d);
  });
  BLACK.forEach(semi => {
    // white key index of the note just left of this black key
    const leftWhite = WHITE.filter(w => w < semi).length;   // 1..5
    const idx = o*7 + leftWhite;
    const note = BASE + o*12 + semi;
    const d = document.createElement('div');
    d.className = 'bk';
    d.style.left = 'calc(' + (idx * (100/14)) + '% - ' + (100/14*0.31) + '%)';
    d.dataset.note = note;
    keysEl.appendChild(d);
  });
}

function noteOn(note, vel) {
  if (pressed.has(note)) return;
  pressed.add(note);
  document.querySelectorAll('[data-note="'+note+'"]').forEach(e => e.classList.add('down'));
  api('/api/midi', {type:'note_on', note, velocity: vel || 90}).catch(e => toast(e.message, true));
}
function noteOff(note) {
  if (!pressed.has(note)) return;
  pressed.delete(note);
  document.querySelectorAll('[data-note="'+note+'"]').forEach(e => e.classList.remove('down'));
  api('/api/midi', {type:'note_off', note}).catch(() => {});
}

keysEl.querySelectorAll('[data-note]').forEach(el => {
  const n = parseInt(el.dataset.note);
  el.addEventListener('pointerdown', e => { e.preventDefault(); el.setPointerCapture(e.pointerId); noteOn(n); });
  el.addEventListener('pointerup', e => { e.preventDefault(); noteOff(n); });
  el.addEventListener('pointercancel', () => noteOff(n));
  el.addEventListener('pointerleave', e => { if (e.buttons === 0) noteOff(n); });
});

const KEYMAP = {a:0,w:1,s:2,e:3,d:4,f:5,t:6,g:7,y:8,h:9,u:10,j:11,k:12};
document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT' || e.repeat) return;
  const off = KEYMAP[e.key.toLowerCase()];
  if (off !== undefined) { e.preventDefault(); noteOn(BASE + off, 90); }
});
document.addEventListener('keyup', e => {
  const off = KEYMAP[e.key.toLowerCase()];
  if (off !== undefined) noteOff(BASE + off);
});

function chord() {
  [60, 64, 67, 72].forEach(n => noteOn(n, 85));
  setTimeout(() => [60, 64, 67, 72].forEach(noteOff), 900);
}
function panic() {
  pressed.forEach(n => noteOff(n));
  api('/api/midi', {type:'all_notes_off'}).then(() => toast('All notes off')).catch(e => toast(e.message, true));
}

// ---- music player ----
let musicState = null;
let openTrackId = null;

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), ss = sec % 60;
  return h ? (h + ':' + String(m).padStart(2,'0') + ':' + String(ss).padStart(2,'0'))
           : (m + ':' + String(ss).padStart(2,'0'));
}
let musicSeekDragging = false;
function musicSeekPreview(v) {
  musicSeekDragging = true;
  const dur = (musicState && musicState.duration_s) || 0;
  const sec = dur ? (Number(v) / 1000) * dur : 0;
  const el = $('music-elapsed'); if (el) el.textContent = fmtTime(sec);
}
async function musicSeekCommit(v) {
  musicSeekDragging = false;
  const dur = (musicState && musicState.duration_s) || 0;
  if (!dur) return;
  const sec = (Number(v) / 1000) * dur;
  try { renderMusic(await api('/api/music', {action:'seek', value: sec})); }
  catch (e) { toast(e.message, true); }
}
function renderMusic(s) {
  musicState = s;
  const hasCurrent = s && s.current >= 0 && s.name;
  const playing = !!(s && s.playing);
  const paused = !!(s && s.paused);
  dot($('d-music'), playing ? 'ok' : (paused ? 'warn' : ''));
  $('t-music').textContent = playing ? 'playing' : (paused ? 'paused' : 'stopped');
  $('music-play').textContent = playing ? 'Pause' : (paused ? 'Resume' : 'Play');
  $('music-now').textContent = hasCurrent ? s.name : 'No track selected.';
  const dur = Number(s && s.duration_s) || 0;
  const elp = Math.min(Number(s && s.elapsed_s) || 0, dur || Infinity);
  const seek = $('music-seek');
  if (seek) {
    seek.disabled = !dur || !hasCurrent;
    if (!musicSeekDragging) {
      seek.value = dur ? Math.round((elp / dur) * 1000) : 0;
      const el = $('music-elapsed'); if (el) el.textContent = fmtTime(elp);
      const du = $('music-duration'); if (du) du.textContent = fmtTime(dur);
    }
  }
  const sp = $('music-source-pill');
  if (hasCurrent && s.source) {
    sp.style.display = '';
    $('t-music-source').textContent = 'source: ' + s.source;
  } else {
    sp.style.display = 'none';
  }
  const shBtn = $('music-shuffle'), rpBtn = $('music-repeat');
  if (shBtn) {
    shBtn.textContent = s.shuffle ? 'Shuffle on' : 'Shuffle';
    shBtn.className = s.shuffle ? 'primary' : '';
  }
  if (rpBtn) {
    const rep = s.repeat || 'off';
    rpBtn.textContent = 'Repeat: ' + rep;
    rpBtn.className = rep === 'off' ? '' : 'primary';
  }
  const upEl = $('music-upnext');
  if (upEl) {
    upEl.textContent = s.fading ? 'Crossfading…'
      : (s.up_next_name ? 'Up next: ' + s.up_next_name : '');
  }
  // music volume slider + playlist select (rebuilt only when options change)
  const volEl = $('music-vol');
  if (volEl && document.activeElement !== volEl) {
    volEl.value = s.volume == null ? 100 : s.volume;
    $('music-vol-v').textContent = volEl.value + '%';
  }
  const xfSel = $('music-crossfade');
  if (xfSel && document.activeElement !== xfSel && s.crossfade_s != null) {
    xfSel.value = String(s.crossfade_s);
  }
  const plSel = $('music-playlist');
  if (plSel) {
    const lists = s.playlists || [];
    const sig = lists.map((p, i) => (p.digit == null ? i + 1 : p.digit) + ':' + p.name + ':' + p.count).join('|');
    if (plSel.dataset.sig !== sig) {
      plSel.dataset.sig = sig;
      plSel.innerHTML = '<option value="__all__">0. All tracks</option>' + lists.map((p, i) =>
        `<option value="${p.name === '' ? '__top__' : esc(p.name)}">${p.digit == null ? i + 1 : p.digit}. ${esc(p.name || '(top level)')} (${p.count})</option>`
      ).join('');
    }
    const want = s.playlist == null ? '__all__' : (s.playlist === '' ? '__top__' : s.playlist);
    if (document.activeElement !== plSel) plSel.value = want;
  }

  renderQueueHistory(s);
  const tracks = (s && s.tracks) || [];
  if (!tracks.length) {
    $('music-list').innerHTML = '<div class="hint">No music files found. Upload audio or insert a USB stick and press Rescan.</div>';
    return;
  }
  const q = (($('music-search') || {}).value || '').trim().toLowerCase();
  const activePl = s.playlist;   // null = all tracks
  const shown = tracks.map((t, i) => ({t, i})).filter(({t}) =>
    (activePl == null || (t.folder || '') === activePl) &&
    (!q || t.name.toLowerCase().includes(q) || (t.source || '').includes(q) ||
     (t.folder || '').toLowerCase().includes(q)));
  if (!shown.length) {
    $('music-list').innerHTML = '<div class="hint">' +
      (q ? 'No tracks match “' + esc(q) + '”.' : 'No tracks in this playlist.') + '</div>';
    return;
  }
  $('music-list').innerHTML = shown.map(({t, i}) => {
    const cur = s.current === i;
    const prefix = cur ? (playing ? '&#9654; ' : (paused ? '&#10074;&#10074; ' : '&bull; ')) : '';
    const open = openTrackId === t.id;
    const style = 'border-radius:10px; justify-content:flex-start; cursor:pointer;'
      + (cur ? ' border-color:#2c5a48; background:#182b24;' : '');
    const actions = open ? `<div class="row" style="padding:0 10px 10px 10px; gap:8px">
        <button class="primary" onclick="event.stopPropagation(); jumpToTrack(${t.id})">Jump to this song</button>
        <button onclick="event.stopPropagation(); musicAction('queue_insert', ${t.id})">Play next</button>
        <button onclick="event.stopPropagation(); musicAction('queue_add', ${t.id})">Add to queue</button>
        <button onclick="event.stopPropagation(); downloadTrack(${t.id})">Download</button>
        <button class="danger" onclick="event.stopPropagation(); deleteTrack(${t.id})">Delete</button>
      </div>` : '';
    return `<div style="margin-bottom:6px">
      <div class="pill" style="${style}" onclick="toggleTrackActions(${t.id})" title="Click for play / queue / download / delete">
        <span style="flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap">${prefix}${esc(t.name)}</span>
        <small style="color:var(--muted); margin-left:10px">${esc(t.source)}</small>
      </div>${actions}
    </div>`;
  }).join('');
}

function renderQueueHistory(s) {
  const qEl = $('music-queue-list');
  if (qEl) {
    const queue = (s && s.queue) || [];
    if (!queue.length) {
      qEl.innerHTML = '<div class="hint">Queue is empty.</div>';
    } else {
      qEl.innerHTML = queue.map((item, i) => `
        <div class="row" style="margin-bottom:6px">
          <span style="flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap">${i + 1}. ${esc(item.name || item.id)}</span>
          <button onclick="event.stopPropagation(); moveQueueItem(${i}, ${i - 1})" ${i === 0 ? 'disabled' : ''} title="Move up">&#8593;</button>
          <button onclick="event.stopPropagation(); moveQueueItem(${i}, ${i + 1})" ${i === queue.length - 1 ? 'disabled' : ''} title="Move down">&#8595;</button>
          <button onclick="event.stopPropagation(); musicAction('queue_remove', ${i})">Remove</button>
        </div>`).join('');
    }
  }
  const hEl = $('music-history-list');
  if (hEl) {
    const history = (s && s.history) || [];
    if (!history.length) {
      hEl.innerHTML = '<div class="hint">Nothing played yet.</div>';
    } else {
      hEl.innerHTML = history.map(item => `
        <div class="row" style="margin-bottom:6px">
          <button style="flex:1; text-align:left" onclick="jumpToTrack(${item.id})">${esc(item.name || item.id)}</button>
        </div>`).join('');
    }
  }
}

async function moveQueueItem(from, to) {
  musicAction('queue_move', {from, to});
}

async function saveQueue() {
  const name = prompt('Save queue as (folder name, blank for a timestamp):');
  if (name === null) return;
  try {
    const r = await api('/api/music', {action: 'queue_save', value: name});
    if (r && r.folder) {
      toast('Saved queue to ' + r.folder + ' (' + (r.count || 0) + ' tracks)');
    } else {
      toast('Queue saved');
    }
    if (r) renderMusic(r);
  } catch (e) { toast(e.message, true); }
}

let libraryHealthTimer = null;
function fmtLibraryDuration(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), ss = sec % 60;
  return h ? (h + ':' + String(m).padStart(2, '0')) : fmtTime(sec);
}
function renderLibraryHealth(job) {
  const statusEl = $('library-health-status');
  const countEl = $('library-health');
  const detailsEl = $('library-health-details');
  if (!statusEl || !countEl || !detailsEl) return;
  if (!job) { statusEl.textContent = ''; return; }
  if (job.status === 'idle') {
    statusEl.textContent = 'Library not checked yet.';
    detailsEl.style.display = 'none';
    detailsEl.textContent = '';
    return;
  }
  if (job.status === 'running') {
    statusEl.textContent = 'Checking library…';
    return;
  }
  if (job.status === 'done') {
    const dups = job.duplicates || [];
    const corrupt = job.corrupt || [];
    const missing = job.missing || [];
    statusEl.textContent = 'Library check complete.';
    countEl.textContent = 'Tracks: ' + (job.total_tracks || 0)
      + ' · Total time: ' + fmtLibraryDuration(job.total_duration_s)
      + ' · Duplicates: ' + dups.length
      + ' · Corrupt: ' + corrupt.length
      + ' · Missing: ' + missing.length;
    const lines = [];
    dups.slice(0, 20).forEach(d => {
      lines.push('Duplicate (' + d.size + ' bytes, ' + fmtLibraryDuration(d.duration_s) + '):');
      (d.paths || []).slice(0, 10).forEach(p => lines.push('  ' + p));
    });
    if (dups.length > 20) lines.push('… and ' + (dups.length - 20) + ' more duplicate groups');
    corrupt.slice(0, 20).forEach(p => lines.push('Corrupt: ' + p));
    if (corrupt.length > 20) lines.push('… and ' + (corrupt.length - 20) + ' more corrupt files');
    missing.slice(0, 20).forEach(p => lines.push('Missing: ' + p));
    if (missing.length > 20) lines.push('… and ' + (missing.length - 20) + ' more missing files');
    if (job.error) lines.push('Error: ' + job.error);
    detailsEl.textContent = lines.join('\n');
    detailsEl.style.display = lines.length ? '' : 'none';
  }
}
async function pollLibraryHealth() {
  try {
    const job = await api('/api/library-health');
    renderLibraryHealth(job);
    if (job.status === 'running') {
      libraryHealthTimer = setTimeout(pollLibraryHealth, 2000);
    } else {
      libraryHealthTimer = null;
    }
  } catch (e) {
    libraryHealthTimer = null;
    toast(e.message, true);
  }
}
async function startLibraryHealth() {
  try {
    const job = await api('/api/library-health', {});
    renderLibraryHealth(job);
    if (job.status === 'running') {
      if (libraryHealthTimer) clearTimeout(libraryHealthTimer);
      libraryHealthTimer = setTimeout(pollLibraryHealth, 2000);
    }
  } catch (e) { toast(e.message, true); }
}

function trackById(id) {
  return ((musicState && musicState.tracks) || []).find(t => t.id === id) || null;
}

function toggleTrackActions(id) {
  openTrackId = openTrackId === id ? null : id;
  if (musicState) renderMusic(musicState);
}

async function jumpToTrack(id) {
  try {
    openTrackId = null;
    renderMusic(await api('/api/music', {action: 'select', id}));
    toast('Playing ' + (musicState.name || 'track'));
  } catch (e) { toast(e.message, true); }
}

function downloadTrack(id) {
  const t = trackById(id);
  downloadWithPin('/api/music/download?id=' + encodeURIComponent(id),
                  t ? t.name : 'track');
}

async function deleteTrack(id) {
  const t = trackById(id);
  if (!t) return;
  if (!confirm('Delete "' + t.name + '"?')) return;
  try {
    openTrackId = null;
    renderMusic(await api('/api/music', {action: 'delete', id}));
    toast('Deleted ' + t.name);
  } catch (e) { toast(e.message, true); }
}

async function loadMusic() {
  try {
    renderMusic(await api('/api/music'));
  } catch (e) { /* keep last state */ }
}

async function musicAction(action, value) {
  const body = {action};
  if (value !== undefined) body.value = value;
  try {
    renderMusic(await api('/api/music', body));
  } catch (e) { toast(e.message, true); }
}

async function toggleShuffle() {
  musicAction('shuffle', !(musicState && musicState.shuffle));
}

async function cycleRepeat() {
  const cur = (musicState && musicState.repeat) || 'off';
  const next = cur === 'off' ? 'all' : (cur === 'all' ? 'one' : 'off');
  musicAction('repeat', next);
}

async function setMusicVolume(v) {
  musicAction('volume', parseInt(v, 10));
}

async function setCrossfade(v) {
  try {
    await api('/api/config', {crossfade_seconds: parseInt(v, 10)});
    toast(parseInt(v, 10) ? 'Crossfade ' + v + 's' : 'Crossfade off');
  } catch (e) { toast(e.message, true); }
  refreshAll();
}

async function setPlaylist(v) {
  musicAction('playlist', v);
}

async function saveDisplay() {
  try {
    await api('/api/config', {display: $('display-mode').value});
    toast($('display-mode').value === 'off' ? 'A49 display off' : 'A49 display: now playing');
  } catch (e) { toast(e.message, true); refreshAll(); }
}

async function saveVolumeMode() {
  try {
    await api('/api/config', {volume_mode: $('volume-mode').value});
    toast('Pad volume keys steer: ' + $('volume-mode').value);
  } catch (e) { toast(e.message, true); refreshAll(); }
}

// ---- numpad: key map, PIN and lights ----
let padData = null, padLights = null;

function rgbHex(r, g, b) {
  const h = n => Math.max(0, Math.min(255, Number(n) || 0)).toString(16).padStart(2, '0');
  return '#' + h(r) + h(g) + h(b);
}

function hexRgb(hex) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(String(hex || ''));
  if (!m) return [255, 255, 255];
  return [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)];
}

function paintLights() {
  const map = new Map(((padLights && padLights.leds) || []).map(l => [l.id, l]));
  document.querySelectorAll('#pad-grid input.pad-colour').forEach(inp => {
    const led = map.get(Number(inp.dataset.led));
    if (led) inp.value = rgbHex(led.r, led.g, led.b);
  });
  const el = $('pad-light-state');
  if (!padLights || !padLights.available) {
    el.textContent = 'numpad not connected';
  } else if (padLights.error) {
    el.textContent = padLights.error;
  } else {
    el.textContent = 'connected · ' + (padLights.leds || []).length + ' keys';
  }
}

function renderPad() {
  if (!padData) return;
  const km = padData.keymap || {};
  const actions = padData.actions || [];
  $('pad-grid').innerHTML = (padData.positions || []).map(p => {
    let control;
    if (p.fixed) {
      control = `<div class="hint" style="margin:0;font-size:11px">${esc(p.note || 'fixed')}</div>`;
    } else {
      const opts = ['<option value="">—</option>'].concat(actions.map(a =>
        `<option value="${esc(a.id)}"${km[p.key] === a.id ? ' selected' : ''}>${esc(a.label)}</option>`
      )).join('');
      control = `<select data-key="${esc(p.key)}" onchange="$('pad-saved').textContent='unsaved'">${opts}</select>`;
    }
    return `<div class="pad-cell${p.fixed ? ' fixed' : ''}">
      <div class="pad-key">${esc(p.label)} <span style="color:var(--muted);font-weight:400">#${p.pos}</span></div>
      ${control}
      <input type="color" class="pad-colour" data-led="${p.pos - 1}" title="light for key ${p.pos}" onchange="$('pad-light-state').textContent='unsaved colours'">
    </div>`;
  }).join('');
  paintLights();
  $('pad-code-state').textContent = padData.code && padData.code.custom
    ? 'custom code set' : 'default code (2327)';
  const wp = padData.web_pin || {};
  $('web-pin-state').textContent = wp.env
    ? 'panel PIN set via PIANO_WEB_PIN environment variable'
    : (wp.set ? 'panel PIN set' : 'no panel PIN (open on the LAN)');
}

async function loadPad() {
  try {
    padData = await api('/api/pad');
    renderPad();
  } catch (e) { toast(e.message, true); }
  await loadLights();
}

async function loadLights() {
  try {
    padLights = await api('/api/pad/lights');
  } catch (e) {
    padLights = {available: false, error: e.message, leds: []};
  }
  paintLights();
}

async function savePad() {
  const keymap = {};
  document.querySelectorAll('#pad-grid select[data-key]').forEach(s => {
    if (s.value) keymap[s.dataset.key] = s.value;
  });
  try {
    padData = await api('/api/pad/keymap', {keymap});
    renderPad();
    $('pad-saved').textContent = 'Saved · pad restarted locked';
    toast('Numpad keys saved');
  } catch (e) { toast(e.message, true); }
}

async function resetPad() {
  if (!confirm('Restore the default key map?')) return;
  try {
    padData = await api('/api/pad/keymap', {reset: true});
    renderPad();
    $('pad-saved').textContent = 'Defaults restored';
    toast('Default keys restored');
  } catch (e) { toast(e.message, true); }
}

async function saveCode() {
  const code = $('pad-code').value.trim();
  if (!/^\d{4,12}$/.test(code)) {
    toast('Code must be 4–12 digits', true);
    return;
  }
  try {
    const r = await api('/api/pad/code', {code});
    $('pad-code').value = '';
    padData.code = r.code;
    $('pad-code-state').textContent = 'custom code set';
    toast('PIN code saved · pad locked');
  } catch (e) { toast(e.message, true); }
}

async function resetCode() {
  if (!confirm('Use the default code 2327?')) return;
  try {
    const r = await api('/api/pad/code', {reset: true});
    padData.code = r.code;
    $('pad-code-state').textContent = 'default code (2327)';
    toast('Default code restored · pad locked');
  } catch (e) { toast(e.message, true); }
}

async function saveWebPin() {
  const pin = $('web-pin').value.trim();
  if (!/^\d{4,12}$/.test(pin)) {
    toast('Panel PIN must be 4–12 digits', true);
    return;
  }
  try {
    const r = await api('/api/web-pin', {pin});
    $('web-pin').value = '';
    sessionStorage.setItem('pianoPin', pin);
    padData.web_pin = r.web_pin;
    $('web-pin-state').textContent = 'panel PIN set';
    toast('Panel PIN saved · this tab is authorised');
  } catch (e) { toast(e.message, true); }
}

async function resetWebPin() {
  if (!confirm('Disable the panel PIN? Anyone on the LAN can then change settings.')) return;
  try {
    const r = await api('/api/web-pin', {reset: true});
    sessionStorage.removeItem('pianoPin');
    padData.web_pin = r.web_pin;
    $('web-pin-state').textContent = 'no panel PIN (open on the LAN)';
    toast('Panel PIN disabled');
  } catch (e) { toast(e.message, true); }
}

async function loadHealth() {
  try {
    const h = await api('/api/health');
    const lines = [
      'piano service: ' + h.piano_service + '    pad service: ' + h.pad_service + '    web service: ' + h.web_service,
      'numpad: ' + (h.pad_connected ? 'connected (' + h.pad_node + ')' : 'not connected')
        + '    pad: ' + (h.pad_locked == null ? '?' : (h.pad_locked ? 'locked' : 'unlocked'))
        + '    hotspot: ' + (h.wifi_hotspot ? 'on (Piano @ 10.42.0.1)' : 'off')
        + '    pad PIN: ' + (h.pad_code_custom ? 'custom' : 'default 2327')
        + '    panel PIN: ' + (h.web_pin_set ? 'set' : 'not set'),
      'lights saved: ' + (h.lights_saved ? 'yes' : 'no')
        + '    tracks: ' + h.music_tracks + (h.music_playing ? ' (playing)' : ''),
      'soundfont: ' + (h.soundfont || '?') + '    gain: ' + h.gain + '    volume: ' + h.sink_volume + '%',
      'disk free: ' + (h.disk_free_mb == null ? '?' : h.disk_free_mb + ' MB')
        + ' / ' + (h.disk_total_mb == null ? '?' : h.disk_total_mb + ' MB')
        + '    CPU temp: ' + (h.cpu_temp_c == null ? '?' : h.cpu_temp_c + ' °C')
        + '    panel uptime: ' + Math.floor((h.uptime_s || 0) / 60) + ' min',
    ];
    $('health').textContent = lines.join('\n');
    const off = h.power === 'off';
    const pState = $('power-state'), pDot = $('power-dot'), pBtn = $('power-toggle');
    if (pState) pState.textContent = off ? 'off' : 'on';
    if (pDot) pDot.className = 'dot' + (off ? ' bad' : ' ok');
    if (pBtn) pBtn.textContent = off ? 'Power on' : 'Power off';
  } catch (e) { $('health').textContent = 'Health unavailable: ' + e.message; }
}

async function togglePower() {
  try {
    const r = await api('/api/power', {action: 'toggle'});
    toast(r.power === 'off' ? 'Appliance off' : 'Appliance on');
    loadHealth();
  } catch (e) { toast(e.message, true); }
}

async function checkUpdates() {
  try {
    const r = await api('/api/update', {});
    toast(r.started ? 'Self-update started — watch piano-update.log; services will restart'
                    : 'Self-update helper not available on this Pi yet');
  } catch (e) { toast(e.message, true); }
}

async function toggleWifi() {
  try {
    const r = await api('/api/wifi', {});
    toast(r.started ? 'WiFi hotspot toggled — join "Piano" (piano1234), then piano.local or 10.42.0.1'
                    : 'WiFi hotspot helper not available on this Pi yet');
    setTimeout(loadHealth, 3000);
  } catch (e) { toast(e.message, true); }
}

function downloadBackup() {
  downloadWithPin('/api/backup', 'piano-backup.zip');
}

function scaledColour(hex) {
  const pct = Number($('pad-light-bright').value) || 100;
  return hexRgb(hex).map(v => Math.round(v * pct / 100));
}

async function applyLightsAll() {
  try {
    padLights = await api('/api/pad/lights', {all: scaledColour($('pad-light-colour').value)});
    paintLights();
    toast('Lights applied to all keys');
  } catch (e) { toast(e.message, true); }
}

async function applyLightsGrid() {
  const leds = {};
  document.querySelectorAll('#pad-grid input.pad-colour').forEach(inp => {
    leds[inp.dataset.led] = hexRgb(inp.value);
  });
  try {
    padLights = await api('/api/pad/lights', {leds});
    paintLights();
    toast('Per-key colours applied');
  } catch (e) { toast(e.message, true); }
}

async function applyLightsOff() {
  try {
    padLights = await api('/api/pad/lights', {all: [0, 0, 0]});
    paintLights();
    toast('Lights off');
  } catch (e) { toast(e.message, true); }
}

async function restoreLights() {
  try {
    padLights = await api('/api/pad/lights', {restore: true});
    paintLights();
    toast('Saved colours restored');
  } catch (e) { toast(e.message, true); }
}

async function uploadMusic(input) {
  const files = Array.from(input.files || []);
  if (!files.length) return;
  let ok = 0, lastErr = null;
  for (let i = 0; i < files.length; i++) {
    const f = files[i];
    $('music-up').textContent = 'Uploading ' + (i + 1) + '/' + files.length + ': ' + f.name + '…';
    try {
      const r = await pinFetch('/api/music/upload', {
        method: 'POST',
        headers: {'X-Filename': f.name, 'Content-Type': 'application/octet-stream'},
        body: f
      });
      const j = await r.json().catch(() => ({error: r.statusText}));
      if (!r.ok || j.error) throw new Error(j.error || r.statusText);
      if (j.snapshot) renderMusic(j.snapshot);
      ok++;
    } catch (e) { lastErr = e; }
  }
  input.value = '';
  if (lastErr && ok === 0) {
    $('music-up').textContent = lastErr.message;
    toast(lastErr.message, true);
  } else if (lastErr) {
    $('music-up').textContent = 'Uploaded ' + ok + '/' + files.length + ' files; last error: ' + lastErr.message;
    toast('Some uploads failed', true);
  } else {
    $('music-up').textContent = 'Uploaded ' + ok + ' file' + (ok === 1 ? '' : 's') + '.';
    toast('Music uploaded');
  }
  loadMusic();
}

refreshAll();
loadSf();
loadMusic();
loadPad();
loadHealth();
setInterval(refreshAll, 4000);
setInterval(loadMusic, 4000);
setInterval(loadHealth, 15000);
</script>
</body>
</html>
"""


def main():
    port = int(os.environ.get("PIANO_WEB_PORT", "80"))
    # Lighting (incl. the locked scheme) is owned by piano-pad.py, which
    # applies it at startup, on (re)attach and on every lock toggle.  The
    # panel deliberately does not apply saved colours here, or it would race
    # the daemon and could show "unlocked" colours while the pad is locked.
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"piano-web listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
