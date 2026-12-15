"""Unit tests for the pad key-press guard and the A49 instrument overlay.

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


class KeyPressGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pad = load_pad_module("piano_pad")

    def test_no_hold_to_ramp(self):
        # The ramp was removed on purpose: one press = exactly one step.
        self.assertFalse(hasattr(self.pad, "VolumeHoldTracker"))
        self.assertFalse(hasattr(self.pad, "VOLUME_RAMP_MS"))

    def test_duplicate_press_rejected_until_release(self):
        guard = self.pad.KeyPressGuard()
        self.assertTrue(guard.press("KEY_KP2"))
        self.assertTrue(guard.is_down("KEY_KP2"))
        self.assertFalse(guard.press("KEY_KP2"))   # bounce/duplicate
        guard.release("KEY_KP2")
        self.assertFalse(guard.is_down("KEY_KP2"))
        self.assertTrue(guard.press("KEY_KP2"))

    def test_release_of_other_key_keeps_down_state(self):
        guard = self.pad.KeyPressGuard()
        guard.press("KEY_KPENTER")
        guard.release("KEY_SOMETHINGELSE")
        self.assertTrue(guard.is_down("KEY_KPENTER"))
        self.assertFalse(guard.press("KEY_KPENTER"))

    def test_clear_forgets_all_keys(self):
        guard = self.pad.KeyPressGuard()
        guard.press("KEY_A")
        guard.press("KEY_B")
        guard.clear()
        self.assertTrue(guard.press("KEY_A"))
        self.assertTrue(guard.press("KEY_B"))

    def test_debounced_rate_limits_per_key(self):
        guard = self.pad.KeyPressGuard()
        self.assertTrue(guard.debounced("KEY_KP2", 100.0, 0.08))
        self.assertFalse(guard.debounced("KEY_KP2", 100.05, 0.08))
        self.assertTrue(guard.debounced("KEY_KP2", 100.09, 0.08))
        self.assertTrue(guard.debounced("KEY_KP3", 100.05, 0.08))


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
