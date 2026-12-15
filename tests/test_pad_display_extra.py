"""Unit tests for pad hold-to-ramp volume and the A49 instrument overlay.

Run from the repo root:

    python3 -m unittest tests.test_pad_display_extra

Pure-logic only: piano-pad.py is loaded via importlib (like
ResetGateTests in tests/test_piano.py) so no SayoDevice hardware is
needed, and a49_display helpers are called directly.
"""

import importlib.util
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import a49_display  # noqa: E402


def load_pad_module(name="piano_pad"):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(REPO, "piano-pad.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VolumeHoldTrackerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pad = load_pad_module("piano_pad")

    def test_ramp_interval_constant(self):
        self.assertEqual(self.pad.VOLUME_RAMP_MS, 150)
        tracker = self.pad.VolumeHoldTracker()
        self.assertEqual(tracker.interval_ms, 150.0)
        self.assertAlmostEqual(tracker.interval, 0.15)

    def test_press_records_hold_and_due_after_interval(self):
        tracker = self.pad.VolumeHoldTracker()
        self.assertFalse(tracker.is_held())
        self.assertEqual(tracker.due(100.0), [])
        self.assertTrue(tracker.press("KEY_KPADD", "volume_up", 100.0))
        self.assertTrue(tracker.is_held())
        self.assertTrue(tracker.is_held("KEY_KPADD"))
        self.assertFalse(tracker.is_held("KEY_KPSUBTRACT"))
        self.assertEqual(tracker.held_key, "KEY_KPADD")
        self.assertEqual(tracker.held_action, "volume_up")
        # Nothing before the 150 ms interval elapses (so the initial
        # press step is never doubled by a ramp).
        self.assertEqual(tracker.due(100.0), [])
        self.assertEqual(tracker.due(100.14), [])
        # One step at the interval, then the next only a full interval later.
        self.assertEqual(tracker.due(100.15), [5])
        self.assertEqual(tracker.due(100.20), [])
        self.assertEqual(tracker.due(100.30), [5])

    def test_press_down_yields_negative_delta(self):
        tracker = self.pad.VolumeHoldTracker()
        tracker.press("KEY_KPSUBTRACT", "volume_down", 0.0)
        self.assertEqual(tracker.due(0.14), [])
        self.assertEqual(tracker.due(0.15), [-5])
        self.assertEqual(tracker.due(0.30), [-5])

    def test_release_stops_ramping(self):
        tracker = self.pad.VolumeHoldTracker()
        tracker.press("KEY_KPADD", "volume_up", 10.0)
        self.assertEqual(tracker.due(10.15), [5])
        tracker.release("KEY_KPADD")
        self.assertFalse(tracker.is_held())
        self.assertIsNone(tracker.held_key)
        self.assertEqual(tracker.due(10.30), [])
        self.assertEqual(tracker.due(11.0), [])

    def test_release_of_other_key_does_not_stop_hold(self):
        tracker = self.pad.VolumeHoldTracker()
        tracker.press("KEY_KPADD", "volume_up", 0.0)
        tracker.release("KEY_SOMETHINGELSE")
        self.assertTrue(tracker.is_held("KEY_KPADD"))
        self.assertEqual(tracker.due(0.15), [5])

    def test_locked_and_power_off_suppress_due(self):
        tracker = self.pad.VolumeHoldTracker()
        tracker.press("KEY_KPADD", "volume_up", 100.0)
        self.assertEqual(tracker.due(100.2, locked=True), [])
        self.assertEqual(tracker.due(100.2, power_off=True), [])
        self.assertEqual(tracker.due(100.2, locked=True, power_off=True), [])
        # The hold is still tracked through the gated stretch ...
        self.assertTrue(tracker.is_held())
        # ... and a single (non-burst) step is pending once ungated.
        self.assertEqual(tracker.due(100.2), [5])
        self.assertEqual(tracker.due(100.2), [])       # no catch-up burst
        self.assertEqual(tracker.due(100.35), [5])

    def test_switching_from_up_to_down_replaces_hold(self):
        tracker = self.pad.VolumeHoldTracker()
        tracker.press("KEY_KPADD", "volume_up", 0.0)
        tracker.press("KEY_KPSUBTRACT", "volume_down", 0.05)
        self.assertEqual(tracker.held_key, "KEY_KPSUBTRACT")
        self.assertEqual(tracker.held_action, "volume_down")
        # The old key's (hypothetical late) release must not cancel the new hold.
        tracker.release("KEY_KPADD")
        self.assertTrue(tracker.is_held("KEY_KPSUBTRACT"))
        # Schedule restarts from the second press, with the new delta.
        self.assertEqual(tracker.due(0.19), [])
        self.assertEqual(tracker.due(0.20), [-5])

    def test_non_volume_press_is_ignored(self):
        tracker = self.pad.VolumeHoldTracker()
        self.assertFalse(tracker.press("KEY_A", "chord", 0.0))
        self.assertFalse(tracker.press("KEY_B", "power_toggle", 0.0))
        self.assertFalse(tracker.is_held())
        self.assertEqual(tracker.due(1.0), [])

    def test_repress_same_key_resets_schedule(self):
        tracker = self.pad.VolumeHoldTracker()
        tracker.press("KEY_KPADD", "volume_up", 0.0)
        tracker.press("KEY_KPADD", "volume_up", 0.10)
        self.assertEqual(tracker.due(0.24), [])
        self.assertEqual(tracker.due(0.25), [5])


class InstrumentOverlayTests(unittest.TestCase):
    def test_first_sighting_is_baseline_no_overlay(self):
        text = a49_display.instrument_overlay_text
        self.assertIsNone(text(None, "Grand Piano"))
        self.assertIsNone(a49_display.instrument_overlay(None, "Grand Piano"))

    def test_change_yields_uppercased_text(self):
        text = a49_display.instrument_overlay_text
        self.assertEqual(text("Grand Piano", "Church Organ"), "CHURCH ORGAN")
        self.assertEqual(
            a49_display.instrument_overlay("Grand Piano", "Church Organ"),
            ("INSTRUMENT", "CHURCH ORGAN"))

    def test_same_name_no_overlay(self):
        text = a49_display.instrument_overlay_text
        self.assertIsNone(text("Grand Piano", "Grand Piano"))
        self.assertIsNone(text("Strings", "Strings"))

    def test_missing_or_none_current_no_overlay(self):
        text = a49_display.instrument_overlay_text
        self.assertIsNone(text("Grand Piano", None))
        self.assertIsNone(text("Grand Piano", ""))
        self.assertIsNone(text("Grand Piano", "   "))
        # Empty/missing previous is also treated as a baseline sighting.
        self.assertIsNone(text("", "Grand Piano"))
        self.assertIsNone(text(None, None))

    def test_long_name_truncated_to_about_16_chars(self):
        text = a49_display.instrument_overlay_text
        out = text("Grand Piano", "A Very Long Instrument Name")
        self.assertEqual(out, "A VERY LONG INST")
        self.assertEqual(len(out), 16)

    def test_overlay_renders(self):
        overlay = a49_display.instrument_overlay("Grand Piano", "Church Organ")
        self.assertEqual(overlay, ("INSTRUMENT", "CHURCH ORGAN"))
        frame = a49_display.render_overlay(*overlay)
        self.assertEqual(len(frame), 512)
        self.assertTrue(any(frame))


if __name__ == "__main__":
    unittest.main()
