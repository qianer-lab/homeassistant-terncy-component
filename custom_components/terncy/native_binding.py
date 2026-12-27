"""Native HA automation service for an explicitly independent Terncy LED."""
from __future__ import annotations

import asyncio
from time import monotonic

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.exceptions import HomeAssistantError

from .binding import allowed_target, resolved_targets, target_state
from .const import DOMAIN

SERVICE = "native_indicator_binding"
FEEDBACK_SERVICE = "native_indicator_feedback"
SUFFIX = "_button_led"
_FEEDBACK_FIELDS = {
    vol.Required("indicator"): cv.entity_id,
    vol.Required("targets"): vol.All(cv.ensure_list, [cv.entity_id], vol.Length(min=1, max=32)),
    vol.Optional("target_registry_ids", default=dict): {str: str},
    vol.Optional("aggregate", default="any"): vol.In(("any", "all")),
    vol.Optional("invert_led", default=False): cv.boolean,
}
FEEDBACK_SCHEMA = vol.Schema(_FEEDBACK_FIELDS)
SCHEMA = vol.Schema({**_FEEDBACK_FIELDS,
    vol.Optional("press", default=False): cv.boolean,
    vol.Optional("entry_id", default=""): cv.string,
    vol.Optional("gateway_id", default=""): cv.string,
    vol.Optional("endpoint", default=""): cv.string,
    vol.Optional("device_id", default=""): cv.string,
})


def resolve_indicator(hass, entity_id):
    """Only native indicator switches, never native relay entities."""
    item = er.async_get(hass).async_get(entity_id)
    if (item is None or item.platform != DOMAIN or item.domain != "switch"
            or item.disabled_by or not item.unique_id.endswith(SUFFIX)):
        return None
    gateway = hass.data.get(DOMAIN, {}).get(item.config_entry_id)
    eid = item.unique_id[:-len(SUFFIX)]
    if gateway is None:
        return None
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, eid)})
    if device is None or device.id != item.device_id or item.config_entry_id not in device.config_entries:
        return None
    return gateway, eid, device.id


def register_native_binding_service(hass: HomeAssistant):
    if all(hass.services.has_service(DOMAIN, name) for name in (SERVICE, FEEDBACK_SERVICE)):
        return
    locks = {}
    feedback_budget = {}
    last_press = {}

    async def execute(call: ServiceCall):
        data = call.data
        feedback_only = call.service == FEEDBACK_SERVICE
        selected = resolve_indicator(hass, data["indicator"])
        if selected is None:
            raise HomeAssistantError("Select a Terncy button indicator, not a relay")
        gateway, eid, device_id = selected
        key = gateway.config_entry.entry_id, eid
        lock = locks.setdefault(key, asyncio.Lock())

        def ready():
            return (resolve_indicator(hass, data["indicator"]) == selected
                    and gateway.button_led_mode(eid) == "independent"
                    and gateway.button_led_can_write(eid)
                    and gateway.button_led_available(eid))

        async with lock:
            if not ready():
                # A staged automation cannot act while the legacy coordinator owns the LED.
                return
            targets = list(dict.fromkeys(data["targets"]))
            reg = er.async_get(hass)
            target_ids = data["target_registry_ids"]
            # Migrated assignments retain immutable registry identities. Native new
            # automations use HA's usual explicit entity selection.
            if not target_ids:
                target_ids = {t: item.id for t in targets if (item := reg.async_get(t))}
            cfg = {"targets": targets, "target_registry_ids": target_ids,
                   "aggregate": data["aggregate"]}
            current = resolved_targets(hass, cfg, feedback=feedback_only)
            if not current or not all(allowed_target(hass, t, feedback=feedback_only) for t in current):
                return
            if not feedback_only and data["press"]:
                if (data["entry_id"], data["gateway_id"], data["endpoint"], data["device_id"]) != (
                    gateway.config_entry.entry_id, gateway.unique_id, eid, device_id
                ):
                    return
                now = monotonic()
                if now - last_press.get(key, float("-inf")) < .4:
                    return
                state = target_state(hass, cfg, for_control=True)
                if state is None:
                    return
                last_press[key] = now
                for domain in ("light", "switch"):
                    current = resolved_targets(hass, cfg)
                    if not ready() or not current or target_state(hass, cfg, for_control=True) is None:
                        return
                    selected_targets = [t for t in current if t.startswith(domain + ".")]
                    if selected_targets and all(allowed_target(hass, t) for t in selected_targets):
                        await hass.services.async_call(domain, "turn_off" if state else "turn_on",
                            blocking=True, target={"entity_id": selected_targets}, context=call.context)
                return

            # The normal 30s automation refresh is only a reconciliation
            # fallback. Resolve transient lost replies promptly using a new
            # verified read, and never blindly repeat an unconfirmed write.
            for delay in (0, .4, 1.0):
                if delay:
                    await asyncio.sleep(delay)
                if not ready() or target_state(hass, cfg, feedback=feedback_only) is None:
                    return
                actual = await gateway.async_get_button_led(eid)
                desired = target_state(hass, cfg, feedback=feedback_only)
                if not ready() or desired is None:
                    return
                if actual is None:
                    continue
                desired ^= data["invert_led"]
                last, count = feedback_budget.get(key, (None, 0))
                if last != desired:
                    count = 0
                    feedback_budget[key] = (desired, count)
                if actual == desired or count >= 3:
                    return
                feedback_budget[key] = (desired, count + 1)
                if await gateway.async_set_button_led(eid, desired):
                    return

    hass.services.async_register(DOMAIN, SERVICE, execute, schema=SCHEMA)
    hass.services.async_register(DOMAIN, FEEDBACK_SERVICE, execute, schema=FEEDBACK_SCHEMA)
