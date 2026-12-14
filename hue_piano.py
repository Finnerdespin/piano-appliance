#!/usr/bin/env python3
"""Hue Dimmer Switch -> piano music stop, fully local (no Hue Bridge).

The dimmer is paired to the SONOFF dongle on this Pi via Zigbee2MQTT.
Zigbee2MQTT publishes button events on the local MQTT broker; this
daemon turns them into calls to the panel's loopback-only
``/api/hue-action`` endpoint:

- OFF press/hold stops ffplay music playback and the FluidSynth
  service (controlled stops, no process killing). It is an edge
  trigger only: music can be started again afterwards, lights or
  no lights, and ON never starts anything.
- Brighter/dimmer optionally nudge the music volume.
- ON and the Hue button are logged (configurable, never "play").

Requires ``paho-mqtt`` at runtime (``python3-paho-mqtt``); importing
this module for tests does not.
"""

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request

log = logging.getLogger("hue-piano")

CONFIG_PATH = os.environ.get(
    "HUE_PIANO_CONFIG",
    os.path.expanduser("~/.config/hue-piano/config.json"))

DEFAULT_CONFIG = {
    "mqtt_host": "127.0.0.1",
    "mqtt_port": 1883,
    "mqtt_topic_prefix": "zigbee2mqtt",
    # Zigbee2MQTT friendly name (or IEEE address) of the dimmer switch.
    "device": "hue_dimmer",
    "panel_url": "http://127.0.0.1/api/hue-action",
    "stop_music_on_off": True,
    "stop_synth_on_off": True,
    # Repeated OFF events inside this window are one press, not many.
    "debounce_s": 2.0,
    # log | volume_up | volume_down   (never starts playback)
    "on_action": "log",
    "brighter_action": "volume_up",
    "dimmer_action": "volume_down",
    "hue_action": "log",
}

_BUTTON_ACTIONS = ("on", "brighter", "dimmer", "hue")


def load_config(path=CONFIG_PATH):
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    if isinstance(data, dict):
        cfg.update(data)
    return cfg


def classify_action(payload):
    """Zigbee2MQTT dimmer payload -> "on"|"off"|"brighter"|"dimmer"|"hue"|None.

    Release events are ignored (the matching press/hold already fired).
    Falls back to a lone ``state`` of ON/OFF when no action is present.
    """
    if not isinstance(payload, dict):
        return None
    action = payload.get("action")
    if isinstance(action, str) and action.strip():
        a = action.strip().lower()
        if a.endswith("-release") or a.endswith("_release"):
            return None
        for suffix in ("-press", "_press", "-hold", "_hold"):
            if a.endswith(suffix):
                a = a[: -len(suffix)]
                break
        if a in ("off", "on", "hue"):
            return a
        if a in ("brightness_up", "brightnessup", "up"):
            return "brighter"
        if a in ("brightness_down", "brightnessdown", "down"):
            return "dimmer"
        return None
    state = payload.get("state")
    if isinstance(state, str):
        state = state.strip().upper()
        if state == "OFF":
            return "off"
        if state == "ON":
            return "on"
    return None


class HttpTransport:
    """POSTs events to the panel's loopback endpoint."""

    def __init__(self, url, timeout=10):
        self._url = url
        self._timeout = timeout

    def __call__(self, payload):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            self._url, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")


class HuePianoController:
    """Maps dimmer events to panel calls, with OFF debounce."""

    def __init__(self, config, transport, clock=time.monotonic):
        self._cfg = config
        self._transport = transport
        self._clock = clock
        self._last_off = None

    def handle_payload(self, payload, now=None):
        event = classify_action(payload)
        if event is None:
            return {"event": None, "sent": False}
        if now is None:
            now = self._clock()
        cfg = self._cfg
        if event == "off":
            debounce = float(cfg.get("debounce_s", 2.0))
            if self._last_off is not None and now - self._last_off < debounce:
                log.info("off event suppressed (debounce)")
                return {"event": "off", "sent": False, "suppressed": True}
            self._last_off = now
            panel = {
                "event": "off",
                "stop_music": bool(cfg.get("stop_music_on_off", True)),
                "stop_synth": bool(cfg.get("stop_synth_on_off", True)),
            }
            return self._send(event, panel)
        action_key = event + "_action"
        if event == "brighter":
            action_key = "brighter_action"
        wanted = str(cfg.get(action_key, "log")).lower()
        if wanted == "volume_up":
            return self._send(event, {"event": "brighter"})
        if wanted == "volume_down":
            return self._send(event, {"event": "dimmer"})
        log.info("dimmer %s press (log only)", event)
        return {"event": event, "sent": False}

    def _send(self, event, panel_payload):
        try:
            reply = self._transport(panel_payload)
            log.info("dimmer %s -> panel %s -> %s", event, panel_payload, reply)
            return {"event": event, "sent": True, "panel": reply}
        except Exception as exc:  # noqa: BLE001 - panel may be restarting
            log.warning("dimmer %s: panel call failed: %s", event, exc)
            return {"event": event, "sent": False, "error": str(exc)}


def run_mqtt(config, controller):
    import paho.mqtt.client as mqtt  # noqa: PLC0415 - runtime-only dep

    prefix = str(config.get("mqtt_topic_prefix", "zigbee2mqtt")).rstrip("/")
    device = str(config.get("device", "hue_dimmer"))
    topic = f"{prefix}/{device}"
    avail_topic = f"{topic}/availability"
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id="hue-piano")
    except (AttributeError, TypeError):
        client = mqtt.Client(client_id="hue-piano")
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def on_connect(_client, _userdata, _flags, *_args):
        _client.subscribe(topic)
        _client.subscribe(avail_topic)
        log.info("subscribed to %s", topic)

    def on_disconnect(_client, _userdata, *_args):
        log.warning("mqtt disconnected (will reconnect)")

    def on_message(_client, _userdata, msg):
        if msg.topic == avail_topic:
            log.info("dimmer availability: %s",
                     msg.payload.decode("utf-8", "replace").strip())
            return
        try:
            payload = json.loads(msg.payload.decode("utf-8") or "{}")
        except ValueError:
            log.warning("non-JSON payload on %s ignored", msg.topic)
            return
        controller.handle_payload(payload)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    host = str(config.get("mqtt_host", "127.0.0.1"))
    port = int(config.get("mqtt_port", 1883))
    log.info("connecting to mqtt %s:%s device %s", host, port, device)
    client.connect(host, port, keepalive=60)
    client.loop_forever(retry_first_connection=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=CONFIG_PATH)
    parser.add_argument(
        "--simulate", metavar="EVENT",
        help="send one synthetic event (off|on|brighter|dimmer|hue) and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    config = load_config(args.config)
    transport = HttpTransport(str(config.get("panel_url",
                                             DEFAULT_CONFIG["panel_url"])))
    controller = HuePianoController(config, transport)
    if args.simulate:
        event = args.simulate.strip().lower()
        payloads = {
            "off": {"action": "off-press"},
            "on": {"action": "on-press"},
            "brighter": {"action": "brightness_up-press"},
            "dimmer": {"action": "brightness_down-press"},
            "hue": {"action": "hue-press"},
        }
        if event not in payloads:
            parser.error("--simulate must be one of: "
                         + ", ".join(sorted(payloads)))
        result = controller.handle_payload(payloads[event])
        print(json.dumps(result))
        return 0 if result.get("sent") or not result.get("error") else 1
    run_mqtt(config, controller)
    return 0


if __name__ == "__main__":
    sys.exit(main())
