#!/usr/bin/env python3
"""Numpad MQ -> piano.local controller.

Reads key events straight from the SayoDevice numpad and calls the piano
web API.  Standard library only, no extra packages.

    piano-pad.py            run the daemon (systemd user service)
    piano-pad.py --learn    print the key name of every key you press
    piano-pad.py --once     run in the foreground, verbose
"""

import fcntl
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from pad_config import (
    CODE_PATH,
    CONFIG_DIR,
    DEFAULT_CODE,
    DEFAULT_KEYMAP,
    KEYMAP_PATH,
    POSITIONS,
    STATUS_PATH,
)
import sayo_lights

# Physical key name -> LED index (position 1 is LED 0).
KEY_TO_LED = {p["key"]: p["pos"] - 1 for p in POSITIONS}

PIANO_URL = os.environ.get("PIANO_URL", "http://piano.local")
DEVICE_MATCH = os.environ.get("PIANO_PAD_MATCH", "SayoDevice Numpad")
GRAB = os.environ.get("PIANO_PAD_GRAB", "0") in ("1", "yes", "true", "on")

DIGIT_KEYS = {
    "KEY_KP0": "0",
    "KEY_KP1": "1",
    "KEY_KP2": "2",
    "KEY_KP3": "3",
    "KEY_KP4": "4",
    "KEY_KP5": "5",
    "KEY_KP6": "6",
    "KEY_KP7": "7",
    "KEY_KP8": "8",
    "KEY_KP9": "9",
}

HEADER = "/usr/include/linux/input-event-codes.h"
EVENT = struct.Struct("llHHi")          # struct input_event, 64-bit
EV_KEY = 0x01
EVIOCGRAB = 0x40044590                  # _IOW('E', 0x90, int)

# DEFAULT_KEYMAP lives in pad_config.py so the web panel edits the same set.

# Factory reset is a two-step confirm: pressing the reset key only *arms*
# it (all keys flash red); typing the pad code again within the window
# executes it.  Pure state machine, unit-tested without hardware.
RESET_ARM_SECONDS = 15.0
RESET_FLASH_RGB = [255, 0, 0]
RESET_FLASH_OFF_RGB = [0, 0, 0]


class ResetGate:
    """One-shot timed gate for confirming a factory reset by PIN re-entry."""

    def __init__(self, window=RESET_ARM_SECONDS):
        self.window = float(window)
        self.deadline = None
        self.generation = 0

    def begin(self, now):
        """Arm (or, press again, disarm).  Returns True when now armed."""
        if self.is_pending(now):
            self.cancel()
            return False
        self.deadline = now + self.window
        self.generation += 1
        return True

    def is_pending(self, now):
        return self.deadline is not None and now < self.deadline

    def confirm(self, now):
        """Consume the gate: True only when armed and still in the window."""
        if not self.is_pending(now):
            self.deadline = None
            return False
        self.cancel()
        return True

    def cancel(self):
        self.deadline = None
        self.generation += 1


def _autolock_seconds_from_env():
    try:
        return float(os.environ.get("PIANO_PAD_AUTOLOCK_SECONDS", "15.0"))
    except (TypeError, ValueError):
        return 15.0


AUTOLOCK_SECONDS = _autolock_seconds_from_env()


class IdleTimer:
    """Track last pad activity; expire after a window of inactivity.

    Pure state machine (like ResetGate), unit-tested without hardware.
    ``touch(now)`` records activity.  ``expired(now, locked)`` is True
    only when unlocked, activity was recorded, and at least ``window``
    seconds have elapsed since the last touch.
    """

    def __init__(self, window=AUTOLOCK_SECONDS):
        self.window = float(window)
        self.last_activity = None

    def touch(self, now):
        self.last_activity = now

    def expired(self, now, locked=False):
        if locked or self.last_activity is None:
            return False
        return now - self.last_activity >= self.window

    # Alias following the ResetGate-style predicate naming.
    def is_expired(self, now, locked=False):
        return self.expired(now, locked)


# Holding a volume key ramps the volume: the initial press adjusts once,
# then adjust_volume(+-5) re-fires every VOLUME_RAMP_MS until release.
# Software-side only -- device autorepeat (value=2) events stay ignored.
VOLUME_RAMP_MS = 150
VOLUME_DELTAS = {"volume_up": 5, "volume_down": -5}


class VolumeHoldTracker:
    """Track a held volume key and when its next ramp step is due.

    Pure state machine (like ResetGate/IdleTimer), unit-tested without
    hardware.  ``press(key, action, now)`` records a volume_up/down press
    (replacing any previously held volume key); other actions are ignored.
    ``release(key)`` clears the hold when that key is released.
    ``due(now, locked, power_off)`` returns a list with one volume delta
    when a ramp step is due, else an empty list.  While locked or powered
    off it returns [] without consuming the pending step, so ramping
    pauses (single step, no catch-up burst) and resumes when ungated.
    ``now`` values are monotonic seconds, like IdleTimer/ResetGate.
    """

    def __init__(self, interval_ms=VOLUME_RAMP_MS, interval_seconds=None):
        if interval_seconds is not None:
            interval_ms = float(interval_seconds) * 1000.0
        self.interval_ms = float(interval_ms)
        self.interval = self.interval_ms / 1000.0
        self.interval_seconds = self.interval
        self._key = None
        self._action = None
        self._delta = 0
        self._pressed_at = None
        self._next_due = None

    @property
    def held_key(self):
        return self._key

    # Short aliases for convenience in daemon()/tests.
    @property
    def key(self):
        return self._key

    @property
    def held_action(self):
        return self._action

    @property
    def action(self):
        return self._action

    @property
    def pressed_at(self):
        return self._pressed_at

    def __bool__(self):
        return self._key is not None

    def is_held(self, key=None):
        if self._key is None:
            return False
        return key is None or key == self._key

    def press(self, key, action, now=None):
        """Record a volume-key press.  True when a hold was recorded."""
        delta = VOLUME_DELTAS.get(action)
        if delta is None:
            return False
        if now is None:
            now = time.monotonic()
        self._key = key
        self._action = action
        self._delta = delta
        self._pressed_at = now
        self._next_due = now + self.interval
        return True

    def release(self, key=None):
        """Clear the hold (only when `key` is the held key, if given)."""
        if self._key is None:
            return False
        if key is not None and key != self._key:
            return False
        self._key = None
        self._action = None
        self._delta = 0
        self._pressed_at = None
        self._next_due = None
        return True

    # Alias: releasing/clearing are the same "stop tracking" operation.
    def clear(self, key=None):
        return self.release(key)

    def due(self, now=None, locked=False, power_off=False):
        """[delta] when a ramp step is due now, else []."""
        if now is None:
            now = time.monotonic()
        if locked or power_off or self._key is None or self._next_due is None:
            return []
        # 1e-6 s tolerance: float addition at a large monotonic base
        # (e.g. 100.15 + 0.15) can land a hair past the exact boundary.
        if now + 1e-6 < self._next_due:
            return []
        delta = self._delta
        # Reschedule from now (not += interval) so a blocked loop or a
        # long gated stretch yields one step, never a catch-up burst.
        self._next_due = now + self.interval
        return [delta]


# --------------------------------------------------------------------------- #
def key_names():
    names = {}
    try:
        with open(HEADER, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r"#define\s+(KEY_\w+|BTN_\w+)\s+(0x[0-9a-fA-F]+|\d+)\s*$",
                             line)
                if m:
                    names.setdefault(int(m.group(2), 0), m.group(1))
    except OSError:
        pass
    return names


KEYS = key_names()


def find_device():
    base = "/sys/class/input"
    try:
        entries = sorted(os.listdir(base))
    except OSError:
        return None
    for entry in entries:
        if not entry.startswith("event"):
            continue
        dev = os.path.join(base, entry)
        try:
            with open(os.path.join(dev, "device", "name"), encoding="utf-8") as fh:
                name = fh.read().strip()
        except OSError:
            continue
        if DEVICE_MATCH.lower() not in name.lower():
            continue
        try:
            with open(os.path.join(dev, "device", "capabilities", "key")) as fh:
                caps = fh.read().strip()
        except OSError:
            caps = ""
        if caps and caps != "0":
            return "/dev/input/" + entry, name
    return None


def load_keymap():
    if not os.path.exists(KEYMAP_PATH):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(KEYMAP_PATH, "w", encoding="utf-8") as fh:
            json.dump(DEFAULT_KEYMAP, fh, indent=2, sort_keys=True)
            fh.write("\n")
        return dict(DEFAULT_KEYMAP)
    try:
        with open(KEYMAP_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return dict(DEFAULT_KEYMAP)


def load_code():
    code = os.environ.get("PIANO_PAD_CODE")
    if code is None:
        try:
            with open(CODE_PATH, encoding="utf-8") as fh:
                code = fh.read()
        except OSError:
            code = None
    if code is None:
        code = DEFAULT_CODE
    code = re.sub(r"\D", "", code.strip())
    if not code:
        code = DEFAULT_CODE
    return code


# --------------------------------------------------------------------------- #
def _web_pin():
    try:
        with open(os.path.expanduser("~/.config/piano/web-pin"),
                  encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def api(path, payload=None, method=None, timeout=4):
    url = PIANO_URL.rstrip("/") + path
    data = None
    headers = {}
    pin = _web_pin()
    if pin:
        headers["X-Piano-Pin"] = pin
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def write_pad_status(locked):
    """Publish lock state for the panel/A49 display (best effort)."""
    try:
        os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"locked": bool(locked), "ts": int(time.time())}, fh)
        os.replace(tmp, STATUS_PATH)
    except OSError:
        pass


def adjust_volume(delta):
    """Pad +5%/−5% keys: exactly one volume per volume_mode.

    "master" (startup default) moves the master sink volume; "piano" only
    FluidSynth's stream volume; "music" only the music volume.  SWITCH
    cycles master -> piano -> music.
    """
    state = api("/api/state")
    cfg = state.get("config", {})
    mode = cfg.get("volume_mode")
    if mode not in ("master", "piano", "music"):
        mode = "master"                    # also migrates the old "both"
    if mode == "master":
        volume = cfg.get("sink_volume", state.get("volume", 80))
        target = max(0, min(100, int(volume) + delta))
        api("/api/config", {"sink_volume": target})
        part = f"master {volume}%->{target}%"
    elif mode == "piano":
        # Piano volume is FluidSynth's own stream gain, NOT the master sink
        # (the sink would audibly move the music too).
        volume = cfg.get("piano_volume", 100)
        target = max(0, min(100, int(volume) + delta))
        api("/api/config", {"piano_volume": target})
        part = f"piano {volume}%->{target}%"
    else:                                  # music
        snap = api("/api/music")
        current = int(snap.get("volume", 100))
        target = max(0, min(100, current + delta))
        if target != current:
            api("/api/music", {"action": "volume", "value": target})
        part = f"music {current}%->{target}%"
    log(f"volume ({mode}): {part}")


def send_notes(notes, velocity=85, hold=0.9):
    for note in notes:
        api("/api/midi", {"type": "note_on", "note": note, "velocity": velocity})
    time.sleep(hold)
    for note in notes:
        api("/api/midi", {"type": "note_off", "note": note})


def action_toggle():
    state = api("/api/state")
    if state.get("service") == "active":
        api("/api/service", {"action": "stop"})
        log("piano stopped")
    else:
        api("/api/service", {"action": "start"})
        log("piano started")


ACTION_HANDLERS = {
    "volume_up": lambda: adjust_volume(+5),
    "volume_down": lambda: adjust_volume(-5),
    "restart": lambda: (api("/api/service", {"action": "restart"}),
                        log("piano restarted")),
    "start": lambda: (api("/api/service", {"action": "start"}),
                      log("piano started")),
    "stop": lambda: (api("/api/service", {"action": "stop"}),
                     log("piano stopped")),
    "toggle": action_toggle,
    "panic": lambda: (api("/api/midi", {"type": "all_notes_off"}),
                      log("all notes off")),
    "chord": lambda: (threading.Thread(
        target=send_notes, args=([60, 64, 67, 72],), daemon=True).start(),
        log("test chord")),
    "chime": None,       # filled in below
    "volume_switch": None,  # filled in below
    "reset_defaults": None,  # handled specially in daemon(): PIN-confirm gate
    "music_play": lambda: (api("/api/music", {"action": "play"}),
                           log("music play/pause")),
    "music_start": lambda: (api("/api/music", {"action": "start"}),
                            log("music start")),
    "music_next": lambda: (api("/api/music", {"action": "next"}),
                           log("music next")),
    "music_prev": lambda: (api("/api/music", {"action": "prev"}),
                           log("music prev")),
    "music_stop": lambda: (api("/api/music", {"action": "stop"}),
                           log("music stop")),
    "music_shuffle": None,  # filled in below
    "power_toggle": None,  # handled specially in daemon(): works locked/off
    "bluetooth_toggle": None,  # handled specially in daemon() (#23)
}


def action_chime():
    state = api("/api/state")
    current = bool(state.get("config", {}).get("chime", True))
    api("/api/config", {"chime": not current})
    log(f"ready chime {'off' if current else 'on'}")


ACTION_HANDLERS["chime"] = action_chime


def action_volume_switch():
    result = api("/api/volume-mode", {"action": "switch"})
    log(f"pad volume keys now steer: {result.get('volume_mode', '?')}")


ACTION_HANDLERS["volume_switch"] = action_volume_switch


def action_music_shuffle():
    result = api("/api/music", {"action": "shuffle"})
    log(f"music shuffle {'on' if result.get('shuffle') else 'off'}")


ACTION_HANDLERS["music_shuffle"] = action_music_shuffle


# Playlist (folder) selection lives in the phone app and the web panel
# only; the pad's digit keys feed the PIN buffer exclusively.


SELFUPDATE_PATH = os.environ.get("PIANO_SELFUPDATE",
                                 "/usr/local/bin/piano-selfupdate")

# WiFi network the Enter/power key tries to join on every press (e.g. when
# the Pi is moved to another place).  An existing NetworkManager profile
# is used when present; otherwise an open-network connect is attempted.
WIFI_SSID = os.environ.get("PIANO_WIFI_SSID", "Hackernet").strip()


def _nmcli_lines(args):
    try:
        out = subprocess.run(["nmcli", *args], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in (out.stdout or "").splitlines()
            if line.strip()]


def choose_wifi_command(ssid, profiles, active_ssid):
    """argv to join `ssid`, or None when already connected / no nmcli path."""
    if active_ssid == ssid:
        return None
    if ssid in profiles:
        return ["connection", "up", "id", ssid]
    return ["device", "wifi", "connect", ssid]


def try_wifi_connect(ssid=WIFI_SSID):
    """Best-effort background join of WIFI_SSID (runs on its own thread)."""
    active = None
    for line in _nmcli_lines(["-t", "-f", "ACTIVE,SSID", "dev", "wifi"]):
        flag, _, name = line.partition(":")
        if flag == "yes":
            active = name
    profiles = _nmcli_lines(["-t", "-f", "NAME", "connection", "show"])
    cmd = choose_wifi_command(ssid, profiles, active)
    if cmd is None:
        log(f"wifi: already connected to {ssid}")
        return
    try:
        proc = subprocess.run(["nmcli", "--wait", "25", *cmd],
                              capture_output=True, text=True, timeout=35)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"wifi: connect to {ssid} failed ({exc})")
        return
    if proc.returncode == 0:
        log(f"wifi: connected to {ssid}")
    else:
        detail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
        log(f"wifi: could not connect to {ssid}"
            + (f" ({detail[-1]})" if detail else ""))


def power_toggle_allowed(locked, power_off):
    """Enter/powerkey asymmetry: turning OFF needs an unlocked pad;
    turning back ON (waking) works while locked."""
    return power_off or not locked


def initial_power_off():
    """Best-effort sync with the web config at daemon startup."""
    try:
        state = api("/api/state")
        cfg = state.get("config", {}) if isinstance(state, dict) else {}
        return cfg.get("power") == "off"
    except Exception:                    # noqa: BLE001 - panel may not be up yet
        return False


def spawn_selfupdate():
    """Kick the Pi's git self-update (detached; helper re-launches itself
    as a transient service and restarts everything when done)."""
    try:
        subprocess.Popen(
            ["sudo", "-n", SELFUPDATE_PATH],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except OSError as exc:
        log(f"self-update: could not start helper ({exc})")
        return
    log("self-update: helper started (git pull + reinstall + restart)")


BT_FLAG_PATH = os.path.join(CONFIG_DIR, "bt-enabled")


def bluetooth_allowed(locked):
    """The Bluetooth toggle needs an unlocked pad (unlike power wake)."""
    return not locked


def toggle_bluetooth_flag():
    """Toggle the flag file the piano-bt service watches.  True = now on."""
    try:
        if os.path.exists(BT_FLAG_PATH):
            os.remove(BT_FLAG_PATH)
            log("bluetooth off")
            return False
        os.makedirs(os.path.dirname(BT_FLAG_PATH), exist_ok=True)
        with open(BT_FLAG_PATH, "w", encoding="utf-8") as fh:
            fh.write("on\n")
        log("bluetooth on: discoverable as 'Piano' — connect from the phone app")
        return True
    except OSError as exc:
        log(f"bluetooth toggle failed ({exc})")
        return False


SFX_DIR = os.environ.get(
    "PIANO_SFX_DIR", os.path.expanduser("~/.local/share/piano/sfx"))
_SFX_EXTS = (".mp3", ".wav")
_SFX_MISSING_LOGGED = set()
# Transition/error sounds outrank clicks: a click still playing must
# never swallow an unlock/lock/wrong-code event (fast PIN typing).
_SFX_PRIORITY = {"button": 0, "locked": 1, "unlocked": 1, "wrong_code": 2}
_sfx_cond = threading.Condition()
_sfx_pending = None
_sfx_current = None
_sfx_proc = None
_sfx_thread = None


def find_sfx(event):
    """Path of the sample for an event ('locked', 'button', ...), or None."""
    names = [event]
    if event == "button":
        names.extend(["button_click", "button_clicked"])
    for name in names:
        for ext in _SFX_EXTS:
            path = os.path.join(SFX_DIR, name + ext)
            if os.path.isfile(path):
                return path
    return None


def _sfx_gain():
    """Playback gain for samples (0..1); PIANO_SFX_GAIN overrides."""
    try:
        gain = float(os.environ.get("PIANO_SFX_GAIN", "0.5"))
    except (TypeError, ValueError):
        gain = 0.5
    return max(0.0, min(1.0, gain))


def _sfx_command(path):
    """Playback command for a sample at reduced gain: paplay for WAV
    (much faster startup than ffplay on the Pi), ffplay otherwise."""
    gain = _sfx_gain()
    if path.lower().endswith(".wav") and shutil.which("paplay"):
        return ["paplay", f"--volume={round(65536 * gain)}", path]
    return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error",
            "-volume", str(round(100 * gain)), path]


def _play_sfx_file(path, event=None):
    """Play one sample to completion (or until a higher-priority event
    interrupts it).  Returns the player exit code."""
    global _sfx_proc
    proc = subprocess.Popen(_sfx_command(path),
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    with _sfx_cond:
        _sfx_proc = proc
        pending_prio = _SFX_PRIORITY.get(_sfx_pending, -1) if _sfx_pending else -1
        if pending_prio > _SFX_PRIORITY.get(event, 0):
            try:
                proc.terminate()
            except OSError:
                pass
    try:
        return proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()
    finally:
        with _sfx_cond:
            if _sfx_proc is proc:
                _sfx_proc = None


def _sfx_worker():
    """Single SFX playback thread: plays queued events in priority order,
    ducking the music once per burst (rapid presses stay ducked instead
    of stuttering pause/resume per click)."""
    global _sfx_pending, _sfx_current
    ducked = False
    while True:
        with _sfx_cond:
            while _sfx_pending is None:
                _sfx_cond.wait()
            event = _sfx_pending
            _sfx_pending = None
            _sfx_current = event
        try:
            path = find_sfx(event)
            if path is None:
                if event not in _SFX_MISSING_LOGGED:
                    _SFX_MISSING_LOGGED.add(event)
                    log(f"sfx: no sample for '{event}' in {SFX_DIR}")
            else:
                if not ducked:
                    try:
                        api("/api/music", {"action": "duck"}, timeout=1.5)
                    except Exception:            # noqa: BLE001 - music optional
                        pass
                    ducked = True
                try:
                    rc = _play_sfx_file(path, event)
                    if rc == 0:
                        log(f"sfx: {event} ({os.path.basename(path)})")
                except (OSError, subprocess.SubprocessError) as exc:
                    log(f"sfx: {event} failed ({exc})")
        except Exception as exc:                 # noqa: BLE001 - never die
            log(f"sfx: worker error ({exc})")
        finally:
            with _sfx_cond:
                _sfx_current = None
        # Burst continuation: keep the duck up briefly for follow-up
        # presses, then unduck once.
        with _sfx_cond:
            if _sfx_pending is None:
                _sfx_cond.wait(timeout=0.25)
            has_pending = _sfx_pending is not None
        if ducked and not has_pending:
            try:
                api("/api/music", {"action": "unduck"}, timeout=1.5)
            except Exception:                    # noqa: BLE001
                pass
            ducked = False


def play_sfx(event):
    """Queue an SFX event for the worker thread.

    Returns False when the event is coalesced away: a click arriving
    while another sound is queued/playing behind a higher-priority
    event.  Transition/error events replace a pending click and
    interrupt a lower-priority sound already playing.
    """
    global _sfx_pending, _sfx_thread
    prio = _SFX_PRIORITY.get(event, 0)
    proc_to_interrupt = None
    with _sfx_cond:
        if _sfx_thread is None:
            _sfx_thread = threading.Thread(
                target=_sfx_worker, daemon=True, name="sfx")
            _sfx_thread.start()
        if _sfx_current is None and _sfx_pending is None:
            _sfx_pending = event
        elif prio == 0:
            if _sfx_pending is not None:
                return False
            _sfx_pending = event
        else:
            pending_prio = _SFX_PRIORITY.get(_sfx_pending, -1) \
                if _sfx_pending else -1
            if pending_prio > prio:
                return False
            _sfx_pending = event
            current_prio = _SFX_PRIORITY.get(_sfx_current, -1) \
                if _sfx_current else -1
            if current_prio < prio:
                proc_to_interrupt = _sfx_proc
        _sfx_cond.notify_all()
    if proc_to_interrupt is not None:
        try:
            proc_to_interrupt.terminate()
        except OSError:
            pass
    return True


def execute_factory_reset():
    """POST the factory reset.  Only called after PIN re-entry confirmation."""
    try:
        api("/api/reset", {})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log(f"RESET failed: {exc}")
        return False
    log("RESET confirmed: all settings restored to defaults, services restarting")
    return True

LAST_VOLUME = os.path.join(CONFIG_DIR, "last_volume")


def action_mute():
    state = api("/api/state")
    volume = state.get("volume")
    if volume is None:
        volume = state.get("config", {}).get("sink_volume", 80)
    volume = int(volume)
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if volume > 0:
        with open(LAST_VOLUME, "w", encoding="utf-8") as fh:
            fh.write(str(volume))
        api("/api/config", {"sink_volume": 0})
        log(f"muted (was {volume}%)")
    else:
        try:
            with open(LAST_VOLUME, encoding="utf-8") as fh:
                restore = int(fh.read().strip() or "80")
        except (OSError, ValueError):
            restore = 80
        restore = max(1, min(100, restore))
        api("/api/config", {"sink_volume": restore})
        log(f"unmuted ({restore}%)")


ACTION_HANDLERS["mute"] = action_mute


SETUP_ORDER = [
    ("volume_down", "volume down 5%"),
    ("volume_up", "volume up 5%"),
    ("chord", "test chord"),
    ("panic", "all notes off"),
    ("toggle", "start / stop piano"),
    ("restart", "restart synth"),
]


def save_keymap(mapping):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = KEYMAP_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(mapping, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, KEYMAP_PATH)


def setup():
    """Interactive binding: the next six distinct keys get the actions in order.

    The mapping is written to disk after every key, so it survives being
    interrupted.  The device is grabbed, so presses do not type anywhere.
    """
    found = find_device()
    if not found:
        print("numpad not found", file=sys.stderr)
        return 1
    path, name = found
    print(f"using {path} ({name})", flush=True)
    print("press these keys, one at a time, in this order:", flush=True)
    for i, (_, label) in enumerate(SETUP_ORDER, 1):
        print(f"  {i}. {label}", flush=True)

    mapping = {}
    with open(path, "rb", buffering=0) as fd:
        try:
            fcntl.ioctl(fd, EVIOCGRAB, 1)
        except OSError as exc:
            print(f"could not grab device: {exc}", flush=True)
        while len(mapping) < len(SETUP_ORDER):
            ready, _, _ = select.select([fd], [], [], 1.0)
            if not ready:
                continue
            event = fd.read(EVENT.size)
            if len(event) < EVENT.size:
                continue
            _, _, etype, code, value = EVENT.unpack(event)
            if etype != EV_KEY or value != 1:
                continue
            key = KEYS.get(code, f"CODE_{code}")
            if key in mapping:
                continue
            action, label = SETUP_ORDER[len(mapping)]
            mapping[key] = action
            save_keymap(mapping)
            print(f"{len(mapping)}. {key:<18} -> {action:<12} ({label}) saved",
                  flush=True)
    print("done:", json.dumps(mapping, sort_keys=True), flush=True)
    return 0


# --------------------------------------------------------------------------- #
def learn():
    found = find_device()
    if not found:
        print("numpad not found", file=sys.stderr)
        return 1
    path, name = found
    print(f"listening on {path} ({name}) — press keys, Ctrl+C to stop", flush=True)
    fd = open(path, "rb", buffering=0)
    index = 0
    while True:
        ready, _, _ = select.select([fd], [], [], 1.0)
        if not ready:
            continue
        event = fd.read(EVENT.size)
        if len(event) < EVENT.size:
            continue
        _, _, etype, code, value = EVENT.unpack(event)
        if etype != EV_KEY or value != 1:
            continue
        index += 1
        print(f"{index:2d}. {KEYS.get(code, f'CODE_{code}')}  (code {code})",
              flush=True)


def find_devices():
    """All event nodes of the pad that actually carry key events."""
    base = "/sys/class/input"
    found = []
    try:
        entries = sorted(os.listdir(base))
    except OSError:
        return found
    for entry in entries:
        if not entry.startswith("event"):
            continue
        dev = os.path.join(base, entry)
        try:
            with open(os.path.join(dev, "device", "name"), encoding="utf-8") as fh:
                name = fh.read().strip()
        except OSError:
            continue
        if DEVICE_MATCH.lower() not in name.lower():
            continue
        try:
            with open(os.path.join(dev, "device", "capabilities", "key")) as fh:
                caps = fh.read().strip()
        except OSError:
            caps = ""
        if caps and caps != "0":
            found.append(("/dev/input/" + entry, name))
    return found


def daemon():
    keymap = load_keymap()
    code = load_code()
    locked = True
    entered = ""
    code_attempt = ""           # locked PIN submission tracking (wrong-code SFX)

    # Appliance power (position 24 / Enter): while off, lights stay black
    # and every other keymap action is ignored.  Tracked locally from the
    # /api/power response; the pad daemon itself keeps running.  Turning
    # off requires an unlocked pad; waking works while locked.
    power_off = initial_power_off()
    power_off_ignore_logged = False
    log(f"startup: {len(keymap)} keys mapped, target {PIANO_URL}, LOCKED, "
        f"power {'off' if power_off else 'on'}")

    # Lighting follows the lock state and is re-applied whenever the pad
    # (re)attaches: locked = dim red on all keys, unlocked = saved colours.
    # Runs on a thread so HID transactions never block key handling; the
    # generation counter drops stale requests when states flip quickly.
    lights_gen = [0]

    def schedule_lights(is_locked, reason):
        lights_gen[0] += 1
        gen = lights_gen[0]

        def work():
            if gen != lights_gen[0]:
                return
            try:
                if power_off:
                    n = sayo_lights.apply_all_off()
                else:
                    n = sayo_lights.apply_for_lock_state(is_locked)
            except (OSError, RuntimeError) as exc:
                log(f"lights: {reason} failed ({exc})")
                return
            if n:
                if power_off:
                    state = "power off (black)"
                elif is_locked:
                    state = "locked scheme"
                else:
                    state = "saved colours"
                log(f"lights: {reason}: applied {state} on {n} keys")

        threading.Thread(target=work, daemon=True).start()

    schedule_lights(True, "locked at startup")
    write_pad_status(True)

    # Factory-reset confirm gate: press reset -> all keys flash red ->
    # type the pad code again within RESET_ARM_SECONDS to execute.
    reset_gate = ResetGate()

    # Auto-lock after AUTOLOCK_SECONDS idle (any key press/release counts).
    idle_timer = IdleTimer()

    # Hold-to-ramp volume: software tracking of held volume keys so a
    # sustained press keeps stepping volume every VOLUME_RAMP_MS.
    volume_tracker = VolumeHoldTracker()

    def _blink_reset(generation):
        while reset_gate.generation == generation and \
                reset_gate.is_pending(time.monotonic()) and not power_off:
            try:
                sayo_lights.apply(
                    {i: list(RESET_FLASH_RGB)
                     for i in range(sayo_lights.LED_COUNT)})
                time.sleep(0.4)
                if reset_gate.generation != generation or \
                        not reset_gate.is_pending(time.monotonic()):
                    break
                sayo_lights.apply(
                    {i: list(RESET_FLASH_OFF_RGB)
                     for i in range(sayo_lights.LED_COUNT)})
                time.sleep(0.4)
            except (OSError, RuntimeError) as exc:
                log(f"lights: reset flash failed ({exc})")
                return
        if reset_gate.generation == generation:
            # window expired on its own: disarm and restore the lock scheme
            reset_gate.cancel()
            log("RESET confirmation timed out; cancelled")
            schedule_lights(locked, "reset confirmation timed out")

    def toggle_reset_pending():
        now = time.monotonic()
        if reset_gate.begin(now):
            log(f"RESET armed: type the pad code within "
                f"{RESET_ARM_SECONDS:.0f}s to confirm (press reset again to cancel)")
            threading.Thread(target=_blink_reset,
                             args=(reset_gate.generation,),
                             daemon=True).start()
        else:
            log("RESET cancelled")
            schedule_lights(locked, "reset cancelled")

    # Safety net: if a press ever clears a key's lamp at the firmware level,
    # put its colour back when the key is released.  (Records are normally
    # written with press-event submode "none" — see sayo_lights — so this
    # should rarely do anything visible.)
    last_restore = {}

    def restore_led_on_release(key):
        if power_off:
            return          # appliance off: keys stay black
        if reset_gate.is_pending(time.monotonic()):
            return          # flashing red for reset confirm; leave it alone
        led = KEY_TO_LED.get(key)
        if led is None:
            return
        if locked:
            rgb = list(sayo_lights.LOCKED_RGB)
        else:
            rgb = sayo_lights.load_saved().get(led)
            if rgb is None:
                return
        stamp = time.monotonic()
        if stamp - last_restore.get(led, 0.0) < 0.3:
            return
        last_restore[led] = stamp

        def work():
            try:
                sayo_lights.apply({led: rgb})
            except (OSError, RuntimeError) as exc:
                log(f"lights: restore led {led} failed ({exc})")

        threading.Thread(target=work, daemon=True).start()
    fds = {}
    seen = set()
    last_action = {}
    last_scan = 0.0
    last_locked_log = 0.0

    while True:
        now = time.monotonic()
        if idle_timer.expired(now, locked):
            locked = True
            entered = ""
            code_attempt = ""
            reset_gate.cancel()
            write_pad_status(True)
            schedule_lights(True, "auto-locked after 15s idle")
            log(f"auto-locked after {AUTOLOCK_SECONDS:g}s idle")
            play_sfx("locked")
        # Hold-to-ramp: re-fire the volume step while a volume key is
        # held.  Same locked/power_off gating as a normal volume press;
        # due() suppresses output while gated but keeps the hold tracked
        # until its release event arrives.
        held_key = volume_tracker.held_key
        if held_key is not None:
            for delta in volume_tracker.due(now, locked=locked,
                                            power_off=power_off):
                last_action[held_key] = now
                idle_timer.touch(now)
                try:
                    adjust_volume(delta)
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    log(f"{held_key}: volume ramp failed: {exc}")
        if now - last_scan >= 5.0:
            last_scan = now
            present = set()
            for path, name in find_devices():
                present.add(path)
                if path in fds:
                    continue
                try:
                    fd = open(path, "rb", buffering=0)
                    if GRAB:
                        fcntl.ioctl(fd, EVIOCGRAB, 1)
                    fds[path] = fd
                    log(f"attached {path} ({name})"
                        + (" grabbed" if GRAB else ""))
                    schedule_lights(locked, f"re-applied on attach of {path}")
                except OSError as exc:
                    log(f"cannot open {path}: {exc}")
            for path in list(fds):
                if path not in present:
                    try:
                        fds.pop(path).close()
                    except OSError:
                        pass
                    # A release event may never arrive for a held key on
                    # a vanished device; don't leave it ramping forever.
                    volume_tracker.release()
                    log(f"detached {path}")

        if not fds:
            time.sleep(1)
            continue

        # Poll faster while a volume key is held so ramp steps are timely.
        select_timeout = 0.05 if volume_tracker.is_held() else 1.0
        try:
            ready, _, _ = select.select(list(fds.values()), [], [],
                                        select_timeout)
        except (OSError, ValueError) as exc:
            log(f"select failed: {exc}")
            for fd in fds.values():
                try:
                    fd.close()
                except OSError:
                    pass
            fds.clear()
            volume_tracker.release()
            continue

        for fd in ready:
            try:
                data = fd.read(EVENT.size)
            except OSError:
                data = b""
            if len(data) < EVENT.size:
                for path, other in list(fds.items()):
                    if other is fd:
                        try:
                            fds.pop(path).close()
                        except OSError:
                            pass
                        volume_tracker.release()
                        log(f"detached {path} (read failed)")
                continue
            _, _, etype, code_num, value = EVENT.unpack(data)
            if etype != EV_KEY or value not in (0, 1):
                continue
            key = KEYS.get(code_num, f"CODE_{code_num}")
            idle_timer.touch(time.monotonic())   # any press/release is use

            if value == 0:                  # key released
                volume_tracker.release(key)
                restore_led_on_release(key)
                continue

            if key not in seen:
                seen.add(key)
                if key in keymap:
                    log(f"key {key} -> {keymap[key]}")
                elif key in DIGIT_KEYS:
                    log(f"key {key} (digit)")
                else:
                    log(f"key {key} (unmapped)")

            if key in DIGIT_KEYS:
                digit = DIGIT_KEYS[key]
                entered = (entered + digit)[-len(code):]
                if entered == code:
                    entered = ""
                    code_attempt = ""
                    if reset_gate.confirm(time.monotonic()):
                        # PIN re-entry after pressing reset: execute, don't lock
                        if not execute_factory_reset():
                            schedule_lights(locked, "reset failed")
                    else:
                        locked = not locked
                        if not locked:
                            idle_timer.touch(time.monotonic())
                        log("UNLOCKED" if not locked else "LOCKED")
                        write_pad_status(locked)
                        schedule_lights(locked,
                                        "unlocked" if not locked else "locked")
                        play_sfx("unlocked" if not locked else "locked")
                elif locked:
                    # PIN submission while locked: a full-length wrong
                    # attempt plays the wrong-code sound instead of a click.
                    code_attempt += digit
                    if len(code_attempt) >= len(code):
                        code_attempt = ""
                        play_sfx("wrong_code")
                    else:
                        play_sfx("button")
                else:
                    play_sfx("button")
                continue

            act = keymap.get(key)
            # Record volume holds before the locked/power_off gates below:
            # the handler gate decides the first step, due() gates ramps,
            # and the release event still clears the hold either way.
            # The existing handler below performs the initial +-5 step;
            # the first ramp is not due until press_time + VOLUME_RAMP_MS,
            # so the 80 ms last_action debounce cannot double-fire it.
            if act in VOLUME_DELTAS:
                volume_tracker.press(key, act, time.monotonic())
            if act != "power_toggle":
                # Every other key press clicks, even locked/ignored ones.
                # The Enter/power key clicks after its toggle instead (see
                # below) so the SFX duck cannot race the power-off pause.
                play_sfx("button")
            if not act:
                continue
            if act == "power_toggle":
                # Appliance power: works while locked (and while off, to
                # wake again), so special-case it before the locked check.
                stamp = time.monotonic()
                if stamp - last_action.get(key, 0) < 0.08:
                    continue
                last_action[key] = stamp
                was_off = power_off
                # Every Enter press also tries to (re)join the WiFi network.
                threading.Thread(target=try_wifi_connect, daemon=True).start()
                if not power_toggle_allowed(locked, power_off):
                    log("power off ignored while locked (unlock with PIN first)")
                    play_sfx("button")
                    continue
                try:
                    result = api("/api/power", {"action": "toggle"})
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    log(f"{key}: power_toggle failed: {exc}")
                    continue
                new_power = result.get("power") if isinstance(result, dict) \
                    else None
                if new_power == "off":
                    power_off = True
                    power_off_ignore_logged = False
                    log("appliance power off (piano stopped; Enter again to wake)")
                elif new_power == "on":
                    power_off = False
                    power_off_ignore_logged = False
                    log("appliance power on")
                else:
                    log(f"power_toggle: unexpected response {result!r}")
                schedule_lights(locked,
                                "power off" if power_off else "power on")
                play_sfx("button")
                if was_off and not power_off:
                    # Waking up also checks git for updates and applies
                    # them itself — no SSH needed from another machine.
                    spawn_selfupdate()
                continue
            if act == "bluetooth_toggle":
                # Phone Bluetooth: toggle only while unlocked (it may
                # still be used while the appliance is off).
                if not bluetooth_allowed(locked):
                    log("bluetooth ignored while locked (unlock with PIN first)")
                    continue
                stamp = time.monotonic()
                if stamp - last_action.get(key, 0) < 0.08:
                    continue
                last_action[key] = stamp
                toggle_bluetooth_flag()
                continue
            if power_off:
                # Digits above may still feed the PIN buffer, but all other
                # keymap actions are ignored while off (logged once).
                if not power_off_ignore_logged:
                    power_off_ignore_logged = True
                    log(f"power off: ignoring {key} -> {act}")
                continue
            if locked:
                stamp = time.monotonic()
                if stamp - last_locked_log >= 1.0:
                    last_locked_log = stamp
                    log(f"locked: ignoring {key} -> {act}")
                continue
            if act == "reset_defaults":
                # Arm/disarm the factory reset; PIN re-entry executes it.
                stamp = time.monotonic()
                if stamp - last_action.get(key, 0) < 0.08:
                    continue
                last_action[key] = stamp
                toggle_reset_pending()
                continue
            handler = ACTION_HANDLERS.get(act)
            if handler is None:
                log(f"{key}: unknown action {act}")
                continue
            stamp = time.monotonic()
            if stamp - last_action.get(key, 0) < 0.08:
                continue
            last_action[key] = stamp
            try:
                handler()
            except (urllib.error.URLError, OSError, ValueError) as exc:
                log(f"{key}: {act} failed: {exc}")


def main():
    if "--learn" in sys.argv:
        return learn()
    return daemon()


if __name__ == "__main__":
    sys.exit(main() or 0)
