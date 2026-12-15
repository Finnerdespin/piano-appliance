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
  and the current track — guarded by a PIN. The pad shows its lock
  state: dim red while locked, your colours while unlocked.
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
| `a49_display.py` | Shows the currently playing song on the Komplete Kontrol A49's OLED (128×32 over HID, protocol per kontrol-rs). User unit `piano-display.service`. |
| `a49_font.py` | 5×7 font data for the A49 display. |
| `keymap.json` | Numpad key → action map (seed file; runtime copy in `~/.config/piano-pad/`). |
| `deploy/` | systemd units and the udev rule. |
| `install.sh` | Installs packages, scripts, units and udev rule. |

Runtime state lives outside the repo:

```
~/.config/piano/config.json        gain, soundfont, chime, sink volume
~/.config/piano-pad/keymap.json    numpad bindings (edited from the panel)
~/.config/piano-pad/code           optional PIN override (default 2327)
~/.config/piano-pad/lights.json    last applied numpad colours, re-applied at boot
~/.config/piano/web-pin            optional panel PIN (protects changes/downloads)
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

`piano-web.py` is a single-file `ThreadingHTTPServer`, LAN-only. Viewing is
open, but an optional **panel PIN** (see below) can protect every change,
upload and download.

| Endpoint | Purpose |
| --- | --- |
| `GET /` | The panel. |
| `GET /api/state` | Service state, MIDI ports, gain, volume, soundfont. |
| `GET /api/soundfonts` | Available `.sf2`/`.sf3` files and the current one. |
| `POST /api/service` | `{"action": "start" \| "stop" \| "restart"}` |
| `POST /api/config` | `{"gain", "sink_volume", "chime", "soundfont"}` |
| `POST /api/midi` | Note on/off, CC, program, pitch bend, all-notes-off. |
| `POST /api/instrument` | `{"preset": "Grand Piano"}` (a name from `GET /api/state`'s `instrument.presets`) or `{"program": 0-127}` — sets the channel-0 GM instrument and persists it. |
| `POST /api/upload` | Soundfont upload (raw body + `X-Filename`). |
| `GET /api/music` | Music library + playback snapshot. |
| `POST /api/music` | `{"action": "play" \| "start" \| "next" \| "prev" \| "stop" \| "scan"}`, `{"action": "select" \| "delete", "id": N}`, `{"action": "shuffle", "value": true/false}` / `{"action": "repeat", "value": "off\|all\|one"}`, `{"action": "queue_add", "value": trackId}` / `{"action": "queue_insert", "value": trackId}` / `{"action": "queue_move", "value": {"from": i, "to": j}}` / `{"action": "queue_save", "value": name?}` / `{"action": "queue_remove", "value": position}` / `{"action": "queue_clear"}`, or `{"action": "seek", "value": seconds}` (also accepts `{"seconds": n}` / `{"percent": 0-100}`) |
| `GET /api/music/download?id=N` | Download a library track as the original file. |
| `POST /api/music/upload` | Audio upload (raw body + `X-Filename`, max 200 MB). |
| `GET /api/health` | Service states, pad connection, disk/CPU temp, track count, uptime. |
| `GET /api/library-health` | Current library health-check job (`idle`/`running`/`done`, with the report fields once done). |
| `POST /api/library-health` | Start a background library health check (ffprobe over the library); returns the job immediately. |
| `GET /api/backup` | Configuration backup ZIP (config, keymap, lights, track list — PINs excluded). |
| `GET /app/piano.apk` | The built phone app, for a cable-free install/update from the phone's browser. |
| `POST /api/web-pin` | `{"pin": "1234"}` to set the optional panel PIN, or `{"reset": true}` to disable it. |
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

The Music card has a **search box** (filters by name/source as you type),
**Shuffle** and **Repeat** (off/all/one) toggles, and an *Up next* line. Turning
shuffle on generates the whole playback queue up front — every song in the
active playlist exactly once, in random order (the current track stays first,
so nothing is interrupted). Next and the auto-advance then walk that queue in
order, Prev walks it backwards, and *Up next* names the real next song. When
the queue runs out, playback stops; repeat-all generates a fresh queue
instead (never starting with the track that just finished) and repeat-one
replays the current track.

A **play-next queue** (web panel and phone app only) can be built with
`queue_add` (track id, appended, max 100), `queue_insert` (track id, inserted
at the head so it plays right after the current track), `queue_move`
(`{"from": i, "to": j}`, the target is clamped after the item is popped),
`queue_remove` (0-based position) and `queue_clear`; the snapshot carries it
as `queue`/`queue_count`. The queue head plays next on auto-advance and on
manual Next (consuming it), but on auto-advance repeat-one still wins — it
replays the current track and leaves the queue untouched — and Prev never
touches the queue. `queue_save` (optional folder name) copies the queued
files into `~/.local/share/piano/music/saved-queues/<name>/` (those are real
copies, so disk use doubles for the saved tracks) and rescans, so the saved
folder appears as a playlist; a name that is already taken gets a `-2`,
`-3`, … suffix, and with no name a timestamp folder is used.
A **recently-played history** (snapshot `history`, most recent first, max 50)
is recorded on real track starts — not on seeks — and persisted in the state
file by path, so it survives restarts and rescans; click an entry in the
panel to play it again. The library also **auto-rescans
every 60 seconds**, so tracks added on USB or in the uploads folder appear
without pressing Rescan (queue and history entries are remapped by path and
dropped if their file vanished).

**Loudness normalization:** the player measures each track once in the
background with ffmpeg's `loudnorm` filter (target −16 LUFS) and caches the
gain (clamped to ±12 dB, keyed by path+size+mtime) in
`~/.local/share/piano/loudness.json`. The effective playback volume is the
music volume × the track's loudness factor (× the 0.7 SFX duck factor while
ducked), clamped to 0–150; unmeasured tracks play at the plain music volume.
Set `PIANO_DISABLE_LOUDNORM=1` to turn the background analysis off. The
snapshot reports how many tracks have been measured as `loudness_tracks`.

**Library health check:** the Music card's **Check library** button starts a
background job that probes every track with ffprobe and reports the track
count, total duration/size, missing and corrupt files, and duplicate groups
(same size and rounded duration). Progress is polled from
`GET /api/library-health`; `POST /api/library-health` starts the job.

The progress bar above the transport row is a scrubber: drag or tap it in
the panel, or drag it in the phone app, to seek. Seeking restarts `ffplay` at
the requested position (the reliable way to seek with `ffplay`'s plain output)
and keeps a paused track paused.

The player also keeps a small state file
(`~/.local/share/piano/music_state.json`): current track, position, playlist,
shuffle/repeat and volume are checkpointed every few seconds and on
every explicit action. After a reboot, service restart or power cycle the
library and position come back **paused** at the saved spot (never autoplay),
so a power-on/resume continues where you left off.

Click a track in the panel to expand its actions:

- **Jump to this song** — makes it current and plays it.
- **Play next** — inserts it at the head of the play-next queue
  (`queue_insert`); **Add to queue** appends it (`queue_add`).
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
| `s` | piano volume −5% | `i` | piano volume +5% |
| `u` | SWITCH volume mode | `r` | mute |
| `>` | previous track | `/` | restart track |
| `b` | music play/pause | `x` | next track |
| `+` | start/stop piano | `"` | restart piano |
| `'` | RESET (confirm by PIN) | `Enter` | power off/on + self-update |
| `.` | shuffle songs on/off | `NumLock` | WiFi hotspot |

Digit keys only feed the PIN buffer. Choosing a music folder (playlist) is
done in the phone app or the web panel (see Music); with nothing selected
there, playback always covers all songs. The instrument presets (panel
*Play* card / `POST /api/instrument`) and the play-next queue are likewise
web-panel and phone-app only — the pad is unchanged and has no keys for them.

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

### Sound effects (SFX)

Short samples in `~/.local/share/piano/sfx/` (`locked.mp3/.wav`,
`unlocked…`, `wrong_code…`, `button…`/`button_click…`) play through the
Pi's audio output **even while locked**: a click for any key press, the
locked/unlocked sounds on PIN transitions (including auto-lock), and the
wrong-code sound when a full-length PIN attempt while locked is wrong.
While an SFX plays, the music volume is dipped to 70% (it keeps
playing, never pauses) and restored afterwards, unless it was already
user-paused — manual play/pause/seek takes over from the dip, so a late
unduck never resurrects a user pause. Playback
runs on one worker thread with priorities (error/lock/unlock sounds
interrupt queued clicks instead of being swallowed by them during fast
PIN entry), rapid clicks coalesce, and a burst ducks the music only
once. WAV samples play via `paplay` (fast startup), other formats via
`ffplay`. SFX playback is best-effort: missing files are logged once
per event (`sfx: no sample for …`) and otherwise harmless. Samples
play at half gain by default (`PIANO_SFX_GAIN` overrides, 0..1).

The pad also **auto-locks after 15 seconds** without any key press or
release (`PIANO_PAD_AUTOLOCK_SECONDS` overrides the window). Auto-lock
cancels any armed reset confirmation, returns the keys to dim red and
publishes the locked state like a manual lock.

### Editing keys, PIN and lights from the panel

The **Numpad** card on `piano.local` edits everything above without touching
files:

- **Key map** — a dropdown per remappable key (the 10 digit positions stay
  fixed for the PIN). *Save keys* writes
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
  colours are kept in `~/.config/piano-pad/lights.json`; the pad daemon owns
  the live state — it applies the locked scheme at startup, re-applies the
  current scheme whenever the pad (re)attaches, shows **dim red on all keys
  while locked**, and restores your colours on unlock. *Re-apply saved* in the
  panel also works any time while unlocked.
- **Panel PIN (optional)** — set a 4–12 digit PIN in the Numpad card and every
  state-changing request (service/config/MIDI/uploads/music actions/key map/
  pad PIN/lights) plus song and backup downloads require it (`X-Piano-Pin`
  header; the panel asks once and remembers it for the tab in
  `sessionStorage`). Stored in `~/.config/piano/web-pin` (mode `0600`), or set
  via the `PIANO_WEB_PIN` environment variable, which takes precedence and
  cannot be disabled from the panel. GET views stay open either way. Anyone
  who can reach the Pi before you set the first PIN can set one themselves —
  set it promptly after installing.

### System health and backup

The **System** card shows service states, pad connection, pad/panel PIN
status, saved-lights state, track count, soundfont/gain/volume, free disk, CPU
temperature and panel uptime (`GET /api/health`).

*Download backup* fetches `piano-backup.zip` with the piano config, key map,
saved lights, health snapshot and the track list — both PIN codes are
deliberately excluded, so keep the file somewhere safe anyway.

### Power (position 24) and self-update

Position 24 (`Enter`) toggles the appliance power. Turning **off** requires
an unlocked pad (pressing Enter while locked is ignored, apart from the
WiFi join attempt); waking back **on** works while locked. Turning off
stops the piano service, pauses the music (it
remembers whether it was playing), blanks the A49 display and turns every
pad light off. The Pi and the pad daemon stay alive — pressing Enter
again turns everything back on, resumes the music if it was playing, and
restores the lock-appropriate lighting. While off, all other pad actions
are ignored. The panel's System card has the same toggle.

Waking up **also checks git for updates** and every Enter press tries to
join the `Hackernet` WiFi network (saved NetworkManager profile if one
exists, otherwise an open-network connect attempt; a secured network with
no profile/password cannot be joined automatically). The self-update
helper retries that join before its git fetch, so a freshly joined
network is used for the update. The pad triggers the root
self-update helper (`/usr/local/bin/piano-selfupdate`, narrowly sudoers-
allowed), which re-launches detached, fast-forwards the
`~/piano-appliance` clone, byte-compiles, reinstalls scripts/units/udev
rules and restarts the services. The panel's *Check for updates* button
(`POST /api/update`) does the same on demand. Logs land in
`~/.local/state/piano-update.log` — after the one-time install of this
helper, the Pi updates itself; nobody needs to SSH in to update it.

Position 23 (`NumLock`) toggles **Bluetooth** for the phone app
(`android/`): while unlocked, pressing it makes the Pi discoverable as
`Piano` and listens on SPP channel 22; the Android app then connects
(pair "Piano" in Android Bluetooth settings first) and controls playback,
volumes, power and services through the Pi-local API bridge
(`piano-bt.service`). Press again to turn Bluetooth off. The A49 display
briefly shows `BLUETOOTH / ENABLED` or `BLUETOOTH / DISABLED` when you
press 23. (The panel's *WiFi hotspot* button still toggles the
internet-less hotspot on `10.42.0.1`.) Note
the Pi has one WiFi radio: starting the hotspot may drop a station
connection (e.g. Hackernet) on the same interface.

### Scheduled reboot

The whole Pi reboots every day at **00:00** (`deploy/piano-reboot.timer`,
`Persistent=false`, so a Pi that's off at midnight doesn't reboot again on
morning boot). Self-update installs and enables the timer; check with
`systemctl list-timers piano-reboot.timer`.

### Phone app

`android/` is a dependency-free Android app (plain Java, no Gradle) with a
dark gold-on-black control surface. It auto-connects to the bonded
`Piano` device and shows now playing with an interpolated progress bar
(drag it to seek), transport (restart / previous / play-pause / next /
shuffle), master and music volume, power and service restarts behind
confirm dialogs, and the music library with search plus folder chips.
The header pill connects or disconnects; the connect screen lists paired
devices and explains the pad's key 23.

Build it with `android/build.sh` (needs JDK, Android SDK platform 34 and
build-tools; outputs `android/build/piano.apk` and a tracked copy at
`android/piano.apk`), then install it either way:

- **Over WiFi, no cable:** self-update installs the tracked APK to
  `~/.local/share/piano/piano.apk` and the panel serves it at
  `/app/piano.apk` (*System → Phone app → Download APK*). Open the panel on
  the phone, download, tap the file, allow Chrome to install unknown apps
  once. This is the normal update path after the first install.
- **Over adb:** `adb install -r android/build/piano.apk`, or wirelessly with
  Android's *Developer options → Wireless debugging* (pair once with
  `adb pair <ip>:<port> <code>`, then `adb connect <ip>:<port>`).

The signing key is created on first build at
`~/.config/piano/android-debug.keystore` (override with
`PIANO_ANDROID_KEYSTORE`, not in the repo): keep it around so upgrades
install over the previous version instead of requiring an uninstall.

### Music transport

When unlocked, the four keys in row 2 (positions 5–8) control the player —
they are ordinary keymap bindings, so they can be remapped in the panel:

| Position | Key | Action |
| --- | --- | --- |
| 5 | `>` (`KEY_102ND`) | previous track |
| 6 | `/` (`KEY_KPSLASH`) | restart current track |
| 7 | `b` (`KEY_B`) | play / pause |
| 8 | `x` (`KEY_X`) | next track |

Folder (playlist) selection is not on the pad: the digit keys only feed the
PIN buffer. Pick a folder in the phone app or in the panel's **Playlist**
dropdown — playback (next/prev/auto-advance and the shuffle queue) then
stays inside it until you pick *All tracks* again; with nothing selected,
all songs play. (Earlier versions put transport on digits 4/5/6 with hold-4 for previous; that has moved to row 2.)

### Pad volume keys and SWITCH

The pad's `+5%`/`−5%` keys (positions 1–2, `i`/`s`) steer exactly one volume
according to the volume mode: **SWITCH** (position 3, `u`) cycles it —
`master → piano → music → master` (startup default `master`). `master`
moves the master sink volume (everything); `piano` only FluidSynth's stream
volume; `music` only ffplay's stream volume. The mode is stored in
`config.json` (`volume_mode`), can be set from the panel's System card, and
is shown on the A49 display as a transient
`VOLUME / MASTER|PIANO|MUSIC` overlay when SWITCH is pressed. The panel's
headphone slider remains the master sink for everything.

The A49's own knobs are *not* volume controls: every MIDI message from the
keyboard — knobs included — passes through to FluidSynth unchanged.

### Reset (position 20)

Position 20 (`'`) is a factory reset with a two-step confirm, so it cannot
fire by accident:

1. Press `'` while unlocked. Nothing resets yet — every key starts
   **flashing red** and the daemon logs `RESET armed`.
2. Type the pad code again within 15 seconds. The reset executes: piano
   config, key map, pad PIN (default `2327`), panel PIN (cleared) and saved
   lights (default colour scheme) return to defaults, then the piano and pad services
   restart.

Letting the window lapse, or pressing `'` again, cancels it and restores
the normal lighting. There is still no undo once confirmed.

### A49 display (now playing)

`piano-display.service` polls `/api/music` once a second and renders the
current track on the keyboard's own OLED (128×32, 1 bpp, over the HID
interface — report `0xe0`, panel-inverted; framing per kontrol-rs). The title
is shown in a 5×7 font, wrapped over up to three lines (21 chars each), with
`position/total` and `PLAYING`/`PAUSED`/`STOPPED` on the last line, e.g.:

```
A THOUSAND YEARS -
CINEMATIC VERSION
1/100 PLAYING
```

Accents and curly quotes are folded to ASCII (the font is upper-case only).
With nothing selected the display reads `NO SONG` / `PIANO READY`.

At startup the daemon sends MIDI mode (`a0 07 00`, so the knobs keep sending
CC) and then disables the keyboard's own display logic (`a0 03 04`); on exit
it sends MIDI mode again, handing the display back to the keyboard. If the
daemon is killed hard (`SIGKILL`) the display stays in host mode until the
daemon restarts or the keyboard is replugged. The udev rule
`29-komplete-kontrol.rules` grants the user access to `/dev/hidraw*` for
`17cc:1740`. A font-table credit: glyph shapes come from kontrol-rs
(`src/font.rs`, public-domain 5×7 patterns).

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
systemctl --user status piano.service piano-pad.service piano-display.service
systemctl status piano-web.service
journalctl --user -u piano -u piano-pad -u piano-display -n 50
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
  the pad loses power. The pad daemon re-applies the current scheme (locked
  red, or your saved colours after unlock) on every (re)attach, so a replug
  heals itself; if the daemon is down, *Re-apply saved* in the panel works too.
- **A49 display blank or stale.** Check `systemctl --user status piano-display`
  and its journal (`now showing: …` lines). The daemon needs read/write access
  to the A49's hidraw node: `/etc/udev/rules.d/29-komplete-kontrol.rules` should
  make it group `finn` mode `0660`; re-apply with `sudo udevadm trigger
  --subsystem-match=hidraw --action=change` and replug if it is still root-only.
  If the daemon was killed with `SIGKILL`, the keyboard stays in host-display
  mode until the daemon restarts (it re-sends the takeover) or you replug.
- **Panel changes return 401.** A panel PIN is set. Click *Enter PIN…* in the
  Numpad card (or send `X-Piano-Pin` / HTTP Basic with the PIN as password).
  To disable it, use *Disable* next to the panel-PIN field — unless it comes
  from `PIANO_WEB_PIN`, which must be removed from the service environment.
- **`piano.local` does not resolve.** Install `avahi-daemon`; some networks
  block multicast DNS, in which case use the Pi's IP address.

## Development

Unit tests (no Pi hardware, FluidSynth, mido or ffplay needed — playback is
faked and USB/HID access is stubbed):

```bash
python3 -m unittest discover -s tests -v
```

GitHub Actions runs the same compile + test suite on every push.

## License

MIT — see [LICENSE](LICENSE).
