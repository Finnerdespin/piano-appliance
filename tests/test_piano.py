"""Unit tests for the piano appliance modules.

Run from the repo root:

    python3 -m unittest discover -s tests -v

No Pi hardware, FluidSynth, mido or ffplay is required: the player spawn is
faked, USB mounting is stubbed out, and mido is stubbed if unavailable.
"""

import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import music_player  # noqa: E402
import pad_config  # noqa: E402
import sayo_lights  # noqa: E402
import a49_display  # noqa: E402


class FakeProc:
    """Minimal ffplay stand-in: alive until terminate()/kill() is called."""

    pid = 424242

    def __init__(self):
        self.dead = False

    def poll(self):
        return 1 if self.dead else None

    def terminate(self):
        self.dead = True

    def kill(self):
        self.dead = True

    def wait(self, timeout=None):
        self.dead = True
        return 0


def make_player(testcase, files=("alpha.mp3", "bravo.mp3", "charlie.mp3")):
    """A MusicPlayer over a temp dir with dummy tracks and a fake spawn."""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    music_dir = os.path.join(tmp.name, "music")
    os.makedirs(music_dir)
    for name in files:
        path = os.path.join(music_dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"not real audio")
    old_dir, old_roots = music_player.MUSIC_DIR, music_player.SCAN_ROOTS
    old_state = music_player.STATE_PATH
    old_loud = (music_player.LOUDNESS_CACHE_PATH,
                music_player.LOUDNORM_CACHE_PATH,
                music_player.LOUDNESS_PATH)
    old_dur_path = music_player.DURATION_CACHE_PATH
    old_loudnorm_env = os.environ.get("PIANO_DISABLE_LOUDNORM")
    music_player.MUSIC_DIR = music_dir
    music_player.SCAN_ROOTS = ()
    music_player.STATE_PATH = os.path.join(tmp.name, "music_state.json")
    loud_path = os.path.join(tmp.name, "loudness.json")
    music_player.LOUDNESS_CACHE_PATH = loud_path
    music_player.LOUDNORM_CACHE_PATH = loud_path
    music_player.LOUDNESS_PATH = loud_path
    music_player.DURATION_CACHE_PATH = os.path.join(tmp.name, "durations.json")
    os.environ["PIANO_DISABLE_LOUDNORM"] = "1"
    testcase.addCleanup(setattr, music_player, "MUSIC_DIR", old_dir)
    testcase.addCleanup(setattr, music_player, "SCAN_ROOTS", old_roots)
    testcase.addCleanup(setattr, music_player, "STATE_PATH", old_state)
    testcase.addCleanup(setattr, music_player, "LOUDNESS_CACHE_PATH", old_loud[0])
    testcase.addCleanup(setattr, music_player, "LOUDNORM_CACHE_PATH", old_loud[1])
    testcase.addCleanup(setattr, music_player, "LOUDNESS_PATH", old_loud[2])
    testcase.addCleanup(setattr, music_player, "DURATION_CACHE_PATH", old_dur_path)

    def _restore_loudnorm_env():
        if old_loudnorm_env is None:
            os.environ.pop("PIANO_DISABLE_LOUDNORM", None)
        else:
            os.environ["PIANO_DISABLE_LOUDNORM"] = old_loudnorm_env
    testcase.addCleanup(_restore_loudnorm_env)
    music_player.MusicPlayer._mount_removable_best_effort = lambda self: None
    player = music_player.MusicPlayer()

    player._spawn_volumes = []

    def fake_spawn(path, start_sec=0, volume=None):
        player._spawn_volumes.append(volume)
        player._proc = FakeProc()
        player._paused = False
        player._paused_since = None
        player._started_at = time.monotonic() - float(start_sec or 0)

    player._spawn_locked = fake_spawn
    # SIGSTOP/SIGCONT on the fake pid would fail; make signals a no-op.
    real_kill = music_player.os.kill
    music_player.os.kill = lambda pid, sig: None
    testcase.addCleanup(setattr, music_player.os, "kill", real_kill)
    testcase.addCleanup(player.handle, "stop")
    return player, music_dir


class MusicPlayerTests(unittest.TestCase):
    def test_snapshot_defaults(self):
        player, _ = make_player(self)
        snap = player.snapshot()
        self.assertEqual(len(snap["tracks"]), 3)
        self.assertFalse(snap["shuffle"])
        self.assertEqual(snap["repeat"], "off")
        self.assertEqual(snap["current"], -1)
        self.assertEqual(snap["up_next_name"], "alpha.mp3")  # would start here

    def test_tracks_carry_duration_key_and_probe_retries_after_failure(self):
        player, music_dir = make_player(self)
        snap = player.snapshot()
        # Every track carries a duration entry (None until probed) so the
        # panel/app never hits a missing key.
        self.assertTrue(snap["tracks"])
        self.assertTrue(all("duration" in t for t in snap["tracks"]))

        # A file outside the scanned library, so the background prober
        # thread (which iterates _tracks) cannot race this test.
        probe_path = os.path.join(os.path.dirname(music_dir), "probe.mp3")
        with open(probe_path, "wb") as fh:
            fh.write(b"not real audio")

        calls = []

        def flaky(cmd, timeout=10):
            calls.append(cmd)
            if len(calls) == 1:
                return 1, "", "boom"
            return 0, "12.5\n", ""

        old_run = music_player._run
        old_retry = music_player.DURATION_RETRY_SECONDS
        music_player._run = flaky
        music_player.DURATION_RETRY_SECONDS = 0.0
        self.addCleanup(setattr, music_player, "_run", old_run)
        self.addCleanup(setattr, music_player, "DURATION_RETRY_SECONDS", old_retry)

        # First probe fails -> None, and the failure is not cached as a
        # permanent answer: the next call probes again and succeeds.
        self.assertIsNone(player._duration_for(probe_path))
        self.assertEqual(player._duration_for(probe_path), 12.5)
        # Success is cached (memory and validated disk cache).
        self.assertEqual(player._duration_for(probe_path), 12.5)
        self.assertEqual(player._disk_duration(probe_path), 12.5)
        self.assertEqual(len(calls), 2)

    def test_stream_index_for_pid(self):
        entries = [
            {"index": 7, "properties": {"application.name": "FluidSynth"}},
            {"index": 9, "properties": {"application.name": "ffplay",
                                       "application.process.id": "111"}},
            {"index": 10, "properties": {"application.name": "ffplay",
                                        "application.process.id": "222"}},
        ]
        self.assertEqual(music_player._stream_index_for_pid(entries, 222), 10)
        self.assertEqual(music_player._stream_index_for_pid(entries, "111"), 9)
        self.assertIsNone(music_player._stream_index_for_pid(entries[:1], 111))
        # Entries carry pids but none matches: no fallback to a wrong stream.
        self.assertIsNone(music_player._stream_index_for_pid(entries, 999))
        # No pid properties anywhere: fall back to the first ffplay stream.
        no_pid = [{"index": 5, "properties": {"application.name": "ffplay"}}]
        self.assertEqual(music_player._stream_index_for_pid(no_pid, 4242), 5)
        self.assertEqual(music_player._stream_index_for_pid(no_pid, None), 5)

    def test_crossfade_starts_near_end_and_stop_cancels_it(self):
        player, _ = make_player(self)
        with player._lock:
            for t in player._tracks:
                t["duration"] = 100.0
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        with player._lock:
            player._started_at = time.monotonic() - 97.0
            player._maybe_crossfade_locked()
            self.assertIsNotNone(player._fade)
            self.assertEqual(player._index, 1)
            out_proc = player._fade["out_proc"]
        self.assertEqual(player._spawn_volumes[-1], 0)  # incoming starts silent
        self.assertFalse(out_proc.dead)
        player.handle("stop")
        self.assertTrue(out_proc.dead)
        self.assertFalse(player.snapshot()["fading"])

    def test_crossfade_disabled_and_repeat_one_never_fade(self):
        player, _ = make_player(self)
        with player._lock:
            for t in player._tracks:
                t["duration"] = 100.0
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        player.set_crossfade_seconds(0)
        with player._lock:
            player._started_at = time.monotonic() - 99.0
            player._maybe_crossfade_locked()
            self.assertIsNone(player._fade)
            self.assertEqual(player._index, 0)
        player.handle("repeat", value="one")
        player.set_crossfade_seconds(5)
        with player._lock:
            player._maybe_crossfade_locked()
            self.assertIsNone(player._fade)
            self.assertEqual(player._index, 0)

    def test_up_next_sequential_and_repeat_all(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        snap = player.handle("select", first["id"])
        self.assertEqual(snap["up_next_name"], "bravo.mp3")
        last = player.snapshot()["tracks"][-1]
        snap = player.handle("select", last["id"])
        self.assertIsNone(snap["up_next_name"])
        snap = player.handle("repeat", value="all")
        self.assertEqual(snap["repeat"], "all")
        self.assertEqual(snap["up_next_name"], "alpha.mp3")

    def test_repeat_one_up_next_is_current(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        snap = player.handle("repeat", value="one")
        self.assertEqual(snap["up_next_index"], snap["current"])
        self.assertEqual(snap["up_next_name"], "alpha.mp3")

    def test_repeat_validation_and_cycle(self):
        player, _ = make_player(self)
        with self.assertRaises(ValueError):
            player.handle("repeat", value="sometimes")
        self.assertEqual(player.handle("repeat")["repeat"], "all")
        self.assertEqual(player.handle("repeat")["repeat"], "one")
        self.assertEqual(player.handle("repeat")["repeat"], "off")

    def test_seek_clamps_and_returns_elapsed(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        # no duration known for dummy files -> seek still sets position
        snap = player.handle("seek", value=12.5)
        self.assertTrue(snap["playing"])
        self.assertGreaterEqual(snap["elapsed_s"], 12.0)
        snap = player.handle("seek", value=-5)
        self.assertGreaterEqual(snap["elapsed_s"], 0.0)

    def test_seek_paused_stays_paused(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        player.handle("play")  # pause
        self.assertTrue(player.snapshot()["paused"])
        snap = player.handle("seek", value=7)
        self.assertTrue(snap["paused"])
        self.assertFalse(snap["playing"])
        self.assertGreaterEqual(snap["elapsed_s"], 6.5)

    def test_duck_dips_volume_without_pausing(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        snap = player.handle("select", first["id"])
        self.assertTrue(snap["playing"])
        snap = player.handle("duck")
        self.assertTrue(snap["playing"])           # dips, never pauses
        self.assertFalse(snap["paused"])
        self.assertTrue(snap["ducked"])
        self.assertEqual(player._effective_volume_locked(),
                         round(snap["volume"] * music_player.DUCK_FACTOR))
        snap = player.handle("duck")               # duplicate duck keeps it
        self.assertTrue(snap["ducked"])
        snap = player.handle("unduck")
        self.assertTrue(snap["playing"])
        self.assertFalse(snap["ducked"])
        self.assertEqual(player._effective_volume_locked(), snap["volume"])
        # user-paused player must not be resumed by unduck
        player.handle("play")                      # pause (user)
        snap = player.handle("duck")
        self.assertTrue(snap["paused"])
        self.assertFalse(snap["ducked"])
        snap = player.handle("unduck")
        self.assertTrue(snap["paused"])
        self.assertFalse(snap["playing"])

    def test_manual_toggle_cancels_duck_ownership(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        player.handle("duck")                      # SFX volume dip
        snap = player.handle("play")               # manual pause wins
        self.assertTrue(snap["paused"])
        self.assertFalse(snap["ducked"])
        snap = player.handle("unduck")             # stale unduck: no-op
        self.assertTrue(snap["paused"])
        self.assertFalse(snap["playing"])
        snap = player.handle("play")               # manual resume, full vol
        self.assertTrue(snap["playing"])
        self.assertFalse(snap["ducked"])

    def test_seek_while_ducked_keeps_duck(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        player.handle("duck")
        snap = player.handle("seek", value=7)
        self.assertTrue(snap["playing"])           # still playing, dipped
        self.assertTrue(snap["ducked"])
        self.assertGreaterEqual(snap["elapsed_s"], 6.5)
        snap = player.handle("unduck")
        self.assertTrue(snap["playing"])
        self.assertFalse(snap["ducked"])

    def test_resume_state_after_restart(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[1]["id"])
        player.handle("shuffle", value=True)
        player.handle("seek", value=9)
        player.handle("play")  # pause -> saves paused position
        snap = player.snapshot()
        self.assertTrue(snap["paused"])
        # simulate restart: new player over same dirs/state; its own
        # construction-time restore must also use a fake spawn
        def fake_spawn(self_, path, start_sec=0):
            self_._proc = FakeProc()
            self_._paused = False
            self_._paused_since = None
            self_._started_at = time.monotonic() - float(start_sec or 0)
        real_spawn = music_player.MusicPlayer._spawn_locked
        music_player.MusicPlayer._spawn_locked = fake_spawn
        self.addCleanup(setattr, music_player.MusicPlayer,
                        "_spawn_locked", real_spawn)
        player2 = music_player.MusicPlayer()
        self.addCleanup(player2.handle, "stop")
        snap2 = player2.snapshot()
        self.assertEqual(snap2["name"], tracks[1]["name"])
        self.assertTrue(snap2["paused"])
        self.assertGreaterEqual(snap2["elapsed_s"], 8.5)
        self.assertTrue(snap2["shuffle"])

    def test_shuffle_toggle_and_next(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        snap = player.handle("shuffle", value=True)
        self.assertTrue(snap["shuffle"])
        # the queue is generated up front: up-next is a real track name
        self.assertEqual(snap["up_next_name"],
                         snap["tracks"][snap["up_next_index"]]["name"])
        self.assertNotEqual(snap["up_next_index"], snap["current"])
        snap = player.handle("next")
        self.assertTrue(snap["playing"])
        self.assertNotEqual(snap["current"], 0)   # never stays on current
        snap = player.handle("shuffle")           # toggle off
        self.assertFalse(snap["shuffle"])

    def test_shuffle_queue_plays_every_track_once(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        snap = player.handle("shuffle", value=True)
        visited = [snap["current"]]
        for _ in range(len(tracks) - 1):
            up_next = snap["up_next_name"]
            snap = player.handle("next")
            self.assertTrue(snap["playing"])
            self.assertEqual(snap["name"], up_next)  # played the queued track
            visited.append(snap["current"])
        self.assertEqual(sorted(visited), list(range(len(tracks))))
        self.assertIsNone(snap["up_next_name"])      # queue exhausted
        snap = player.handle("next")                 # repeat off: stop
        self.assertFalse(snap["playing"])
        self.assertEqual(snap["current"], visited[-1])

    def test_shuffle_prev_walks_the_queue_backwards(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        player.handle("shuffle", value=True)
        second = player.handle("next")["current"]
        player.handle("next")
        snap = player.handle("prev")
        self.assertEqual(snap["current"], second)
        snap = player.handle("prev")
        self.assertEqual(snap["current"], 0)

    def test_shuffle_off_returns_to_sequential(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        player.handle("shuffle", value=True)
        player.handle("next")
        player.handle("shuffle", value=False)
        player.handle("select", tracks[0]["id"])
        snap = player.handle("next")
        self.assertEqual(snap["current"], 1)
        self.assertEqual(snap["up_next_name"], "charlie.mp3")

    def test_shuffle_repeat_all_reshuffles(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        player.handle("shuffle", value=True)
        player.handle("repeat", value="all")
        visited = [0]
        for _ in range(5):
            snap = player.handle("next")
            self.assertTrue(snap["playing"])
            self.assertNotEqual(snap["current"], visited[-1])
            visited.append(snap["current"])
        self.assertEqual(set(visited[:3]), {0, 1, 2})  # first pass: all once

    def test_select_unknown_track_raises(self):
        player, _ = make_player(self)
        with self.assertRaises(ValueError):
            player.handle("select", 9999)

    def test_delete_removes_file_and_rescans(self):
        player, music_dir = make_player(self)
        track = player.snapshot()["tracks"][0]
        snap = player.handle("delete", track["id"])
        self.assertEqual(len(snap["tracks"]), 2)
        self.assertFalse(os.path.exists(os.path.join(music_dir, track["name"])))

    def test_snapshot_volume_playlist_and_timing_defaults(self):
        player, _ = make_player(self)
        snap = player.snapshot()
        self.assertEqual(snap["volume"], 100)
        self.assertIsNone(snap["playlist"])
        self.assertEqual(snap["playlist_digit"], 0)
        self.assertEqual(snap["playlists"], [{"name": "", "count": 3, "digit": 1}])
        self.assertEqual(snap["elapsed_s"], 0.0)
        self.assertIsNone(snap["duration_s"])   # dummy files do not probe
        self.assertTrue(all(t["folder"] == "" for t in snap["tracks"]))

    def test_volume_clamps_and_validates(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        self.assertEqual(player.handle("volume", value=55)["volume"], 55)
        self.assertEqual(player.handle("volume", value=999)["volume"], 100)
        self.assertEqual(player.handle("volume", value=-5)["volume"], 0)
        with self.assertRaises(ValueError):
            player.handle("volume", value="loud")

    def test_playlist_scopes_transport_to_folder(self):
        player, _ = make_player(
            self, files=("rock/one.mp3", "rock/two.mp3", "jazz/three.mp3"))
        snap = player.snapshot()
        self.assertEqual(snap["playlists"],
                         [{"name": "jazz", "count": 1, "digit": 1},
                          {"name": "rock", "count": 2, "digit": 2}])
        snap = player.handle("playlist", value="rock")
        self.assertEqual(snap["playlist"], "rock")
        one = [t for t in snap["tracks"] if t["name"] == "one.mp3"][0]
        snap = player.handle("select", one["id"])
        self.assertEqual(snap["name"], "one.mp3")
        snap = player.handle("next")
        self.assertEqual(snap["name"], "two.mp3")
        # repeat off: next at the playlist end stops instead of leaving it
        snap = player.handle("next")
        self.assertEqual(snap["name"], "two.mp3")
        self.assertFalse(snap["playing"])
        snap = player.handle("prev")
        self.assertEqual(snap["name"], "one.mp3")
        snap = player.handle("playlist", value="__all__")
        self.assertIsNone(snap["playlist"])
        with self.assertRaises(ValueError):
            player.handle("playlist", value="nope")

    def test_playlist_digit_selects_nth_folder(self):
        # sorted folders: "" (top level, digit 1), jazz (2), rock (3)
        player, _ = make_player(
            self, files=("top.mp3", "jazz/three.mp3",
                         "rock/one.mp3", "rock/two.mp3"))
        snap = player.snapshot()
        self.assertEqual(snap["playlists"],
                         [{"name": "", "count": 1, "digit": 1},
                          {"name": "jazz", "count": 1, "digit": 2},
                          {"name": "rock", "count": 2, "digit": 3}])
        self.assertEqual(snap["playlist_digit"], 0)

        snap = player.handle("playlist", value=1)
        self.assertEqual(snap["playlist"], "")
        self.assertEqual(snap["playlist_digit"], 1)

        snap = player.handle("playlist", value="2")
        self.assertEqual(snap["playlist"], "jazz")
        self.assertEqual(snap["playlist_digit"], 2)

        snap = player.handle("playlist_digit", value=3)
        self.assertEqual(snap["playlist"], "rock")
        self.assertEqual(snap["playlist_digit"], 3)

        # transport stays scoped to the digit-selected folder
        one = [t for t in snap["tracks"] if t["name"] == "one.mp3"][0]
        snap = player.handle("select", one["id"])
        self.assertEqual(player.handle("next")["name"], "two.mp3")
        snap = player.handle("next")   # stops at the folder end
        self.assertEqual(snap["name"], "two.mp3")
        self.assertFalse(snap["playing"])
        self.assertEqual(snap["playlist_digit"], 3)

        # selecting by name reports the same digit; __all__ resets to 0
        snap = player.handle("playlist", value="jazz")
        self.assertEqual(snap["playlist_digit"], 2)
        snap = player.handle("playlist", value="__all__")
        self.assertIsNone(snap["playlist"])
        self.assertEqual(snap["playlist_digit"], 0)

    def test_playlist_digit_zero_means_all(self):
        player, _ = make_player(
            self, files=("top.mp3", "rock/one.mp3"))
        for value in (0, "0"):
            player.handle("playlist", value="rock")
            snap = player.handle("playlist", value=value)
            self.assertIsNone(snap["playlist"])
            self.assertEqual(snap["playlist_digit"], 0)
        player.handle("playlist", value="rock")
        snap = player.handle("playlist_digit", value=0)
        self.assertIsNone(snap["playlist"])
        self.assertEqual(snap["playlist_digit"], 0)
        snap = player.set_playlist_digit("1")   # first folder = top level
        self.assertEqual(snap["playlist"], "")
        self.assertEqual(snap["playlist_digit"], 1)

    def test_playlist_digit_out_of_range_raises(self):
        player, _ = make_player(
            self, files=("top.mp3", "rock/one.mp3"))   # only 2 folders
        for action, value in (("playlist", 3), ("playlist", "9"),
                              ("playlist_digit", 9), ("playlist_digit", "3")):
            with self.assertRaises(ValueError, msg=f"{action} {value!r}"):
                player.handle(action, value=value)
        # no folders at all: any non-zero digit is out of range
        empty, _ = make_player(self, files=())
        with self.assertRaises(ValueError):
            empty.handle("playlist", value=1)
        self.assertEqual(empty.handle("playlist", value=0)["playlist_digit"], 0)

    def test_playlist_digit_invalid_values_raise(self):
        player, _ = make_player(self)
        for value in (-1, 10, "x", "", None, True, 1.5):
            with self.assertRaises(ValueError, msg=f"digit {value!r}"):
                player.handle("playlist_digit", value=value)
        # failed attempts leave the active playlist untouched
        self.assertIsNone(player.snapshot()["playlist"])
        self.assertEqual(player.snapshot()["playlist_digit"], 0)

    def test_queue_add_next_plays_queued_before_sequential(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]      # alpha, bravo, charlie
        player.handle("select", tracks[0]["id"])
        snap = player.handle("queue_add", value=tracks[2]["id"])
        self.assertEqual(snap["queue_count"], 1)
        self.assertEqual(snap["queue"],
                         [{"id": tracks[2]["id"], "name": "charlie.mp3"}])
        self.assertEqual(snap["up_next_name"], "charlie.mp3")
        snap = player.handle("next")              # manual next consumes queue
        self.assertEqual(snap["name"], "charlie.mp3")
        self.assertEqual(snap["queue"], [])
        self.assertEqual(snap["queue_count"], 0)

    def test_queue_peek_does_not_consume(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        player.handle("queue_add", value=tracks[2]["id"])
        for _ in range(3):
            snap = player.snapshot()
            self.assertEqual(snap["up_next_name"], "charlie.mp3")
            self.assertEqual(snap["queue_count"], 1)

    def test_queue_remove_clear_and_invalid_raise(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("queue_add", value=tracks[1]["id"])
        player.handle("queue_add", value=tracks[2]["id"])
        snap = player.handle("queue_remove", value=0)
        self.assertEqual([q["name"] for q in snap["queue"]], ["charlie.mp3"])
        with self.assertRaises(ValueError):
            player.handle("queue_remove", value=1)     # now out of range
        with self.assertRaises(ValueError):
            player.handle("queue_remove", value=-1)
        with self.assertRaises(ValueError):
            player.handle("queue_add", value=9999)     # unknown track id
        with self.assertRaises(ValueError):
            player.handle("queue_add", value="nope")
        snap = player.handle("queue_clear")
        self.assertEqual(snap["queue"], [])
        self.assertEqual(snap["queue_count"], 0)
        with self.assertRaises(ValueError):
            player.handle("queue_remove", value=0)

    def test_repeat_one_precedence_over_queue(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        player.handle("queue_add", value=tracks[2]["id"])
        snap = player.handle("repeat", value="one")
        self.assertEqual(snap["up_next_name"], "alpha.mp3")   # repeat-one wins
        self.assertEqual(snap["up_next_index"], snap["current"])
        with player._lock:                                     # auto-advance
            nxt = player._advance_index_locked()
        self.assertEqual(nxt, tracks[0]["id"] - 1)             # current index 0
        snap = player.snapshot()
        self.assertEqual(snap["queue_count"], 1)               # queue untouched
        self.assertEqual(snap["queue"][0]["name"], "charlie.mp3")

    def test_queue_survives_in_snapshot_order(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("queue_add", value=tracks[2]["id"])
        player.handle("queue_add", value=tracks[1]["id"])
        snap = player.snapshot()
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["charlie.mp3", "bravo.mp3"])
        self.assertEqual(snap["queue_count"], 2)
        self.assertEqual(snap["up_next_name"], "charlie.mp3")

    def test_queue_prev_ignores_queue(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[2]["id"])
        player.handle("queue_add", value=tracks[0]["id"])
        snap = player.handle("prev")
        self.assertEqual(snap["name"], "bravo.mp3")     # sequential prev
        self.assertEqual(snap["queue_count"], 1)        # queue left intact

    def test_queue_remap_by_rescan_after_insert_before(self):
        player, music_dir = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[1]["id"])        # bravo
        player.handle("queue_add", value=tracks[2]["id"])  # charlie
        # new file sorting (by name) before the queued track shifts indices
        with open(os.path.join(music_dir, "aardvark.mp3"), "wb") as fh:
            fh.write(b"not real audio")
        with player._lock:
            changed = player._auto_rescan_locked()
        self.assertTrue(changed)
        snap = player.snapshot()
        self.assertEqual(len(snap["tracks"]), 4)
        self.assertEqual(snap["name"], "bravo.mp3")     # current remapped
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["charlie.mp3"])                # same track by name
        self.assertEqual(snap["up_next_name"], "charlie.mp3")

    def test_queue_entry_dropped_when_track_deleted(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("queue_add", value=tracks[1]["id"])
        snap = player.handle("delete", tracks[1]["id"])
        self.assertEqual(snap["queue"], [])
        self.assertEqual(snap["queue_count"], 0)


    # ---- queue_insert / queue_move / queue_save ----
    def test_queue_insert_plays_next_at_head(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        player.handle("queue_add", value=tracks[2]["id"])      # charlie queued
        snap = player.handle("queue_insert", value=tracks[1]["id"])  # bravo jumps head
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["bravo.mp3", "charlie.mp3"])
        self.assertEqual(snap["queue_count"], 2)
        self.assertEqual(snap["up_next_name"], "bravo.mp3")
        snap = player.handle("next")
        self.assertEqual(snap["name"], "bravo.mp3")
        # queue_insert uses track_id positionally too (like queue_add)
        snap = player.handle("queue_insert", tracks[0]["id"])
        self.assertEqual(snap["queue"][0]["name"], "alpha.mp3")

    def test_queue_insert_cap(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        for _ in range(music_player.MAX_QUEUE):
            player.handle("queue_insert", value=tracks[0]["id"])
        self.assertEqual(player.snapshot()["queue_count"], music_player.MAX_QUEUE)
        with self.assertRaises(ValueError):
            player.handle("queue_insert", value=tracks[0]["id"])

    def test_queue_move_reorder_and_clamp(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        for t in tracks:
            player.handle("queue_add", value=t["id"])
        snap = player.handle("queue_move", value={"from": 0, "to": 2})
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["bravo.mp3", "charlie.mp3", "alpha.mp3"])
        snap = player.handle("queue_move", value={"from": 2, "to": 0})
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["alpha.mp3", "bravo.mp3", "charlie.mp3"])
        # "to" is clamped after the pop: past-the-end means the tail
        snap = player.handle("queue_move", value={"from": 0, "to": 99})
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["bravo.mp3", "charlie.mp3", "alpha.mp3"])
        snap = player.handle("queue_move", value={"from": 1, "to": -5})
        self.assertEqual([q["name"] for q in snap["queue"]],
                         ["charlie.mp3", "bravo.mp3", "alpha.mp3"])

    def test_queue_move_invalid_raises(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("queue_add", value=tracks[0]["id"])
        player.handle("queue_add", value=tracks[1]["id"])
        bad_values = [
            {"from": 2, "to": 0}, {"from": -1, "to": 0}, {"from": 0},
            {"to": 0}, {}, None, "nope", [0, 1],
            {"from": "a", "to": 0}, {"from": 0, "to": 1.5},
            {"from": True, "to": 0}, {"from": 0, "to": False},
        ]
        for bad in bad_values:
            with self.assertRaises(ValueError, msg=f"value {bad!r}"):
                player.handle("queue_move", value=bad)
        self.assertEqual([q["name"] for q in player.snapshot()["queue"]],
                         ["alpha.mp3", "bravo.mp3"])

    def test_queue_save_copies_and_scans(self):
        player, music_dir = make_player(self)
        tracks = player.snapshot()["tracks"]
        with self.assertRaises(ValueError):
            player.handle("queue_save", value="empty")
        player.handle("queue_add", value=tracks[1]["id"])
        player.handle("queue_add", value=tracks[2]["id"])
        snap = player.handle("queue_save", value="My Mix")
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["count"], 2)
        folder = snap["folder"]
        self.assertEqual(os.path.dirname(folder),
                         os.path.join(music_dir, "saved-queues"))
        self.assertEqual(sorted(os.listdir(folder)), ["bravo.mp3", "charlie.mp3"])
        # the rescan makes the saved folder a playlist with the copies
        self.assertEqual(len(snap["tracks"]), 5)
        self.assertIn("saved-queues/My Mix",
                      [p["name"] for p in snap["playlists"]])
        # saving under the same name again gets a -2 suffix
        snap2 = player.handle("queue_save", value="My Mix")
        self.assertTrue(snap2["folder"].endswith("My Mix-2"))
        self.assertEqual(snap2["count"], 2)

    def test_queue_save_default_name_is_timestamp_folder(self):
        player, music_dir = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("queue_add", value=tracks[0]["id"])
        snap = player.handle("queue_save")
        self.assertTrue(snap["ok"])
        self.assertTrue(os.path.dirname(snap["folder"]).endswith("saved-queues"))
        self.assertEqual(snap["count"], 1)
        self.assertTrue(os.path.isfile(os.path.join(snap["folder"], "alpha.mp3")))

    # ---- recently-played history ----
    def test_history_record_order_and_seek_no_duplicate(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        self.assertEqual(player.snapshot()["history"], [])
        snap = player.handle("select", tracks[0]["id"])
        self.assertEqual([h["name"] for h in snap["history"]], ["alpha.mp3"])
        snap = player.handle("select", tracks[2]["id"])
        self.assertEqual([h["name"] for h in snap["history"]],
                         ["charlie.mp3", "alpha.mp3"])
        # replaying a track moves it to the front, still unique
        snap = player.handle("select", tracks[0]["id"])
        self.assertEqual([h["name"] for h in snap["history"]],
                         ["alpha.mp3", "charlie.mp3"])
        # seek respawns with start_sec>0: no new/reordered history entry
        snap = player.handle("seek", value=9)
        self.assertEqual([h["name"] for h in snap["history"]],
                         ["alpha.mp3", "charlie.mp3"])
        self.assertEqual(len(snap["history"]), 2)
        # persisted by path in the state payload
        with player._lock:
            payload = player._state_payload_locked()
        self.assertEqual([os.path.basename(p) for p in payload["history"]],
                         ["alpha.mp3", "charlie.mp3"])

    def test_history_survives_rescan_remap(self):
        player, music_dir = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[1]["id"])
        player.handle("select", tracks[2]["id"])
        with open(os.path.join(music_dir, "aardvark.mp3"), "wb") as fh:
            fh.write(b"not real audio")
        with player._lock:
            player._scan_locked()
        snap = player.snapshot()
        self.assertEqual([h["name"] for h in snap["history"]],
                         ["charlie.mp3", "bravo.mp3"])

    # ---- loudness normalization ----
    def test_loudness_gain_clamp_math(self):
        gain = music_player._loudness_gain_db
        self.assertEqual(gain(-16.0), 0.0)
        self.assertEqual(gain(-20.0), 4.0)
        self.assertEqual(gain(-28.0), 12.0)
        self.assertEqual(gain(-40.0), 12.0)     # clamped
        self.assertEqual(gain(-4.0), -12.0)
        self.assertEqual(gain(0.0), -12.0)      # clamped
        self.assertEqual(music_player.MusicPlayer._loudness_gain_db(-20.0), 4.0)
        self.assertEqual(music_player.LOUDNORM_TARGET_LUFS, -16.0)

    def test_effective_volume_cache_and_duck(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        player.handle("select", tracks[0]["id"])
        path = tracks[0]["path"]
        st = os.stat(path)
        with player._lock:
            self.assertEqual(player._loudness_factor_locked(), 1.0)
            self.assertEqual(player._effective_volume_locked(), 100)
            player._loudness_cache[path] = {
                "size": st.st_size, "mtime": st.st_mtime, "gain_db": -6.0}
            self.assertAlmostEqual(player._loudness_factor_locked(),
                                   10 ** (-6.0 / 20.0), places=6)
            self.assertEqual(player._effective_volume_locked(), 50)
        snap = player.handle("duck")
        self.assertTrue(snap["ducked"])
        with player._lock:
            # 100 * 10^(-6/20) * 0.7 ~= 35
            self.assertEqual(player._effective_volume_locked(), 35)
        player.handle("unduck")
        with player._lock:
            player._loudness_cache[path] = {
                "size": st.st_size, "mtime": st.st_mtime, "gain_db": 12.0}
            # 100 * ~3.98 clamps to 150
            self.assertEqual(player._effective_volume_locked(), 150)

    def test_loudness_cache_save_load_roundtrip(self):
        player, _ = make_player(self)
        tracks = player.snapshot()["tracks"]
        path = tracks[0]["path"]
        st = os.stat(path)
        entry = {"size": st.st_size, "mtime": st.st_mtime, "gain_db": -3.5}
        with player._loudness_lock:
            player._loudness_cache[path] = dict(entry)
        player._save_loudness_cache()
        cache_path = music_player._loudness_cache_path()
        self.assertTrue(os.path.isfile(cache_path))
        with open(cache_path, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk[path]["gain_db"], -3.5)
        # reload into a cleared cache
        with player._loudness_lock:
            player._loudness_cache = {}
        player._load_loudness_cache()
        with player._loudness_lock:
            loaded = dict(player._loudness_cache.get(path) or {})
        self.assertEqual(loaded["gain_db"], -3.5)
        self.assertEqual(loaded["size"], st.st_size)
        self.assertAlmostEqual(loaded["mtime"], st.st_mtime, places=6)
        self.assertEqual(player.snapshot()["loudness_tracks"], 1)
        # a corrupt cache file loads as empty instead of raising
        with open(cache_path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        player._load_loudness_cache()
        with player._loudness_lock:
            self.assertEqual(player._loudness_cache, {})


class SayoLightsTests(unittest.TestCase):
    def test_frame_checksum_and_layout(self):
        payload = bytes(range(11))
        frame = sayo_lights._frame(16, payload, 1, 3)
        self.assertEqual(len(frame), 64)
        self.assertEqual(frame[0], 0x02)
        self.assertEqual(frame[1], 16)
        self.assertEqual(frame[2], 13)            # payload + 2
        self.assertEqual(frame[3], 1)             # write
        self.assertEqual(frame[4], 3)
        self.assertEqual(frame[16], sum(frame[:16]) & 0xFF)

    def test_read_frame_layout(self):
        frame = sayo_lights._frame(16, b"", 0, 5)
        self.assertEqual(frame[2], 2)
        self.assertEqual(frame[5], sum(frame[:5]) & 0xFF)

    def test_clamp_rgb(self):
        self.assertEqual(sayo_lights.clamp_rgb([300, -1, 12]), [255, 0, 12])
        with self.assertRaises(ValueError):
            sayo_lights.clamp_rgb([1, 2])

    def test_default_unlocked_scheme(self):
        scheme = sayo_lights.default_unlocked_colors()
        self.assertEqual(len(scheme), 24)
        w, y, g, t = (sayo_lights.COLOR_WHITE, sayo_lights.COLOR_YELLOW,
                      sayo_lights.COLOR_GREEN, sayo_lights.COLOR_TERRACOTTA)
        rows = [[scheme[r * 4 + c] for c in range(4)] for r in range(6)]
        self.assertEqual(rows, [[w, w, w, y], [g, g, g, g], [w, w, w, t],
                                [w, w, w, t], [w, w, w, t], [w, t, t, t]])
        # mutating a copy must not disturb the module-level scheme
        scheme[0][0] = 1
        self.assertEqual(sayo_lights.UNLOCKED_DEFAULT_COLORS[0], w)

    def test_locked_colour_constant(self):
        r, g, b = sayo_lights.LOCKED_RGB
        self.assertGreater(r, 0)
        self.assertEqual((g, b), (0, 0))

    def test_record_for_rgb_clears_press_event(self):
        # Factory records carry press-event submode 1 (values[2]); a press
        # then clears/masks the lamp.  Applied colours must use submode 0.
        record = {"action": 0, "values": [0, 0, 1, 10, 20, 30, 100, 100, 1]}
        out = sayo_lights.record_for_rgb(record, [72, 0, 0])
        self.assertEqual(out["action"], 0)
        self.assertEqual(out["values"][2], 0)
        self.assertEqual(out["values"][3:6], [72, 0, 0])
        self.assertEqual(out["values"][6:], [100, 100, 1])   # untouched rest
        self.assertEqual(record["values"][2], 1)             # input unchanged


class PadConfigTests(unittest.TestCase):
    def test_layout_counts(self):
        self.assertEqual(len(pad_config.POSITIONS), 24)
        self.assertEqual(len(pad_config.MAPPABLE_KEYS), 14)
        fixed = {p["pos"] for p in pad_config.POSITIONS if p["fixed"]}
        self.assertEqual(fixed, {9, 10, 11, 13, 14, 15, 17, 18, 19, 21})

    def test_seed_keymap_matches_defaults(self):
        with open(os.path.join(REPO, "keymap.json")) as fh:
            seed = json.load(fh)
        self.assertEqual(seed, pad_config.DEFAULT_KEYMAP)

    def test_every_default_action_exists(self):
        for action in pad_config.DEFAULT_KEYMAP.values():
            self.assertIn(action, pad_config.ACTIONS)


def load_web_module():
    """Load piano-web.py (hyphenated) with temp dirs and a stubbed mido."""
    try:
        import mido  # noqa: F401
    except ImportError:
        stub = types.ModuleType("mido")
        stub.get_input_names = lambda: []
        stub.get_output_names = lambda: []
        stub.Message = lambda *a, **k: types.SimpleNamespace()
        sys.modules["mido"] = stub
    spec = importlib.util.spec_from_file_location(
        "piano_web", os.path.join(REPO, "piano-web.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WebPinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_module()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.web.WEB_PIN_PATH = os.path.join(self._tmp.name, "web-pin")
        self._old_env = os.environ.pop("PIANO_WEB_PIN", None)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.pop("PIANO_WEB_PIN", None)
        if self._old_env is not None:
            os.environ["PIANO_WEB_PIN"] = self._old_env

    @staticmethod
    def _handler(headers):
        return types.SimpleNamespace(headers=headers)

    def test_open_when_no_pin_set(self):
        self.assertFalse(self.web.web_pin_set())
        self.assertTrue(self.web.request_pin_ok(self._handler({})))

    def test_env_pin_required_and_header_accepted(self):
        os.environ["PIANO_WEB_PIN"] = "4321"
        h = self.web.request_pin_ok
        self.assertFalse(h(self._handler({})))
        self.assertFalse(h(self._handler({"X-Piano-Pin": "0000"})))
        self.assertTrue(h(self._handler({"X-Piano-Pin": "4321"})))

    def test_basic_auth_password_accepted(self):
        import base64
        os.environ["PIANO_WEB_PIN"] = "4321"
        token = base64.b64encode(b"piano:4321").decode()
        handler = self._handler({"Authorization": "Basic " + token})
        self.assertTrue(self.web.request_pin_ok(handler))

    def test_file_pin_set_and_reset(self):
        result = self.web.api_web_pin({"pin": "1234"})
        self.assertTrue(result["web_pin"]["set"])
        self.assertEqual(self.web.web_pin_expected(), "1234")
        self.web.api_web_pin({"reset": True})
        self.assertFalse(self.web.web_pin_set())

    def test_short_pin_rejected(self):
        with self.assertRaises(ValueError):
            self.web.api_web_pin({"pin": "12"})

    def test_env_pin_cannot_be_reset_via_file(self):
        os.environ["PIANO_WEB_PIN"] = "4321"
        with self.assertRaises(ValueError):
            self.web.api_web_pin({"reset": True})


class A49DisplayTests(unittest.TestCase):
    def test_fix_text_folds_accents_and_case(self):
        self.assertEqual(a49_display.fix_text("Café del Mar ’99"),
                         "CAFE DEL MAR '99")

    def test_wrap_respects_line_width(self):
        lines = a49_display.wrap("a very long song title that keeps going and going")
        self.assertTrue(all(len(line) <= 21 for line in lines))
        self.assertEqual(lines[0], "A VERY LONG SONG")
        # overlong single word is hard-split
        lines = a49_display.wrap("x" * 30)
        self.assertEqual([len(line) for line in lines], [21, 9])

    def test_render_snapshot_has_title_and_status(self):
        snap = {"name": "My Song.mp3", "current": 2, "playing": True,
                "tracks": [{}, {}, {}]}
        frame = a49_display.render_snapshot(snap)
        self.assertEqual(len(frame), 512)
        self.assertTrue(any(frame))
        # different states render differently
        other = a49_display.render_snapshot(
            {"name": "Other.mp3", "current": 0, "playing": False, "paused": True,
             "tracks": [{}]})
        self.assertNotEqual(frame, other)
        self.assertEqual(a49_display.render_snapshot(None),
                         a49_display.render_snapshot({}))

    def test_frame_reports_framing_and_inversion(self):
        frame = bytes([0xFF] * 512)          # natural "all lit"
        reports = a49_display.frame_reports(frame)
        self.assertEqual(len(reports), 2)
        for i, report in enumerate(reports):
            self.assertEqual(len(report), 265)
            self.assertEqual(report[0], 0xE0)
            self.assertEqual(report[3], [0, 2][i])
            self.assertEqual(list(report[4:9]), [0x00, 0x80, 0x00, 0x02, 0x00])
            # panel is inverted: lit pixels are clear bits on the wire
            self.assertEqual(set(report[9:]), {0x00})
        dark = a49_display.frame_reports(bytes(512))
        self.assertEqual(set(dark[0][9:]), {0xFF})

    def test_fmt_time(self):
        self.assertEqual(a49_display.fmt_time(None), "--:--")
        self.assertEqual(a49_display.fmt_time(0), "0:00")
        self.assertEqual(a49_display.fmt_time(65), "1:05")
        self.assertEqual(a49_display.fmt_time(3661), "1:01:01")

    def test_render_with_progress_and_marquee(self):
        snap = {"name": "Short.mp3", "current": 0, "playing": True,
                "tracks": [{}], "elapsed_s": 30.0, "duration_s": 120.0}
        early = a49_display.render_snapshot(snap, now=100.0)
        later = dict(snap, elapsed_s=90.0)
        self.assertNotEqual(early, a49_display.render_snapshot(later, now=100.0))
        long_snap = {"name": ("A Very Long Song Title That Keeps Going "
                              "And Going And Going.mp3"),
                     "current": 0, "playing": True, "tracks": [{}],
                     "elapsed_s": 0.0, "duration_s": 60.0}
        f1 = a49_display.render_snapshot(long_snap, now=100.0)
        f2 = a49_display.render_snapshot(long_snap, now=103.0)
        self.assertNotEqual(f1, f2)          # marquee scrolled

    def test_render_overlay(self):
        frame = a49_display.render_overlay("VOLUME", "65%")
        self.assertEqual(len(frame), 512)
        self.assertTrue(any(frame))
        self.assertNotEqual(frame, a49_display.render_overlay("VOLUME", "66%"))

    def test_hotspot_overlay_messages(self):
        ov = a49_display.hotspot_overlay
        self.assertIsNone(ov(None, True))
        self.assertIsNone(ov(True, True))
        self.assertIsNone(ov(False, None))
        self.assertEqual(ov(False, True), ("HOTSPOT", "ACTIVATED"))
        self.assertEqual(ov(True, False), ("HOTSPOT", "DEACTIVATED"))
        frame = a49_display.render_overlay(*ov(False, True))
        self.assertTrue(any(frame))

    def test_bluetooth_overlay_messages(self):
        ov = a49_display.bluetooth_overlay
        self.assertIsNone(ov(None, True))
        self.assertIsNone(ov(True, True))
        self.assertIsNone(ov(False, None))
        self.assertEqual(ov(False, True), ("BLUETOOTH", "ENABLED"))
        self.assertEqual(ov(True, False), ("BLUETOOTH", "DISABLED"))
        frame = a49_display.render_overlay(*ov(False, True))
        self.assertTrue(any(frame))


class VolumeModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import mido  # noqa: F401
        except ImportError:
            stub = types.ModuleType("mido")
            stub.get_input_names = lambda: []
            stub.get_output_names = lambda: []
            stub.Message = lambda *a, **k: types.SimpleNamespace()
            sys.modules["mido"] = stub
        cls.web = load_web_module()

    def test_api_volume_mode_cycles_and_persists(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old_path, old_dir = self.web.CONFIG_PATH, self.web.CONFIG_DIR
        self.web.CONFIG_PATH = os.path.join(tmp.name, "config.json")
        self.web.CONFIG_DIR = tmp.name
        self.addCleanup(setattr, self.web, "CONFIG_PATH", old_path)
        self.addCleanup(setattr, self.web, "CONFIG_DIR", old_dir)
        self.assertEqual(self.web.api_volume_mode({"action": "switch"})["volume_mode"],
                         "piano")
        self.assertEqual(self.web.load_config()["volume_mode"], "piano")
        self.assertEqual(self.web.api_volume_mode({"action": "switch"})["volume_mode"],
                         "music")
        self.assertEqual(self.web.api_volume_mode({"action": "switch"})["volume_mode"],
                         "master")
        with self.assertRaises(ValueError):
            self.web.api_volume_mode({"action": "spin"})
        with self.assertRaises(ValueError):
            self.web.api_config({"volume_mode": "everything"})

    def test_api_music_volume_persists_to_config(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        web = self.web
        old_path, old_dir, old_player = web.CONFIG_PATH, web.CONFIG_DIR, web._player
        web.CONFIG_PATH = os.path.join(tmp.name, "config.json")
        web.CONFIG_DIR = tmp.name

        class StubPlayer:
            def handle(self, action, track_id=None, value=None):
                return {"volume": int(value)}

        web._player = StubPlayer()

        def restore():
            web.CONFIG_PATH, web.CONFIG_DIR, web._player = old_path, old_dir, old_player
        self.addCleanup(restore)
        web.api_music({"action": "volume", "value": 80})
        self.assertEqual(web.load_config()["music_volume"], 80)

    def test_api_config_piano_volume_persists_separately(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        web = self.web
        old_path, old_dir = web.CONFIG_PATH, web.CONFIG_DIR
        web.CONFIG_PATH = os.path.join(tmp.name, "config.json")
        web.CONFIG_DIR = tmp.name
        self.addCleanup(setattr, web, "CONFIG_PATH", old_path)
        self.addCleanup(setattr, web, "CONFIG_DIR", old_dir)
        result = web.api_config({"piano_volume": 55})
        self.assertEqual(web.load_config()["piano_volume"], 55)
        self.assertEqual(web.load_config()["sink_volume"], 80)  # master untouched
        self.assertIn("piano_volume_applied", result)
        with self.assertRaises(ValueError):
            web.api_config({"piano_volume": 101})

    def test_api_config_crossfade_seconds_clamps_and_applies(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        web = self.web
        old_path, old_dir = web.CONFIG_PATH, web.CONFIG_DIR
        web.CONFIG_PATH = os.path.join(tmp.name, "config.json")
        web.CONFIG_DIR = tmp.name
        self.addCleanup(setattr, web, "CONFIG_PATH", old_path)
        self.addCleanup(setattr, web, "CONFIG_DIR", old_dir)
        web.api_config({"crossfade_seconds": 10})
        self.assertEqual(web.load_config()["crossfade_seconds"], 10)
        self.assertEqual(web._player.snapshot()["crossfade_s"], 10)
        web.api_config({"crossfade_seconds": 99})
        self.assertEqual(web.load_config()["crossfade_seconds"], 30)
        with self.assertRaises(ValueError):
            web.api_config({"crossfade_seconds": "soon"})
        web.api_config({"crossfade_seconds": 5})  # restore default

    def test_reset_defaults_restores_everything(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        web = self.web
        saved_globals = {}
        for name in ("CONFIG_PATH", "CONFIG_DIR", "PAD_KEYMAP_PATH",
                     "PAD_CODE_PATH", "WEB_PIN_PATH"):
            saved_globals[name] = getattr(web, name)
        for name in ("CONFIG_PATH", "PAD_KEYMAP_PATH", "PAD_CODE_PATH",
                     "WEB_PIN_PATH"):
            setattr(web, name, os.path.join(tmp.name, name.lower() + ".tmp"))
        web.CONFIG_DIR = tmp.name
        old_lights, old_sdir = web.sayo_lights.LIGHTS_PATH, web.sayo_lights.CONFIG_DIR
        web.sayo_lights.LIGHTS_PATH = os.path.join(tmp.name, "lights.json")
        web.sayo_lights.CONFIG_DIR = tmp.name
        restarted = []
        old_schedule = web._schedule_restarts
        web._schedule_restarts = lambda: restarted.append(True)

        def restore():
            for name, val in saved_globals.items():
                setattr(web, name, val)
            web.sayo_lights.LIGHTS_PATH = old_lights
            web.sayo_lights.CONFIG_DIR = old_sdir
            web._schedule_restarts = old_schedule
        self.addCleanup(restore)

        # dirty every setting first
        web.save_config({"soundfont": "/x.sf3", "gain": 1.5, "chime": False,
                         "sink_volume": 12, "display": "off",
                         "volume_mode": "music"})
        with open(web.PAD_KEYMAP_PATH, "w") as fh:
            fh.write('{"KEY_S": "mute"}')
        with open(web.PAD_CODE_PATH, "w") as fh:
            fh.write("9999\n")
        with open(web.WEB_PIN_PATH, "w") as fh:
            fh.write("9753\n")
        web.sayo_lights.save({0: [1, 2, 3]})

        result = web.api_reset_defaults()
        self.assertTrue(result["ok"])
        self.assertEqual(restarted, [True])
        cfg = web.load_config()
        self.assertEqual(cfg["volume_mode"], "master")
        self.assertEqual(cfg["display"], "song")
        self.assertEqual(cfg["sink_volume"], 80)
        self.assertTrue(cfg["chime"])
        self.assertEqual(web.load_pad_keymap().get("KEY_4"), "reset_defaults")
        self.assertEqual(web.load_pad_keymap().get("KEY_U"), "volume_switch")
        self.assertFalse(os.path.exists(web.PAD_CODE_PATH))
        self.assertFalse(os.path.exists(web.WEB_PIN_PATH))
        lights = web.sayo_lights.load_saved()
        self.assertEqual(lights.get(23), sayo_lights.COLOR_TERRACOTTA)


class ResetGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "piano_pad", os.path.join(REPO, "piano-pad.py"))
        cls.pad = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.pad)

    def test_begin_then_confirm_within_window(self):
        gate = self.pad.ResetGate(window=15.0)
        self.assertFalse(gate.is_pending(100.0))
        self.assertTrue(gate.begin(100.0))
        self.assertTrue(gate.is_pending(114.9))
        self.assertTrue(gate.confirm(110.0))
        self.assertFalse(gate.is_pending(110.0))
        self.assertFalse(gate.confirm(110.0))   # one-shot

    def test_confirm_after_expiry_fails(self):
        gate = self.pad.ResetGate(window=15.0)
        self.assertTrue(gate.begin(100.0))
        self.assertFalse(gate.is_pending(115.0))
        self.assertFalse(gate.confirm(120.0))

    def test_second_begin_disarms(self):
        gate = self.pad.ResetGate(window=15.0)
        self.assertTrue(gate.begin(0.0))
        self.assertFalse(gate.begin(5.0))
        self.assertFalse(gate.is_pending(6.0))
        self.assertFalse(gate.confirm(6.0))

    def test_flash_colours(self):
        self.assertEqual(self.pad.RESET_FLASH_RGB, [255, 0, 0])
        self.assertEqual(self.pad.RESET_FLASH_OFF_RGB, [0, 0, 0])

    def test_toggle_bluetooth_flag(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = self.pad.BT_FLAG_PATH
        self.pad.BT_FLAG_PATH = os.path.join(tmp.name, "bt-enabled")
        try:
            self.assertTrue(self.pad.toggle_bluetooth_flag())
            self.assertTrue(os.path.exists(self.pad.BT_FLAG_PATH))
            self.assertFalse(self.pad.toggle_bluetooth_flag())
            self.assertFalse(os.path.exists(self.pad.BT_FLAG_PATH))
        finally:
            self.pad.BT_FLAG_PATH = old

    def test_bluetooth_allowed_only_unlocked(self):
        self.assertFalse(self.pad.bluetooth_allowed(True))
        self.assertTrue(self.pad.bluetooth_allowed(False))

    def test_music_shuffle_handler_toggles_via_api(self):
        calls = []
        old_api = self.pad.api

        def fake_api(path, payload=None, method=None):
            calls.append((path, payload))
            return {"shuffle": True}

        self.pad.api = fake_api
        try:
            self.pad.ACTION_HANDLERS["music_shuffle"]()
        finally:
            self.pad.api = old_api
        self.assertEqual(calls, [("/api/music", {"action": "shuffle"})])

    def test_find_sfx_prefers_mp3_and_button_click_alias(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old_dir = self.pad.SFX_DIR
        self.pad.SFX_DIR = tmp.name
        self.addCleanup(setattr, self.pad, "SFX_DIR", old_dir)
        self.assertIsNone(self.pad.find_sfx("locked"))
        open(os.path.join(tmp.name, "locked.wav"), "wb").close()
        self.assertTrue(self.pad.find_sfx("locked").endswith("locked.wav"))
        open(os.path.join(tmp.name, "locked.mp3"), "wb").close()
        self.assertTrue(self.pad.find_sfx("locked").endswith("locked.mp3"))
        open(os.path.join(tmp.name, "button_click.mp3"), "wb").close()
        self.assertTrue(self.pad.find_sfx("button").endswith("button_click.mp3"))

    def test_sfx_priority_event_not_skipped_by_click(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("button", "unlocked", "locked", "wrong_code"):
            open(os.path.join(tmp.name, name + ".wav"), "wb").close()
        played, calls = [], []

        def fake_play(path, event=None):
            played.append(os.path.basename(path))
            time.sleep(0.25)
            return 0

        def fake_api(path, payload=None, method=None, timeout=4):
            calls.append((payload or {}).get("action"))
            return {}

        old_dir, old_api, old_play =             self.pad.SFX_DIR, self.pad.api, self.pad._play_sfx_file
        self.pad.SFX_DIR = tmp.name
        self.pad.api = fake_api
        self.pad._play_sfx_file = fake_play
        try:
            self.assertTrue(self.pad.play_sfx("button"))
            # wait until the click is actually playing
            deadline = time.monotonic() + 3
            while not played and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(played, ["button.wav"])
            self.assertTrue(self.pad.play_sfx("unlocked"))   # must not skip
            self.assertFalse(self.pad.play_sfx("button"))    # coalesced away
            deadline = time.monotonic() + 3
            while played != ["button.wav", "unlocked.wav"] \
                    and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(played, ["button.wav", "unlocked.wav"])
            deadline = time.monotonic() + 3
            while "unduck" not in calls and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(calls.count("duck"), 1)   # one duck per burst
            self.assertEqual(calls.count("unduck"), 1)
        finally:
            self.pad.SFX_DIR = old_dir
            self.pad.api = old_api
            self.pad._play_sfx_file = old_play

    def test_sfx_command_prefers_paplay_for_wav(self):
        import shutil
        wav_cmd = self.pad._sfx_command("/x/button.wav")
        mp3_cmd = self.pad._sfx_command("/x/button.mp3")
        if shutil.which("paplay"):
            self.assertEqual(wav_cmd[0], "paplay")
        self.assertEqual(mp3_cmd[0], "ffplay")

    def test_wifi_choice_logic(self):
        choose = self.pad.choose_wifi_command
        self.assertEqual(self.pad.WIFI_SSID, "Hackernet")
        self.assertIsNone(choose("Hackernet", ["Hackernet"], "Hackernet"))
        self.assertEqual(choose("Hackernet", ["Hackernet", "Home"], "Home"),
                         ["connection", "up", "id", "Hackernet"])
        self.assertEqual(choose("Hackernet", ["Home"], "Home"),
                         ["device", "wifi", "connect", "Hackernet"])
        # Profile/SSID with a trailing space ("Hackernet ") must match the
        # stripped name but be passed to nmcli verbatim (ids are exact).
        self.assertEqual(choose("Hackernet", ["Hackernet ", "Home"], "Home"),
                         ["connection", "up", "id", "Hackernet "])
        self.assertIsNone(choose("Hackernet", ["Hackernet "], "Hackernet "))
        self.assertEqual(choose("Hackernet ", ["Hackernet"], "Home"),
                         ["connection", "up", "id", "Hackernet"])

    def test_power_toggle_allowed_asymmetric(self):
        allowed = self.pad.power_toggle_allowed
        self.assertFalse(allowed(locked=True, power_off=False))   # off needs unlock
        self.assertTrue(allowed(locked=True, power_off=True))    # wake while locked
        self.assertTrue(allowed(locked=False, power_off=False))  # off while unlocked
        self.assertTrue(allowed(locked=False, power_off=True))   # on while unlocked

    def test_initial_power_off_from_api(self):
        old_api = self.pad.api
        try:
            self.pad.api = lambda path, payload=None, method=None: \
                {"config": {"power": "off"}}
            self.assertTrue(self.pad.initial_power_off())
            self.pad.api = lambda path, payload=None, method=None: \
                {"config": {"power": "on"}}
            self.assertFalse(self.pad.initial_power_off())

            def boom(path, payload=None, method=None):
                raise OSError("panel down")
            self.pad.api = boom
            self.assertFalse(self.pad.initial_power_off())
        finally:
            self.pad.api = old_api


class BackupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_module()

    def test_backup_zip_contents_exclude_pins(self):
        import io
        import zipfile
        data = self.web.build_backup_zip()
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            self.assertIn("piano-config.json", names)
            self.assertIn("piano-pad/keymap.json", names)
            self.assertIn("tracklist.tsv", names)
            for name in names:
                self.assertNotIn("web-pin", name)
                self.assertNotIn("code", name)


class IdleTimerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "piano_pad_idle", os.path.join(REPO, "piano-pad.py"))
        cls.pad = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.pad)

    def test_touch_resets_window(self):
        timer = self.pad.IdleTimer(window=15.0)
        timer.touch(100.0)
        self.assertFalse(timer.expired(114.9, locked=False))
        timer.touch(110.0)
        self.assertFalse(timer.expired(124.9, locked=False))
        self.assertTrue(timer.expired(125.0, locked=False))

    def test_expiry_boundary(self):
        timer = self.pad.IdleTimer(window=15.0)
        timer.touch(100.0)
        self.assertFalse(timer.expired(100.0, locked=False))
        self.assertFalse(timer.expired(114.9, locked=False))
        self.assertTrue(timer.expired(115.0, locked=False))
        self.assertTrue(timer.expired(200.0, locked=False))

    def test_locked_state_unaffected(self):
        timer = self.pad.IdleTimer(window=15.0)
        timer.touch(100.0)
        self.assertFalse(timer.expired(115.0, locked=True))
        self.assertFalse(timer.expired(10000.0, locked=True))
        # also unaffected when never touched
        untouched = self.pad.IdleTimer(window=15.0)
        self.assertFalse(untouched.expired(10000.0, locked=True))
        self.assertFalse(untouched.expired(10000.0, locked=False))

    def test_default_window_uses_autolock_seconds(self):
        timer = self.pad.IdleTimer()
        self.assertEqual(timer.window, self.pad.AUTOLOCK_SECONDS)
        timer.touch(0.0)
        boundary = self.pad.AUTOLOCK_SECONDS
        self.assertFalse(timer.expired(boundary - 0.1, locked=False))
        self.assertTrue(timer.expired(boundary, locked=False))

    def test_touch_after_expiry_starts_new_window(self):
        timer = self.pad.IdleTimer(window=15.0)
        timer.touch(0.0)
        self.assertTrue(timer.expired(15.0, locked=False))
        timer.touch(20.0)
        self.assertFalse(timer.expired(34.9, locked=False))
        self.assertTrue(timer.expired(35.0, locked=False))


class PowerPadConfigTests(unittest.TestCase):
    """Task 4: position 24 (Enter) defaults to the appliance power toggle."""

    def test_kpenter_bound_to_power_toggle(self):
        self.assertEqual(pad_config.DEFAULT_KEYMAP["KEY_KPENTER"],
                         "power_toggle")
        self.assertEqual(pad_config.ACTIONS["power_toggle"],
                         "Power off/on (appliance)")
        pos24 = [p for p in pad_config.POSITIONS if p["pos"] == 24][0]
        self.assertEqual(pos24["key"], "KEY_KPENTER")
        self.assertIn("KEY_KPENTER", pad_config.MAPPABLE_KEYS)


class SayoAllOffTests(unittest.TestCase):
    """Task 4: apply_all_off() sets every LED static black."""

    def test_apply_all_off_covers_every_led_black(self):
        seen = {}
        old_apply = sayo_lights.apply
        sayo_lights.apply = lambda colors: seen.update(colors) or 24
        self.addCleanup(setattr, sayo_lights, "apply", old_apply)
        self.assertEqual(sayo_lights.apply_all_off(), 24)
        self.assertEqual(sorted(seen), list(range(sayo_lights.LED_COUNT)))
        self.assertTrue(all(rgb == [0, 0, 0] for rgb in seen.values()))
        self.assertEqual(sayo_lights.all_off_colors(),
                         {i: [0, 0, 0] for i in range(24)})

    def test_all_off_record_is_static_without_press_event(self):
        record = {"action": 0, "values": [0, 0, 1, 10, 20, 30, 100, 100, 1]}
        out = sayo_lights.record_for_rgb(record, sayo_lights.OFF_RGB)
        self.assertEqual(out["values"][0], 0)    # fixed colour
        self.assertEqual(out["values"][2], 0)    # no press event
        self.assertEqual(out["values"][3:6], [0, 0, 0])


class DisplayPowerOffTests(unittest.TestCase):
    """Task 4: config power == "off" renders a fully black frame."""

    SNAP = {"name": "My Song.mp3", "current": 0, "playing": True,
            "tracks": [{}]}

    def test_blank_when_power_off_regardless_of_music_and_overlay(self):
        blank = bytes(a49_display.FRAME_BYTES)
        overlay = a49_display.render_overlay("VOLUME", "65%")
        self.assertTrue(any(overlay))
        self.assertEqual(
            a49_display.render_for_state(
                self.SNAP, {"power": "off", "display": "song"},
                overlay_frame=overlay),
            blank)
        self.assertEqual(
            a49_display.render_snapshot(self.SNAP, cfg={"power": "off"}),
            blank)
        self.assertEqual(
            a49_display.render_snapshot(dict(self.SNAP, power="off")),
            blank)

    def test_on_renders_normally(self):
        frame = a49_display.render_for_state(
            self.SNAP, {"power": "on", "display": "song"})
        self.assertEqual(len(frame), 512)
        self.assertTrue(any(frame))
        self.assertEqual(a49_display.blank_frame(), bytes(512))


class _StubPowerPlayer:
    """Music player stand-in: "play" toggles play/pause, like the real one."""

    def __init__(self, playing):
        self.playing = playing
        self.calls = []

    def snapshot(self):
        return {"playing": self.playing, "paused": not self.playing,
                "tracks": []}

    def handle(self, action, track_id=None, value=None):
        self.calls.append(action)
        if action == "play":
            self.playing = not self.playing
        return self.snapshot()


class WebPowerTests(unittest.TestCase):
    """Task 4: config validation plus api_power toggle with stubbed
    userctl/player (systemctl and audio must never be touched here)."""

    @classmethod
    def setUpClass(cls):
        cls.web = load_web_module()

    def setUp(self):
        web = self.web
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = {name: getattr(web, name) for name in
                       ("CONFIG_PATH", "CONFIG_DIR", "_player", "userctl",
                        "_power_was_playing", "_service_state")}
        web.CONFIG_PATH = os.path.join(self._tmp.name, "config.json")
        web.CONFIG_DIR = self._tmp.name
        web._power_was_playing = False
        self.ctl_calls = []

        def fake_userctl(*args, **kwargs):
            self.ctl_calls.append((args, kwargs))
            return (0, "", "")

        web.userctl = fake_userctl
        self._old_env = os.environ.pop("PIANO_WEB_PIN", None)
        self.addCleanup(self._restore)

    def _restore(self):
        web = self.web
        for name, value in self._saved.items():
            setattr(web, name, value)
        os.environ.pop("PIANO_WEB_PIN", None)
        if self._old_env is not None:
            os.environ["PIANO_WEB_PIN"] = self._old_env

    def _ctl_actions(self):
        return [args for args, _kwargs in self.ctl_calls]

    def test_config_power_default_validation_and_persistence(self):
        web = self.web
        self.assertEqual(web.load_config()["power"], "on")
        web.api_config({"power": "off"})
        self.assertEqual(web.load_config()["power"], "off")
        web.api_config({"power": "on"})
        self.assertEqual(web.load_config()["power"], "on")
        with self.assertRaises(ValueError):
            web.api_config({"power": "banana"})

    def test_toggle_off_pauses_and_toggle_on_resumes_when_playing(self):
        web = self.web
        player = _StubPowerPlayer(playing=True)
        web._player = player

        result = web.api_power({"action": "toggle"})
        self.assertEqual(result, {"ok": True, "power": "off"})
        self.assertEqual(web.load_config()["power"], "off")
        self.assertEqual(self._ctl_actions(), [("stop", "piano.service")])
        self.assertEqual(player.calls, ["play"])     # toggled -> paused
        self.assertFalse(player.playing)
        self.assertTrue(web._power_was_playing)

        result = web.api_power({"action": "toggle"})
        self.assertEqual(result, {"ok": True, "power": "on"})
        self.assertEqual(web.load_config()["power"], "on")
        self.assertEqual(self._ctl_actions(),
                         [("stop", "piano.service"),
                          ("start", "piano.service")])
        self.assertEqual(player.calls, ["play", "play"])  # resumed
        self.assertTrue(player.playing)
        self.assertFalse(web._power_was_playing)

    def test_no_pause_or_resume_when_music_was_not_playing(self):
        web = self.web
        player = _StubPowerPlayer(playing=False)
        web._player = player
        self.assertEqual(web.api_power({"action": "toggle"})["power"], "off")
        self.assertFalse(web._power_was_playing)
        self.assertEqual(web.api_power({"action": "toggle"})["power"], "on")
        self.assertEqual(player.calls, [])           # never toggled
        self.assertEqual(self._ctl_actions(),
                         [("stop", "piano.service"),
                          ("start", "piano.service")])

    def test_explicit_targets_and_repeated_off_preserves_was_playing(self):
        web = self.web
        player = _StubPowerPlayer(playing=True)
        web._player = player
        self.assertEqual(web.api_power({"action": "off"})["power"], "off")
        self.assertTrue(web._power_was_playing)
        # repeated explicit off must not forget that music was playing
        self.assertEqual(web.api_power({"action": "off"})["power"], "off")
        self.assertTrue(web._power_was_playing)
        self.assertEqual(player.calls, ["play"])     # paused only once
        self.assertEqual(web.api_power({"action": "on"})["power"], "on")
        self.assertTrue(player.playing)              # resumed once
        self.assertEqual(player.calls, ["play", "play"])
        self.assertFalse(web._power_was_playing)

    def test_invalid_power_action_rejected(self):
        web = self.web
        web._player = _StubPowerPlayer(playing=False)
        with self.assertRaises(ValueError):
            web.api_power({"action": "spin"})
        self.assertEqual(web.load_config()["power"], "on")
        self.assertEqual(self.ctl_calls, [])

    def test_health_gains_power(self):
        web = self.web
        web._player = _StubPowerPlayer(playing=False)
        web._service_state = lambda *a, **k: "active"
        web.api_config({"power": "off"})
        self.assertEqual(web.api_health()["power"], "off")
        web.api_config({"power": "on"})
        self.assertEqual(web.api_health()["power"], "on")

    def test_wifi_hotspot_active_detection(self):
        web = self.web
        old_run = web.run
        try:
            web.run = lambda *a, **k: (0, "PianoHotspot\nHome\n", "")
            self.assertTrue(web._wifi_hotspot_active())
            web.run = lambda *a, **k: (0, "Home\n", "")
            self.assertFalse(web._wifi_hotspot_active())
            web.run = lambda *a, **k: (1, "", "")
            self.assertFalse(web._wifi_hotspot_active())
        finally:
            web.run = old_run

    def test_api_update_spawns_selfupdate_helper(self):
        web = self.web
        calls = []
        old = web._spawn_selfupdate
        web._spawn_selfupdate = lambda: calls.append(True) or True
        try:
            result = web.api_update()
        finally:
            web._spawn_selfupdate = old
        self.assertTrue(result["ok"])
        self.assertTrue(result["started"])
        self.assertEqual(calls, [True])

    def test_api_wifi_spawns_hotspot_helper(self):
        web = self.web
        old_path, old_spawn = web.WIFI_HELPER_PATH, web._spawn_detached
        web.WIFI_HELPER_PATH = __file__          # exists -> helper "installed"
        spawned = []
        web._spawn_detached = lambda path: spawned.append(path) or True
        try:
            result = web.api_wifi()
        finally:
            web.WIFI_HELPER_PATH, web._spawn_detached = old_path, old_spawn
        self.assertTrue(result["ok"])
        self.assertTrue(result["started"])
        self.assertEqual(result["addr"], "10.42.0.1")
        self.assertEqual(len(spawned), 1)

class InstrumentPresetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_module()

    def setUp(self):
        web = self.web
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = {name: getattr(web, name) for name in
                       ("CONFIG_PATH", "CONFIG_DIR", "send_midi", "mido")}
        web.CONFIG_PATH = os.path.join(self._tmp.name, "config.json")
        web.CONFIG_DIR = self._tmp.name
        self.sent = []
        web.send_midi = lambda msg: self.sent.append(msg)

        class FakeMessage:
            def __init__(self, *args, **kwargs):
                self.type = args[0] if args else kwargs.pop("type", None)
                for key, val in kwargs.items():
                    setattr(self, key, val)

        web.mido = types.SimpleNamespace(Message=FakeMessage)

        def restore():
            for name, value in self._saved.items():
                setattr(web, name, value)
        self.addCleanup(restore)

    def test_preset_by_name_helper(self):
        web = self.web
        self.assertEqual(web._preset_by_name("Grand Piano"),
                         {"name": "Grand Piano", "program": 0, "volume": 100})
        self.assertEqual(web._preset_by_name("Strings")["program"], 48)
        self.assertEqual(web._preset_by_name("Strings")["volume"], 95)
        self.assertIsNone(web._preset_by_name("Banjo"))
        self.assertIsNone(web._preset_by_name(None))

    def test_preset_volumes_in_state(self):
        web = self.web
        for preset in web.INSTRUMENT_PRESETS:
            self.assertIn("volume", preset)
            self.assertTrue(0 <= preset["volume"] <= 127)
            if preset["name"] == "Grand Piano":
                self.assertEqual(preset["volume"], 100)
            else:
                self.assertTrue(80 <= preset["volume"] <= 115,
                                msg=preset["name"])
        state = web._instrument_state(
            dict(web.DEFAULTS, instrument_preset="Flute"))
        self.assertEqual(state["volume"], 115)
        self.assertEqual(state["presets"], web.INSTRUMENT_PRESETS)
        # raw program state uses volume 100
        state = web._instrument_state(
            dict(web.DEFAULTS, instrument_preset="Program 40"))
        self.assertEqual(state["volume"], 100)

    def test_api_instrument_preset_sends_and_persists(self):
        web = self.web
        result = web.api_instrument({"preset": "Church Organ"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["instrument"]["current"], "Church Organ")
        self.assertEqual(result["instrument"]["program"], 19)
        self.assertEqual(result["presets"], web.INSTRUMENT_PRESETS)
        self.assertEqual(web.load_config()["instrument_preset"], "Church Organ")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0].type, "program_change")
        self.assertEqual(self.sent[0].program, 19)
        self.assertEqual(self.sent[0].channel, 0)
        # per-preset volume trim: CC7 right after the program change
        church = web._preset_by_name("Church Organ")
        self.assertEqual(self.sent[1].type, "control_change")
        self.assertEqual(self.sent[1].control, 7)
        self.assertEqual(self.sent[1].value, church["volume"])
        self.assertEqual(self.sent[1].channel, 0)
        self.assertEqual(result["instrument"]["volume"], church["volume"])
        self.assertEqual(web._instrument_state()["current"], "Church Organ")

    def test_api_instrument_unknown_preset_raises(self):
        web = self.web
        with self.assertRaises(ValueError):
            web.api_instrument({"preset": "Banjo"})
        self.assertEqual(self.sent, [])          # nothing sent or persisted
        self.assertEqual(web.load_config()["instrument_preset"], "Grand Piano")
        with self.assertRaises(ValueError):
            web.api_instrument({})

    def test_api_instrument_raw_program(self):
        web = self.web
        result = web.api_instrument({"program": 48})   # matches Strings
        self.assertEqual(result["instrument"]["current"], "Strings")
        self.assertEqual(self.sent[-2].program, 48)
        self.assertEqual(self.sent[-1].type, "control_change")
        self.assertEqual(self.sent[-1].control, 7)
        self.assertEqual(self.sent[-1].value,
                         web._preset_by_name("Strings")["volume"])
        result = web.api_instrument({"program": 40})   # no preset matches
        self.assertEqual(result["instrument"]["current"], "Program 40")
        self.assertEqual(result["instrument"]["program"], 40)
        self.assertEqual(self.sent[-2].program, 40)
        self.assertEqual(self.sent[-1].value, 100)     # raw program: 100
        self.assertEqual(result["instrument"]["volume"], 100)
        self.assertEqual(web.load_config()["instrument_preset"], "Program 40")
        self.assertEqual(web._instrument_state()["program"], 40)
        for bad in (-1, 128, "loud", True):
            with self.assertRaises(ValueError, msg=f"program {bad!r}"):
                web.api_instrument({"program": bad})

    def test_load_config_resets_unknown_preset(self):
        web = self.web
        cfg = dict(web.DEFAULTS, instrument_preset="Banjo")
        web.save_config(cfg)
        self.assertEqual(web.load_config()["instrument_preset"], "Grand Piano")
        cfg = dict(web.DEFAULTS, instrument_preset="Program 40")
        web.save_config(cfg)
        self.assertEqual(web.load_config()["instrument_preset"], "Program 40")
        self.assertEqual(web._instrument_state(cfg)["program"], 40)

    def test_api_music_queue_routing(self):
        web = self.web
        calls = []

        class StubPlayer:
            def handle(self, action, track_id=None, value=None):
                calls.append((action, track_id, value))
                return {"queue_count": 0}

        old_player = web._player
        web._player = StubPlayer()
        self.addCleanup(setattr, web, "_player", old_player)
        web.api_music({"action": "queue_add", "value": 7})
        web.api_music({"action": "queue_insert", "value": 8})
        web.api_music({"action": "queue_move", "value": {"from": 0, "to": 1}})
        web.api_music({"action": "queue_save", "value": "mix"})
        web.api_music({"action": "queue_save"})
        web.api_music({"action": "queue_remove", "value": 0})
        web.api_music({"action": "queue_clear"})
        self.assertEqual(calls, [("queue_add", None, 7),
                                 ("queue_insert", None, 8),
                                 ("queue_move", None, {"from": 0, "to": 1}),
                                 ("queue_save", None, "mix"),
                                 ("queue_save", None, None),
                                 ("queue_remove", None, 0),
                                 ("queue_clear", None, None)])


class LibraryHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_module()

    def setUp(self):
        self.web._health_job = {"status": "idle", "started_at": None,
                                "finished_at": None}

    def test_library_health_report_grouping(self):
        web = self.web
        entries = [
            {"path": "/m/a.mp3", "name": "a.mp3", "size": 1000,
             "duration": 180.0, "exists": True, "probe_ok": True},
            {"path": "/m/b.mp3", "name": "b.mp3", "size": 1000,
             "duration": 180.4, "exists": True, "probe_ok": True},
            {"path": "/m/c.mp3", "name": "c.mp3", "size": 1000,
             "duration": 181.0, "exists": True, "probe_ok": True},
            {"path": "/m/d.mp3", "name": "d.mp3", "size": 2000,
             "duration": 90.0, "exists": True, "probe_ok": True},
            {"path": "/m/e.mp3", "name": "e.mp3", "size": 2000,
             "duration": 90.2, "exists": True, "probe_ok": True},
            {"path": "/m/missing.mp3", "name": "missing.mp3", "size": 0,
             "duration": None, "exists": False, "probe_ok": False},
            {"path": "/m/bad.mp3", "name": "bad.mp3", "size": 500,
             "duration": None, "exists": True, "probe_ok": False},
            {"path": "/m/zero.mp3", "name": "zero.mp3", "size": 500,
             "duration": 0, "exists": True, "probe_ok": True},
            {"path": "/m/unique.mp3", "name": "unique.mp3", "size": 999,
             "duration": 10.0, "exists": True, "probe_ok": True},
        ]
        report = web._library_health_report(entries)
        self.assertEqual(report["total_tracks"], 9)
        self.assertEqual(report["total_size_bytes"],
                         1000 * 3 + 2000 * 2 + 500 * 2 + 999)
        self.assertAlmostEqual(report["total_duration_s"],
                               180.0 + 180.4 + 181.0 + 90.0 + 90.2 + 10.0,
                               places=1)
        self.assertEqual(report["missing"], ["/m/missing.mp3"])
        self.assertEqual(report["corrupt"], ["/m/bad.mp3", "/m/zero.mp3"])
        # sorted by size descending; 180.0/180.4 group together (round)
        self.assertEqual(
            report["duplicates"],
            [{"size": 2000, "duration_s": 90.0,
              "paths": ["/m/d.mp3", "/m/e.mp3"]},
             {"size": 1000, "duration_s": 180.0,
              "paths": ["/m/a.mp3", "/m/b.mp3"]}])

    def test_library_health_report_caps_duplicate_groups(self):
        web = self.web
        entries = []
        for i in range(60):
            for suffix in ("a", "b"):
                entries.append({
                    "path": f"/m/g{i}{suffix}.mp3", "name": f"g{i}{suffix}.mp3",
                    "size": 1000 + i, "duration": 60.0,
                    "exists": True, "probe_ok": True})
        report = web._library_health_report(entries)
        self.assertEqual(len(report["duplicates"]), 50)
        self.assertEqual(report["duplicates"][0]["size"], 1059)

    def test_library_health_empty_report(self):
        report = self.web._library_health_report([])
        self.assertEqual(report, {"total_tracks": 0, "total_duration_s": 0.0,
                                  "total_size_bytes": 0, "missing": [],
                                  "corrupt": [], "duplicates": []})

    def test_library_health_endpoint_start_and_status(self):
        web = self.web
        gate = threading.Event()
        probed = {
            "a.mp3": (True, 1000, 180.0, True),
            "b.mp3": (True, 1000, 180.0, True),
            "c.mp3": (False, 0, None, False),
            "d.mp3": (True, 500, None, False),
        }

        def fake_probe(path):
            gate.wait(timeout=5)
            return probed[os.path.basename(path)]

        tracks = [{"path": f"/fake/{name}", "name": name}
                  for name in ("a.mp3", "b.mp3", "c.mp3", "d.mp3")]

        class StubPlayer:
            def snapshot(self):
                return {"tracks": list(tracks)}

        old_probe, old_player = web._probe_track, web._player
        web._probe_track = fake_probe
        web._player = StubPlayer()

        def restore():
            web._probe_track, web._player = old_probe, old_player
            gate.set()
        self.addCleanup(restore)

        self.assertEqual(web.api_library_health_status()["status"], "idle")
        started = web.api_library_health_start()
        self.assertEqual(started["status"], "running")
        # a second start while running returns the running job, no new run
        again = web.api_library_health_start()
        self.assertEqual(again["status"], "running")
        gate.set()
        job = {}
        for _ in range(100):
            job = web.api_library_health_status()
            if job.get("status") == "done":
                break
            time.sleep(0.05)
        self.assertEqual(job["status"], "done")
        self.assertIsNotNone(job.get("finished_at"))
        self.assertEqual(job["total_tracks"], 4)
        self.assertEqual(job["missing"], ["/fake/c.mp3"])
        self.assertEqual(job["corrupt"], ["/fake/d.mp3"])
        self.assertEqual(job["duplicates"],
                         [{"size": 1000, "duration_s": 180.0,
                           "paths": ["/fake/a.mp3", "/fake/b.mp3"]}])
        # report fields are also available nested
        self.assertEqual(job["report"]["total_tracks"], 4)


class BtBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "piano_bt", os.path.join(REPO, "piano-bt.py"))
        cls.bt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.bt)

    def test_instrument_cmd_forwards_only_present_keys(self):
        calls = []
        old = self.bt.api_call
        self.bt.api_call = lambda path, body=None, **kw: calls.append((path, body)) or {"ok": True}
        self.addCleanup(setattr, self.bt, "api_call", old)
        self.bt.handle_request({"cmd": "instrument", "preset": "Flute"})
        self.bt.handle_request({"cmd": "instrument", "program": 9})
        self.assertEqual(calls, [("/api/instrument", {"preset": "Flute"}),
                                 ("/api/instrument", {"program": 9})])

    def test_music_queue_actions_flow_via_generic_music_cmd(self):
        calls = []
        old = self.bt.api_call
        self.bt.api_call = lambda path, body=None, **kw: calls.append((path, body)) or {"ok": True}
        self.addCleanup(setattr, self.bt, "api_call", old)
        self.bt.handle_request({"cmd": "music", "action": "queue_add", "value": 3})
        self.bt.handle_request({"cmd": "music", "action": "queue_insert", "value": 4})
        self.bt.handle_request({"cmd": "music", "action": "queue_move",
                                "value": {"from": 0, "to": 1}})
        self.bt.handle_request({"cmd": "music", "action": "queue_save",
                                "value": "mix"})
        self.assertEqual(calls, [("/api/music",
                                  {"action": "queue_add", "value": 3}),
                                 ("/api/music",
                                  {"action": "queue_insert", "value": 4}),
                                 ("/api/music",
                                  {"action": "queue_move",
                                   "value": {"from": 0, "to": 1}}),
                                 ("/api/music",
                                  {"action": "queue_save", "value": "mix"})])


    def test_new_cmds_forward_paths_bodies_timeouts(self):
        calls = []
        old = self.bt.api_call

        def fake(path, body=None, timeout=5):
            calls.append((path, body, timeout))
            return {"ok": True, "config": {"volume_mode": "piano"}}

        self.bt.api_call = fake
        self.addCleanup(setattr, self.bt, "api_call", old)
        self.bt.handle_request({"cmd": "soundfonts"})
        self.bt.handle_request({"cmd": "midi", "type": "note_on", "note": 60})
        self.bt.handle_request({"cmd": "pad_keymap", "keymap": {"KEY_S": "mute"}})
        self.bt.handle_request({"cmd": "pad_code", "code": "1234"})
        self.bt.handle_request({"cmd": "web_pin", "pin": "4321"})
        self.bt.handle_request({"cmd": "pad_lights"})
        self.bt.handle_request({"cmd": "pad_lights_set", "all": [1, 2, 3]})
        self.bt.handle_request({"cmd": "wifi", "action": "off"})
        self.bt.handle_request({"cmd": "update", "anything": 1})
        self.bt.handle_request({"cmd": "library_health", "action": "start"})
        self.bt.handle_request({"cmd": "library_health"})
        self.assertEqual(calls, [
            ("/api/soundfonts", None, 10),
            ("/api/midi", {"type": "note_on", "note": 60}, 5),
            ("/api/pad/keymap", {"keymap": {"KEY_S": "mute"}}, 65),
            ("/api/pad/code", {"code": "1234"}, 65),
            ("/api/web-pin", {"pin": "4321"}, 30),
            ("/api/pad/lights", None, 5),
            ("/api/pad/lights", {"all": [1, 2, 3]}, 30),
            ("/api/wifi", {}, 10),
            ("/api/update", {}, 10),
            ("/api/library-health", {}, 10),
            ("/api/library-health", None, 10),
        ])

    def test_volume_mode_set_normalizes_reply_and_cycle(self):
        calls = []
        old = self.bt.api_call

        def fake(path, body=None, timeout=5):
            calls.append((path, body))
            return {"ok": True, "config": {"volume_mode": "piano"}}

        self.bt.api_call = fake
        self.addCleanup(setattr, self.bt, "api_call", old)
        reply = self.bt.handle_request({"cmd": "volume_mode",
                                        "volume_mode": "piano"})
        self.assertEqual(reply["volume_mode"], "piano")
        self.bt.handle_request({"cmd": "volume_mode", "action": "switch"})
        self.assertEqual(calls, [("/api/config", {"volume_mode": "piano"}),
                                 ("/api/volume-mode", {"action": "switch"})])

    def test_web_pin_env_precedence(self):
        old_env = os.environ.get("PIANO_WEB_PIN")
        os.environ["PIANO_WEB_PIN"] = "9999"
        try:
            self.assertEqual(self.bt.web_pin(), "9999")
        finally:
            if old_env is None:
                os.environ.pop("PIANO_WEB_PIN", None)
            else:
                os.environ["PIANO_WEB_PIN"] = old_env


class LocalIpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_module()

    def _fake_socket(self, ip_by_target):
        web = self.web

        class FakeSock:
            def __init__(self, *a, **k):
                self._ip = None

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def connect(self, addr):
                if addr[0] not in ip_by_target:
                    raise OSError("no route")
                self._ip = ip_by_target[addr[0]]

            def getsockname(self):
                return (self._ip, 80)

        return FakeSock

    def test_local_ip_prefers_first_target_and_caches(self):
        web = self.web
        old_sock, old_cache = web.socket.socket, dict(web._LOCAL_IP_CACHE)
        web.socket.socket = self._fake_socket({"192.168.1.1": "192.168.1.50"})
        web._LOCAL_IP_CACHE.update(value=None, expires=0.0)
        try:
            self.assertEqual(web._local_ip(), "192.168.1.50")
            # second call served from cache even if socket would fail now
            web.socket.socket = self._fake_socket({})
            self.assertEqual(web._local_ip(), "192.168.1.50")
        finally:
            web.socket.socket = old_sock
            web._LOCAL_IP_CACHE.update(old_cache)

    def test_local_ip_rejects_loopback_and_falls_back(self):
        web = self.web
        old_sock, old_cache = web.socket.socket, dict(web._LOCAL_IP_CACHE)
        web.socket.socket = self._fake_socket(
            {"192.168.1.1": "127.0.1.1", "8.8.8.8": "10.0.0.5"})
        web._LOCAL_IP_CACHE.update(value=None, expires=0.0)
        try:
            self.assertEqual(web._local_ip(), "10.0.0.5")
        finally:
            web.socket.socket = old_sock
            web._LOCAL_IP_CACHE.update(old_cache)

    def test_local_ip_none_when_no_route(self):
        web = self.web
        old_sock, old_cache = web.socket.socket, dict(web._LOCAL_IP_CACHE)
        web.socket.socket = self._fake_socket({})
        web._LOCAL_IP_CACHE.update(value=None, expires=0.0)
        try:
            self.assertIsNone(web._local_ip())
        finally:
            web.socket.socket = old_sock
            web._LOCAL_IP_CACHE.update(old_cache)


if __name__ == "__main__":
    unittest.main()
