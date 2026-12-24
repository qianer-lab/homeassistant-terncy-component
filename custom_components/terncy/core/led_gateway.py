"""Gateway-facing LED capability and observations (never invoke the relay setter)."""

import asyncio
import re

from ..binding import BINDINGS, ENABLE, led_mode
from .led_channel import LedChannel

READABLE = {
    "TERNCY-WS10-D4": {"01", "02", "03", "04"},
    "TERNCY-WS04-D3": {"01", "02", "03"},
}
# Other Terncy wall-switch families can qualify only through an explicit
# authenticated Attr41 boolean read. Never scan arbitrary relay/plug profiles.
def capability(model, version, profile, eid):
    m = re.fullmatch(r"[a-fA-F0-9]{16}-(\d{2})", eid)
    if profile != 2 or not m or not isinstance(model, str):
        return False, False
    if model in READABLE:
        return m[1] in READABLE[model], False
    return bool(re.fullmatch(r"TERNCY-WS[A-Z0-9-]+", model) and 1 <= int(m[1]) <= 16), False


class GatewayLed:
    def _led_init(self):
        self._led_caps = {}
        self._led_state = {}
        self._led_online = set()
        self._led_rechecks = {}
        self._led_models = {}
        self._led_proof_epoch = {}
        self._led_probes = {}
        self._led_probe_lock = asyncio.Lock()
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
        opts = self.config_entry.options
        if opts.get(ENABLE) is not True:
            return "factory"
        return led_mode(opts.get(BINDINGS, {}).get(eid), self.unique_id)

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

    def _led_revoke(self, eid):
        """Invalidate endpoint proof and all work from its earlier identity."""
        self._led_proof_epoch[eid] = self._led_proof_epoch.get(eid, 0) + 1
        if self.button_led_readable(eid):
            self._led_caps[eid] = (True, False)
        for pending in (self._led_probes, self._led_rechecks):
            if task := pending.pop(eid, None):
                task.cancel()
        self._led_state_update(eid, None)

    def _led_probe(self, eid):
        if not self.button_led_available(eid) or eid in self._led_probes:
            return
        async def probe():
            async with self._led_probe_lock:
                if not self.button_led_available(eid) or not self.button_led_readable(eid):
                    return
                generation = self._led.generation
                identity = self._led_models.get(eid)
                epoch = self._led_proof_epoch.get(eid, 0)
                model = identity[1] if identity else None
                # Known families have documented proto3 zero semantics; other
                # families require an explicit scalar before writes are offered.
                value = await self._led.read(eid, explicit_read=model not in READABLE)
                if (type(value) is bool and generation == self._led.generation
                    and self.button_led_available(eid) and self._led_models.get(eid) == identity
                    and self._led_proof_epoch.get(eid, 0) == epoch):
                    self._led_caps[eid] = (True, True)
                    if hasattr(self, "parsed_devices"):
                        self._ensure_led_entity(eid)
                    self._led_state_update(eid, value)
                    self._led_discovered()
                else:
                    self.logger.debug("Indicator capability pending: no verified Attr41 boolean for %s", eid)
        task = self.async_create_task(probe())
        self._led_probes[eid] = task
        task.add_done_callback(lambda done: self._led_probes.pop(eid, None)
            if self._led_probes.get(eid) is done else None)

    def _on_led_report(self, eid, value):
        if not self.button_led_readable(eid) or not self.button_led_available(eid):
            return False
        self._led_state_update(eid, value)
        if type(value) is bool and not self.button_led_supported(eid):
            self._led_probe(eid)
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
            for t in list(self._led_probes.values()):
                t.cancel()
            self._led_probes.clear()
        for eid in tuple(self._led_caps):
            if not up and eid in self._led_models:
                self._led_revoke(eid)
            else:
                self._led_state_update(eid, None)
            if up:
                if eid in self._led_models:
                    self._led_probe(eid)
                elif self.button_led_mode(eid) == "independent":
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

    async def async_poll_button_led(self, eid):
        """Low-frequency read-only refresh of an opted-in independent key."""
        channel = self._led
        if not channel:
            return None
        generation = channel.generation
        epoch = self._led_proof_epoch.get(eid, 0)
        identity = self._led_models.get(eid)

        # Serialize the fallback read with manual write/readback transactions.
        # Otherwise a slow, pre-write response can restore an older HA value.
        async with channel.lock:
            if (
                self._led is not channel or generation != channel.generation
                or self.config_entry.options.get("enable_mqtt_led") is not True
                or self.button_led_mode(eid) != "independent"
                or not self.button_led_available(eid)
                or not self.button_led_supported(eid)
                or not self.button_led_readable(eid)
                or self._led_proof_epoch.get(eid, 0) != epoch
                or self._led_models.get(eid) != identity
            ):
                return None
            return await channel.read(eid)

    async def async_set_button_led(self, eid, enabled):
        if (
            not self._led
            or type(enabled) is not bool
            or not self.button_led_supported(eid)
            or not self.button_led_available(eid)
            or self.button_led_mode(eid) not in ("independent", "follow")
        ):
            return False
        epoch = self._led_proof_epoch.get(eid, 0)
        identity = self._led_models.get(eid)
        mode = self.button_led_mode(eid)
        def eligible():
            return (self.button_led_available(eid) and self.button_led_supported(eid)
                and self._led_proof_epoch.get(eid, 0) == epoch
                and self._led_models.get(eid) == identity and self.button_led_mode(eid) == mode)
        return await self._led.write(eid, enabled, eligible=eligible)
