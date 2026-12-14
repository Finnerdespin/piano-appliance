#!/usr/bin/env bash
# One-time setup of the offline Hue Dimmer integration on the Piano Pi.
#
# Installs: local Mosquitto broker (localhost only), Node 22 (Zigbee2MQTT
# 2.14 needs Node >= 22.2; the Pi's Node 20 is too old), Zigbee2MQTT for the
# SONOFF dongle, and enables the zigbee2mqtt + hue-piano user services.
#
# This does NOT touch the Hue Bridge, any light, or any Hue app pairing.
# Pairing the dimmer is a separate, manual step (see README "Hue Dimmer").
# Run on the Pi as the finn user, from the repo root:
#   bash deploy/hue-piano-install.sh
set -euo pipefail
if [[ $EUID -eq 0 ]]; then
  echo "Run this as the finn user, NOT with sudo (it calls sudo itself)." >&2
  exit 1
fi
cd "$(dirname "$0")/.."

APP_HOME="$HOME"
Z2M_DIR="$APP_HOME/.local/share/zigbee2mqtt"
NODE_VERSION="v22.14.0"
Z2M_VERSION="2.14.4"

echo "==> packages: mosquitto, python3-paho-mqtt, build tools"
sudo apt-get update
sudo apt-get install -y mosquitto mosquitto-clients python3-paho-mqtt build-essential python3 \
  curl git xz-utils

echo "==> mosquitto: localhost only"
echo -e "listener 1883 127.0.0.1\nallow_anonymous true" \
  | sudo tee /etc/mosquitto/conf.d/piano.conf >/dev/null
sudo systemctl enable --now mosquitto

echo "==> Node $NODE_VERSION (arm64) into ~/.local/node/current"
NODE_DIR="$APP_HOME/.local/node-$NODE_VERSION"
if [[ ! -x "$NODE_DIR/bin/node" ]]; then
  tmp="$(mktemp -d)"
  curl -fsSL "https://nodejs.org/dist/$NODE_VERSION/node-$NODE_VERSION-linux-arm64.tar.xz" \
    -o "$tmp/node.tar.xz"
  mkdir -p "$NODE_DIR"
  tar -xJf "$tmp/node.tar.xz" -C "$NODE_DIR" --strip-components=1
  rm -rf "$tmp"
fi
mkdir -p "$APP_HOME/.local/node"
ln -sfn "$NODE_DIR" "$APP_HOME/.local/node/current"
export PATH="$APP_HOME/.local/node/current/bin:$PATH"
node --version

echo "==> Zigbee2MQTT $Z2M_VERSION into $Z2M_DIR"
if [[ ! -d "$Z2M_DIR/.git" ]]; then
  mkdir -p "$(dirname "$Z2M_DIR")"
  git clone --branch "$Z2M_VERSION" --depth 1 \
    https://github.com/Koenkk/zigbee2mqtt.git "$Z2M_DIR"
fi
corepack enable
corepack prepare pnpm@11.26.0 --activate
(cd "$Z2M_DIR" && pnpm install --frozen-lockfile && pnpm run build)

SERIAL_PORT="$(ls /dev/serial/by-id/*SONOFF* 2>/dev/null | head -1 || true)"
if [[ -z "$SERIAL_PORT" ]]; then
  echo "ERROR: no SONOFF dongle found under /dev/serial/by-id/" >&2
  exit 1
fi
echo "==> dongle: $SERIAL_PORT"

mkdir -p "$Z2M_DIR/data"
if [[ ! -f "$Z2M_DIR/data/configuration.yaml" ]]; then
  cat > "$Z2M_DIR/data/configuration.yaml" <<EOF
homeassistant: false
permit_join: false
mqtt:
  base_topic: zigbee2mqtt
  server: mqtt://127.0.0.1:1883
serial:
  port: $SERIAL_PORT
  adapter: ember
frontend:
  enabled: true
  host: 127.0.0.1
  port: 8081
advanced:
  log_level: info
EOF
  echo "wrote $Z2M_DIR/data/configuration.yaml"
fi

# The serial device must be readable by the user services.
if ! id -nG | grep -qw dialout; then
  echo "adding $USER to dialout (takes effect after the units below restart)"
  sudo usermod -aG dialout "$USER"
fi

echo "==> systemd user units"
mkdir -p "$APP_HOME/.config/systemd/user"
for unit in hue-piano zigbee2mqtt; do
  sed "s#/home/finn#$APP_HOME#g" "deploy/$unit.service" \
    > "$APP_HOME/.config/systemd/user/$unit.service"
done

if [[ ! -f "$APP_HOME/.config/hue-piano/config.json" ]]; then
  mkdir -p "$APP_HOME/.config/hue-piano"
  cat > "$APP_HOME/.config/hue-piano/config.json" <<'EOF'
{
  "device": "hue_dimmer",
  "stop_music_on_off": true,
  "stop_synth_on_off": true,
  "brighter_action": "volume_up",
  "dimmer_action": "volume_down",
  "on_action": "log",
  "hue_action": "log"
}
EOF
  echo "wrote default ~/.config/hue-piano/config.json (device name is a placeholder until pairing)"
fi

install -m 755 hue_piano.py "$APP_HOME/.local/bin/hue_piano.py"

systemctl --user daemon-reload
systemctl --user enable --now zigbee2mqtt.service
systemctl --user enable --now hue-piano.service

cat <<'EOF'

Done. Next, pair the dimmer switch (physical steps, ~1 minute):
  1. Open a 120 s pairing window:
       mosquitto_pub -t zigbee2mqtt/bridge/request/permit_join \
         -m '{"value": true, "time": 120}'
     (or use the Zigbee2MQTT frontend on 127.0.0.1:8081 via an SSH tunnel)
  2. Hold the dimmer's ON button for 10 seconds, close to the Pi/dongle,
     until its light blinks green.
  3. When it appears in Zigbee2MQTT, rename it to "hue_dimmer"
     (Settings -> Devices, or edit ~/.config/hue-piano/config.json to match
     the friendly name Zigbee2MQTT assigned), then restart hue-piano:
       systemctl --user restart hue-piano.service
EOF
