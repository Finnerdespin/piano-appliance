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
    music_player.MUSIC_DIR = music_dir
    music_player.SCAN_ROOTS = ()
    testcase.addCleanup(setattr, music_player, "MUSIC_DIR", old_dir)
    testcase.addCleanup(setattr, music_player, "SCAN_ROOTS", old_roots)
    music_player.MusicPlayer._mount_removable_best_effort = lambda self: None
    player = music_player.MusicPlayer()

    def fake_spawn(path, start_sec=0):
        player._proc = FakeProc()
        player._paused = False

    player._spawn_locked = fake_spawn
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

    def test_shuffle_toggle_and_next(self):
        player, _ = make_player(self)
        first = player.snapshot()["tracks"][0]
        player.handle("select", first["id"])
        snap = player.handle("shuffle", value=True)
        self.assertTrue(snap["shuffle"])
        self.assertEqual(snap["up_next_name"], "a random track")
        snap = player.handle("next")
        self.assertTrue(snap["playing"])
        self.assertNotEqual(snap["current"], 0)   # never stays on current
        snap = player.handle("shuffle")           # toggle off
        self.assertFalse(snap["shuffle"])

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
        self.assertEqual(snap["playlists"], [{"name": "", "count": 3}])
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
                         [{"name": "jazz", "count": 1},
                          {"name": "rock", "count": 2}])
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
        self.assertEqual(lights.get(23), [255, 255, 255])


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


if __name__ == "__main__":
    unittest.main()
