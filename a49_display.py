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


def song_title(name):
    base = os.path.basename(name or "")
    root, _ext = os.path.splitext(base)
    return fix_text(root).strip() or fix_text(base).strip()


def render_snapshot(snap):
    """Build the 512-byte frame for a music snapshot dict."""
    frame = bytearray(FRAME_BYTES)
    name = (snap or {}).get("name")
    tracks = (snap or {}).get("tracks") or []
    current = (snap or {}).get("current", -1)
    if name:
        lines = wrap(song_title(name))[:3]
        if len(lines) == 3 and len(wrap(song_title(name))) > 3:
            lines[2] = lines[2][:CHARS_PER_LINE - 1] + "+"
        status = "PLAYING" if snap.get("playing") else \
            ("PAUSED" if snap.get("paused") else "STOPPED")
        pos = f"{current + 1}/{len(tracks)}" if 0 <= current < len(tracks) else ""
        lines.append(f"{pos} {status}".strip())
    else:
        lines = ["NO SONG", "", "PIANO READY"]
    for i, line in enumerate(lines[:4]):
        draw_text(frame, 0, i * 8, line)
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


def fetch_snapshot():
    url = PIANO_URL.rstrip("/") + "/api/music"
    with urllib.request.urlopen(url, timeout=3) as resp:
        return json.loads(resp.read() or b"{}")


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
    while not stop["flag"]:
        try:
            if disp._fd is None and not disp.open():
                time.sleep(3)
                continue
            snap = fetch_snapshot()
            frame = render_snapshot(snap)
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
