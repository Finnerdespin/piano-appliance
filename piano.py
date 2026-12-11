#!/usr/bin/env python3
"""Headless piano bridge for the Komplete Kontrol A49.

Runs FluidSynth, forwards every MIDI message from the keyboard to it
unchanged (except knobs 1 and 2, see below), and plays a short chime once
the synth is ready.

Runtime settings live in ~/.config/piano/config.json and are edited by the
web control panel (piano-web.py).
"""

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request

import mido

CONFIG_PATH = os.path.expanduser("~/.config/piano/config.json")
SOUNDFONT_DIRS = (
    "/usr/share/sounds/sf3",
    "/usr/share/sounds/sf2",
    "/usr/share/soundfonts",
    os.path.expanduser("~/.local/share/sounds/sf3"),
    os.path.expanduser("~/.local/share/sounds/sf2"),
)
DEFAULT_SOUNDFONT = "/usr/share/sounds/sf3/MuseScore_General_Full.sf3"
SOUNDFONT_ALT = "/usr/share/sounds/sf3/MuseScore_General.sf3"

DEFAULTS = {
    "soundfont": DEFAULT_SOUNDFONT,
    "gain": 0.7,
    "chime": True,
    "sink_volume": 80,
}

INPUT_MATCH = os.environ.get("PIANO_INPUT_MATCH", "KOMPLETE KONTROL A49")
OUTPUT_MATCH = os.environ.get("PIANO_OUTPUT_MATCH", "Piano")
FS_LOG = os.path.expanduser("~/.local/state/piano-fluidsynth.log")

CHIME_NOTES = (72, 76, 79, 84)      # C5 E5 G5 C6
CHIME_VELOCITY = 50

# The A49's first two knobs become volume controls in MIDI mode (page 1:
# CC 14/15, page 2: CC 22/23 — see kontrol-rs doc/Captured_Codes.md).
# What they steer is the knob_mode config ("both" | "piano" | "music"),
# cycled by the numpad SWITCH key or the panel: in "both" (the startup
# default) knob 1 is the piano volume and knob 2 the music volume; in
# "piano"/"music" both knobs steer that one volume.  Values are absolute
# knob positions; we apply them relatively (delta from the previous message
# for that CC, wrapped at 128) so there is no jump to the knob's resting
# position, and swallow these CCs instead of forwarding them.  Everything
# else — including CC 1 from the mod wheel — passes through unchanged.
KNOBS = {14: 0, 22: 0, 15: 1, 23: 1}       # CC -> knob index (0 or 1)
PERCENT_PER_STEP = 2
PIANO_URL = os.environ.get("PIANO_URL", "http://127.0.0.1").rstrip("/")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("piano")


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        log.warning("could not read %s: %s", CONFIG_PATH, exc)
    return cfg


def quiet(*cmd):
    try:
        return subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None


def prepare_audio(sink_volume):
    """Wait for PipeWire, unmute the analog mixer, pick the 3.5 mm sink."""
    for _ in range(120):
        r = quiet("wpctl", "status")
        if r is not None and r.returncode == 0:
            break
        time.sleep(0.5)
    else:
        log.warning("PipeWire was not ready after 60 s; continuing anyway")

    quiet("amixer", "-c", "Headphones", "sset", "PCM", "90%", "unmute")

    try:
        out = subprocess.run(
            ["pactl", "list", "short", "sinks"],
            capture_output=True, text=True, timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""

    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and "mailbox" in parts[1]:
            name = parts[1]
            quiet("pactl", "set-default-sink", name)
            quiet("pactl", "set-sink-mute", name, "0")
            quiet("pactl", "set-sink-volume", name, f"{int(sink_volume)}%")
            log.info("default sink -> %s at %s%%", name, int(sink_volume))
            break


def find(names, needle):
    needle = needle.lower()
    for name in names:
        if needle in name.lower():
            return name
    return None


def play_ready_chime(port):
    """Short ascending arpeggio so you know it is ready to play."""
    try:
        time.sleep(0.5)                 # let the audio graph settle
        for note in CHIME_NOTES:
            port.send(mido.Message("note_on", note=note,
                                   velocity=CHIME_VELOCITY, channel=0))
            time.sleep(0.14)
            port.send(mido.Message("note_off", note=note,
                                   velocity=0, channel=0))
            time.sleep(0.02)
        log.info("ready chime played")
    except Exception as exc:            # noqa: BLE001
        log.warning("ready chime failed: %s", exc)


def _api_json(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    try:
        with open(os.path.expanduser("~/.config/piano/web-pin"),
                  encoding="utf-8") as fh:
            pin = fh.read().strip()
        if pin:
            headers["X-Piano-Pin"] = pin
    except OSError:
        pass
    req = urllib.request.Request(PIANO_URL + path, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.loads(resp.read() or b"{}")


def knob_target(control, mode):
    """Which volume ('piano'/'music') a knob CC steers in the given mode."""
    index = KNOBS.get(control)
    if index is None:
        return None
    if mode == "piano":
        return "piano"
    if mode == "music":
        return "music"
    return "piano" if index == 0 else "music"      # "both" (default)


class KnobVolumes:
    """Turns knob CC deltas into piano/music volume changes (worker thread)."""

    def __init__(self):
        self._queue = queue.Queue()
        self._last_raw = {}
        self._lock = threading.Lock()
        self._last_log = {}
        threading.Thread(target=self._worker, daemon=True,
                         name="knob-volumes").start()

    def feed(self, control, value):
        """Record one knob CC.  Returns True when the message is swallowed."""
        if control not in KNOBS:
            return False
        with self._lock:
            prev = self._last_raw.get(control)
            self._last_raw[control] = value
        if prev is None:
            return True                    # baseline only, no jump
        delta = value - prev
        if delta > 64:
            delta -= 128
        elif delta < -64:
            delta += 128
        delta = max(-15, min(15, delta))
        if delta:
            self._queue.put((control, delta))
        return True

    def _read_mode(self):
        mode = load_config().get("knob_mode")
        return mode if mode in ("both", "piano", "music") else "both"

    def _worker(self):
        while True:
            control, delta = self._queue.get()
            pending = [(control, delta)]
            while True:                    # coalesce a burst of detents
                try:
                    pending.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            mode = self._read_mode()       # SWITCH applies from the next detent
            totals = {}
            for ctl, d in pending:
                target = knob_target(ctl, mode)
                if target:
                    totals[target] = totals.get(target, 0) + d
            for tgt, total in totals.items():
                if total:
                    self._apply(tgt, total)

    def _apply(self, target, delta_steps):
        """Apply a volume delta.  The web API is the primary path (it keeps
        every layer in sync); if it is unreachable or rejects us, fall back
        to driving PipeWire directly so the knobs still always work."""
        new = None
        try:
            if target == "piano":
                state = _api_json("/api/state")
                current = int(state.get("config", {}).get("sink_volume", 80))
                new = max(0, min(100, current + delta_steps * PERCENT_PER_STEP))
                if new != current:
                    _api_json("/api/config", {"sink_volume": new})
            else:
                snap = _api_json("/api/music")
                current = int(snap.get("volume", 100))
                new = max(0, min(100, current + delta_steps * PERCENT_PER_STEP))
                if new != current:
                    _api_json("/api/music", {"action": "volume", "value": new})
        except Exception as exc:            # noqa: BLE001 - knobs must not die
            log.warning("knob %s volume via API failed (%s); using pactl",
                        target, exc)
            new = self._apply_direct(target, delta_steps)
            if new is None:
                return
        stamp = time.monotonic()
        if stamp - self._last_log.get(target, 0.0) >= 1.0:
            self._last_log[target] = stamp
            log.info("knob: %s volume -> %d%%", target, new)

    def _apply_direct(self, target, delta_steps):
        """Fallback: set the volume with pactl, no web service involved."""
        import re
        try:
            if target == "piano":
                out = subprocess.run(
                    ["pactl", "get-sink-volume", "@DEFAULT_SINK@"],
                    capture_output=True, text=True, timeout=3).stdout
                m = re.search(r"(\d+)%", out or "")
                current = int(m.group(1)) if m else 80
                new = max(0, min(100, current + delta_steps * PERCENT_PER_STEP))
                subprocess.run(
                    ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{new}%"],
                    capture_output=True, timeout=3)
                cfg = load_config()
                cfg["sink_volume"] = new
                with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
                    json.dump(cfg, fh, indent=2, sort_keys=True)
                    fh.write("\n")
                return new
            out = subprocess.run(
                ["pactl", "-f", "json", "list", "sink-inputs"],
                capture_output=True, text=True, timeout=3).stdout
            for entry in json.loads(out or "[]"):
                props = entry.get("properties") or {}
                ident = " ".join(str(props.get(k, "")) for k in
                                 ("application.name",
                                  "application.process.binary", "media.name"))
                if "ffplay" in ident.lower() and entry.get("index") is not None:
                    # current ffplay stream volume from its volume field
                    cur = 100
                    vol = entry.get("volume") or {}
                    if isinstance(vol, dict) and vol.get("value"):
                        cur = max(vol["value"].values()) * 100 // 65536
                    new = max(0, min(100, cur + delta_steps * PERCENT_PER_STEP))
                    subprocess.run(
                        ["pactl", "set-sink-input-volume",
                         str(entry["index"]), f"{new}%"],
                        capture_output=True, timeout=3)
                    return new
        except Exception as exc:            # noqa: BLE001
            log.warning("knob %s volume direct failed: %s", target, exc)
        return None


def resolve_soundfont(cfg):
    path = cfg.get("soundfont") or DEFAULT_SOUNDFONT
    if os.path.exists(path):
        return path
    log.warning("soundfont missing: %s", path)
    for candidate in (DEFAULT_SOUNDFONT, SOUNDFONT_ALT):
        if os.path.exists(candidate):
            return candidate
    for directory in SOUNDFONT_DIRS:
        try:
            for name in sorted(os.listdir(directory)):
                if name.lower().endswith((".sf2", ".sf3")):
                    return os.path.join(directory, name)
        except OSError:
            continue
    return path


def main():
    cfg = load_config()
    prepare_audio(cfg.get("sink_volume", DEFAULTS["sink_volume"]))

    soundfont = resolve_soundfont(cfg)
    gain = float(cfg.get("gain", DEFAULTS["gain"]))
    os.makedirs(os.path.dirname(FS_LOG), exist_ok=True)
    fslog = open(FS_LOG, "w")

    fluidsynth = subprocess.Popen(
        [
            "fluidsynth", "-a", "pipewire", "-m", "alsa_seq", "-p", "Piano",
            "-r", "48000",
            "-o", "audio.period-size=1024",
            "-o", "audio.periods=2",
            "-o", "midi.autoconnect=0",
            "-o", "synth.polyphony=128",
            "-g", f"{gain:.2f}",
            soundfont,
        ],
        stdin=subprocess.PIPE,
        stdout=fslog,
        stderr=subprocess.STDOUT,
    )
    log.info("fluidsynth pid=%d gain=%.2f soundfont=%s",
             fluidsynth.pid, gain, soundfont)

    out = None
    inp = None
    last_scan = 0.0
    chimed = False
    knobs = KnobVolumes()

    while True:
        if fluidsynth.poll() is not None:
            log.error("fluidsynth exited rc=%s", fluidsynth.returncode)
            return 1

        now = time.monotonic()

        if now - last_scan >= 2.0:
            last_scan = now
            try:
                if out is None:
                    name = find(mido.get_output_names(), OUTPUT_MATCH)
                    if name:
                        out = mido.open_output(name)
                        log.info("synth out -> %s", name)
                        if cfg.get("chime", True) and not chimed:
                            chimed = True
                            threading.Thread(
                                target=play_ready_chime, args=(out,), daemon=True
                            ).start()

                name = find(mido.get_input_names(), INPUT_MATCH)
                if inp is None and name:
                    inp = mido.open_input(name)
                    log.info("midi in <- %s", name)
                elif inp is not None and not name:
                    log.warning("keyboard disappeared: %s", INPUT_MATCH)
                    try:
                        inp.close()
                    except Exception:
                        pass
                    inp = None
            except Exception as exc:            # noqa: BLE001 - keep running
                log.warning("port scan failed: %s", exc)

        if inp is not None:
            try:
                while True:
                    msg = inp.poll()
                    if msg is None:
                        break
                    if msg.type == "control_change" and \
                            knobs.feed(msg.control, msg.value):
                        continue        # knob 1/2: volume, not synth CC
                    if out is not None:
                        out.send(msg)
            except Exception as exc:            # noqa: BLE001 - keep running
                log.warning("midi input error: %s", exc)
                try:
                    inp.close()
                except Exception:
                    pass
                inp = None

        time.sleep(0.002)


if __name__ == "__main__":
    sys.exit(main())
