"""Shared SayoDevice Numpad MQ configuration.

Both the evdev daemon (piano-pad.py) and the web panel (piano-web.py) import
this module so the key positions, actions, defaults and file paths stay in
sync.  Standard library only.
"""

import os

CONFIG_DIR = os.path.expanduser("~/.config/piano-pad")
KEYMAP_PATH = os.path.join(CONFIG_DIR, "keymap.json")
CODE_PATH = os.path.join(CONFIG_DIR, "code")
LIGHTS_PATH = os.path.join(CONFIG_DIR, "lights.json")
STATUS_PATH = os.path.join(CONFIG_DIR, "status.json")

DEFAULT_CODE = "2327"
MIN_CODE_LEN = 4
MAX_CODE_LEN = 12

# Hard cap for the piano (FluidSynth stream) volume.  Enforced by the pad
# volume keys, the web panel config API and the synth on start, so the
# piano stream can never be louder than this (master/music are unaffected).
PIANO_VOLUME_MAX = 40

# 4x6 layout, left to right, top to bottom.  Digit keys are "fixed": the
# daemon consumes them for the PIN buffer only, so the panel cannot remap
# them.  Music transport lives on positions 5-8 (row 2).
POSITIONS = [
    {"pos": 1, "key": "KEY_S", "label": "s", "fixed": False},
    {"pos": 2, "key": "KEY_I", "label": "i", "fixed": False},
    {"pos": 3, "key": "KEY_U", "label": "u", "fixed": False},
    {"pos": 4, "key": "KEY_R", "label": "r", "fixed": False},
    {"pos": 5, "key": "KEY_102ND", "label": ">", "fixed": False},
    {"pos": 6, "key": "KEY_KPSLASH", "label": "/", "fixed": False},
    {"pos": 7, "key": "KEY_B", "label": "b", "fixed": False},
    {"pos": 8, "key": "KEY_X", "label": "x", "fixed": False},
    {"pos": 9, "key": "KEY_KP7", "label": "7", "fixed": True,
     "note": "PIN digit"},
    {"pos": 10, "key": "KEY_KP8", "label": "8", "fixed": True,
     "note": "PIN digit"},
    {"pos": 11, "key": "KEY_KP9", "label": "9", "fixed": True,
     "note": "PIN digit"},
    {"pos": 12, "key": "KEY_KPPLUS", "label": "+", "fixed": False},
    {"pos": 13, "key": "KEY_KP4", "label": "4", "fixed": True,
     "note": "PIN digit"},
    {"pos": 14, "key": "KEY_KP5", "label": "5", "fixed": True,
     "note": "PIN digit"},
    {"pos": 15, "key": "KEY_KP6", "label": "6", "fixed": True,
     "note": "PIN digit"},
    {"pos": 16, "key": "KEY_3", "label": '"', "fixed": False},
    {"pos": 17, "key": "KEY_KP1", "label": "1", "fixed": True,
     "note": "PIN digit"},
    {"pos": 18, "key": "KEY_KP2", "label": "2", "fixed": True,
     "note": "PIN digit"},
    {"pos": 19, "key": "KEY_KP3", "label": "3", "fixed": True,
     "note": "PIN digit"},
    {"pos": 20, "key": "KEY_4", "label": "'", "fixed": False},
    {"pos": 21, "key": "KEY_KP0", "label": "0", "fixed": True,
     "note": "PIN digit"},
    {"pos": 22, "key": "KEY_COMMA", "label": ".", "fixed": False},
    {"pos": 23, "key": "KEY_NUMLOCK", "label": "NumLock", "fixed": False},
    {"pos": 24, "key": "KEY_KPENTER", "label": "Enter", "fixed": False},
]

MAPPABLE_KEYS = [p["key"] for p in POSITIONS if not p["fixed"]]

DEFAULT_KEYMAP = {
    # row 1:  s  i  u  r
    "KEY_S": "volume_down",
    "KEY_I": "volume_up",
    "KEY_U": "volume_switch",
    "KEY_R": "mute",
    # row 2:  >  /  b  x   (music transport)
    "KEY_102ND": "music_prev",
    "KEY_KPSLASH": "music_start",
    "KEY_B": "music_play",
    "KEY_X": "music_next",
    # row 3 right column:  +
    "KEY_KPPLUS": "toggle",
    # row 4 right column:  "
    "KEY_3": "restart",
    # row 5 right column:  '
    "KEY_4": "reset_defaults",
    # row 6: 0(DIGIT) . NumLock Enter
    "KEY_COMMA": "music_shuffle",
    "KEY_NUMLOCK": "bluetooth_toggle",
    "KEY_KPENTER": "power_toggle",
}

# Action id -> label shown in the panel.  The daemon implements each id in
# ACTION_HANDLERS; anything not listed here is rejected by the panel.
ACTIONS = {
    "volume_up": "Volume up 5%",
    "volume_down": "Volume down 5%",
    "mute": "Mute / unmute",
    "toggle": "Start or stop the piano",
    "restart": "Restart the piano",
    "start": "Start the piano",
    "stop": "Stop the piano",
    "panic": "All notes off",
    "chord": "Play test chord",
    "chime": "Toggle ready chime",
    "volume_switch": "Switch pad volume keys: master / piano / music",
    "reset_defaults": "RESET: press, then re-enter PIN to confirm factory reset",
    "music_play": "Music: play / pause",
    "music_start": "Music: restart track",
    "music_next": "Music: next track",
    "music_prev": "Music: previous track",
    "music_stop": "Music: stop",
    "music_shuffle": "Music: shuffle on/off",
    "power_toggle": "Power off/on (appliance)",
    "bluetooth_toggle": "Toggle Bluetooth (phone app)",
}
