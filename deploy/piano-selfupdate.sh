#!/usr/bin/env bash
# Piano self-update helper (runs as root via a narrow sudoers rule).
#
# Called with no arguments by piano-pad.py (SWITCH/power-on) and by the web
# panel's "Check for updates" button.  It:
#   1. re-executes itself from a temp copy and re-launches as a detached
#      systemd transient service, so restarting piano-pad mid-update
#      cannot kill the update;
#   2. fetches and fast-forwards the ~/piano-appliance git clone;
#   3. byte-compiles everything BEFORE touching the installed copies;
#   4. installs scripts, systemd units and udev rules;
#   5. restarts piano-web plus the user services (piano, pad, display).
#
# No arguments are accepted by design: the sudoers rule only allows this
# exact invocation.  Output goes to ~/.local/state/piano-update.log.
set -euo pipefail

if [[ "${1:-}" != "--child" ]]; then
  tmp="$(mktemp /tmp/piano-selfupdate.XXXXXX.sh)"
  cp "$0" "$tmp"
  chmod 755 "$tmp"
  if command -v systemd-run >/dev/null 2>&1; then
    exec systemd-run --no-block --collect \
      --unit="piano-selfupdate-$$" /bin/bash "$tmp" --child
  fi
  exec /bin/bash "$tmp" --child
fi

APP_USER="${PIANO_APP_USER:-${SUDO_USER:-}}"
if [[ -z "$APP_USER" ]]; then
  APP_USER="$(getent passwd 1000 | cut -d: -f1)"
fi
APP_USER="${APP_USER:-finn}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
APP_UID="$(id -u "$APP_USER")"
REPO="$APP_HOME/piano-appliance"
BIN_DIR="$APP_HOME/.local/bin"
USER_UNITS="$APP_HOME/.config/systemd/user"
LOG="$APP_HOME/.local/state/piano-update.log"
REPO_URL="https://github.com/Finnerdespin/piano-appliance.git"

mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
log() { echo "[$(date '+%F %T')] $*"; }

log "self-update started (user=$APP_USER, repo=$REPO)"

# Best-effort WiFi join (Enter key / panel does the same from the pad):
# use the saved NetworkManager profile when there is one, otherwise try
# an open-network connect.  A secured network without a profile/password
# simply fails here and the git fetch below will fail the same way it
# would have anyway.  Runs BEFORE the fetch so a freshly joined network
# is usable for the update.
#
# If the Pi is already online (DNS resolves), do NOT touch WiFi at all:
# rejoining can drop a working connection, and nmcli's active-SSID
# listing is unreliable from this transient unit.
WIFI_SSID="${PIANO_WIFI_SSID:-Hackernet}"
git config --global --add safe.directory "$REPO" 2>/dev/null || true
runuser -u "$APP_USER" -- git config --global --add safe.directory "$REPO" 2>/dev/null || true
if getent hosts github.com >/dev/null 2>&1; then
  log "wifi: already online; skipping $WIFI_SSID join"
elif command -v nmcli >/dev/null 2>&1; then
  ACTIVE_SSID="$(nmcli -t -f ACTIVE,SSID dev wifi 2>/dev/null | awk -F: '$1=="yes"{print $2; exit}')"
  if [[ "$ACTIVE_SSID" == "$WIFI_SSID" ]]; then
    log "wifi: already connected to $WIFI_SSID"
  elif nmcli -t -f NAME connection show 2>/dev/null | grep -Fxq "$WIFI_SSID"; then
    log "wifi: connecting to saved profile $WIFI_SSID"
    timeout 30 nmcli --wait 25 connection up id "$WIFI_SSID" || log "wifi: connect to $WIFI_SSID failed"
  else
    log "wifi: no saved profile for $WIFI_SSID; trying open connect"
    timeout 35 nmcli --wait 25 device wifi connect "$WIFI_SSID" || log "wifi: connect to $WIFI_SSID failed"
  fi
else
  log "wifi: nmcli not found; skipping $WIFI_SSID"
fi

exec 9>/run/lock/piano-selfupdate.lock
if ! flock -n 9; then
  log "another self-update is already running; exiting"
  exit 0
fi

run_app() { runuser -u "$APP_USER" -- "$@"; }

if [[ ! -d "$REPO/.git" ]]; then
  log "no clone at $REPO; cloning"
  run_app git clone --quiet "$REPO_URL" "$REPO"
fi

cd "$REPO"
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  log "ERROR: tracked files modified in $REPO; refusing to update over local edits"
  exit 1
fi

run_app git fetch --quiet origin master
LOCAL="$(git rev-parse HEAD)"
REMOTE="$(git rev-parse origin/master)"
if [[ "$LOCAL" == "$REMOTE" ]]; then
  log "already up to date ($LOCAL)"
  exit 0
fi
log "update available: $LOCAL -> $REMOTE"

run_app git pull --quiet --ff-only origin master
log "pulled $(git rev-parse --short HEAD): $(git log -1 --format=%s)"

# Compile BEFORE installing anything.
run_app python3 -m py_compile \
  piano.py piano-web.py piano-pad.py music_player.py \
  pad_config.py sayo_lights.py a49_font.py a49_display.py piano-bt.py \
  hue_piano.py
log "compile ok"

# Scripts.
install -o "$APP_USER" -g "$APP_USER" -m 755 piano.py        "$BIN_DIR/piano.py"
install -o "$APP_USER" -g "$APP_USER" -m 755 piano-web.py    "$BIN_DIR/piano-web.py"
install -o "$APP_USER" -g "$APP_USER" -m 755 piano-pad.py    "$BIN_DIR/piano-pad.py"
install -o "$APP_USER" -g "$APP_USER" -m 755 a49_display.py  "$BIN_DIR/a49_display.py"
install -o "$APP_USER" -g "$APP_USER" -m 644 music_player.py "$BIN_DIR/music_player.py"
install -o "$APP_USER" -g "$APP_USER" -m 644 pad_config.py   "$BIN_DIR/pad_config.py"
install -o "$APP_USER" -g "$APP_USER" -m 644 sayo_lights.py  "$BIN_DIR/sayo_lights.py"
install -o "$APP_USER" -g "$APP_USER" -m 644 a49_font.py     "$BIN_DIR/a49_font.py"
install -o "$APP_USER" -g "$APP_USER" -m 644 piano-bt.py     "$BIN_DIR/piano-bt.py"
install -o "$APP_USER" -g "$APP_USER" -m 755 hue_piano.py    "$BIN_DIR/hue_piano.py"

# Built phone app, served by the panel at /app/piano.apk (WiFi install).
if [[ -f android/piano.apk ]]; then
  install -d -o "$APP_USER" -g "$APP_USER" -m 755 "$APP_HOME/.local/share/piano"
  install -o "$APP_USER" -g "$APP_USER" -m 644 android/piano.apk \
    "$APP_HOME/.local/share/piano/piano.apk"
fi

# User units.
mkdir -p "$USER_UNITS"
for unit in piano piano-pad piano-display hue-piano; do
  sed -e "s#/home/finn#$APP_HOME#g" "deploy/$unit.service" \
    > "$USER_UNITS/$unit.service"
  chown "$APP_USER:$APP_USER" "$USER_UNITS/$unit.service"
done
# Zigbee2MQTT unit only exists once hue-piano-install.sh has set it up.
if [[ -d "$APP_HOME/.local/share/zigbee2mqtt" ]]; then
  sed -e "s#/home/finn#$APP_HOME#g" "deploy/zigbee2mqtt.service" \
    > "$USER_UNITS/zigbee2mqtt.service"
  chown "$APP_USER:$APP_USER" "$USER_UNITS/zigbee2mqtt.service"
fi

# System web unit + udev rules + this helper + sudoers (root-only parts).
sed -e "s#User=finn#User=$APP_USER#" \
    -e "s#Group=finn#Group=$APP_USER#" \
    -e "s#/run/user/1000#/run/user/$APP_UID#" \
    -e "s#/home/finn#$APP_HOME#g" \
    deploy/piano-web.service > /etc/systemd/system/piano-web.service
sed -e "s#/home/finn#$APP_HOME#g" \
    deploy/piano-bt.service > /etc/systemd/system/piano-bt.service
systemctl enable piano-bt.service >/dev/null 2>&1 || true

for rule in 60-sayo-numpad.rules 29-komplete-kontrol.rules; do
  sed -e "s#GROUP=\"finn\"#GROUP=\"$APP_USER\"#g" "deploy/$rule" \
    > "/etc/udev/rules.d/$rule"
done

install -m 755 deploy/piano-selfupdate.sh /usr/local/bin/piano-selfupdate
install -m 755 deploy/piano-wifi-hotspot.sh /usr/local/bin/piano-wifi-hotspot
sed -e "s#__APP_USER__#$APP_USER#g" deploy/piano-selfupdate.sudoers > /tmp/piano-selfupdate.sudoers.tmp
visudo -cf /tmp/piano-selfupdate.sudoers.tmp >/dev/null
install -m 440 /tmp/piano-selfupdate.sudoers.tmp /etc/sudoers.d/piano-selfupdate
rm -f /tmp/piano-selfupdate.sudoers.tmp

udevadm control --reload-rules || true
udevadm trigger --subsystem-match=hidraw --action=change || true
udevadm trigger --subsystem-match=input --action=change || true

systemctl daemon-reload
runuser -u "$APP_USER" -- env XDG_RUNTIME_DIR="/run/user/$APP_UID" \
  systemctl --user daemon-reload
runuser -u "$APP_USER" -- env XDG_RUNTIME_DIR="/run/user/$APP_UID" \
  systemctl --user enable piano.service piano-pad.service piano-display.service \
  >/dev/null 2>&1 || true

log "restarting services"
systemctl restart piano-web.service piano-bt.service
runuser -u "$APP_USER" -- env XDG_RUNTIME_DIR="/run/user/$APP_UID" \
  systemctl --user restart piano.service piano-pad.service piano-display.service
runuser -u "$APP_USER" -- env XDG_RUNTIME_DIR="/run/user/$APP_UID" \
  systemctl --user try-restart hue-piano.service zigbee2mqtt.service || true

chown "$APP_USER:$APP_USER" "$LOG" || true
log "self-update complete"
