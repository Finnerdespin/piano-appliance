#!/usr/bin/env bash
# Toggle the Pi's local WiFi hotspot (no internet involved).
#
# Called with no arguments by piano-pad.py (position 23 / NumLock) and by
# the web panel, via a narrow sudoers rule (see
# deploy/piano-selfupdate.sudoers).  First press creates/starts the
# "PianoHotspot" NetworkManager connection; second press brings it down.
#
# The AP is a plain local subnet (10.42.0.1/24, no gateway, IPv6 off), so
# clients reach piano.local / 10.42.0.1 directly and nothing is routed to
# the internet through it.  SSID/password come from
# ~/.config/piano/wifi.json {"ssid": "...", "password": "..."} when
# present (password omitted/empty = open network); defaults are
# SSID "Piano", password "piano1234".
set -euo pipefail

APP_USER="${SUDO_USER:-}"
if [[ -z "$APP_USER" ]]; then
  APP_USER="$(getent passwd 1000 | cut -d: -f1)"
fi
APP_USER="${APP_USER:-finn}"
APP_HOME="$(getent passwd "$APP_USER" | cut -d: -f6)"
LOG="$APP_HOME/.local/state/piano-wifi.log"
CON_ID="PianoHotspot"
AP_ADDR="10.42.0.1/24"

mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
log() { echo "[$(date '+%F %T')] $*"; }
finish() { chown "$APP_USER:$APP_USER" "$LOG" 2>/dev/null || true; }
trap finish EXIT

SSID="Piano"
PASSWORD="piano1234"
CFG="$APP_HOME/.config/piano/wifi.json"
if [[ -f "$CFG" ]]; then
  mapfile -t _vals < <(python3 - "$CFG" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except Exception:
    data = {}
print(data.get("ssid") or "Piano")
print(data.get("password") or "")
PY
)
  SSID="${_vals[0]:-Piano}"
  PASSWORD="${_vals[1]:-}"
fi

IFACE="$(nmcli -t -f DEVICE,TYPE device status 2>/dev/null \
  | awk -F: '$2=="wifi"{print $1; exit}')"
IFACE="${IFACE:-wlan0}"

if nmcli -t -f NAME connection show --active 2>/dev/null | grep -Fxq "$CON_ID"; then
  nmcli --wait 10 connection down id "$CON_ID" || true
  log "hotspot off (was $SSID on $IFACE)"
  exit 0
fi

if ! nmcli -t -f NAME connection show 2>/dev/null | grep -Fxq "$CON_ID"; then
  ADD=(nmcli connection add type wifi ifname "$IFACE" con-name "$CON_ID"
       ssid "$SSID" mode ap ipv4.method manual ipv4.addresses "$AP_ADDR"
       ipv6.method ignore connection.autoconnect no)
  if [[ -n "$PASSWORD" ]]; then
    ADD+=(wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASSWORD")
  fi
  log "creating hotspot profile $CON_ID (ssid=$SSID iface=$IFACE)"
  "${ADD[@]}"
fi

log "starting hotspot $SSID on $IFACE at ${AP_ADDR%%/*}"
timeout 35 nmcli --wait 25 connection up id "$CON_ID"
log "hotspot on: ssid=$SSID address=${AP_ADDR%%/*}"
