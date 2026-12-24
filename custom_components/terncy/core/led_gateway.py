"""Gateway-facing LED capability and observations (never invoke the relay setter)."""

import asyncio
import re

from .led_channel import LedChannel

READABLE = {
    "TERNCY-WS10-D4": {"01", "02", "03", "04"},
    "TERNCY-WS04-D3": {"01", "02", "03"},
}
WRITABLE = {("TERNCY-WS10-D4", "10", "04")}


def capability(model, version, profile, eid):
    m = re.fullmatch(r"[a-fA-F0-9]{16}-(\d{2})", eid)
    if profile != 2 or not m or m[1] not in READABLE.get(model, ()):
        return False, False
    return True, (model, str(version), m[1]) in WRITABLE


class GatewayLed:
    def _led_init(self):
        self._led_caps = {}
        self._led_state = {}
        self._led_online = set()
        self._led_rechecks = {}
        self._led_up = False
        self._led = None
        if self.config_entry.options.get("enable_mqtt_led") is True:
            self._led = LedChannel(
                self.api,
                self.config_entry.options.get("mqtt_led_cert_sha256", ""),
                self._on_led_report,
                self._on_led_ready,
                self.async_create_background_task,
            )

    def button_led_readable(self, eid):
        return self._led_caps.get(eid, (False, False))[0]

    def button_led_supported(self, eid):
        return self._led_caps.get(eid, (False, False))[1]

    def button_led_mode(self, eid):
        cfg = self.config_entry.options.get("button_led_bindings", {}).get(eid, {})
        return (
            cfg.get("mode", "factory")
            if cfg.get("gateway_id") == self.unique_id
            else "factory"
        )

    def button_led_available(self, eid):
        return (
            self._led_up
            and self.is_connected
            and eid in self._led_online
            and not self._stopped
        )

    def _led_discovered(self):
        self.hass.bus.async_fire(
            "terncy_led_ready",
            {"gateway_id": self.unique_id, "entry_id": self.config_entry.entry_id},
        )

    def _led_state_update(self, eid, v):
        self._led_state[eid] = v
        self.update_listeners(eid, [{"attr": "terncyButtonLed", "value": v}])

    def _on_led_report(self, eid, value):
        if not self.button_led_readable(eid) or not self.button_led_available(eid):
            return False
        self._led_state_update(eid, value)
        if value is None and self.button_led_mode(eid) in ("independent", "follow"):
            if eid not in self._led_rechecks:

                async def recheck():
                    # Deferring also ensures the reader never awaits its own RPC.
                    await asyncio.sleep(0)
                    for _ in range(2):
                        if self._led_state.get(
                            eid
                        ) is not None or not self.button_led_available(eid):
                            break
                        if await self.async_get_button_led(eid) is not None:
                            break

                t = self.async_create_task(recheck())
                self._led_rechecks[eid] = t
                t.add_done_callback(
                    lambda done: self._led_rechecks.pop(eid, None)
                    if self._led_rechecks.get(eid) is done
                    else None
                )
        return True

    def _on_led_ready(self, up):
        if up and self._led.endpoint:
            # Future legacy-channel reconnect can use the identity-verified route.
            # Do not interrupt an existing connected JSON channel.
            self.api.ip, self.api.port = self._led.endpoint
        self._led_up = up
        if not up:
            for t in list(self._led_rechecks.values()):
                t.cancel()
            self._led_rechecks.clear()
        for eid in tuple(self._led_caps):
            self._led_state_update(eid, None)
            if up and self.button_led_mode(eid) == "independent":
                self.async_create_task(self.async_get_button_led(eid))
        if up:
            self._led_discovered()

    async def async_get_button_led(self, eid):
        if (
            not self._led
            or not self.button_led_available(eid)
            or not self.button_led_readable(eid)
        ):
            return None
        return await self._led.read(eid)

    async def async_set_button_led(self, eid, enabled):
        if (
            not self._led
            or type(enabled) is not bool
            or not self.button_led_supported(eid)
            or not self.button_led_available(eid)
            or self.button_led_mode(eid) not in ("independent", "follow")
        ):
            return False
        return await self._led.write(eid, enabled)
