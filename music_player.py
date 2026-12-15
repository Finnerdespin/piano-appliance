#!/usr/bin/env python3
"""Music library and player for the piano panel.

Stdlib only. Playback uses ffplay (PipeWire/Pulse compat) so it mixes with
the running FluidSynth. USB media are discovered best-effort via lsblk/udisksctl.
"""

import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import threading
import time

AUDIO_EXTS = {
    ".mp3", ".flac", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wma",
}
MUSIC_DIR = os.path.expanduser("~/.local/share/piano/music")
STATE_PATH = os.path.expanduser("~/.local/share/piano/music_state.json")
SCAN_ROOTS = ("/media", "/run/media", "/mnt")
MAX_UPLOAD = 200 * 1024 * 1024
DUCK_FACTOR = 0.7             # music volume fraction while an SFX plays
MAX_QUEUE = 100               # max tracks in the explicit play-next queue
MAX_HISTORY = 50              # max recently-played history entries
LOUDNORM_TARGET_LUFS = -16.0
LOUDNESS_CACHE_PATH = os.path.expanduser("~/.local/share/piano/loudness.json")
# Aliases for the cache path (same file); tests may monkeypatch either name.
LOUDNORM_CACHE_PATH = LOUDNESS_CACHE_PATH
LOUDNESS_PATH = LOUDNESS_CACHE_PATH
_LOUDNESS_CACHE_PATH_ORIGINAL = LOUDNESS_CACHE_PATH
DURATION_CACHE_PATH = os.path.expanduser("~/.local/share/piano/durations.json")
_DURATION_CACHE_PATH_ORIGINAL = DURATION_CACHE_PATH
DURATION_RETRY_SECONDS = 120.0       # wait before re-probing a failed file


def _duration_cache_path():
    """Current duration-cache path (honours monkeypatching)."""
    return globals().get("DURATION_CACHE_PATH") or _DURATION_CACHE_PATH_ORIGINAL


def _loudness_cache_path():
    """Current loudness-cache path (honours monkeypatching of any alias)."""
    for name in ("LOUDNESS_CACHE_PATH", "LOUDNORM_CACHE_PATH", "LOUDNESS_PATH"):
        value = globals().get(name)
        if value and value != _LOUDNESS_CACHE_PATH_ORIGINAL:
            return value
    return globals().get("LOUDNESS_CACHE_PATH") or _LOUDNESS_CACHE_PATH_ORIGINAL


def _loudness_gain_db(measured_lufs):
    """Gain (dB) bringing measured_lufs to target, clamped to +/-12 dB."""
    try:
        measured = float(measured_lufs)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(measured):
        return 0.0
    if measured == -math.inf:
        return 12.0
    if measured == math.inf:
        return -12.0
    return max(-12.0, min(12.0, LOUDNORM_TARGET_LUFS - measured))


def _parse_loudnorm_input_i(text):
    """Last "input_i" value from ffmpeg loudnorm JSON output, or None."""
    if not text:
        return None
    matches = re.findall(r'"input_i"\s*:\s*"([^"]+)"', text)
    if not matches:
        matches = re.findall(r'"input_i"\s*:\s*(-?[\d.]+)', text)
    if not matches:
        return None
    try:
        value = float(matches[-1])
    except (TypeError, ValueError):
        return None
    return value


try:
    AUTO_RESCAN_SECONDS = max(
        10, int(os.environ.get("PIANO_MUSIC_RESCAN_SECONDS", "60")))
except ValueError:
    AUTO_RESCAN_SECONDS = 60


def _run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _stream_index_for_pid(entries, pid):
    """Sink-input index for the stream owned by `pid`, or None.

    Matches PipeWire's application.process.id (a string in pactl JSON).
    When entries carry process ids but none matches `pid`, returns None
    (that stream is gone; touching another stream would be wrong — this
    matters during crossfades).  Falls back to the first ffplay stream
    only when no entry carries a process id at all, so single-stream
    volume control keeps working on setups without the property.
    """
    ffplay_index = None
    any_pid = False
    for entry in entries or []:
        props = entry.get("properties") or {}
        ident = " ".join(str(props.get(k, "")) for k in
                         ("application.name", "application.process.binary",
                          "media.name", "application.icon_name"))
        if "ffplay" not in ident.lower():
            continue
        if ffplay_index is None:
            ffplay_index = entry.get("index")
        prop = str(props.get("application.process.id", ""))
        if prop:
            any_pid = True
            if pid is not None and prop == str(pid):
                return entry.get("index")
    if pid is not None and any_pid:
        return None
    return ffplay_index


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
        self._shuffle_order = []      # queue: track indices in play order
        self._shuffle_pos = -1        # position of _index in _shuffle_order
        self._queue = []              # explicit play-next queue: track indices
        self._history = []            # recently played: track indices, newest first
        self._loudness_cache = {}     # path -> {size, mtime, gain_db}
        self._loudness_lock = threading.Lock()
        self._loudness_analyzing = set()
        self._loudness_failed = set()  # paths that failed analysis this run
        self._volume = 100            # music volume %, independent of piano
        self._playlist = None         # folder name, or None = all tracks
        self._started_at = None       # monotonic time the position was 0
        self._paused_since = None
        self._ducked = False          # paused by an SFX duck (auto-resume)
        self._duration_cache = {}     # path -> duration seconds (probed OK)
        self._duration_disk_cache = {}  # path -> {size, mtime, duration}
        self._duration_lock = threading.Lock()
        self._duration_failed_at = {}  # path -> monotonic of last failed probe
        self._crossfade_seconds = 5     # overlap fade length; 0 = off
        self._fade = None               # active crossfade state or None
        self._last_saved = 0.0
        self._save_interval = 5.0     # seconds between position checkpoints
        os.makedirs(MUSIC_DIR, exist_ok=True)
        self._load_loudness_cache()
        self._load_duration_cache()
        self._scan_locked()
        self._restore_state_locked()
        t = threading.Thread(target=self._watch_loop, daemon=True)
        t.start()
        t2 = threading.Thread(target=self._duration_probe_loop, daemon=True)
        t2.start()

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

    def set_volume(self, value):
        """Set the stored music volume (no playback side effects)."""
        with self._lock:
            try:
                self._volume = max(0, min(100, int(float(value))))
            except (TypeError, ValueError):
                pass

    def set_crossfade_seconds(self, value):
        """Set the crossfade overlap in seconds (0 = off, clamped 0..30)."""
        with self._lock:
            try:
                self._crossfade_seconds = max(0, min(30, int(float(value))))
            except (TypeError, ValueError):
                pass

    def handle(self, action, track_id=None, value=None):
        queue_save_result = None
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
                self._set_shuffle_locked(
                    bool(value) if value is not None else not self._shuffle)
            elif action == "repeat":
                self._set_repeat_locked(value)
            elif action == "volume":
                self._set_volume_locked(value)
            elif action == "playlist":
                self._set_playlist_locked(value)
            elif action == "playlist_digit":
                self._set_playlist_digit_locked(value)
            elif action == "seek":
                self._seek_locked(value)
            elif action == "queue_add":
                self._queue_add_locked(value if value is not None else track_id)
            elif action == "queue_insert":
                self._queue_insert_locked(
                    value if value is not None else track_id)
            elif action == "queue_move":
                self._queue_move_locked(value)
            elif action == "queue_save":
                queue_save_result = self._queue_save_locked(value)
            elif action == "queue_remove":
                self._queue_remove_locked(
                    value if value is not None else track_id)
            elif action == "queue_clear":
                self._queue = []
            elif action == "duck":
                self._duck_locked()
            elif action == "unduck":
                self._unduck_locked()
            else:
                raise ValueError("unsupported action")
            result = self._snapshot_locked()
            if queue_save_result:
                result.update(queue_save_result)
            if action in ("play", "start", "next", "prev", "stop", "select",
                          "delete", "shuffle", "repeat", "volume",
                          "playlist", "playlist_digit", "seek",
                          "queue_add", "queue_insert", "queue_move",
                          "queue_save",
                          "queue_remove", "queue_clear"):
                self._save_state_locked(force=(action != "seek"))
            return result

    def _clear_shuffle_locked(self):
        self._shuffle_order = []
        self._shuffle_pos = -1

    def _set_shuffle_locked(self, on):
        # Turning shuffle on generates the full playback queue up front:
        # every track in the active playlist exactly once, in random
        # order (see _build_shuffle_locked). Turning it off discards it.
        self._shuffle = bool(on)
        self._clear_shuffle_locked()
        if self._shuffle:
            self._build_shuffle_locked()

    def _queue_add_locked(self, value):
        index, _track = self._find_locked(value)
        if len(self._queue) >= MAX_QUEUE:
            raise ValueError(f"queue is full (max {MAX_QUEUE})")
        self._queue.append(index)

    def _queue_insert_locked(self, value):
        index, _track = self._find_locked(value)
        if len(self._queue) >= MAX_QUEUE:
            raise ValueError(f"queue is full (max {MAX_QUEUE})")
        self._queue.insert(0, index)

    @staticmethod
    def _queue_move_index(value, key):
        raw = value.get(key) if isinstance(value, dict) else None
        if isinstance(raw, bool):
            raise ValueError(f"queue_move {key} must be an integer")
        if isinstance(raw, int):
            return raw
        if isinstance(raw, float) and raw.is_integer():
            return int(raw)
        raise ValueError(f"queue_move {key} must be an integer")

    def _queue_move_locked(self, value):
        if not isinstance(value, dict) or "from" not in value or "to" not in value:
            raise ValueError('queue_move needs {"from": i, "to": j}')
        src = self._queue_move_index(value, "from")
        dst = self._queue_move_index(value, "to")
        if not 0 <= src < len(self._queue):
            raise ValueError("queue position out of range")
        item = self._queue.pop(src)
        dst = max(0, min(dst, len(self._queue)))
        self._queue.insert(dst, item)

    def _queue_save_locked(self, value=None):
        """Copy queued files into MUSIC_DIR/saved-queues/<name>.

        Copies duplicate the files (acceptable; the new folder then shows
        up as a playlist after a rescan)."""
        valid = [i for i in self._queue if 0 <= i < len(self._tracks)]
        if not valid:
            raise ValueError("queue is empty")
        raw_name = None
        if isinstance(value, dict):
            raw_name = value.get("name", value.get("value"))
        elif value is not None:
            raw_name = value
        if raw_name is None or (isinstance(raw_name, str) and not raw_name.strip()):
            base = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        else:
            # _safe_name falls back to "track" for unusable names; detect
            # that case (nothing usable survived sanitising) ourselves.
            cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_",
                             os.path.basename(str(raw_name).strip())).strip("._ ")
            base = _safe_name(str(raw_name)) if cleaned else "saved-queue"
        parent = os.path.join(MUSIC_DIR, "saved-queues")
        os.makedirs(parent, exist_ok=True)
        folder = os.path.join(parent, base)
        counter = 2
        while os.path.exists(folder):
            folder = os.path.join(parent, f"{base}-{counter}")
            counter += 1
        os.makedirs(folder)
        count = 0
        used_names = set()
        for index in valid:
            src = self._tracks[index]["path"]
            if not os.path.isfile(src):
                continue
            name = os.path.basename(src) or "track"
            dest = os.path.join(folder, name)
            if name in used_names or os.path.exists(dest):
                root, ext = os.path.splitext(name)
                n = 2
                dest = os.path.join(folder, f"{root}-{n}{ext}")
                while dest in used_names or os.path.exists(dest):
                    n += 1
                    dest = os.path.join(folder, f"{root}-{n}{ext}")
                name = os.path.basename(dest)
            try:
                shutil.copy2(src, dest)
            except OSError:
                continue
            used_names.add(name)
            count += 1
        # Rescan so the saved folder appears as a playlist.
        self._scan_locked()
        return {"ok": True, "folder": folder, "count": count}

    def _record_history_locked(self, index=None):
        idx = self._index if index is None else index
        if not isinstance(idx, int) or isinstance(idx, bool):
            return
        if not 0 <= idx < len(self._tracks):
            return
        self._history = [i for i in self._history if i != idx]
        self._history.insert(0, idx)
        del self._history[MAX_HISTORY:]

    def _queue_remove_locked(self, value):
        if isinstance(value, bool):
            raise ValueError("queue position must be a number")
        try:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError("queue position must be an integer")
            pos = int(value)
        except (TypeError, ValueError):
            raise ValueError("queue position must be a number") from None
        if not 0 <= pos < len(self._queue):
            raise ValueError("queue position out of range")
        self._queue.pop(pos)

    def _queue_next_locked(self, consume=False):
        """Head of the explicit play-next queue, or None.

        Invalid heads (stale indices) are dropped; with consume=False
        (peek) a valid head is left in place."""
        while self._queue:
            index = self._queue[0]
            if 0 <= index < len(self._tracks):
                if consume:
                    self._queue.pop(0)
                return index
            self._queue.pop(0)
        return None

    def _sync_shuffle_pos_locked(self, index=None):
        """Sync _shuffle_pos to index (default: current) in the shuffle
        order, refreshing the order first if the track set changed."""
        if not self._shuffle:
            return
        self._ensure_shuffle_locked()
        idx = self._index if index is None else index
        if idx in self._shuffle_order:
            self._shuffle_pos = self._shuffle_order.index(idx)

    def _set_repeat_locked(self, value):
        mode = str(value or "").strip().lower()
        if mode in ("off", "all", "one"):
            self._repeat = mode
        elif mode == "":
            cycle = {"off": "all", "all": "one", "one": "off"}
            self._repeat = cycle.get(self._repeat, "off")
        else:
            raise ValueError("repeat must be off, all or one")

    # ------------------------------------------------------------------ #
    # playlists (folders), volume, timing
    # ------------------------------------------------------------------ #
    def _folders_locked(self):
        counts = {}
        for t in self._tracks:
            folder = t.get("folder", "")
            counts[folder] = counts.get(folder, 0) + 1
        # "digit" is the folder's 1-based index in this sorted order: the
        # pad digit key that selects it (1 = first folder, top level ""
        # when present). Folders past the ninth have a digit > 9 and no key.
        return [{"name": name, "count": counts[name], "digit": i + 1}
                for i, name in enumerate(sorted(counts))]

    def _playlist_digit_locked(self, folders=None):
        # 0 = all tracks; otherwise the active folder's 1-based index in
        # the sorted playlist order, or None if it is no longer listed.
        if self._playlist is None:
            return 0
        if folders is None:
            folders = self._folders_locked()
        for i, p in enumerate(folders):
            if p["name"] == self._playlist:
                return p.get("digit", i + 1)
        return None

    @staticmethod
    def _playlist_digit_value(value):
        """Digit int for digit-shaped values (0-9 int or "0"-"9"), else None.

        Bools are rejected (True is an int in Python, not a pad key).
        Multi-character strings stay folder names, even ones like "10".
        """
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            text = value.strip()
            if len(text) == 1 and text in "0123456789":
                return int(text)
        return None

    def set_playlist_digit(self, value):
        """Select a playlist by pad digit: 0 = all, 1-9 = Nth folder."""
        with self._lock:
            self._set_playlist_digit_locked(value)
            return self._snapshot_locked()

    def _set_playlist_digit_locked(self, value):
        digit = self._playlist_digit_value(value)
        if digit is None or not 0 <= digit <= 9:
            raise ValueError(f"playlist digit must be 0-9: {value!r}")
        if digit == 0:
            self._playlist = None
            self._clear_shuffle_locked()
            return
        folders = self._folders_locked()
        if digit > len(folders):
            raise ValueError(f"unknown playlist digit: {digit}")
        self._playlist = folders[digit - 1]["name"]
        self._clear_shuffle_locked()

    def _play_indices_locked(self):
        if self._playlist is None:
            return list(range(len(self._tracks)))
        return [i for i, t in enumerate(self._tracks)
                if t.get("folder", "") == self._playlist]

    def _set_playlist_locked(self, value):
        # "__all__" = every track; "__top__" = the top-level folder (name "");
        # a digit (0/"0" = all, 1..9 = Nth folder in sorted order) selects
        # by pad key; anything else is a folder name from the snapshot list.
        # Note: a folder literally named "0".."9" is shadowed by its digit.
        digit = self._playlist_digit_value(value)
        if digit is not None and 0 <= digit <= 9:
            self._set_playlist_digit_locked(digit)
            return
        if value is None or str(value) in ("__all__", "all"):
            self._playlist = None
            self._clear_shuffle_locked()
            return
        name = "" if str(value) == "__top__" else str(value)
        if name not in {p["name"] for p in self._folders_locked()}:
            raise ValueError(f"unknown playlist: {value}")
        self._playlist = name
        self._clear_shuffle_locked()

    def _load_duration_cache(self):
        """Load persisted probe results (tolerant of missing/corrupt)."""
        cache = {}
        try:
            with open(_duration_cache_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:                        # noqa: BLE001 - tolerant
            data = None
        if isinstance(data, dict):
            for path, entry in data.items():
                if not isinstance(path, str) or not isinstance(entry, dict):
                    continue
                try:
                    duration = float(entry.get("duration"))
                    size = int(entry["size"])
                    mtime = float(entry["mtime"])
                except (TypeError, ValueError, KeyError):
                    continue
                if duration > 0:
                    cache[path] = {"size": size, "mtime": mtime,
                                   "duration": duration}
        with self._duration_lock:
            self._duration_disk_cache = cache

    def _save_duration_cache(self):
        """Persist probe results (thread-safe, best effort)."""
        path = _duration_cache_path()
        with self._duration_lock:
            data = {k: dict(v) for k, v in self._duration_disk_cache.items()}
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)
        except Exception:                        # noqa: BLE001 - best effort
            pass

    def _disk_duration(self, path):
        """Persisted duration for path when size+mtime still match."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        with self._duration_lock:
            entry = self._duration_disk_cache.get(path)
        if entry and entry.get("size") == st.st_size and \
                entry.get("mtime") == st.st_mtime:
            return entry.get("duration")
        return None

    def _duration_for(self, path):
        """Track duration in seconds via ffprobe, or None when unknown.

        Successful probes are cached in memory and persisted (validated
        by size+mtime on later loads).  Failures are remembered only for
        DURATION_RETRY_SECONDS, so a transient ffprobe error cannot stick
        a song at "--:--" forever.
        """
        with self._duration_lock:
            cached = self._duration_cache.get(path)
            failed_at = self._duration_failed_at.get(path)
        if cached:
            return cached
        if failed_at is not None and \
                time.monotonic() - failed_at < DURATION_RETRY_SECONDS:
            return None
        value = self._disk_duration(path)
        if value:
            with self._duration_lock:
                self._duration_cache[path] = value
            return value
        probed = None
        rc, out, _ = _run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path], timeout=5)
        if rc == 0:
            try:
                parsed = float((out or "").strip().splitlines()[0])
                if parsed > 0:
                    probed = parsed
            except (ValueError, IndexError):
                probed = None
        if probed:
            with self._duration_lock:
                self._duration_cache[path] = probed
                self._duration_failed_at.pop(path, None)
                try:
                    st = os.stat(path)
                    self._duration_disk_cache[path] = {
                        "size": st.st_size, "mtime": st.st_mtime,
                        "duration": probed}
                except OSError:
                    pass
            self._save_duration_cache()
            return probed
        with self._duration_lock:
            self._duration_failed_at[path] = time.monotonic()
        return None

    def _duration_probe_loop(self):
        """Background prober: fill in durations for the whole library.

        Runs forever (daemon thread): whenever tracks lack a duration,
        probe them one by one (outside the player lock) and store the
        result on the track dicts.  This is what makes every song show
        its length in the panel/app instead of "--:--" (previously only
        the currently-playing track was ever probed, on spawn).
        """
        while True:
            try:
                with self._lock:
                    todo = [t["path"] for t in self._tracks
                            if not t.get("duration")]
                probed_any = False
                for path in todo:
                    value = self._duration_for(path)
                    if value:
                        probed_any = True
                        with self._lock:
                            for t in self._tracks:
                                if t["path"] == path:
                                    t["duration"] = value
                                    break
                time.sleep(0.05 if probed_any else 3.0)
            except Exception:                    # noqa: BLE001 - keep alive
                time.sleep(3.0)

    def _note_duration_locked(self, track):
        if track is not None:
            track["duration"] = self._duration_for(track["path"])

    def _elapsed_locked(self):
        if self._started_at is None:
            return 0.0
        end = self._paused_since if (self._paused and self._paused_since
                                     is not None) else time.monotonic()
        return max(0.0, end - self._started_at)

    def _set_volume_locked(self, value):
        try:
            vol = int(float(value))
        except (TypeError, ValueError):
            raise ValueError("volume must be a number") from None
        self._volume = max(0, min(100, vol))
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if self._apply_sink_volume_locked():
            return
        # Fallback: restart the track at the current position with -volume.
        cur = self._current_locked()
        if cur is None:
            return
        elapsed = self._elapsed_locked()
        was_paused = self._paused
        was_ducked = bool(self._ducked)
        self._stop_locked()
        self._spawn_locked(cur["path"], start_sec=elapsed)
        if was_paused:
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
                self._paused = True
                self._paused_since = time.monotonic()
                self._ducked = was_ducked
            except (OSError, AttributeError):
                pass
        elif was_ducked and self._proc is not None:
            self._ducked = True
            self._apply_sink_volume_locked()

    def _seek_locked(self, value):
        """Seek within the current track. value is seconds (number) or
        {"seconds": n} / {"percent": 0-100}."""
        if isinstance(value, dict):
            if "percent" in value:
                try:
                    pct = float(value["percent"])
                except (TypeError, ValueError):
                    raise ValueError("seek percent must be a number") from None
                cur = self._current_locked()
                dur = cur.get("duration") if cur else None
                if not dur:
                    raise ValueError("track duration unknown")
                target = (max(0.0, min(100.0, pct)) / 100.0) * float(dur)
            elif "seconds" in value:
                try:
                    target = float(value["seconds"])
                except (TypeError, ValueError):
                    raise ValueError("seek seconds must be a number") from None
            else:
                raise ValueError("seek needs seconds or percent")
        else:
            try:
                target = float(value)
            except (TypeError, ValueError):
                raise ValueError("seek must be a number of seconds") from None
        cur = self._current_locked()
        if cur is None:
            raise RuntimeError("no track selected")
        duration = cur.get("duration")
        if duration:
            target = max(0.0, min(float(duration), target))
        else:
            target = max(0.0, target)
        proc = self._proc
        alive = proc is not None and proc.poll() is None
        was_paused = bool(self._paused) if alive else False
        was_ducked = bool(self._ducked)
        # restarting ffplay is the reliable way to seek
        self._stop_locked()
        self._spawn_locked(cur["path"], start_sec=target)
        if was_paused and self._proc is not None:
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
                self._paused = True
                self._paused_since = time.monotonic()
                self._ducked = was_ducked
            except (OSError, AttributeError):
                self._paused = False
                self._paused_since = None
        if was_ducked and self._proc is not None and not self._paused:
            self._ducked = True
            self._apply_sink_volume_locked()

    def _state_payload_locked(self):
        cur = self._current_locked()
        return {
            "version": 1,
            "path": cur["path"] if cur else None,
            "elapsed": round(self._elapsed_locked(), 2),
            "playing": bool(self._proc is not None
                            and self._proc.poll() is None
                            and not self._paused),
            "paused": bool(self._proc is not None
                           and self._proc.poll() is None
                           and self._paused),
            "playlist": self._playlist,
            "shuffle": self._shuffle,
            "repeat": self._repeat,
            "volume": self._volume,
            "queue": [self._tracks[i]["path"] for i in self._queue
                      if 0 <= i < len(self._tracks)],
            "history": [self._tracks[i]["path"] for i in self._history
                        if 0 <= i < len(self._tracks)],
            "saved_at": time.time(),
        }

    def _save_state_locked(self, force=False):
        now = time.monotonic()
        if not force and (now - self._last_saved) < self._save_interval:
            return
        self._last_saved = now
        try:
            os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
            tmp = STATE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._state_payload_locked(), fh)
            os.replace(tmp, STATE_PATH)
        except Exception:
            pass

    def _restore_state_locked(self):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as fh:
                st = json.load(fh)
        except Exception:
            return
        if not isinstance(st, dict):
            return
        # Restore settings first.
        if st.get("repeat") in ("off", "all", "one"):
            self._repeat = st["repeat"]
        try:
            self._volume = max(0, min(100, int(float(st.get("volume", self._volume)))))
        except (TypeError, ValueError):
            pass
        folders = {t.get("folder", "") for t in self._tracks}
        pl = st.get("playlist")
        if pl is None or (isinstance(pl, str) and pl in folders):
            self._playlist = pl
        want_shuffle = bool(st.get("shuffle"))
        # Restore current track by path.
        path = st.get("path")
        if path:
            for i, t in enumerate(self._tracks):
                if t["path"] == path:
                    self._index = i
                    break
        queue_paths = st.get("queue")
        if isinstance(queue_paths, list):
            by_path = {t["path"]: i for i, t in enumerate(self._tracks)}
            self._queue = [by_path[p] for p in queue_paths
                           if p in by_path][:MAX_QUEUE]
        history_paths = st.get("history")
        if isinstance(history_paths, list):
            by_path = {t["path"]: i for i, t in enumerate(self._tracks)}
            restored = []
            for p in history_paths:
                if p in by_path and by_path[p] not in restored:
                    restored.append(by_path[p])
                if len(restored) >= MAX_HISTORY:
                    break
            self._history = restored
        if want_shuffle:
            self._shuffle = True
            self._build_shuffle_locked()
            # keep current track position if it was in queue
            if self._index in self._shuffle_order:
                self._shuffle_pos = self._shuffle_order.index(self._index)
        # Resume playback position (best-effort). Restore as paused (never
        # autoplay on boot/service restart) so position is kept without
        # surprising audio; the user/power-toggle resumes explicitly.
        try:
            elapsed = float(st.get("elapsed") or 0)
        except (TypeError, ValueError):
            elapsed = 0.0
        cur = self._current_locked()
        was_active = bool(st.get("playing")) or bool(st.get("paused"))
        if cur and was_active and os.path.isfile(cur["path"]):
            try:
                self._spawn_locked(cur["path"], start_sec=max(0.0, elapsed))
                if self._proc is not None:
                    os.kill(self._proc.pid, signal.SIGSTOP)
                    self._paused = True
                    self._paused_since = time.monotonic()
            except Exception:
                self._proc = None
                self._paused = False
                self._started_at = None
                self._paused_since = None

    @staticmethod
    def _loudness_gain_db(measured_lufs):
        return _loudness_gain_db(measured_lufs)

    def _load_loudness_cache(self):
        """Load the loudness cache (tolerant of missing/corrupt files)."""
        cache = {}
        try:
            with open(_loudness_cache_path(), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:                        # noqa: BLE001 - tolerant
            data = None
        if isinstance(data, dict):
            for path, entry in data.items():
                if not isinstance(path, str) or not isinstance(entry, dict):
                    continue
                try:
                    gain = float(entry.get("gain_db"))
                except (TypeError, ValueError):
                    continue
                clean = {"gain_db": gain}
                if "size" in entry:
                    try:
                        clean["size"] = int(entry["size"])
                    except (TypeError, ValueError):
                        pass
                if "mtime" in entry:
                    try:
                        clean["mtime"] = float(entry["mtime"])
                    except (TypeError, ValueError):
                        pass
                cache[path] = clean
        with self._loudness_lock:
            self._loudness_cache = cache

    def _save_loudness_cache(self):
        """Persist the loudness cache (thread-safe via _loudness_lock)."""
        path = _loudness_cache_path()
        with self._loudness_lock:
            data = {k: (dict(v) if isinstance(v, dict) else v)
                    for k, v in self._loudness_cache.items()}
            try:
                directory = os.path.dirname(path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
                os.replace(tmp, path)
            except Exception:                    # noqa: BLE001 - best effort
                pass

    # Alias sometimes used for the cache save.
    _save_loudness_cache_locked = _save_loudness_cache

    def _loudness_factor_locked(self, path=None):
        """Linear loudness factor for path (default: current track)."""
        if path is None:
            cur = self._current_locked()
            if cur is None:
                return 1.0
            path = cur["path"]
        with self._loudness_lock:
            raw_entry = self._loudness_cache.get(path)
            entry = dict(raw_entry) if isinstance(raw_entry, dict) else {}
            if not entry and raw_entry is not None and \
                    not isinstance(raw_entry, dict):
                entry = {"gain_db": raw_entry}
        if not entry:
            return 1.0
        try:
            gain_db = float(entry.get("gain_db"))
        except (TypeError, ValueError):
            return 1.0
        # Stale entries (size/mtime present but changed on disk) are ignored;
        # entries without either key are honoured as-is.
        if "size" in entry or "mtime" in entry:
            try:
                st = os.stat(path)
            except OSError:
                st = None
            if st is not None:
                if "size" in entry:
                    try:
                        if int(entry["size"]) != st.st_size:
                            return 1.0
                    except (TypeError, ValueError):
                        pass
                if "mtime" in entry:
                    try:
                        if abs(float(entry["mtime"]) - st.st_mtime) > 0.01:
                            return 1.0
                    except (TypeError, ValueError):
                        pass
        return 10 ** (gain_db / 20.0)

    def _effective_volume_locked(self):
        factor = self._loudness_factor_locked()
        duck = DUCK_FACTOR if self._ducked else 1.0
        try:
            base = float(self._volume)
        except (TypeError, ValueError):
            base = 100.0
        return max(0, min(150, round(base * factor * duck)))

    def _maybe_start_loudness_analysis_locked(self, path):
        """Start background loudnorm analysis for path if needed/unseen."""
        if os.environ.get("PIANO_DISABLE_LOUDNORM") == "1":
            return
        try:
            st = os.stat(path)
        except OSError:
            return
        size, mtime = st.st_size, st.st_mtime
        with self._loudness_lock:
            entry = self._loudness_cache.get(path)
            if isinstance(entry, dict) and entry:
                try:
                    if int(entry.get("size", -1)) == size and \
                            abs(float(entry.get("mtime", -1)) - mtime) <= 0.01 and \
                            "gain_db" in entry:
                        return
                except (TypeError, ValueError, AttributeError):
                    pass
            if path in self._loudness_analyzing or path in self._loudness_failed:
                return
            self._loudness_analyzing.add(path)
        thread = threading.Thread(
            target=self._loudness_analysis_worker,
            args=(path, size, mtime), daemon=True)
        thread.start()

    def _loudness_analysis_worker(self, path, size, mtime):
        try:
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-i", path,
                 "-af", "loudnorm=print_format=json",
                 "-f", "null", "-"],
                capture_output=True, text=True, timeout=180)
            measured = _parse_loudnorm_input_i(
                (getattr(proc, "stderr", "") or "") +
                (getattr(proc, "stdout", "") or ""))
            if measured is None:
                raise ValueError("loudnorm measurement missing")
            gain = _loudness_gain_db(measured)
            with self._loudness_lock:
                self._loudness_cache[path] = {
                    "size": int(size), "mtime": float(mtime),
                    "gain_db": float(gain)}
            self._save_loudness_cache()
            with self._lock:
                cur = self._current_locked()
                if cur is not None and cur["path"] == path and \
                        self._proc is not None and self._proc.poll() is None and \
                        not self._paused:
                    self._apply_sink_volume_locked()
        except Exception:                        # noqa: BLE001 - skip silently
            with self._loudness_lock:
                self._loudness_failed.add(path)
        finally:
            with self._loudness_lock:
                self._loudness_analyzing.discard(path)

    def _set_stream_volume(self, pid, pct):
        """Set one ffplay stream's volume via pactl; True on success.

        Safe to call without the player lock (subprocess only), which is
        how the crossfade ramp thread uses it.
        """
        rc, out, _ = _run(["pactl", "-f", "json", "list", "sink-inputs"],
                          timeout=3)
        if rc != 0 or not out.strip():
            return False
        try:
            entries = json.loads(out)
        except ValueError:
            return False
        idx = _stream_index_for_pid(entries, pid)
        if idx is None:
            return False
        rc2, _, _ = _run(
            ["pactl", "set-sink-input-volume", str(idx), f"{int(pct)}%"],
            timeout=3)
        return rc2 == 0

    def _apply_sink_volume_locked(self):
        """Set the current ffplay stream volume live via pactl; True on success.

        While a crossfade is running the fade thread owns both streams'
        volumes, so this is a no-op (returns True) to avoid fighting it;
        volume/duck changes made meanwhile apply when the fade completes.
        """
        if self._fade is not None:
            return True
        proc = self._proc
        pid = proc.pid if proc is not None else None
        return self._set_stream_volume(pid, self._effective_volume_locked())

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
        folders = self._folders_locked()
        cur = self._current_locked()
        if cur is not None and not cur.get("duration"):
            # Lazily probe the current track so seek/progress work even
            # before the background prober reaches it (cached afterwards).
            cur["duration"] = self._duration_for(cur["path"])
        proc_alive = self._proc is not None and self._proc.poll() is None
        playing = proc_alive and not self._paused
        paused = proc_alive and self._paused
        up_index, up_name = self._peek_next_locked()
        queue = [{"id": self._tracks[i]["id"], "name": self._tracks[i]["name"]}
                 for i in self._queue if 0 <= i < len(self._tracks)]
        history = [{"id": self._tracks[i]["id"],
                    "name": self._tracks[i]["name"]}
                   for i in self._history if 0 <= i < len(self._tracks)]
        with self._loudness_lock:
            loudness_tracks = len(self._loudness_cache)
        return {
            "tracks": list(self._tracks),
            "current": self._index if cur else -1,
            "playing": playing,
            "paused": paused,
            "ducked": bool(self._ducked and proc_alive),
            "source": cur["source"] if cur else None,
            "name": cur["name"] if cur else None,
            "shuffle": self._shuffle,
            "repeat": self._repeat,
            "up_next_index": up_index,
            "up_next_name": up_name,
            "volume": self._volume,
            "elapsed_s": round(self._elapsed_locked(), 1) if proc_alive else 0.0,
            "duration_s": (round(cur["duration"], 1)
                           if cur and cur.get("duration") else None),
            "crossfade_s": self._crossfade_seconds,
            "fading": self._fade is not None,
            "playlist": self._playlist,
            "playlist_digit": self._playlist_digit_locked(folders),
            "playlists": folders,
            "queue": queue,
            "queue_count": len(queue),
            "history": history,
            "loudness_tracks": loudness_tracks,
        }

    def _peek_next_locked(self):
        """(index, name) the auto-advance would play next, or (None, label)."""
        indices = self._play_indices_locked()
        if not indices:
            return None, None
        if self._repeat == "one" and self._current_locked() is not None:
            cur = self._current_locked()
            return self._index, cur["name"]
        queued = self._queue_next_locked(consume=False)
        if queued is not None:
            return queued, self._tracks[queued]["name"]
        if self._shuffle:
            self._ensure_shuffle_locked()
            if not self._shuffle_order:
                return None, None
            if self._shuffle_pos + 1 < len(self._shuffle_order):
                nxt = self._shuffle_order[self._shuffle_pos + 1]
                return nxt, self._tracks[nxt]["name"]
            if self._repeat == "all":
                return None, "a reshuffle"
            return None, None
        if self._index in indices:
            pos = indices.index(self._index)
            if pos + 1 < len(indices):
                nxt = indices[pos + 1]
                return nxt, self._tracks[nxt]["name"]
        elif self._index < 0:
            return indices[0], self._tracks[indices[0]]["name"]
        if self._repeat == "all":
            return indices[0], self._tracks[indices[0]]["name"]
        return None, None

    def _advance_index_locked(self):
        """Index for auto-advance on natural track end, or None to stop."""
        if self._repeat == "one" and self._current_locked() is not None:
            return self._index
        queued = self._queue_next_locked(consume=True)
        if queued is not None:
            self._sync_shuffle_pos_locked(queued)
            return queued
        indices = self._play_indices_locked()
        if not indices:
            return None
        if self._shuffle:
            return self._shuffle_next_locked()
        if self._index in indices:
            pos = indices.index(self._index)
            if pos + 1 < len(indices):
                return indices[pos + 1]
        return indices[0] if self._repeat == "all" else None

    def _build_shuffle_locked(self, current_first=True):
        """Generate the shuffle queue: every track in the active
        playlist exactly once, in random order. With current_first the
        current track (if in the playlist) is moved to the front so
        enabling shuffle never interrupts what is playing; everything
        else then plays in the generated order."""
        order = self._play_indices_locked()
        random.shuffle(order)
        self._shuffle_pos = -1
        if current_first and self._index in order:
            order.remove(self._index)
            order.insert(0, self._index)
            self._shuffle_pos = 0
        self._shuffle_order = order

    def _ensure_shuffle_locked(self):
        """Rebuild the queue if the playable track set changed (scan,
        delete, playlist switch), and sync the position to the current
        track (manual selects land wherever they sit in the queue)."""
        if not self._shuffle:
            return
        if sorted(self._shuffle_order) != sorted(self._play_indices_locked()):
            self._build_shuffle_locked()
            return
        if self._index in self._shuffle_order:
            self._shuffle_pos = self._shuffle_order.index(self._index)
        else:
            self._shuffle_pos = -1

    def _shuffle_next_locked(self):
        """Next index in the shuffle queue, or None when the queue is
        exhausted. With repeat-all a fresh queue is generated for the
        next pass, never starting with the track that just finished."""
        self._ensure_shuffle_locked()
        if not self._shuffle_order:
            return None
        if self._shuffle_pos + 1 < len(self._shuffle_order):
            return self._shuffle_order[self._shuffle_pos + 1]
        if self._repeat != "all":
            return None
        current = self._index
        self._build_shuffle_locked(current_first=False)
        if len(self._shuffle_order) > 1 and \
                self._shuffle_order[0] == current:
            self._shuffle_order[0], self._shuffle_order[1] = \
                self._shuffle_order[1], self._shuffle_order[0]
        return self._shuffle_order[0] if self._shuffle_order else None

    def _shuffle_prev_locked(self):
        """Previous index in the shuffle queue, or None at its start
        (the caller then restarts the current track)."""
        self._ensure_shuffle_locked()
        if self._shuffle_pos > 0:
            return self._shuffle_order[self._shuffle_pos - 1]
        return None

    def _current_locked(self):
        if 0 <= self._index < len(self._tracks):
            return self._tracks[self._index]
        return None

    @staticmethod
    def _terminate_proc(proc, was_paused=False):
        """Terminate a player process (SIGCONT first when stopped)."""
        if proc is None:
            return
        if was_paused:
            # a SIGSTOPped process only handles SIGTERM after SIGCONT
            try:
                os.kill(proc.pid, signal.SIGCONT)
            except OSError:
                pass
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

    def _stop_locked(self):
        proc = self._proc
        was_paused = self._paused
        fade = self._fade
        self._fade = None
        if fade is not None:
            fade["cancelled"] = True
        self._proc = None
        self._paused = False
        self._ducked = False
        self._started_at = None
        self._paused_since = None
        if fade is not None:
            self._terminate_proc(fade.get("out_proc"), was_paused)
        self._terminate_proc(proc, was_paused)

    def _spawn_locked(self, path, start_sec=0, volume=None):
        for t in self._tracks:
            if t["path"] == path:
                self._note_duration_locked(t)
                break
        if volume is None:
            # Effective volume uses the ducked state at spawn time (before
            # the fresh spawn clears _ducked below); callers that restore
            # a duck re-apply the sink volume afterwards.
            effective_volume = self._effective_volume_locked()
        else:
            # Explicit spawn volume (crossfade spawns the incoming track
            # silent and ramps it up via pactl).
            effective_volume = max(0, min(150, int(volume)))
        cmd = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error",
               "-volume", str(effective_volume)]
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
            self._ducked = False
            self._paused_since = None
            self._started_at = time.monotonic() - float(start_sec or 0)
            if not start_sec:
                cur = self._current_locked()
                if cur is not None and cur["path"] == path:
                    self._record_history_locked()
            self._maybe_start_loudness_analysis_locked(path)
        except OSError as exc:
            self._proc = None
            self._paused = False
            self._ducked = False
            self._started_at = None
            self._paused_since = None
            raise RuntimeError(f"could not start player: {exc}") from exc

    def _start_current_locked(self, restart=False):
        cur = self._current_locked()
        if cur is None:
            if self._shuffle:
                self._ensure_shuffle_locked()
                if self._shuffle_order:
                    self._index = self._shuffle_order[0]
                    cur = self._tracks[self._index]
            if cur is None:
                indices = self._play_indices_locked()
                if indices:
                    self._index = indices[0]
                    cur = self._tracks[self._index]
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
        # Real _spawn_locked already recorded this (start_sec==0); recording
        # again is idempotent (unique, front) and keeps history correct
        # when _spawn_locked is stubbed in tests.
        self._record_history_locked()

    def _toggle_play_locked(self):
        proc = self._proc
        alive = proc is not None and proc.poll() is None
        if not alive:
            # start current (in shuffle mode: the queue's first track
            # when nothing is selected yet); handled by _start_current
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
            fade = self._fade
            if fade is not None and fade.get("out_pid"):
                try:
                    os.kill(fade["out_pid"], signal.SIGCONT)
                except OSError:
                    pass
            if self._paused_since is not None and self._started_at is not None:
                self._started_at += time.monotonic() - self._paused_since
            self._paused_since = None
            self._paused = False
            self._ducked = False
            self._apply_sink_volume_locked()
        else:
            fade = self._fade
            try:
                os.kill(proc.pid, signal.SIGSTOP)
                if fade is not None and fade.get("out_pid"):
                    try:
                        os.kill(fade["out_pid"], signal.SIGSTOP)
                    except OSError:
                        pass
            except OSError:
                self._proc = None
                self._paused = False
                self._ducked = False
                return
            self._paused_since = time.monotonic()
            self._paused = True
            self._ducked = False

    def _cancel_fade_locked(self):
        """Abort an active crossfade, keeping the incoming track playing
        at full volume (the outgoing stream is terminated)."""
        fade = self._fade
        if fade is None:
            return
        fade["cancelled"] = True
        self._fade = None
        self._terminate_proc(fade.get("out_proc"), self._paused)
        self._apply_sink_volume_locked()

    def _maybe_crossfade_locked(self):
        """Start an overlap crossfade when the current track is about to
        end naturally and a next track exists.  Called from _poll_end
        with the player lock held, current process alive and unpaused.
        """
        if self._fade is not None:
            return
        fade_s = self._crossfade_seconds or 0
        if fade_s <= 0:
            return
        cur = self._current_locked()
        if cur is None or not cur.get("duration"):
            return
        remaining = float(cur["duration"]) - self._elapsed_locked()
        # _poll_end ticks every 0.5s; trigger inside the fade window.
        if remaining <= 0 or remaining > fade_s + 0.5:
            return
        next_index, _ = self._peek_next_locked()
        if next_index is None or next_index == self._index:
            return
        nxt = self._tracks[next_index] \
            if 0 <= next_index < len(self._tracks) else None
        if nxt is None or not os.path.isfile(nxt["path"]):
            return
        out_proc = self._proc
        if out_proc is None:
            return
        out_base = self._effective_volume_locked()
        advanced = self._advance_index_locked()
        if advanced is None or advanced == self._index:
            return
        self._index = advanced
        self._fade = None
        in_base = self._effective_volume_locked()
        cur2 = self._current_locked()
        if cur2 is None or not os.path.isfile(cur2["path"]):
            self._terminate_proc(out_proc, False)
            self._proc = None
            self._paused = False
            self._started_at = None
            self._save_state_locked(force=True)
            return
        try:
            self._spawn_locked(cur2["path"], start_sec=0, volume=0)
        except Exception:
            # Incoming track could not start: stop cleanly.
            self._terminate_proc(out_proc, False)
            self._proc = None
            self._paused = False
            self._started_at = None
            self._save_state_locked(force=True)
            return
        fade = {
            "out_proc": out_proc,
            "out_pid": getattr(out_proc, "pid", None),
            "in_pid": getattr(self._proc, "pid", None) if self._proc else None,
            "out_base": out_base,
            "in_base": in_base,
            "duration": max(0.5, remaining),
            "elapsed": 0.0,
            "cancelled": False,
        }
        self._fade = fade
        thread = threading.Thread(target=self._crossfade_ramp,
                                  args=(fade,), daemon=True)
        fade["thread"] = thread
        thread.start()
        self._save_state_locked(force=True)

    def _crossfade_ramp(self, fade):
        """Ramp outgoing stream down and incoming stream up (own thread).

        Progress accumulates only while unpaused; the thread exits
        quietly when the fade is cancelled or superseded.
        """
        step = 0.1
        while True:
            done = False
            with self._lock:
                if self._fade is not fade or fade.get("cancelled"):
                    return
                if not self._paused:
                    fade["elapsed"] += step
                total = fade["duration"] or step
                t = min(1.0, fade["elapsed"] / total)
                out_pct = round(fade["out_base"] * (1.0 - t))
                in_pct = round(fade["in_base"] * t)
                done = t >= 1.0 and not self._paused
            # pactl outside the player lock (subprocess latency)
            self._set_stream_volume(fade.get("out_pid"), out_pct)
            self._set_stream_volume(fade.get("in_pid"), in_pct)
            if done:
                break
            time.sleep(step)
        with self._lock:
            if self._fade is not fade or fade.get("cancelled"):
                return
            self._fade = None
            self._terminate_proc(fade.get("out_proc"), self._paused)
            # _apply works again now that the fade is cleared: full
            # effective volume for the incoming track (honours volume
            # or duck changes made during the fade).
            if self._proc is not None and self._proc.poll() is None \
                    and not self._paused:
                self._apply_sink_volume_locked()
            self._save_state_locked(force=True)

    def _duck_locked(self):
        """Dip the music volume while an SFX plays (never pauses it).

        Only applies while actually playing; a user-paused player is
        left alone and _unduck_locked will not touch it.  Best effort:
        if the live sink volume cannot be set, the music simply stays
        at full volume underneath the sample.
        """
        if self._ducked:
            return                           # already dipped: keep it
        proc = self._proc
        if proc is None or self._paused or proc.poll() is not None:
            return
        self._ducked = True
        self._apply_sink_volume_locked()

    def _unduck_locked(self):
        """Restore full music volume after an SFX, but only if
        _duck_locked dipped it and nobody has taken manual control
        since."""
        if not self._ducked:
            return
        self._ducked = False
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        self._apply_sink_volume_locked()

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
        i, track = self._find_locked(track_id)
        if self._playlist is not None and \
                track.get("folder", "") != self._playlist:
            self._playlist = track.get("folder", "")
            self._clear_shuffle_locked()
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
        indices = self._play_indices_locked()
        if not indices:
            raise RuntimeError("no tracks available")
        if delta > 0:
            # Manual next consumes the explicit queue head (prev never
            # touches it). As before, repeat-one only governs the
            # natural auto-advance/peek, not this explicit skip.
            queued = self._queue_next_locked(consume=True)
            if queued is not None:
                self._index = queued
                self._sync_shuffle_pos_locked(queued)
                self._start_current_locked(restart=True)
                return
        if self._shuffle:
            if delta > 0:
                nxt = self._shuffle_next_locked()
                if nxt is None:
                    # end of the shuffle queue (repeat off): stop here
                    self._stop_locked()
                    return
                self._index = nxt
            else:
                prv = self._shuffle_prev_locked()
                if prv is not None:
                    self._index = prv
                elif self._index not in indices:
                    self._index = indices[-1]
                # else: at the queue start, restart the current track
        elif self._index not in indices:
            self._index = indices[0] if delta >= 0 else indices[-1]
        else:
            pos = indices.index(self._index)
            newpos = pos + delta
            if newpos < 0 or newpos >= len(indices):
                # clamp at the ends of the active playlist; repeat-all wraps
                if delta > 0 and self._repeat == "all":
                    self._index = indices[0]
                else:
                    self._stop_locked()
                    self._index = indices[0] if newpos < 0 else indices[-1]
                    return
            else:
                self._index = indices[newpos]
        self._start_current_locked(restart=True)

    # ------------------------------------------------------------------ #
    # scanning
    # ------------------------------------------------------------------ #
    def _scan_locked(self):
        current_path = None
        cur = self._current_locked()
        if cur:
            current_path = cur["path"]
        queue_paths = [self._tracks[i]["path"] for i in self._queue
                       if 0 <= i < len(self._tracks)]
        history_paths = [self._tracks[i]["path"] for i in self._history
                         if 0 <= i < len(self._tracks)]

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

        # remap the play-next queue by path (drops vanished tracks, e.g.
        # via _delete_locked which rescans); the shuffle order is rebuilt
        # lazily by _ensure_shuffle_locked when the set changed.
        by_path = {t["path"]: i for i, t in enumerate(self._tracks)}
        self._queue = [by_path[p] for p in queue_paths if p in by_path]
        remapped_history = []
        for p in history_paths:
            if p in by_path and by_path[p] not in remapped_history:
                remapped_history.append(by_path[p])
        self._history = remapped_history[:MAX_HISTORY]

        # a playlist whose folder vanished falls back to everything
        if self._playlist is not None and \
                self._playlist not in {t.get("folder", "") for t in tracks}:
            self._playlist = None
            self._clear_shuffle_locked()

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
                rel = os.path.relpath(dirpath, root)
                folder = "" if rel == "." else rel
                if source != "local":
                    folder = os.path.join(root, folder) if folder else root
                tracks.append({
                    "id": 0,
                    "name": name,
                    "source": source,
                    "path": real,
                    "folder": folder,
                    "duration": self._disk_duration(real),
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
    def _auto_rescan_locked(self):
        """Rescan the library; force-save state only if the track count
        changed (otherwise the throttled checkpoint in the poll loop is
        enough). Returns True when the count changed."""
        before = len(self._tracks)
        self._scan_locked()
        changed = len(self._tracks) != before
        self._save_state_locked(force=changed)
        return changed

    def _watch_loop(self):
        last_rescan = time.monotonic()
        while True:
            time.sleep(0.5)
            try:
                self._poll_end()
            except Exception:
                pass
            if time.monotonic() - last_rescan >= max(10, AUTO_RESCAN_SECONDS):
                last_rescan = time.monotonic()
                try:
                    with self._lock:
                        self._auto_rescan_locked()
                except Exception:
                    pass

    def _poll_end(self):
        with self._lock:
            proc = self._proc
            if proc is None or self._paused:
                return
            rc = proc.poll()
            if rc is None:
                self._maybe_crossfade_locked()
                # periodic position checkpoint so reboot/power-loss can resume
                self._save_state_locked(force=False)
                return
            # process ended; if it was stopped/cleared by an action, _proc would differ
            # (we hold lock, and actions also take lock). So this is a natural end.
            if self._fade is not None:
                self._fade["cancelled"] = True
                self._fade = None
            self._proc = None
            self._paused = False
            # advance per shuffle/repeat; stop at end of list (repeat off)
            if not self._tracks:
                self._index = -1
                return
            next_index = self._advance_index_locked()
            if next_index is None:
                self._index = len(self._tracks) - 1
                self._started_at = None
                self._paused_since = None
                self._save_state_locked(force=True)
                return
            self._index = next_index
            cur = self._current_locked()
            if cur and os.path.isfile(cur["path"]):
                try:
                    self._spawn_locked(cur["path"], start_sec=0)
                    self._save_state_locked(force=True)
                except Exception:
                    # could not play next; leave stopped
                    self._proc = None
                    self._paused = False
                    self._save_state_locked(force=True)
