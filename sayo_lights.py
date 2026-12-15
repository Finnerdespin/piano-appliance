"""SayoDevice Numpad MQ lighting control.

Talks to the vendor HID interface (usage page 0xFF00, report id 0x02) with
the "std" protocol: cmd 16, method 0 = read, 1 = write, one 10-byte record
per LED (action, 9 values, RGB at values[3:6]).

Only lighting commands are used.  The flash "Save" command (cmd 4), the
bootloader and memory opcodes are deliberately not implemented: every change
here is RAM-only and disappears when the pad is unplugged.  Standard library
only.
"""

import glob
import json
import os
import select
import threading
import time

VID = 0x8089
PID = 0x0008
REPORT_ID = 0x02
CMD_LIGHT = 16
LED_COUNT = 24

from pad_config import CONFIG_DIR, LIGHTS_PATH

_LOCK = threading.Lock()

# Starting record for an LED that cannot be read: static, fixed colour.
# values[2] is the press event submode (vendor table: 0 = none,
# 1 = on-at-press/off-at-release, 2 = off-at-press/on-at-release); the
# factory value 1 makes a press clear/mask the lamp, so we write 0.
_TEMPLATE = {
    "action": 0,
    "values": [0, 0, 0, 255, 255, 255, 100, 100, 1],
}


def record_for_rgb(record, rgb):
    """Copy of a lighting record forced to a static colour with no press event."""
    out = {"action": 0, "values": list(record["values"])}
    if out["values"]:
        out["values"][0] = 0          # fixed colour (not palette/random)
    if len(out["values"]) > 2:
        out["values"][2] = 0          # press event submode: none
    out["values"][3:6] = clamp_rgb(rgb)
    return out


def _uevent_field(path, key):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(key + "="):
                    return line.rstrip("\n").split("=", 1)[1]
    except OSError:
        pass
    return None


def find_node():
    """Return the /dev/hidrawN vendor interface, or None."""
    want = f"0003:{VID:08x}:{PID:08x}"
    for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        if (_uevent_field(uevent, "HID_ID") or "").lower() != want:
            continue
        if not (_uevent_field(uevent, "HID_PHYS") or "").endswith("input1"):
            continue
        return uevent.replace("/device/uevent", "").replace(
            "/sys/class/hidraw", "/dev")
    return None


def available():
    return find_node() is not None


def _frame(cmd, payload, method, index):
    buf = bytearray(64)
    buf[0] = REPORT_ID
    buf[1] = cmd
    buf[2] = len(payload) + 2 if method else 2
    buf[3] = method
    buf[4] = index
    if method:
        buf[5:5 + len(payload)] = payload
    buf[buf[2] + 3] = sum(buf[:buf[2] + 3]) & 0xFF
    return bytes(buf)


def _txn(fd, cmd, payload, method, index, timeout=1.0):
    os.write(fd, _frame(cmd, payload, method, index))
    end = time.time() + timeout
    while True:
        left = end - time.time()
        if left <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], left)
        if not ready:
            return None
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            continue
        if not data:
            return None
        if data[0] == REPORT_ID and data[1] == 0 and len(data) >= 15:
            return data
        # stale/unrelated report: keep waiting briefly


def _read_led(fd, index):
    reply = _txn(fd, CMD_LIGHT, b"", 0, index)
    if reply is None or reply[4] != index:
        return None
    return {"action": reply[5], "values": list(reply[6:15])}


def _write_led(fd, index, record):
    payload = bytes([record["action"] & 0xFF] + list(record["values"])[:9])
    return _txn(fd, CMD_LIGHT, payload, 1, index) is not None


def _rgb_from(values):
    return [values[3], values[4], values[5]]


def clamp_rgb(rgb):
    out = []
    for part in rgb:
        try:
            n = int(part)
        except (TypeError, ValueError):
            n = 0
        out.append(max(0, min(255, n)))
    if len(out) != 3:
        raise ValueError("colour must be [r, g, b]")
    return out


def read_all():
    """Return the current colour of every LED as a list of dicts."""
    with _LOCK:
        node = find_node()
        if node is None:
            raise RuntimeError("numpad not connected")
        fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
        try:
            leds = []
            for index in range(LED_COUNT):
                record = _read_led(fd, index)
                if record is None:
                    continue
                rgb = _rgb_from(record["values"])
                leds.append({"id": index, "r": rgb[0], "g": rgb[1],
                             "b": rgb[2]})
            if not leds:
                raise RuntimeError("numpad did not answer the light query")
            return leds
        finally:
            os.close(fd)


def apply(colors):
    """Set colours.  ``colors`` maps LED index -> (r, g, b).

    Unlisted LEDs are left alone.  Each written LED keeps its effect and
    timing bytes and is forced to a static fixed colour.
    """
    wanted = {}
    for index, rgb in colors.items():
        index = int(index)
        if not 0 <= index < LED_COUNT:
            raise ValueError(f"bad LED index: {index}")
        wanted[index] = clamp_rgb(rgb)
    if not wanted:
        return 0

    with _LOCK:
        node = find_node()
        if node is None:
            raise RuntimeError("numpad not connected")
        fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
        try:
            written = 0
            for index in sorted(wanted):
                record = _read_led(fd, index)
                if record is None:
                    record = {"action": _TEMPLATE["action"],
                              "values": list(_TEMPLATE["values"])}
                record = record_for_rgb(record, wanted[index])
                if _write_led(fd, index, record):
                    written += 1
            return written
        finally:
            os.close(fd)


def load_saved():
    """Colour map from disk, as {led_index: [r, g, b]}."""
    try:
        with open(LIGHTS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        leds = data.get("leds", data)
        if not isinstance(leds, dict):
            return {}
        out = {}
        for key, rgb in leds.items():
            index = int(key)
            if 0 <= index < LED_COUNT:
                out[index] = clamp_rgb(rgb)
        return out or default_unlocked_colors()
    except (OSError, ValueError, TypeError, AttributeError):
        return default_unlocked_colors()


def save(colors):
    """Persist colours so the panel can restore them later."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    data = {"leds": {str(int(k)): clamp_rgb(v) for k, v in colors.items()}}
    tmp = LIGHTS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, LIGHTS_PATH)


def apply_saved():
    """Best-effort restore of the last saved lights (called at boot)."""
    saved = load_saved()
    if not saved:
        return 0
    try:
        return apply(saved)
    except (OSError, RuntimeError):
        return 0


# Dim red shown on every key while the pad is locked, so the lock state is
# visible at a glance.  Static on purpose: the breathing/blink record fields
# (speed etc.) are not hardware-confirmed for this generation.
LOCKED_RGB = [72, 0, 0]

# Black shown on every key while the appliance is powered off.
OFF_RGB = [0, 0, 0]

# Default unlocked colour scheme (used until custom colours are saved,
# and restored by a factory reset).  Rows are pad rows top-to-bottom,
# positions 1-24 left-to-right; LED index = position - 1.
COLOR_WHITE = [255, 255, 255]
COLOR_YELLOW = [255, 255, 0]
COLOR_GREEN = [0, 255, 0]
COLOR_TERRACOTTA = [201, 111, 74]      # #C96F4A

_UNLOCKED_SCHEME_ROWS = [
    [COLOR_WHITE, COLOR_WHITE, COLOR_WHITE, COLOR_YELLOW],
    [COLOR_GREEN, COLOR_GREEN, COLOR_GREEN, COLOR_GREEN],
    [COLOR_WHITE, COLOR_WHITE, COLOR_WHITE, COLOR_TERRACOTTA],
    [COLOR_WHITE, COLOR_WHITE, COLOR_WHITE, COLOR_TERRACOTTA],
    [COLOR_WHITE, COLOR_WHITE, COLOR_WHITE, COLOR_TERRACOTTA],
    [COLOR_WHITE, COLOR_TERRACOTTA, COLOR_TERRACOTTA, COLOR_TERRACOTTA],
]

UNLOCKED_DEFAULT_COLORS = {
    row * 4 + col: list(_UNLOCKED_SCHEME_ROWS[row][col])
    for row in range(6) for col in range(4)
}


def default_unlocked_colors():
    """Fresh copy of the default unlocked colour map {led: [r, g, b]}."""
    return {i: list(rgb) for i, rgb in UNLOCKED_DEFAULT_COLORS.items()}


def all_off_colors():
    """Colour map with every LED black, as {led_index: [r, g, b]}."""
    return {i: list(OFF_RGB) for i in range(LED_COUNT)}


def apply_all_off():
    """Set every LED static black (appliance power-off state).

    ``apply()`` forces each record to a static fixed colour with no press
    event, so black stays black until something else is applied.  Raises
    RuntimeError/OSError when the pad cannot be reached, like ``apply()``.
    """
    return apply(all_off_colors())


def apply_for_lock_state(locked):
    """Apply the lighting for a lock state.

    Locked: every key dim red.  Unlocked: the saved colours (0 if none saved,
    leaving whatever the pad currently shows).  Raises RuntimeError/OSError
    when the pad cannot be reached; callers that must not fail should use
    apply_saved() instead.
    """
    if locked:
        return apply({i: list(LOCKED_RGB) for i in range(LED_COUNT)})
    saved = load_saved()
    if not saved:
        return 0
    return apply(saved)
