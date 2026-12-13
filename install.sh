#!/usr/bin/env bash
#
# Install the headless piano appliance on a Raspberry Pi (or any Debian-ish
# Linux box) for the *current* desktop user.
#
#   ./install.sh
#
# Run it as the user that should own the piano services, not as root.
# It asks for sudo only for the system-wide parts (udev rule, system unit,
# disabling the stock FluidSynth service).

set -euo pipefail

USER_NAME="$(id -un)"
USER_ID="$(id -u)"
HOME_DIR="$HOME"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME_DIR/.local/bin"
CONFIG_DIR="$HOME_DIR/.config/piano"
PAD_CONFIG_DIR="$HOME_DIR/.config/piano-pad"
MUSIC_DIR="$HOME_DIR/.local/share/piano/music"
SYSTEMD_USER="$HOME_DIR/.config/systemd/user"

if [ "$USER_NAME" = "root" ]; then
  echo "Run this as your normal user, not root." >&2
  exit 1
fi
if [ ! -d /run/systemd/system ]; then
  echo "This installer expects systemd." >&2
  exit 1
fi

echo "==> Installing packages"
sudo apt-get update
sudo apt-get install -y fluidsynth ffmpeg python3-mido python3-pip avahi-daemon
# mido is only used to talk to ALSA MIDI; the distro package is preferred, pip
# is the fallback for images where python3-mido is missing.
python3 -c "import mido" 2>/dev/null || python3 -m pip install --user mido

echo "==> Installing scripts into $BIN_DIR"
install -d "$BIN_DIR" "$CONFIG_DIR" "$PAD_CONFIG_DIR" "$MUSIC_DIR" "$SYSTEMD_USER"
install -m 755 "$REPO_DIR/piano.py"      "$BIN_DIR/piano.py"
install -m 755 "$REPO_DIR/piano-web.py"  "$BIN_DIR/piano-web.py"
install -m 755 "$REPO_DIR/piano-pad.py"  "$BIN_DIR/piano-pad.py"
install -m 755 "$REPO_DIR/a49_display.py" "$BIN_DIR/a49_display.py"
install -m 644 "$REPO_DIR/music_player.py" "$BIN_DIR/music_player.py"
install -m 644 "$REPO_DIR/pad_config.py"   "$BIN_DIR/pad_config.py"
install -m 644 "$REPO_DIR/sayo_lights.py"  "$BIN_DIR/sayo_lights.py"
install -m 644 "$REPO_DIR/a49_font.py"     "$BIN_DIR/a49_font.py"
install -m 644 "$REPO_DIR/piano-bt.py"     "$BIN_DIR/piano-bt.py"

# Keep local edits: only seed the sample files when they do not exist yet.
[ -f "$CONFIG_DIR/config.json" ] || install -m 644 "$REPO_DIR/config.example.json" "$CONFIG_DIR/config.json"
[ -f "$PAD_CONFIG_DIR/keymap.json" ] || install -m 644 "$REPO_DIR/keymap.json" "$PAD_CONFIG_DIR/keymap.json"

echo "==> Installing user services"
sed -e "s#/home/finn#$HOME_DIR#g" "$REPO_DIR/deploy/piano.service"     > "$SYSTEMD_USER/piano.service"
sed -e "s#/home/finn#$HOME_DIR#g" "$REPO_DIR/deploy/piano-pad.service" > "$SYSTEMD_USER/piano-pad.service"
sed -e "s#/home/finn#$HOME_DIR#g" "$REPO_DIR/deploy/piano-display.service" > "$SYSTEMD_USER/piano-display.service"

echo "==> Installing web panel (system service on port 80)"
sed -e "s#User=finn#User=$USER_NAME#" \
    -e "s#Group=finn#Group=$USER_NAME#" \
    -e "s#/run/user/1000#/run/user/$USER_ID#" \
    -e "s#/home/finn#$HOME_DIR#g" \
    "$REPO_DIR/deploy/piano-web.service" | sudo tee /etc/systemd/system/piano-web.service >/dev/null
sed -e "s#/home/finn#$HOME_DIR#g" \
    "$REPO_DIR/deploy/piano-bt.service" | sudo tee /etc/systemd/system/piano-bt.service >/dev/null

echo "==> Installing udev rules for the SayoDevice Numpad MQ and the A49 display"
sed -e "s#GROUP=\"finn\"#GROUP=\"$USER_NAME\"#g" \
    "$REPO_DIR/deploy/60-sayo-numpad.rules" | sudo tee /etc/udev/rules.d/60-sayo-numpad.rules >/dev/null
sed -e "s#GROUP=\"finn\"#GROUP=\"$USER_NAME\"#g" \
    "$REPO_DIR/deploy/29-komplete-kontrol.rules" | sudo tee /etc/udev/rules.d/29-komplete-kontrol.rules >/dev/null
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=input --action=change
sudo udevadm trigger --subsystem-match=hidraw --action=change

echo "==> Installing the git self-update helper (pad Enter key / panel button)"
sudo install -m 755 "$REPO_DIR/deploy/piano-selfupdate.sh" /usr/local/bin/piano-selfupdate
sudo install -m 755 "$REPO_DIR/deploy/piano-wifi-hotspot.sh" /usr/local/bin/piano-wifi-hotspot
sed -e "s#__APP_USER__#$USER_NAME#g" "$REPO_DIR/deploy/piano-selfupdate.sudoers" \
  | sudo tee /etc/sudoers.d/piano-selfupdate >/dev/null
sudo chmod 440 /etc/sudoers.d/piano-selfupdate
sudo visudo -cf /etc/sudoers.d/piano-selfupdate >/dev/null

echo "==> Disabling the stock FluidSynth service (we run our own)"
sudo systemctl disable --now fluidsynth.service 2>/dev/null || true

echo "==> Enabling lingering for $USER_NAME (services without login)"
sudo loginctl enable-linger "$USER_NAME"

echo "==> Enabling services"
systemctl --user daemon-reload
systemctl --user enable --now piano.service
systemctl --user enable --now piano-pad.service
systemctl --user enable --now piano-display.service
sudo systemctl daemon-reload
sudo systemctl enable --now piano-web.service
sudo systemctl enable --now piano-bt.service

cat <<EOF

Done. Check the result:

  systemctl --user status piano.service piano-pad.service
  systemctl status piano-web.service
  curl -s http://127.0.0.1/api/state

Then open http://$(hostname).local/ from another machine on the LAN.

Remaining manual steps:
  * Hostname: sudo raspi-config  ->  System Options -> Hostname  ->  piano
  * Soundfont: drop a .sf2/.sf3 in /usr/share/sounds/sf3 and pick it in the panel.
  * Audio out: the panel and piano.py select the 3.5 mm (headphone) sink and
    raise the analog mixer; set it once from the panel if your card differs.
EOF
