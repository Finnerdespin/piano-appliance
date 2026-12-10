# Headless Piano Appliance

A Raspberry Pi that turns a **Komplete Kontrol A49** into a self-contained piano:
no monitor, no keyboard, no login. Power on, wait a few seconds, play. The
sound comes out of the 3.5 mm jack, a small web panel at `piano.local` controls
everything, and a **SayoDevice Numpad MQ** works as a physical remote — with a
PIN gate and music transport on the number keys.

```
                     USB                     USB
 Komplete Kontrol A49 ──► Raspberry Pi ◄──────── SayoDevice Numpad MQ
                              │
                              ├─ piano.service      mido → FluidSynth → PipeWire → 3.5 mm jack
                              ├─ piano-pad.service  evdev → HTTP API (PIN gate, transport)
                              └─ piano-web.service  stdlib HTTP panel + JSON API on :80
                                                        ▲
                                                   http://piano.local
```

Everything is plain Python 3 with the standard library, except `mido` for MIDI
and the external `fluidsynth` / `ffmpeg` binaries.

## Features

- **Plays at boot.** Two systemd user units plus lingering; no desktop session
  needed. Ready chime (C5–E5–G5–C6) when the synth is up.
- **Bit-perfect MIDI pass-through.** Every message from the A49 goes to
  FluidSynth unchanged — no CC remapping, no dropped messages.
- **No crackle.** FluidSynth at 48 kHz with `audio.period-size=1024` and
  `audio.periods=2`, talking to PipeWire directly.
- **Hot-plug tolerant.** Both MIDI ports and the audio client are re-scanned
  every 2 s, so unplugging and reconnecting the keyboard just works.
- **Web panel** (`http://piano.local`): service start/stop/restart, gain,
  master volume, soundfont select/upload, on-screen and computer keyboard,
  test chord, all-notes-off, log tail.
- **Music player** that mixes with the piano: 100+ tracks from the panel or a
  USB stick, play/pause/restart/skip.
- **Physical remote** with 24 keys: volume, mute, chord, panic, chime, restart
  and the current track — guarded by a PIN.
- **Everything about the pad is editable from the panel:** per-key actions,
  the PIN code, and per-key RGB lighting.

## Hardware

| Part | Notes |
| --- | --- |
| Raspberry Pi 4 | Any Pi with USB and a 3.5 mm jack; tested on a Pi 4. |
| Komplete Kontrol A49 | Class-compliant USB MIDI. |
| SayoDevice Numpad MQ | `8089:0008`, 4×6 keys, exposes keyboard + consumer + mouse + vendor HID interfaces. |
| 3.5 mm output | Wired to the Pi's headphone jack (the `mailbox` PipeWire sink). |

## Software layout

| File | Role |
| --- | --- |
| `piano.py` | Starts FluidSynth, bridges MIDI from the A49, plays the ready chime. User unit `piano.service`. |
| `piano-web.py` | HTTP panel + JSON API on port 80. System unit `piano-web.service` (runs as you, binds 80 via `CAP_NET_BIND_SERVICE`). |
| `music_player.py` | Music library, `ffplay` playback, pause/resume, auto-advance, USB scan. |
| `piano-pad.py` | Reads the numpad via `evdev`, handles the PIN gate and calls the API. User unit `piano-pad.service`. |
| `pad_config.py` | Shared numpad layout, action list, defaults and config paths, imported by both the daemon and the panel. |
| `sayo_lights.py` | Per-key RGB lighting over the vendor HID interface (cmd 16, RAM only, no flash writes). |
| `keymap.json` | Numpad key → action map (seed file; runtime copy in `~/.config/piano-pad/`). |
| `deploy/` | systemd units and the udev rule. |
| `install.sh` | Installs packages, scripts, units and udev rule. |

Runtime state lives outside the repo:

```
~/.config/piano/config.json        gain, soundfont, chime, sink volume
~/.config/piano-pad/keymap.json    numpad bindings (edited from the panel)
~/.config/piano-pad/code           optional PIN override (default 2327)
~/.config/piano-pad/lights.json    last applied numpad colours, re-applied at boot
~/.local/share/piano/music/        uploaded music
~/.local/state/piano-fluidsynth.log
```

## Install

On a fresh Raspberry Pi OS (Bookworm) with the Pi on the LAN:

```bash
git clone https://github.com/Finnerdespin/piano-appliance.git
cd piano-appliance
./install.sh
```

Then set the hostname so the panel answers at `piano.local`:

```bash
sudo raspi-config     # System Options → Hostname → piano
```

Reboot. From another machine, open `http://piano.local/`.

The installer expects to run as the user who will own the services, and uses
`sudo` for the system-wide pieces: the web unit, the udev rule, disabling the
stock `fluidsynth.service`, and `loginctl enable-linger`.

## The web panel

`piano-web.py` is a single-file `ThreadingHTTPServer`, LAN-only and
unauthenticated by design.

| Endpoint | Purpose |
| --- | --- |
| `GET /` | The panel. |
| `GET /api/state` | Service state, MIDI ports, gain, volume, soundfont. |
| `GET /api/soundfonts` | Available `.sf2`/`.sf3` files and the current one. |
| `POST /api/service` | `{"action": "start" \| "stop" \| "restart"}` |
| `POST /api/config` | `{"gain", "sink_volume", "chime", "soundfont"}` |
| `POST /api/midi` | Note on/off, CC, program, pitch bend, all-notes-off. |
| `POST /api/upload` | Soundfont upload (raw body + `X-Filename`). |
| `GET /api/music` | Music library + playback snapshot. |
| `POST /api/music` | `{"action": "play" \| "start" \| "next" \| "prev" \| "stop" \| "scan"}`, or `{"action": "select" \| "delete", "id": N}` |
| `GET /api/music/download?id=N` | Download a library track as the original file. |
| `POST /api/music/upload` | Audio upload (raw body + `X-Filename`, max 200 MB). |
| `GET /api/pad` | Numpad positions, action list, current key map, whether a custom PIN is set. |
| `POST /api/pad/keymap` | `{"keymap": {...}}` to save bindings, or `{"reset": true}` for defaults. Restarts the pad daemon. |
| `POST /api/pad/code` | `{"code": "1234"}` (4–12 digits) to set the PIN, or `{"reset": true}` for `2327`. Restarts the pad daemon. |
| `GET /api/pad/lights` | Current per-key RGB colours read back from the pad. |
| `POST /api/pad/lights` | `{"all": [r,g,b]}`, `{"leds": {"0": [r,g,b], ...}}`, or `{"restore": true}` to re-apply saved colours. |

`play` is a toggle: start when stopped, pause when playing, resume when
paused. `start` restarts the current track from zero.

## Music

Playback uses `ffplay` into PipeWire, so music mixes with the piano instead of
stopping it. Tracks come from two sources:

1. **Uploads** — anything you send from the panel lands in
   `~/.local/share/piano/music/`.
2. **USB media** — on `scan`, the player looks for removable filesystems under
   `/media`, `/run/media` and `/mnt`, tries `udisksctl mount` for unmounted USB
   block devices, and walks the result a few levels deep.

Supported extensions: `.mp3 .flac .wav .ogg .oga .opus .m4a .aac .wma`.
Pause/resume is done with `SIGSTOP`/`SIGCONT` on the `ffplay` process; when a
track ends naturally the player advances to the next one and keeps going,
stopping at the end of the list.

Click a track in the panel to expand three actions:

- **Jump to this song** — makes it current and plays it.
- **Download** — sends the original file with `Content-Disposition: attachment`,
  including Unicode filenames (RFC 5987). Downloads are looked up by track id,
  never by path, so only library files can be fetched.
- **Delete** — asks for confirmation, removes the file and rescans. Deleting
  the track that is playing stops playback first. Read-only USB media fail
  with an error and leave the list unchanged.

## Numpad

The pad is a 4 × 6 matrix. Digits send keypad codes (`KEY_KP0`–`KEY_KP9`);
the quote keys are firmware quirks: `"` sends `KEY_3` and `'` sends `KEY_4`,
`.` sends `KEY_COMMA` and `>` sends `KEY_102ND`.

```
 s     i     u     r
 >     /     b     x
 7     8     9     +
 4     5     6     "
 1     2     3     '
 0     .   NumLk  Enter
```

Default bindings (`keymap.json`):

| Key | Action | Key | Action |
| --- | --- | --- | --- |
| `s` | volume down | `i` | volume up |
| `u` | test chord | `r` | panic (all notes off) |
| `b` | ready chime | `x` | mute |
| `>` / `.` | start/stop piano | `/` / `Enter` | restart piano |
| `+` | volume up | `NumLock` | mute |

Keys are debounced at 80 ms and the device is re-scanned every 5 s, so
unplugging the pad is harmless.

### PIN gate

The daemon starts **locked**. Enter the code (`2327` by default) on the
number keys to unlock; enter it again to lock. While locked every control key
is ignored (and logged at most once a second). Only keypad digits count as
code digits, so `"`/`'` never disturb the buffer.

The code is resolved as:

1. `PIANO_PAD_CODE` environment variable,
2. `~/.config/piano-pad/code` (whitespace stripped),
3. `2327`.

The code itself is never logged.

### Editing keys, PIN and lights from the panel

The **Numpad** card on `piano.local` edits everything above without touching
files:

- **Key map** — a dropdown per remappable key (the 10 digit positions stay
  fixed: they feed the PIN and the music transport). *Save keys* writes
  `~/.config/piano-pad/keymap.json` and restarts `piano-pad.service`, which
  comes back locked. Unknown keys/actions and remapping a digit key are
  rejected with HTTP 400.
- **PIN code** — set a new 4–12 digit code or go back to the default `2327`.
  The code is stored in `~/.config/piano-pad/code` (mode `0600`) and never
  shown again; the panel only reports whether a custom code is set.
- **Lights** — pick one colour (plus a brightness slider) for all 24 keys, or
  a colour per key, or switch all lights off. Colours are written to the pad's
  RAM over the vendor HID interface (`0xFF00` page, report `0x02`, cmd `16` —
  read-modify-write per LED, forcing a static fixed colour). Nothing is written
  to flash: unplug the pad and the stored lighting returns. The last applied
  colours are kept in `~/.config/piano-pad/lights.json` and re-applied when
  either the panel or the pad daemon starts, and with *Re-apply saved* any time.

### Music transport

When unlocked, digits **4**, **5** and **6** control the player:

| Digit | Action |
| --- | --- |
| `4` (`KEY_KP4`) | tap: restart the current track from the beginning |
| `4` held ≥ 0.6 s | go back to the previous track |
| `5` (`KEY_KP5`) | play / pause |
| `6` (`KEY_KP6`) | skip to the next track |

Because these are digit keys they still feed the PIN buffer; that is what lets
you type a code containing 4, 5 or 6 on the same keys.

The tap/hold split is decided on key release: `piano-pad.py` remembers when 4
went down and, if it is still down after `HOLD_SECONDS` (0.6 s), sends `prev`
instead of `start`. Holding a key while the pad is locked does nothing.

## Configuration

`~/.config/piano/config.json`:

```json
{
  "chime": true,
  "gain": 0.7,
  "sink_volume": 80,
  "soundfont": "/usr/share/sounds/sf3/MuseScore_General_Full.sf3"
}
```

Changing `gain` or `soundfont` restarts `piano.service`; volume and chime are
applied live. Soundfonts can be dropped into `/usr/share/sounds/sf3` or
uploaded from the panel.

## Troubleshooting

```bash
systemctl --user status piano.service piano-pad.service
systemctl status piano-web.service
journalctl --user -u piano -u piano-pad -n 50
tail -f ~/.local/state/piano-fluidsynth.log
```

- **No audio at boot.** Check that `loginctl show-user "$USER" -p Linger`
  says `yes`; without lingering the user units only start after a login.
- **Crackle.** Keep the synthesizer at 48 kHz with the 1024/2 period settings;
  lower period sizes trade latency for dropouts on a Pi.
- **Numpad does nothing.** `ls -l /dev/input/by-id/*Sayo*` should be readable by
  your user. Re-apply the udev rule and replug the device.
- **Lights cannot be edited.** The panel says "numpad not connected" when the
  vendor HID interface (`input1`, e.g. `/dev/hidraw2`) is missing or not owned
  by your group. Check the `hidraw*` line in `/etc/udev/rules.d/60-sayo-numpad.rules`,
  run `sudo udevadm trigger --subsystem-match=hidraw --action=change`, and replug.
  Lighting changes are RAM-only by design (no flash save), so they revert when
  the pad loses power unless the panel re-applies `lights.json` — which it does
  on startup.
- **`piano.local` does not resolve.** Install `avahi-daemon`; some networks
  block multicast DNS, in which case use the Pi's IP address.

## License

MIT — see [LICENSE](LICENSE).
