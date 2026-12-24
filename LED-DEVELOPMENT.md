# Native button indicator: MQTT side channel (development)

Based on official Terncy 1.0.60. The companion options/binding change is required to enable this feature; default operation and relay entity IDs are unchanged. No separate MQTT broker or duplicate credentials.

- Write gate: **TERNCY-WS10-D4, firmware 10, profile 2, endpoint 04**. Other model/firmware/profile combinations do not inherit this permission. WS04-D3 has only read evidence. Eligible endpoints of these two models can be queried, but a successful response is not proof of LED illumination or relay isolation.
- A new `<eid>_button_led` switch is created for independent mode only. The device-owned ID and user-selected per-endpoint mode must match. Follow mode uses a separate, gateway-scoped event; factory mode does not write.
- Authenticated gateway-issued result #64 must succeed and a distinct #41/#42 read must match before a write returns success. This is an independent *gateway property* read, not measurement at the switch. No ACK, event, or MQTT PUBACK alone is enough.
- An attr-41 push without a value is unknown, never implicitly off. Recheck the property; do not change a relay, guess the value, or replay an unconfirmed write.
- Existing ConfigEntry credentials are used only after TLS server identity verification. The default validates the system CA and the stable gateway name `<hub-id>.local`. For self-signed local hubs use the exact certificate SHA-256 fingerprint independently confirmed by the owner. No silent trust-on-first-use. Do not record or share a token.
- Discovery uses the existing gateway ID (not IP) and DNS-SD address/port. An IP change invalidates the old MQTT connection and its in-flight RPCs. The new route must pass TLS, MQTT CONNACK and topic SUBACK before becoming ready. The legacy JSON connection is not interrupted merely because the LED channel changes address.
- Event names: `terncy_led_ready` with `entry_id` and `gateway_id`; `terncy_led_button_pressed` adds `source`, `click_times` and HA `device_id`. The original `terncy_pressed` event is unchanged.
- On the exact HA 2025.4.2 + terncy 0.4.1 environment, run `python -m unittest discover -s tests -p test_mqtt_led.py -v`. TLS, WebSockets and MQTT run on loopback with temporary certificates; no private network access or live actuation.
- Protocol attribution: [lifetimr reference](https://github.com/lifetimr/homeassistant-terncy-component/tree/9559dd1bde6df4181d4ca2dbb339cab810d8467e), MIT; see `custom_components/terncy/LICENSE`. This module deals only with indicator attr 41, not the dial-angle feature.
