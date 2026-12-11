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
import struct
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
MUSIC_KEYS = {
    "KEY_KP4": "start",
    "KEY_KP5": "play",
    "KEY_KP6": "next",
}
# Holding a music key runs a second action instead of the tap action.
# Hold 4 to step back to the previous track; a short tap still restarts.
HOLD_MUSIC = {
    "KEY_KP4": "prev",
}
HOLD_SECONDS = 0.6

HEADER = "/usr/include/linux/input-event-codes.h"
EVENT = struct.Struct("llHHi")          # struct input_event, 64-bit
EV_KEY = 0x01
EVIOCGRAB = 0x40044590                  # _IOW('E', 0x90, int)

# DEFAULT_KEYMAP lives in pad_config.py so the web panel edits the same set.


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
def api(path, payload=None, method=None):
    url = PIANO_URL.rstrip("/") + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=4) as resp:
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
    state = api("/api/state")
    volume = state.get("volume")
    if volume is None:
        volume = state.get("config", {}).get("sink_volume", 80)
    target = max(0, min(100, int(volume) + delta))
    api("/api/config", {"sink_volume": target})
    log(f"volume {volume}% -> {target}%")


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
}


def action_chime():
    state = api("/api/state")
    current = bool(state.get("config", {}).get("chime", True))
    api("/api/config", {"chime": not current})
    log(f"ready chime {'off' if current else 'on'}")


ACTION_HANDLERS["chime"] = action_chime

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
    log(f"startup: {len(keymap)} keys mapped, target {PIANO_URL}, LOCKED")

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
                n = sayo_lights.apply_for_lock_state(is_locked)
            except (OSError, RuntimeError) as exc:
                log(f"lights: {reason} failed ({exc})")
                return
            if n:
                state = "locked scheme" if is_locked else "saved colours"
                log(f"lights: {reason}: applied {state} on {n} keys")

        threading.Thread(target=work, daemon=True).start()

    schedule_lights(True, "locked at startup")
    write_pad_status(True)

    # Safety net: if a press ever clears a key's lamp at the firmware level,
    # put its colour back when the key is released.  (Records are normally
    # written with press-event submode "none" — see sayo_lights — so this
    # should rarely do anything visible.)
    last_restore = {}

    def restore_led_on_release(key):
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
    hold_since = {}             # key -> monotonic press time (hold candidates)

    def send_music(key, action, label):
        stamp = time.monotonic()
        if stamp - last_action.get(key, 0) < 0.08:
            return
        last_action[key] = stamp
        try:
            api("/api/music", {"action": action})
            log(label)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log(f"{key}: music {action} failed: {exc}")

    while True:
        now = time.monotonic()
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
                    log(f"detached {path}")

        if not fds:
            time.sleep(1)
            continue

        try:
            ready, _, _ = select.select(list(fds.values()), [], [], 1.0)
        except (OSError, ValueError) as exc:
            log(f"select failed: {exc}")
            for fd in fds.values():
                try:
                    fd.close()
                except OSError:
                    pass
            fds.clear()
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
                        log(f"detached {path} (read failed)")
                continue
            _, _, etype, code_num, value = EVENT.unpack(data)
            if etype != EV_KEY or value not in (0, 1):
                continue
            key = KEYS.get(code_num, f"CODE_{code_num}")

            if value == 0:                  # key released
                since = hold_since.pop(key, None)
                if since is not None:
                    if time.monotonic() - since >= HOLD_SECONDS:
                        send_music(key + ":hold", HOLD_MUSIC[key],
                                   f"music {HOLD_MUSIC[key]}")
                    else:
                        label = ("music play/pause"
                                 if MUSIC_KEYS[key] == "play"
                                 else f"music {MUSIC_KEYS[key]}")
                        send_music(key, MUSIC_KEYS[key], label)
                restore_led_on_release(key)
                continue

            if key not in seen:
                seen.add(key)
                if key in keymap:
                    log(f"key {key} -> {keymap[key]}")
                elif key in MUSIC_KEYS:
                    extra = (f" (hold: {HOLD_MUSIC[key]})"
                             if key in HOLD_MUSIC else "")
                    log(f"key {key} -> music {MUSIC_KEYS[key]}{extra}")
                elif key in DIGIT_KEYS:
                    log(f"key {key} (digit)")
                else:
                    log(f"key {key} (unmapped)")

            if key in DIGIT_KEYS:
                entered = (entered + DIGIT_KEYS[key])[-len(code):]
                toggled = False
                if entered == code:
                    locked = not locked
                    entered = ""
                    toggled = True
                    log("UNLOCKED" if not locked else "LOCKED")
                    write_pad_status(locked)
                    schedule_lights(locked,
                                    "unlocked" if not locked else "locked")
                if (not toggled) and (not locked) and key in MUSIC_KEYS:
                    if key in HOLD_MUSIC:
                        hold_since[key] = time.monotonic()
                    else:
                        label = ("music play/pause"
                                 if MUSIC_KEYS[key] == "play"
                                 else f"music {MUSIC_KEYS[key]}")
                        send_music(key, MUSIC_KEYS[key], label)
                continue

            act = keymap.get(key)
            if not act:
                continue
            if locked:
                stamp = time.monotonic()
                if stamp - last_locked_log >= 1.0:
                    last_locked_log = stamp
                    log(f"locked: ignoring {key} -> {act}")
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
