#!/usr/bin/env python3
"""Music library and player for the piano panel.

Stdlib only. Playback uses ffplay (PipeWire/Pulse compat) so it mixes with
the running FluidSynth. USB media are discovered best-effort via lsblk/udisksctl.
"""

import os
import random
import re
import signal
import subprocess
import threading
import time

AUDIO_EXTS = {
    ".mp3", ".flac", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wma",
}
MUSIC_DIR = os.path.expanduser("~/.local/share/piano/music")
SCAN_ROOTS = ("/media", "/run/media", "/mnt")
MAX_UPLOAD = 200 * 1024 * 1024


def _run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _is_audio(name):
    return os.path.splitext(name)[1].lower() in AUDIO_EXTS


def _safe_name(name):
    name = os.path.basename((name or "").strip())
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip("._ ")
    return name or "track"


class MusicPlayer:
    def __init__(self):
        self._lock = threading.Lock()
        self._tracks = []
        self._index = -1
        self._proc = None
        self._paused = False
        self._next_id = 1
        self._shuffle = False
        self._repeat = "off"          # "off" | "all" | "one"
        self._history = []            # previous indices (shuffle "prev")
        os.makedirs(MUSIC_DIR, exist_ok=True)
        self._scan_locked()
        t = threading.Thread(target=self._watch_loop, daemon=True)
        t.start()

    # ------------------------------------------------------------------ #
    # public
    # ------------------------------------------------------------------ #
    def scan(self):
        with self._lock:
            self._scan_locked()
            return self._snapshot_locked()

    def snapshot(self):
        with self._lock:
            return self._snapshot_locked()

    def handle(self, action, track_id=None, value=None):
        with self._lock:
            if action == "play":
                self._toggle_play_locked()
            elif action == "start":
                self._start_current_locked(restart=True)
            elif action == "next":
                self._step_locked(1)
            elif action == "prev":
                self._step_locked(-1)
            elif action == "stop":
                self._stop_locked()
            elif action == "scan":
                self._scan_locked()
            elif action == "select":
                self._select_locked(track_id)
            elif action == "delete":
                self._delete_locked(track_id)
            elif action == "shuffle":
                self._shuffle = bool(value) if value is not None else not self._shuffle
            elif action == "repeat":
                self._set_repeat_locked(value)
            else:
                raise ValueError("unsupported action")
            return self._snapshot_locked()

    def _set_repeat_locked(self, value):
        mode = str(value or "").strip().lower()
        if mode in ("off", "all", "one"):
            self._repeat = mode
        elif mode == "":
            cycle = {"off": "all", "all": "one", "one": "off"}
            self._repeat = cycle.get(self._repeat, "off")
        else:
            raise ValueError("repeat must be off, all or one")

    def track(self, track_id):
        """Return a copy of one track (for downloads), or None."""
        with self._lock:
            for t in self._tracks:
                if t["id"] == track_id:
                    return dict(t)
            return None

    def save_upload(self, filename, data):
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("bad upload data")
        if len(data) <= 0 or len(data) > MAX_UPLOAD:
            raise ValueError("bad upload size")
        name = _safe_name(filename)
        if not _is_audio(name):
            raise ValueError("file must be an audio file")
        os.makedirs(MUSIC_DIR, exist_ok=True)
        dest = os.path.join(MUSIC_DIR, name)
        if os.path.exists(dest):
            root, ext = os.path.splitext(name)
            n = 1
            while os.path.exists(dest):
                dest = os.path.join(MUSIC_DIR, f"{root}_{n}{ext}")
                n += 1
        tmp = dest + ".part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
        with self._lock:
            self._scan_locked()
            track = next((t for t in self._tracks if t["path"] == dest), None)
            return {"ok": True, "track": track, "snapshot": self._snapshot_locked()}

    def save_upload_stream(self, filename, rfile, length):
        if length <= 0 or length > MAX_UPLOAD:
            raise ValueError("bad upload size")
        name = _safe_name(filename)
        if not _is_audio(name):
            raise ValueError("file must be an audio file")
        os.makedirs(MUSIC_DIR, exist_ok=True)
        dest = os.path.join(MUSIC_DIR, name)
        if os.path.exists(dest):
            root, ext = os.path.splitext(name)
            n = 1
            while os.path.exists(dest):
                dest = os.path.join(MUSIC_DIR, f"{root}_{n}{ext}")
                n += 1
        tmp = dest + ".part"
        remaining = length
        try:
            with open(tmp, "wb") as fh:
                while remaining > 0:
                    chunk = rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        raise ValueError("upload truncated")
                    fh.write(chunk)
                    remaining -= len(chunk)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        os.replace(tmp, dest)
        with self._lock:
            self._scan_locked()
            track = next((t for t in self._tracks if t["path"] == dest), None)
            return {"ok": True, "track": track, "snapshot": self._snapshot_locked()}

    # ------------------------------------------------------------------ #
    # internal helpers (lock must be held unless noted)
    # ------------------------------------------------------------------ #
    def _snapshot_locked(self):
        cur = self._current_locked()
        proc_alive = self._proc is not None and self._proc.poll() is None
        playing = proc_alive and not self._paused
        paused = proc_alive and self._paused
        up_index, up_name = self._peek_next_locked()
        return {
            "tracks": list(self._tracks),
            "current": self._index if cur else -1,
            "playing": playing,
            "paused": paused,
            "source": cur["source"] if cur else None,
            "name": cur["name"] if cur else None,
            "shuffle": self._shuffle,
            "repeat": self._repeat,
            "up_next_index": up_index,
            "up_next_name": up_name,
        }

    def _peek_next_locked(self):
        """(index, name) the auto-advance would play next, or (None, label)."""
        if not self._tracks:
            return None, None
        if self._repeat == "one" and self._current_locked() is not None:
            cur = self._current_locked()
            return self._index, cur["name"]
        if self._shuffle:
            return None, "a random track"
        nxt = self._index + 1
        if 0 <= nxt < len(self._tracks):
            return nxt, self._tracks[nxt]["name"]
        if self._repeat == "all":
            return 0, self._tracks[0]["name"]
        return None, None

    def _advance_index_locked(self):
        """Index for auto-advance on natural track end, or None to stop."""
        if not self._tracks:
            return None
        if self._repeat == "one" and self._current_locked() is not None:
            return self._index
        if self._shuffle:
            return self._random_next_locked()
        nxt = self._index + 1
        if nxt >= len(self._tracks):
            return 0 if self._repeat == "all" else None
        return nxt

    def _random_next_locked(self):
        if len(self._tracks) <= 1:
            return 0 if self._tracks else None
        choices = [i for i in range(len(self._tracks)) if i != self._index]
        return random.choice(choices)

    def _current_locked(self):
        if 0 <= self._index < len(self._tracks):
            return self._tracks[self._index]
        return None

    def _stop_locked(self):
        proc = self._proc
        self._proc = None
        self._paused = False
        if proc is None:
            return
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

    def _spawn_locked(self, path, start_sec=0):
        cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error"]
        if start_sec > 0:
            cmd += ["-ss", str(float(start_sec))]
        cmd.append(path)
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._paused = False
        except OSError as exc:
            self._proc = None
            self._paused = False
            raise RuntimeError(f"could not start player: {exc}") from exc

    def _start_current_locked(self, restart=False):
        cur = self._current_locked()
        if cur is None:
            if self._tracks:
                self._index = 0
                cur = self._tracks[0]
            else:
                raise RuntimeError("no tracks available")
        # restart from 0 always for explicit start; also used internally
        self._stop_locked()
        if not os.path.isfile(cur["path"]):
            # stale entry; rescan and try once more
            self._scan_locked()
            cur = self._current_locked()
            if cur is None or not os.path.isfile(cur["path"]):
                raise RuntimeError("track file not found")
        self._spawn_locked(cur["path"], start_sec=0)

    def _toggle_play_locked(self):
        proc = self._proc
        alive = proc is not None and proc.poll() is None
        if not alive:
            # start current (or first)
            if self._current_locked() is None and self._tracks:
                self._index = 0
            self._start_current_locked(restart=True)
            return
        if self._paused:
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except OSError:
                # process gone; restart
                self._proc = None
                self._paused = False
                self._start_current_locked(restart=True)
                return
            self._paused = False
        else:
            try:
                os.kill(proc.pid, signal.SIGSTOP)
            except OSError:
                self._proc = None
                self._paused = False
                return
            self._paused = True

    def _find_locked(self, track_id):
        try:
            tid = int(track_id)
        except (TypeError, ValueError):
            raise ValueError("bad track id") from None
        for i, t in enumerate(self._tracks):
            if t["id"] == tid:
                return i, t
        raise ValueError("unknown track")

    def _select_locked(self, track_id):
        i, _ = self._find_locked(track_id)
        self._index = i
        self._start_current_locked(restart=True)

    def _delete_locked(self, track_id):
        _, track = self._find_locked(track_id)
        was_current = self._current_locked() is track
        try:
            os.remove(track["path"])
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RuntimeError(f"could not delete: {exc}") from exc
        if was_current:
            self._stop_locked()
            self._index = -1
        self._scan_locked()

    def _step_locked(self, delta):
        if not self._tracks:
            raise RuntimeError("no tracks available")
        if self._index < 0:
            self._index = 0 if delta >= 0 else len(self._tracks) - 1
        elif delta > 0 and self._shuffle:
            self._history.append(self._index)
            self._index = self._random_next_locked()
        elif delta < 0 and self._shuffle and self._history:
            self._index = self._history.pop()
        else:
            new = self._index + delta
            if new < 0 or new >= len(self._tracks):
                # clamp at ends; stop at end as per spec (repeat-all wraps on
                # manual next too, unless the user picked a sequential stop)
                if delta > 0 and self._repeat == "all":
                    self._index = 0
                else:
                    self._stop_locked()
                    self._index = 0 if new < 0 else len(self._tracks) - 1
                    return
            else:
                self._index = new
        self._start_current_locked(restart=True)

    # ------------------------------------------------------------------ #
    # scanning
    # ------------------------------------------------------------------ #
    def _scan_locked(self):
        current_path = None
        cur = self._current_locked()
        if cur:
            current_path = cur["path"]

        tracks = []
        seen = set()
        self._next_id = 1

        # local music dir
        os.makedirs(MUSIC_DIR, exist_ok=True)
        self._collect_dir(MUSIC_DIR, "local", tracks, seen, depth=2)

        # USB/removable mounts
        self._mount_removable_best_effort()
        for root in SCAN_ROOTS:
            if not os.path.isdir(root):
                continue
            self._collect_dir(root, "usb", tracks, seen, depth=3)

        # stable-ish sort: local first, then usb, then name
        tracks.sort(key=lambda t: (0 if t["source"] == "local" else 1, t["name"].lower(), t["path"]))

        # reassign ids in sorted order
        for t in tracks:
            t["id"] = self._next_id
            self._next_id += 1

        self._tracks = tracks

        # restore current selection by path
        if current_path:
            for i, t in enumerate(self._tracks):
                if t["path"] == current_path:
                    self._index = i
                    break
            else:
                # current track disappeared
                if self._index >= len(self._tracks):
                    self._index = len(self._tracks) - 1
                if not self._tracks:
                    self._index = -1
        else:
            if not self._tracks:
                self._index = -1
            elif self._index < 0:
                self._index = -1
            elif self._index >= len(self._tracks):
                self._index = len(self._tracks) - 1

    def _collect_dir(self, root, source, tracks, seen, depth):
        # walk up to depth levels below root (root itself counts as level 0)
        root = os.path.realpath(root)
        if not os.path.isdir(root):
            return
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            # prune hidden dirs
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            cur_depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
            if cur_depth >= depth:
                dirnames[:] = []
            for name in sorted(filenames):
                if name.startswith(".") or not _is_audio(name):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    real = os.path.realpath(path)
                    if not os.path.isfile(real):
                        continue
                except OSError:
                    continue
                if real in seen:
                    continue
                seen.add(real)
                tracks.append({
                    "id": 0,
                    "name": name,
                    "source": source,
                    "path": real,
                })

    def _mount_removable_best_effort(self):
        rc, out, _ = _run(["lsblk", "-J", "-o", "NAME,PATH,MOUNTPOINT,RM,TRAN,TYPE"], timeout=10)
        devices = []
        if rc == 0 and out.strip():
            try:
                data = __import__("json").loads(out)
                devices = self._lsblk_devices(data.get("blockdevices", []))
            except Exception:
                devices = []
        if not devices:
            # fallback to -P parsing
            rc, out, _ = _run(["lsblk", "-P", "-o", "NAME,PATH,MOUNTPOINT,RM,TRAN,TYPE"], timeout=10)
            if rc == 0:
                devices = self._lsblk_from_p(out)
        for dev in devices:
            path = dev.get("path") or ""
            mnt = (dev.get("mountpoint") or "").strip()
            rm = str(dev.get("rm", "")).strip().lower()
            tran = str(dev.get("tran", "")).strip().lower()
            dtype = str(dev.get("type", "")).strip().lower()
            is_removable = rm in ("1", "true", "yes") or tran == "usb"
            if not is_removable or mnt or not path:
                continue
            # only try mountable partition/disk types
            if dtype and dtype not in ("part", "disk"):
                continue
            _run(["udisksctl", "mount", "-b", path, "--no-user-interaction"], timeout=15)

    def _lsblk_devices(self, nodes):
        out = []
        for node in nodes or []:
            out.append(node)
            children = node.get("children") or []
            out.extend(self._lsblk_devices(children))
        return out

    def _lsblk_from_p(self, text):
        # parse KEY="VALUE" lines
        devices = []
        for line in text.splitlines():
            dev = {}
            for m in re.finditer(r'([A-Z_]+)="([^"]*)"', line):
                dev[m.group(1).lower()] = m.group(2)
            if dev:
                devices.append(dev)
        return devices

    # ------------------------------------------------------------------ #
    # watcher: auto-advance on natural end
    # ------------------------------------------------------------------ #
    def _watch_loop(self):
        while True:
            time.sleep(0.5)
            try:
                self._poll_end()
            except Exception:
                pass

    def _poll_end(self):
        with self._lock:
            proc = self._proc
            if proc is None or self._paused:
                return
            rc = proc.poll()
            if rc is None:
                return
            # process ended; if it was stopped/cleared by an action, _proc would differ
            # (we hold lock, and actions also take lock). So this is a natural end.
            self._proc = None
            self._paused = False
            # advance per shuffle/repeat; stop at end of list (repeat off)
            if not self._tracks:
                self._index = -1
                return
            next_index = self._advance_index_locked()
            if next_index is None:
                self._index = len(self._tracks) - 1
                return
            if self._shuffle and next_index != self._index:
                self._history.append(self._index)
            self._index = next_index
            cur = self._current_locked()
            if cur and os.path.isfile(cur["path"]):
                try:
                    self._spawn_locked(cur["path"], start_sec=0)
                except Exception:
                    # could not play next; leave stopped
                    self._proc = None
                    self._paused = False
