"""Local, opt-in HA button bindings. No relay/protocol operations live here."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from time import monotonic

from homeassistant.core import callback, valid_entity_id
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from .const import DOMAIN, EVENT_DATA_CLICK_TIMES, EVENT_DATA_SOURCE

_LOGGER = logging.getLogger(__name__)
ENABLE = "enable_mqtt_led"
BINDINGS = "button_led_bindings"
UNBOUND_CONFIRMED = "no_native_led_binding_confirmed"
FOLLOW = "follow"
MODES = ("factory", "independent", FOLLOW)
DOMAINS = {"light", "switch"}
RECONCILE_INTERVAL = timedelta(seconds=30)


def led_mode(cfg, gateway_id):
    """The hub does not report native LED feedback ownership; never infer it."""
    if (isinstance(cfg, dict) and cfg.get(UNBOUND_CONFIRMED) is True
            and cfg.get("gateway_id") == gateway_id
            and cfg.get("mode") in ("independent", FOLLOW)):
        return cfg["mode"]
    return "factory"


def allowed_target(hass, entity_id):
    """Validate backend as well as the picker: no Terncy relay/LED, groups or wildcard."""
    if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
        return False
    if entity_id.partition(".")[0] not in DOMAINS:
        return False
    item = er.async_get(hass).async_get(entity_id)
    state = hass.states.get(entity_id)
    return (
        state is not None
        and item is not None and item.platform not in (DOMAIN, "group")
        and not item.disabled_by
        and "entity_id" not in state.attributes
    )


def resolved_targets(hass, binding):
    """Resolve immutable registry IDs, not names that can be renamed and reused."""
    targets = binding.get("targets")
    if not isinstance(targets, list) or not targets or len(targets) > 32:
        return None
    ids = binding.get("target_registry_ids", {})
    reg = er.async_get(hass)
    result = []
    for original in targets:
        key = ids.get(original)
        item = reg.async_get(key) if isinstance(key, str) else None
        if item is None or item.id != key or item.disabled_by or item.platform in (DOMAIN, "group"):
            return None
        if item.entity_id.partition(".")[0] not in DOMAINS:
            return None
        result.append(item.entity_id)
    return result


def target_state(hass, binding, *, for_control=False):
    """Return True/False/None, never mistake missing/unknown for light OFF."""
    targets = resolved_targets(hass, binding)
    if not targets or not all(allowed_target(hass, target) for target in targets):
        return None
    values = [hass.states.get(target).state for target in targets]
    unknown = any(value not in ("on", "off") for value in values)
    if for_control and unknown:
        return None  # do not start a partial command against unavailable loads
    if binding.get("aggregate", "any") == "all":
        if "off" in values:
            return False
        return None if unknown else True
    if "on" in values:
        return True
    return None if unknown else False


class ButtonBindings:
    """An HA config-entry-owned coordinator; state changes never call target services."""

    def __init__(self, hass, gateway, entry):
        self.hass = hass
        self.gateway = gateway
        self.entry = entry
        self.entry_id = entry.entry_id
        self.enabled = entry.options.get(ENABLE) is True
        self.cert_pin = entry.options.get("mqtt_led_cert_sha256", "")
        self.config = dict(entry.options.get(BINDINGS, {}))
        self._removers = []
        self._state_remove = None
        self._by_target = {}
        self._debounce = {}
        self._tasks = set()
        self._syncing = set()
        self._dirty = set()
        self._pressing = set()
        self._last_press = {}
        self._queued_at = {}
        self._queued_source = {}
        self._last_actual = {}
        self._last_desired = {}
        self._retry_handles = {}
        self._retry_budget = {}
        self._write_budget = {}
        self._independent_poll_task = None
        self.stats = {"confirmed": 0, "read_failed": 0, "write_failed": 0,
                      "errors": 0, "conflicts_paused": 0, "last_confirmed_ms": None}
        self._stopped = False

    def start(self):
        if not self.enabled:
            return
        follow = {
            eid: cfg for eid, cfg in self.config.items()
            if led_mode(cfg, self.gateway.unique_id) == FOLLOW
        }
        clicks = any(cfg.get("single_press") is True for cfg in follow.values())
        if clicks:
            self._removers.append(self.hass.bus.async_listen(
                f"{DOMAIN}_led_button_pressed", self._pressed
            ))
        self._sync_cfg = {eid: cfg for eid, cfg in follow.items() if cfg.get("sync_led") is True}
        self._independent_cfg = tuple(
            eid for eid, cfg in self.config.items()
            if led_mode(cfg, self.gateway.unique_id) == "independent"
        )
        if self._sync_cfg or self._independent_cfg:
            self._removers.append(
                async_track_time_interval(self.hass, self._tick, RECONCILE_INTERVAL)
            )
        if self._sync_cfg:
            self._removers.extend((
                self.hass.bus.async_listen(f"{DOMAIN}_led_ready", self._gateway_ready),
                self.hass.bus.async_listen(f"{DOMAIN}_led_push", self._led_push),
                self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed),
            ))
            self._refresh_targets()
            self._reconcile(None)

    @callback
    def _refresh_targets(self):
        by_target = {}
        for eid, cfg in self._sync_cfg.items():
            for target in resolved_targets(self.hass, cfg) or []:
                by_target.setdefault(target, set()).add(eid)
        if by_target == self._by_target:
            return
        if self._state_remove:
            self._state_remove()
            self._state_remove = None
        self._by_target = by_target
        if by_target:
            self._state_remove = async_track_state_change_event(self.hass, list(by_target), self._changed)

    @callback
    def _registry_changed(self, event):
        # Only targeted names/UUIDs can change the subscriptions. Old names
        # reused by different registry records never regain control.
        data = event.data
        entity_id = data.get("entity_id")
        if data.get("old_entity_id") in self._by_target or entity_id in self._by_target:
            self._refresh_targets()
            self._reconcile(None)
            return
        item = er.async_get(self.hass).async_get(entity_id) if entity_id else None
        if item and any(item.id in cfg.get("target_registry_ids", {}).values() for cfg in self._sync_cfg.values()):
            self._refresh_targets()
            self._reconcile(None)

    @callback
    def _gateway_ready(self, event):
        if (event.data.get("entry_id") == self.entry_id
                and event.data.get("gateway_id") == self.gateway.unique_id):
            self._reconcile(None)

    @callback
    def _led_push(self, event):
        # A late physical observation may contradict a previous no-op read.
        # Never write from the push: schedule a fresh verified read, retaining
        # the same correction budget and exact HA binding ownership.
        if (event.data.get("entry_id") != self.entry_id
                or event.data.get("gateway_id") != self.gateway.unique_id):
            return
        eid = event.data.get("endpoint")
        cfg = self._sync_cfg.get(eid)
        actual = event.data.get("on")
        if cfg is None or type(actual) is not bool or not self._ready(eid):
            return
        desired = target_state(self.hass, cfg)
        if desired is not None and actual != (desired ^ (cfg.get("invert_led") is True)):
            self._schedule(eid, "push_mismatch")

    @callback
    def _changed(self, event):
        for eid in self._by_target.get(event.data.get("entity_id"), ()):
            self._schedule(eid, "state")

    @callback
    def _tick(self, now):
        self._reconcile(now)
        # Reconnect already triggers a read/probe in GatewayLed. The independent
        # timer is only a fallback for silent external changes; it never writes.
        # Bound outstanding work even when the gateway is slow or many keys
        # are configured. No queued catch-up burst after a prior poll.
        if (not self._stopped and self._independent_cfg
                and (self._independent_poll_task is None or self._independent_poll_task.done())):
            self._independent_poll_task = self._track(self._poll_independent())

    async def _poll_independent(self):
        for eid in self._independent_cfg:
            if not self._ready(eid):
                continue
            try:
                await self.gateway.async_poll_button_led(eid)
            except Exception as error:
                _LOGGER.debug("Independent indicator refresh failed (%s)", type(error).__name__)

    @callback
    def _reconcile(self, _now):
        # A periodic verified read also catches short reconnects or a changed LED
        # after startup, without writing unchanged state. No light service here.
        for eid in self._sync_cfg:
            self._schedule(eid, "reconcile")

    @callback
    def _schedule(self, eid, source="retry"):
        if retry := self._retry_handles.pop(eid, None):
            retry.cancel()
        if self._stopped:
            return
        # Record meaningful target transitions even while another read/write
        # is in-flight. A target state cycle must reset the correction budget.
        cfg = self._sync_cfg.get(eid)
        desired = target_state(self.hass, cfg) if cfg is not None else None
        if desired is not None:
            desired ^= cfg.get("invert_led") is True
            prior = self._last_desired.get(eid)
            if prior is not None and prior != desired:
                self._write_budget.pop(eid, None)
                self._retry_budget.pop(eid, None)
            self._last_desired[eid] = desired
        _LOGGER.debug("LED sync scheduled source=%s desired=%s ready=%s", source, desired, self._ready(eid))
        if source == "state" or eid not in self._queued_source:
            self._queued_source[eid] = source
        if eid in self._debounce:
            return
        self._queued_at.setdefault(eid, monotonic())
        self._debounce[eid] = self.hass.loop.call_later(.075, self._launch_sync, eid)

    @callback
    def _launch_sync(self, eid):
        self._debounce.pop(eid, None)
        if self._stopped:
            return
        if eid in self._syncing:
            self._dirty.add(eid)
            return
        self._syncing.add(eid)
        self._track(self._sync(eid, self._queued_at.pop(eid), self._queued_source.pop(eid, "retry")))

    def _track(self, coro):
        task = self.hass.async_create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _ready(self, eid):
        # Options are updated before HA finishes unloading the old coordinator.
        # During that interval revoke old behavior immediately, not on next reload.
        return (not self._stopped and self.entry.options.get(ENABLE) is True
                and self.entry.options.get(BINDINGS, {}).get(eid) == self.config.get(eid)
                and self.gateway.is_connected and self.gateway.button_led_supported(eid)
                and led_mode(self.config.get(eid), self.gateway.unique_id) != "factory")

    @callback
    def _retry_sync(self, eid, cfg):
        # A transient missing/read-raced reply must not wait for the next 30s
        # reconciliation. Retry through the ordinary verified READ path, never
        # directly replay a possibly successful write.
        desired = target_state(self.hass, cfg)
        if desired is None or not self._ready(eid) or eid in self._retry_handles:
            return
        desired ^= cfg.get("invert_led") is True
        last, count = self._retry_budget.get(eid, (None, 0))
        if last != desired:
            count = 0
        if count >= 2:
            return
        self._retry_budget[eid] = (desired, count + 1)
        self._retry_handles[eid] = self.hass.loop.call_later((.4, 1.0)[count], self._schedule, eid)

    async def _sync(self, eid, queued_at, source="retry"):
        try:
            cfg = self.config[eid]
            if not self._ready(eid) or target_state(self.hass, cfg) is None:
                _LOGGER.debug("LED sync skipped source=%s ready=%s desired=%s", source,
                              self._ready(eid), target_state(self.hass, cfg))
                return
            read_start = monotonic()
            actual = await self.gateway.async_get_button_led(eid)
            _LOGGER.debug("LED sync read source=%s actual=%s read_ms=%d queue_ms=%d", source,
                          actual, round((monotonic() - read_start) * 1000),
                          round((read_start - queued_at) * 1000))
            desired = target_state(self.hass, cfg)  # may have changed while awaiting MQTT
            if actual is None:
                self.stats["read_failed"] += 1
                _LOGGER.debug("Button indicator read unavailable; retrying verified read")
                self._retry_sync(eid, cfg)
                return
            if not self._ready(eid) or desired is None:
                return
            desired ^= cfg.get("invert_led") is True
            previous_actual = self._last_actual.get(eid)
            self._last_actual[eid] = actual
            _LOGGER.debug("LED sync decision source=%s desired=%s actual=%s", source, desired, actual)
            # Follow is authoritative on HA target transitions, never on LED push.
            # Avoid fighting another controller forever: at most three corrective
            # writes for an unchanged requested state. A changed HA state or an
            # explicit reload starts a fresh budget; simple availability does not.
            last, count = self._write_budget.get(eid, (None, 0))
            if last != desired:
                count = 0
                self._write_budget[eid] = (desired, 0)
            if actual != desired:
                if count >= 3:
                    if count == 3:
                        self.stats["conflicts_paused"] += 1
                        self._write_budget[eid] = (desired, 4)
                        _LOGGER.warning("Indicator correction paused after repeated disagreement; change target or reload")
                    return
                self._write_budget[eid] = (desired, count + 1)
                # True means MQTT ACK plus a matching independent readback.
                if await self.gateway.async_set_button_led(eid, desired) is True:
                    elapsed_ms = round((monotonic() - queued_at) * 1000)
                    self._last_actual[eid] = desired
                    self.stats["confirmed"] += 1
                    self._retry_budget.pop(eid, None)
                    self.stats["last_confirmed_ms"] = elapsed_ms
                    _LOGGER.debug("Button LED confirmed after %d ms (queue, write and verification)", elapsed_ms)
                else:
                    self.stats["write_failed"] += 1
                    _LOGGER.debug("Button LED not confirmed; retry will read first")
                    self._retry_sync(eid, cfg)
            else:
                self._retry_budget.pop(eid, None)
                # A transition immediately after a contrary confirmed state
                # can see a stale matching read. Verify once more without a
                # write or changing the periodic reconciliation interval.
                if source == "state" and previous_actual is not None and previous_actual != desired:
                    self._retry_sync(eid, cfg)
        except Exception as error:  # no immediate replay after uncertain writes
            self.stats["errors"] += 1
            _LOGGER.warning("Indicator reconciliation failed (%s)", type(error).__name__)
        finally:
            self._syncing.discard(eid)
            if eid in self._dirty:
                self._dirty.remove(eid)
                self._schedule(eid, "dirty")

    @callback
    def _pressed(self, event):
        eid = event.data.get(EVENT_DATA_SOURCE)
        if (not isinstance(eid, str) or eid not in self.config
                or event.data.get("entry_id") != self.entry_id
                or event.data.get("gateway_id") != self.gateway.unique_id):
            return
        cfg = self.config[eid]
        times = event.data.get(EVENT_DATA_CLICK_TIMES)
        if (
            not isinstance(cfg, dict) or cfg.get("mode") != FOLLOW
            or cfg.get("single_press") is not True or type(times) is not int or times != 1
            or eid in self._pressing or not self._ready(eid)
        ):
            return
        device = dr.async_get(self.hass).async_get_device(identifiers={(DOMAIN, eid)})
        if (
            device is None or self.entry_id not in device.config_entries
            or device.id != event.data.get("device_id")
        ):
            return
        now = monotonic()
        if now - self._last_press.get(eid, float("-inf")) < .4:
            return
        self._last_press[eid] = now
        self._pressing.add(eid)
        self._track(self._act(eid, event.context))

    async def _act(self, eid, context):
        try:
            cfg = self.config[eid]
            state = target_state(self.hass, cfg, for_control=True)
            if state is None or not self._ready(eid):
                return
            # Set an explicit end state rather than individually toggling mixed targets.
            for domain in ("light", "switch"):
                current = resolved_targets(self.hass, cfg)
                if not current or target_state(self.hass, cfg, for_control=True) is None:
                    return
                targets = [t for t in current if t.partition(".")[0] == domain]
                if targets and self._ready(eid) and all(allowed_target(self.hass, t) for t in targets):
                    await self.hass.services.async_call(
                        domain, "turn_off" if state else "turn_on", blocking=True,
                        target={"entity_id": targets}, context=context,
                    )
        except Exception as error:
            _LOGGER.warning("Selected target service failed (%s); not retrying", type(error).__name__)
        finally:
            self._pressing.discard(eid)

    async def stop(self):
        self._stopped = True
        if self._state_remove:
            self._state_remove()
            self._state_remove = None
        for remove in self._removers:
            remove()
        for handle in self._debounce.values():
            handle.cancel()
        self._debounce.clear()
        for handle in self._retry_handles.values():
            handle.cancel()
        self._retry_handles.clear()
        self._retry_budget.clear()
        self._queued_at.clear()
        self._queued_source.clear()
        self._last_actual.clear()
        self._last_desired.clear()
        self._removers.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
