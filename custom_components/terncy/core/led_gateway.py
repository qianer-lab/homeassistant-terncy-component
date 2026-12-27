"""Gateway-facing LED capability and observations (never invoke the relay setter)."""

import asyncio
import re
from types import SimpleNamespace

from ..binding import BINDINGS, ENABLE, led_mode
from .led_channel import LedChannel
from .led_proof import LedProofs

PROBE_RETRY = (10, 20, 40, 80, 120)

READABLE = {
    # WS04-D2: exact two-key family. The identified live key reads 1
    # while dark keys elide proto3 zero. A fresh correlated typed success
    # is still mandatory for each endpoint; no response/error is not proof.
    "TERNCY-WS04-D2": {"01", "02"},
    "TERNCY-WS10-D4": {"01", "02", "03", "04"},
    "TERNCY-WS04-D3": {"01", "02", "03"},
}
# Preserve existing write eligibility exactly; new switch/button categories
# are read-only discovery candidates until separately validated on real hardware.
def _legacy_candidate(model, profile, endpoint):
    if profile != 2:
        return False
    if model in READABLE:
        return endpoint in READABLE[model]
    return bool(re.fullmatch(r"TERNCY-WS[A-Z0-9-]+", model) and 1 <= int(endpoint) <= 16)


def capability(model, version, profile, eid):
    m = re.fullmatch(r"[a-fA-F0-9]{16}-(\d{2})", eid)
    if not m or not isinstance(model, str) or not 1 <= int(m[1]) <= 16:
        return False, False
    # BS01-G3 was read on all three physical endpoints without an explicit
    # indicator value. The owner opted out of further Attr41 probing;
    # native button discovery and event handling remain independent.
    if model == "TERNCY-BS01-G3":
        return False, False
    if _legacy_candidate(model, profile, m[1]):
        return True, False
    if model in READABLE:
        return False, False
    # Use only real discovered switch/button services, not synthetic EIDs.
    # Profile 6 is explicitly the Terncy button profile; profile 2/4
    # are admitted for wall/wireless-switch model families only.
    vendor = bool(re.fullmatch(r"TERNCY-[A-Z0-9-]{1,48}", model))
    family = bool(re.fullmatch(r"TERNCY-(?:WS|BS)[A-Z0-9-]{1,48}", model))
    return vendor and (profile == 6 or (profile in (2, 4) and family)), False


class GatewayLed:
    def _led_init(self):
        self._led_caps = {}
        self._led_probe_only = set()
        self._led_state = {}
        self._led_listeners = {}
        self._led_entities = {}
        self._led_online = set()
        self._led_rechecks = {}
        self._led_uncertain = set()
        self._led_models = {}
        self._led_proof_epoch = {}
        self._led_probes = {}
        self._led_probe_retry = {}
        self._led_probe_failures = {}
        self._led_proofs = LedProofs(self.unique_id, self.config_entry.options.get("mqtt_led_cert_sha256", ""))
        self._led_up = False
        self._led = None
        if self.config_entry.options.get(ENABLE) is True:
            self._led_safe(self._led_create)

    def _led_safe(self, function, *args):
        """LED failures must never abort the native SDK event/registry path."""
        try:
            return function(*args)
        except Exception as exc:
            self.logger.warning("LED side channel ignored failure (%s)", type(exc).__name__)

    def _led_create(self):
        # Snapshot identity and credentials, not the SDK transport or route.
        credentials = SimpleNamespace(dev_id=self.api.dev_id,
            username=self.api.username, token=self.api.token)
        self._led = LedChannel(
            credentials, self.config_entry.options.get("mqtt_led_cert_sha256", ""),
            self._on_led_report, self._on_led_ready, self.async_create_background_task,
        )

    async def _led_load_proofs(self):
        if self._led is None:
            return
        try:
            await self._led_proofs.load(self.hass, self.config_entry.entry_id)
        except Exception as exc:
            self.logger.warning("LED capability history unavailable (%s)", type(exc).__name__)

    def _led_explicit_read(self, eid):
        identity = self._led_models.get(eid)
        # Keep the original table for validated families. Unknown families
        # require an explicit read unless this exact identity proved it before.
        # No identity only occurs in legacy fixture/status paths; never grants
        # new capability because discovery probes always require identity.
        return bool(identity and identity[1] not in READABLE
                    and not self._led_proofs.proved(eid, identity))

    def _led_connected(self):
        if self._led and self.config_entry.options.get(ENABLE) is True:
            self._led.route(self.unique_id, self.api.ip, self.api.port)

    def _led_disconnected(self):
        self._led_online.clear()
        if self._led:
            self._led.pause()

    async def _led_stop_safe(self):
        if self._led:
            try:
                await self._led.stop()
            except Exception as exc:
                self.logger.warning("LED stop ignored failure (%s)", type(exc).__name__)
        try:
            await self._led_proofs.flush()
        except Exception as exc:
            self.logger.warning("LED capability history save unavailable (%s)", type(exc).__name__)

    def _led_pressed(self, eid, device_id):
        if self._led and self.button_led_can_write(eid):
            self.hass.bus.async_fire("terncy_led_button_pressed", {
                "entry_id": self.config_entry.entry_id, "gateway_id": self.unique_id,
                "source": eid, "click_times": 1, "device_id": device_id,
            })

    def _led_offline(self, eid):
        self._led_online.discard(eid)
        if self.button_led_readable(eid):
            self._led_revoke(eid)

    def _led_forget(self, eid):
        self._led_offline(eid)
        self._led_proofs.forget(eid)
        self._led_caps.pop(eid, None)
        self._led_probe_only.discard(eid)
        self._led_models.pop(eid, None)
        self._led_state.pop(eid, None)
        self._led_entities.pop(eid, None)
        self._led_listeners.pop(eid, None)

    def _led_device_seen(self, model, device_data, svc, online):
        if not self._led:
            return
        eid = svc["id"]
        caps = capability(model, device_data.get("version"), svc.get("profile"), eid)
        previously_online = eid in self._led_online
        version = device_data.get("version")
        identity = (device_data["id"], model, str(version) if type(version) in (int, str) else None)
        probe_only = caps[0] and not _legacy_candidate(model, svc.get("profile"), eid[-2:])
        role_changed = eid in self._led_models and probe_only != (eid in self._led_probe_only)
        if role_changed:
            self._led_proofs.forget(eid)
        if probe_only:
            self._led_probe_only.add(eid)
        else:
            self._led_probe_only.discard(eid)
        self._led_proofs.forget_changed(eid, identity if caps[0] else None)
        changed = (role_changed or not previously_online or self._led_models.get(eid) != identity
                   or not self.button_led_readable(eid))
        if self.button_led_readable(eid) and (changed or not online or not caps[0]):
            self._led_revoke(eid)
        if caps[0]:
            if changed:
                self._led_caps[eid] = caps
            self._led_models[eid] = identity
        else:
            self._led_caps.pop(eid, None)
            self._led_models.pop(eid, None)
        if caps[0] and online:
            self._led_online.add(eid)
        else:
            self._led_online.discard(eid)
        if caps[0] and online and self._led_up and (changed or not self.button_led_supported(eid)):
            self._led_probe(eid)

    def button_led_readable(self, eid):
        return self._led_caps.get(eid, (False, False))[0]

    def button_led_supported(self, eid):
        return self._led_caps.get(eid, (False, False))[1]

    def button_led_can_write(self, eid):
        return self.button_led_supported(eid) and eid not in self._led_probe_only

    def button_led_mode(self, eid):
        if eid in self._led_probe_only:
            return "factory"
        opts = self.config_entry.options
        if opts.get(ENABLE) is not True:
            return "factory"
        return led_mode(opts.get(BINDINGS, {}).get(eid), self.unique_id)

    def button_led_historical(self, eid):
        """Prior explicit protocol proof, not current availability."""
        return self._led_proofs.proved(eid, self._led_models.get(eid))

    def button_led_online(self, eid):
        """Physical availability in the native gateway snapshot, not MQTT proof."""
        return self.is_connected and eid in self._led_online and not self._stopped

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

    def add_led_listener(self, eid, listener):
        self._led_listeners.setdefault(eid, set()).add(listener)
        return lambda: self._led_listeners.get(eid, set()).discard(listener)

    def _led_state_update(self, eid, v):
        self._led_state[eid] = v
        for listener in tuple(self._led_listeners.get(eid, ())):
            self._led_safe(listener, [{"attr": "terncyButtonLed", "value": v}])

    def _led_revoke(self, eid):
        """Invalidate endpoint proof and all work from its earlier identity."""
        self._led_proof_epoch[eid] = self._led_proof_epoch.get(eid, 0) + 1
        if self.button_led_readable(eid):
            self._led_caps[eid] = (True, False)
        for pending in (self._led_probes, self._led_rechecks):
            if task := pending.pop(eid, None):
                task.cancel()
        if handle := self._led_probe_retry.pop(eid, None):
            handle.cancel()
        self._led_probe_failures.pop(eid, None)
        self._led_uncertain.discard(eid)
        self._led_state_update(eid, None)

    def _led_probe(self, eid, *, retry=False, urgent=False):
        if not self.button_led_available(eid) or eid in self._led_probes:
            return
        if handle := self._led_probe_retry.get(eid):
            if not urgent:
                return
            self._led_probe_retry.pop(eid, None)
            handle.cancel()

        async def probe():
            generation = self._led.generation
            identity = self._led_models.get(eid)
            epoch = self._led_proof_epoch.get(eid, 0)

            def eligible():
                return (self.button_led_available(eid) and self.button_led_readable(eid)
                        and generation == self._led.generation
                        and self._led_models.get(eid) == identity
                        and self._led_proof_epoch.get(eid, 0) == epoch)

            # A discovery snapshot can contain dozens of endpoints. Defer the
            # first unassigned/unproven key briefly to let configured or
            # previously verified keys take the first available slots.
            if (not retry and self.button_led_mode(eid) == "factory"
                    and not self._led_proofs.proved(eid, identity)):
                await asyncio.sleep(.15)
            # Probe and status reads share the bounded background slots, not
            # the global write lock. Failed keys release their slot between
            # attempts so one unresponsive endpoint cannot monopolize them.
            for delay in ((0,) if retry else (0, .2, .6)):
                if delay:
                    await asyncio.sleep(delay)
                if not eligible():
                    return
                async with self._led.poll_slots, self._led.endpoint_lock(eid):
                    if not eligible():
                        return
                    explicit = identity is None or self._led_explicit_read(eid)
                    # A new session needs a live typed read even with history.
                    value = await self._led.read(eid, explicit_read=explicit, timeout=2,
                        diagnostic_model=identity[1] if identity else None)
                if type(value) is bool and eligible():
                    if explicit:
                        self._led_proofs.remember_explicit(eid, identity)
                    self._led_probe_failures.pop(eid, None)
                    self._led_caps[eid] = (True, True)
                    if hasattr(self, "parsed_devices"):
                        self._ensure_led_entity(eid)
                    self._led_state_update(eid, value)
                    self._led_discovered()
                    return
            if eligible():
                count = self._led_probe_failures.get(eid, 0)
                self._led_probe_failures[eid] = min(count + 1, len(PROBE_RETRY) - 1)

                def later():
                    self._led_probe_retry.pop(eid, None)
                    if eligible() and not self.button_led_supported(eid):
                        self._led_probe(eid, retry=True)

                self._led_probe_retry[eid] = asyncio.get_running_loop().call_later(
                    PROBE_RETRY[count], later)
                self.logger.debug("Indicator capability pending; scheduled bounded read retry")
        task = self.async_create_task(probe())
        self._led_probes[eid] = task
        task.add_done_callback(lambda done: self._led_probes.pop(eid, None)
            if self._led_probes.get(eid) is done else None)

    def _on_led_report(self, eid, value):
        if not self.button_led_readable(eid) or not self.button_led_available(eid):
            return False
        if type(value) is bool:
            self._led_uncertain.discard(eid)
            self._led_state_update(eid, value)
            if not self.button_led_supported(eid):
                self._led_probe(eid, urgent=True)
            return True

        # An omitted Attr41 value is not an offline notification. Keep the
        # last verified value briefly while an independent read resolves it;
        # if both reads fail, report unknown/unavailable instead of guessing.
        self._led_uncertain.add(eid)
        if not (self.button_led_supported(eid) or self.button_led_mode(eid) in ("independent", "follow")):
            self._led_state_update(eid, None)
            return True
        if eid not in self._led_rechecks:
            generation = self._led.generation
            epoch = self._led_proof_epoch.get(eid, 0)

            def eligible():
                return (eid in self._led_uncertain and self.button_led_available(eid)
                        and self._led.generation == generation
                        and self._led_proof_epoch.get(eid, 0) == epoch)

            async def recheck():
                await asyncio.sleep(0)  # never await the reader's own RPC
                for _ in range(2):
                    if not eligible():
                        return
                    if await self.async_get_button_led(eid, timeout=2) is not None:
                        return
                if eligible():
                    self._led_state_update(eid, None)

            t = self.async_create_task(recheck())
            self._led_rechecks[eid] = t
            t.add_done_callback(lambda done: self._led_rechecks.pop(eid, None)
                if self._led_rechecks.get(eid) is done else None)
        return True

    def _on_led_ready(self, up):
        self._led_up = up
        if not up:
            self._led_uncertain.clear()
            for handle in self._led_probe_retry.values():
                handle.cancel()
            self._led_probe_retry.clear()
            self._led_probe_failures.clear()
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

    async def async_get_button_led(self, eid, *, timeout=None):
        channel = self._led
        if not channel or not self.button_led_available(eid) or not self.button_led_readable(eid):
            return None
        generation = channel.generation
        epoch = self._led_proof_epoch.get(eid, 0)
        async with channel.endpoint_lock(eid):
            if (channel is not self._led or generation != channel.generation
                    or self._led_proof_epoch.get(eid, 0) != epoch
                    or not self.button_led_available(eid) or not self.button_led_readable(eid)):
                return None
            identity = self._led_models.get(eid)
            return await channel.read(eid, explicit_read=self._led_explicit_read(eid), timeout=timeout,
                diagnostic_model=identity[1] if identity else None)

    async def async_poll_button_led(self, eid, *, status_only=False):
        """Read-only refresh; status observation is never write authority."""
        channel = self._led
        if not channel:
            return None
        generation = channel.generation
        epoch = self._led_proof_epoch.get(eid, 0)
        identity = self._led_models.get(eid)
        mode = self.button_led_mode(eid)

        # Background reads are bounded and ordered per physical endpoint.
        # They must not occupy the global write queue or delay another LED.
        async with channel.poll_slots, channel.endpoint_lock(eid):
            if (
                self._led is not channel or generation != channel.generation
                or self.config_entry.options.get("enable_mqtt_led") is not True
                or self.button_led_mode(eid) != mode
                or (mode not in ("factory", "follow") if status_only else mode != "independent")
                or not self.button_led_available(eid)
                or not self.button_led_supported(eid)
                or not self.button_led_readable(eid)
                or self._led_proof_epoch.get(eid, 0) != epoch
                or self._led_models.get(eid) != identity
            ):
                return None
            return await channel.read(eid, explicit_read=self._led_explicit_read(eid), timeout=2,
                diagnostic_model=identity[1] if identity else None)

    async def async_set_button_led(self, eid, enabled):
        if (
            not self._led
            or type(enabled) is not bool
            or not self.button_led_can_write(eid)
            or not self.button_led_available(eid)
            or self.button_led_mode(eid) not in ("independent", "follow")
        ):
            return False
        epoch = self._led_proof_epoch.get(eid, 0)
        identity = self._led_models.get(eid)
        mode = self.button_led_mode(eid)
        def eligible():
            return (self.button_led_available(eid) and self.button_led_can_write(eid)
                and self._led_proof_epoch.get(eid, 0) == epoch
                and self._led_models.get(eid) == identity and self.button_led_mode(eid) == mode)
        return await self._led.write(eid, enabled, eligible=eligible)
