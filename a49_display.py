#!/usr/bin/env python3
"""Show the currently playing song on the Komplete Kontrol A49 display.

The A49's OLED (128x32, 1 bit per pixel) is host-rendered over the same HID
interface the buttons use: report 0xe0 carries two 128-byte pages (256
payload bytes, panel-inverted), preceded by [0xa0, 0x07, 0x00] (MIDI mode)
and [0xa0, 0x03, 0x04] (disable the keyboard's own display logic).  The
framing follows kontrol-rs / komplementary-kontrol; this daemon is a small
stdlib-only version that polls the piano web API for the music state and
redraws only when it changes.  On exit it sends MIDI mode back, returning
the display to the keyboard's own logic.

    a49_display.py              run the daemon (systemd user service)
    a49_display.py --once TEXT  show TEXT for 10 s, then restore and exit
"""

import glob
import json
import os
import signal
import sys
import time
import unicodedata
import urllib.request

from a49_font import FONT

VID = 0x17CC
PID = 0x1740
WIDTH = 128
PAGES = 4
PAGE_BYTES = WIDTH
FRAME_BYTES = PAGES * PAGE_BYTES
REPORT_HEADER = [0xE0, 0x00, 0x00, 0x00, 0x00, 0x80, 0x00, 0x02, 0x00]
MIDI_MODE = bytes([0xA0, 0x07, 0x00])
DISABLE_LOCAL = bytes([0xA0, 0x03, 0x04])
TAKEOVER = [MIDI_MODE, DISABLE_LOCAL]

PIANO_URL = os.environ.get("PIANO_URL", "http://127.0.0.1")
POLL_SECONDS = float(os.environ.get("A49_DISPLAY_POLL", "1.0"))
CHARS_PER_LINE = 21            # 21 * 6 - 1 = 127 px with the 5x7 font


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def find_node():
    """Return the /dev/hidrawN node of the A49's HID interface, or None."""
    want = f"0003:{VID:08x}:{PID:08x}"
    fallback = None
    for uevent in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        fields = {}
        try:
            with open(uevent, encoding="utf-8") as fh:
                for line in fh:
                    if "=" in line:
                        k, v = line.rstrip("\n").split("=", 1)
                        fields[k] = v
        except OSError:
            continue
        if fields.get("HID_ID", "").lower() != want:
            continue
        node = uevent.replace("/device/uevent", "").replace(
            "/sys/class/hidraw", "/dev")
        if (fields.get("HID_PHYS") or "").endswith("input2"):
            return node
        fallback = fallback or node
    return fallback


def fix_text(text):
    """Fold text to what the 5x7 font can show: ASCII, upper-case."""
    text = (text or "").replace("’", "'").replace("‘", "'") \
        .replace("“", '"').replace("”", '"') \
        .replace("–", "-").replace("—", "-")
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    return text.upper()


def wrap(text, width=CHARS_PER_LINE):
    """Word-wrap to at most `width` characters per line (hard-split long words)."""
    lines = []
    current = ""
    for word in fix_text(text).split():
        while len(word) > width:
            if current:
                lines.append(current)
                current = ""
            lines.append(word[:width])
            word = word[width:]
        if not word:
            continue
        trial = word if not current else f"{current} {word}"
        if len(trial) <= width:
            current = trial
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def draw_text(frame, x, row, text):
    """Draw one line of 5x7 text into the frame (bytearray, 512 bytes)."""
    column = x
    for ch in text:
        glyph = FONT.get(ch, FONT["?"])
        for glyph_col in glyph:
            if column >= WIDTH:
                return
            for r in range(7):
                if glyph_col & (1 << r):
                    y = row + r
                    frame[(y // 8) * PAGE_BYTES + column] |= 1 << (y % 8)
            column += 1
        column += 1                      # spacing column


def frame_reports(frame):
    """The two wire reports for a frame (pages 0-1, then 2-3), inverted."""
    reports = []
    for page in (0, 2):
        header = bytearray(REPORT_HEADER)
        header[3] = page
        start = page * PAGE_BYTES
        payload = bytes((~b) & 0xFF for b in frame[start:start + 256])
        reports.append(bytes(header) + payload)
    return reports


def draw_text_scaled(frame, x, row, text, scale=2):
    """Draw text with each glyph pixel scaled ×scale (for overlay values)."""
    column = x
    for ch in text:
        glyph = FONT.get(ch, FONT["?"])
        for glyph_col in glyph:
            for sx in range(scale):
                target = column + sx
                if target >= WIDTH:
                    continue
                for r in range(7):
                    if glyph_col & (1 << r):
                        for sy in range(scale):
                            y = row + r * scale + sy
                            if y < PAGES * 8:
                                frame[(y // 8) * PAGE_BYTES + target] |= 1 << (y % 8)
            column += scale
        column += scale


def text_width(text, scale=1):
    if not text:
        return 0
    return (len(text) * 6 - 1) * scale


def draw_centered(frame, row, text, scale=1):
    x = max(0, (WIDTH - text_width(text, scale)) // 2)
    if scale == 1:
        draw_text(frame, x, row, text)
    else:
        draw_text_scaled(frame, x, row, text, scale)


def draw_bar(frame, x, row, width, height, fraction):
    filled = int(round(width * max(0.0, min(1.0, fraction or 0.0))))
    for dx in range(width):
        target = x + dx
        if target >= WIDTH:
            break
        for dy in range(height):
            y = row + dy
            if y >= PAGES * 8:
                continue
            edge = dy == 0 or dy == height - 1 or dx == 0 or dx == width - 1
            if edge or dx <= filled:
                frame[(y // 8) * PAGE_BYTES + target] |= 1 << (y % 8)


def fmt_time(seconds):
    if seconds is None:
        return "--:--"
    total = int(round(seconds))
    if total < 0:
        total = 0
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def render_overlay(label, value):
    """Big transient message: small label on row 0, value scaled below it."""
    frame = bytearray(FRAME_BYTES)
    draw_centered(frame, 0, fix_text(label))
    value = fix_text(value)
    if text_width(value, scale=2) <= WIDTH:
        draw_centered(frame, 9, value, scale=2)
    else:
        for i, line in enumerate(wrap(value)[:2]):
            draw_centered(frame, 9 + i * 8, line)
    return bytes(frame)


def song_title(name):
    base = os.path.basename(name or "")
    root, _ext = os.path.splitext(base)
    return fix_text(root).strip() or fix_text(base).strip()


def is_power_off(cfg=None, snap=None):
    """True when the appliance power config (or snapshot) says "off"."""
    if isinstance(cfg, dict) and cfg.get("power") == "off":
        return True
    if isinstance(snap, dict):
        if snap.get("power") == "off":
            return True
        snap_cfg = snap.get("config")
        if isinstance(snap_cfg, dict) and snap_cfg.get("power") == "off":
            return True
    return False


def blank_frame():
    """A fully black frame."""
    return bytes(FRAME_BYTES)


def render_for_state(snap, cfg=None, now=None, overlay_frame=None):
    """Choose the frame for a music snapshot + appliance config.

    Appliance power off wins over everything (music, overlays and the
    display mode): the frame is fully black.  Otherwise a live overlay
    wins over the now-playing snapshot, and display "off" is black too.
    """
    cfg = cfg or {}
    if is_power_off(cfg, snap):
        return blank_frame()
    if cfg.get("display") == "off":
        return blank_frame()
    if overlay_frame is not None:
        return overlay_frame
    return render_snapshot(snap, now=now)


def render_snapshot(snap, now=None, cfg=None):
    """Build the 512-byte frame for a music snapshot dict.

    Layout: title on rows 0/8 (marquee-scrolled on row 0 when it does not
    fit two lines), progress bar at row 17, status/time on row 24.
    """
    if is_power_off(cfg, snap):
        return blank_frame()
    if now is None:
        now = time.monotonic()
    frame = bytearray(FRAME_BYTES)
    snap = snap or {}
    name = snap.get("name")
    tracks = snap.get("tracks") or []
    current = snap.get("current", -1)
    if not name:
        for i, line in enumerate(["NO SONG", "", "PIANO READY"]):
            draw_text(frame, 0, i * 8, line)
        return bytes(frame)

    title = song_title(name)
    if len(title) > 2 * CHARS_PER_LINE:
        text = title + "   "
        offset = int(now * 2) % len(text)
        window = (text * 2)[offset:offset + CHARS_PER_LINE]
        draw_text(frame, 0, 0, window)
    else:
        for i, line in enumerate(wrap(title)[:2]):
            draw_text(frame, 0, i * 8, line)

    elapsed = float(snap.get("elapsed_s") or 0.0)
    duration = snap.get("duration_s")
    fraction = (elapsed / duration) if duration else 0.0
    draw_bar(frame, 0, 17, WIDTH, 5, fraction)

    status = "PLAYING" if snap.get("playing") else \
        ("PAUSED" if snap.get("paused") else "STOPPED")
    pos = f"{current + 1}/{len(tracks)}" if 0 <= current < len(tracks) else ""
    left = f"{pos} {status}".strip()
    times = f"{fmt_time(elapsed)} / {fmt_time(duration)}"
    combined = f"{left} {times}" if left else times
    if len(combined) > CHARS_PER_LINE:
        combined = f"{status} {times}"
    draw_text(frame, 0, 24, combined[:CHARS_PER_LINE])
    return bytes(frame)


def render_text(text):
    frame = bytearray(FRAME_BYTES)
    for i, line in enumerate(wrap(text)[:4]):
        draw_text(frame, 0, i * 8, line)
    return bytes(frame)


class Display:
    def __init__(self):
        self._fd = None
        self._node = None

    def _write_all(self, data):
        view = memoryview(data)
        while view:
            try:
                n = os.write(self._fd, view)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            if n <= 0:
                raise OSError("short hidraw write")
            view = view[n:]

    def open(self):
        node = os.environ.get("A49_HIDRAW") or find_node()
        if not node:
            return False
        if node == self._node and self._fd is not None:
            return True
        self.close(restore=False)
        self._fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
        self._node = node
        for report in TAKEOVER:
            self._write_all(report)
        log(f"display: opened {node}, takeover sent")
        return True

    def show(self, frame):
        for report in frame_reports(frame):
            self._write_all(report)

    def close(self, restore=True):
        if self._fd is None:
            return
        if restore:
            try:
                self._write_all(MIDI_MODE)
            except OSError:
                pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None
        self._node = None


def hotspot_overlay(previous, current):
    """Overlay for a hotspot state change, or None (incl. first sighting)."""
    if previous is None or current is None or previous == current:
        return None
    return ("HOTSPOT", "ACTIVATED" if current else "DEACTIVATED")


def bluetooth_overlay(previous, current):
    """Overlay for a Bluetooth enable/disable, or None (incl. first sighting)."""
    if previous is None or current is None or previous == current:
        return None
    return ("BLUETOOTH", "ENABLED" if current else "DISABLED")


def instrument_overlay_text(previous, current):
    """Overlay text for an instrument preset change, or None.

    None covers the first sighting after startup (previous is None,
    used as the baseline), a missing/empty current preset (older
    servers without an "instrument" key), and an unchanged preset.
    The text is the new preset name upper-cased, truncated to fit.
    """
    if previous is None or current is None:
        return None
    prev = str(previous).strip()
    cur = str(current).strip()
    if not prev or not cur:
        return None
    if fix_text(prev) == fix_text(cur):
        return None
    return fix_text(cur)[:16]


def instrument_overlay(previous, current):
    """("INSTRUMENT", text) for a preset change, or None (incl. baseline)."""
    text = instrument_overlay_text(previous, current)
    if text is None:
        return None
    return ("INSTRUMENT", text)


def fetch_json(path):
    url = PIANO_URL.rstrip("/") + path
    with urllib.request.urlopen(url, timeout=3) as resp:
        return json.loads(resp.read() or b"{}")


def fetch_snapshot():
    return fetch_json("/api/music")


PAD_STATUS_PATH = os.path.expanduser("~/.config/piano-pad/status.json")
OVERLAY_SECONDS = 2.5


def read_pad_locked():
    try:
        with open(PAD_STATUS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return bool(data["locked"]) if isinstance(data, dict) else None
    except (OSError, ValueError, KeyError):
        return None


def main(argv):
    if "--once" in argv:
        text = argv[argv.index("--once") + 1] if len(argv) > argv.index("--once") + 1 else "HELLO"
        disp = Display()
        if not disp.open():
            print("A49 HID device not found", file=sys.stderr)
            return 1
        try:
            disp.show(render_text(text))
            log(f"showing {text!r} for 10 s")
            time.sleep(10)
        finally:
            disp.close(restore=True)
        return 0

    stop = {"flag": False}

    def on_signal(signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    disp = Display()
    last_frame = None
    last_label = None
    baseline = None            # last seen values for overlay change detection
    overlay = None             # (frame_bytes, expiry_monotonic)
    while not stop["flag"]:
        try:
            if disp._fd is None and not disp.open():
                time.sleep(3)
                continue
            snap = fetch_snapshot()
            try:
                state = fetch_json("/api/state")
            except Exception:                    # noqa: BLE001 - overlays only
                state = {}
            cfg = state.get("config", {}) if isinstance(state, dict) else {}
            now = time.monotonic()

            # ---- change detection for transient overlays ----
            # Older servers may lack "instrument" entirely; a missing or
            # empty value keeps the previous baseline (like bluetooth on
            # a failed /api/state fetch) instead of resetting it to None.
            instrument = state.get("instrument") if isinstance(state, dict) \
                else None
            instrument_current = instrument.get("current") \
                if isinstance(instrument, dict) else None
            if not instrument_current and baseline is not None:
                instrument_current = baseline.get("instrument")
            current = {
                "volume": cfg.get("sink_volume"),
                "piano_volume": cfg.get("piano_volume"),
                "mute": bool(state.get("mute")) if state else None,
                "music_volume": snap.get("volume"),
                "soundfont": state.get("soundfont_name") or cfg.get("soundfont"),
                "locked": read_pad_locked(),
                "volume_mode": cfg.get("volume_mode"),
                "hotspot": state.get("wifi_hotspot") if state else None,
                "bluetooth": (state.get("bluetooth") if state
                              else (baseline or {}).get("bluetooth")),
                "instrument": instrument_current,
            }
            if baseline is None:
                baseline = current
            else:
                new_overlay = None
                if current["locked"] != baseline["locked"] and \
                        current["locked"] is not None:
                    new_overlay = ("PAD", "LOCKED" if current["locked"]
                                   else "UNLOCKED")
                elif hotspot_overlay(baseline["hotspot"],
                                     current["hotspot"]) is not None:
                    new_overlay = hotspot_overlay(baseline["hotspot"],
                                                  current["hotspot"])
                elif bluetooth_overlay(baseline["bluetooth"],
                                       current["bluetooth"]) is not None:
                    new_overlay = bluetooth_overlay(baseline["bluetooth"],
                                                    current["bluetooth"])
                elif current["volume_mode"] != baseline["volume_mode"] and \
                        current["volume_mode"]:
                    new_overlay = ("VOLUME", str(current["volume_mode"]).upper())
                elif current["soundfont"] != baseline["soundfont"] and \
                        current["soundfont"]:
                    sf = os.path.basename(str(current["soundfont"]))
                    new_overlay = ("SOUNDFONT", os.path.splitext(sf)[0])
                elif instrument_overlay(baseline["instrument"],
                                        current["instrument"]) is not None:
                    new_overlay = instrument_overlay(baseline["instrument"],
                                                     current["instrument"])
                elif current["piano_volume"] != baseline["piano_volume"] and \
                        current["piano_volume"] is not None:
                    new_overlay = ("PIANO VOL", f'{current["piano_volume"]}%')
                elif current["volume"] != baseline["volume"] and \
                        current["volume"] is not None:
                    new_overlay = ("VOLUME", "MUTED" if current["mute"]
                                   else f'{current["volume"]}%')
                elif current["mute"] != baseline["mute"]:
                    new_overlay = ("VOLUME", "MUTED" if current["mute"]
                                   else f'{current["volume"]}%')
                if new_overlay is None and \
                        current["music_volume"] != baseline["music_volume"] and \
                        current["music_volume"] is not None:
                    new_overlay = ("MUSIC VOL", f'{current["music_volume"]}%')
                if new_overlay:
                    overlay = (render_overlay(*new_overlay),
                               now + OVERLAY_SECONDS)
                    log(f"overlay: {new_overlay[0]} {new_overlay[1]}")
                baseline = current

            # ---- choose the frame ----
            # Appliance power off (cfg power == "off") renders fully black
            # regardless of music, overlays or the display mode.
            live_overlay = overlay[0] if overlay is not None and \
                now < overlay[1] else None
            frame = render_for_state(snap, cfg, now=now,
                                     overlay_frame=live_overlay)
            if frame != last_frame:
                disp.show(frame)
                last_frame = frame
                label = song_title(snap.get("name")) if snap.get("name") else "(no song)"
                if label != last_label:
                    log(f"now showing: {label}")
                    last_label = label
        except (OSError, ValueError) as exc:
            log(f"display: {exc} (will retry)")
            disp.close(restore=False)
            last_frame = None
            time.sleep(3)
            continue
        time.sleep(POLL_SECONDS)
    disp.close(restore=True)
    log("display: restored MIDI mode, exiting")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
