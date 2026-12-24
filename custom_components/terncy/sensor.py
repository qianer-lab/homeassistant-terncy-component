"""Sensor platform support for Terncy."""

import logging

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from .binding import BINDINGS, FOLLOW, resolved_targets
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .hass.entity import TerncyEntity
from .hass.entity_descriptions import TerncySensorDescription
from .utils import get_attr_value

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
):
    TerncyEntity.ADD[f"{entry.entry_id}.sensor"] = async_add_entities


class TerncySensor(TerncyEntity, SensorEntity):
    """Represents a Terncy Sensor"""

    entity_description: TerncySensorDescription

    def update_state(self, attrs):
        """Update terncy state."""
        # _LOGGER.debug("%s <= %s", self.eid, attrs)
        if (
            value := get_attr_value(attrs, self.entity_description.value_attr)
        ) is not None:
            self._attr_native_value = self.entity_description.value_fn(value)
        if self.hass:
            self.async_write_ha_state()


TerncyEntity.NEW["sensor"] = TerncySensor


class TerncyLedMode(TerncyEntity, SensorEntity):
    """Current locally authorized mode, separate from physical LED observation."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["factory", "independent", "follow"]

    @property
    def native_value(self):
        return self.gateway.button_led_mode(self.eid)

    def update_state(self, attrs):
        if self.hass:
            self.async_write_ha_state()

    async def async_added_to_hass(self):
        self.async_on_remove(self.gateway.add_led_listener(self.eid, self.update_state))


class TerncyLedTargets(TerncyLedMode):
    """Names for the actual current registry UUIDs, not stale entity IDs."""

    _attr_device_class = None
    _attr_options = None

    def _targets(self):
        if self.gateway.button_led_mode(self.eid) != FOLLOW:
            return [], 0
        cfg = self.gateway.config_entry.options.get(BINDINGS, {}).get(self.eid, {})
        targets = cfg.get("targets", [])
        ids = cfg.get("target_registry_ids", {})
        rows, missing = [], 0
        if not isinstance(targets, list) or not isinstance(ids, dict):
            return [], 1
        reg = er.async_get(self.hass)
        for target in targets[:32]:
            current = resolved_targets(self.hass, {"targets":[target], "target_registry_ids":ids})
            if not current:
                missing += 1
                continue
            item = reg.async_get(current[0])
            state = self.hass.states.get(current[0])
            name = item.name or (state.attributes.get("friendly_name") if state else None) or item.original_name or current[0]
            rows.append({"entity_id":current[0], "name":name})
        return rows, missing

    @property
    def native_value(self):
        rows, missing = self._targets()
        names = [row["name"] for row in rows]
        if missing:
            names.append(f"({missing} unresolved)")
        # HA states are limited to 255 characters; full names are in attributes.
        value = ", ".join(names) or "—"
        return value if len(value) <= 255 else value[:252] + "..."

    @property
    def extra_state_attributes(self):
        rows, missing = self._targets()
        return {"targets":rows, "unresolved_count":missing}

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._remove_target_listener = None
        @callback
        def target_changed(event):
            self.async_write_ha_state()

        @callback
        def clear_target_listener():
            if self._remove_target_listener:
                self._remove_target_listener()
                self._remove_target_listener = None

        @callback
        def registry_changed(event):
            clear_target_listener()
            rows, _ = self._targets()
            if rows:
                self._remove_target_listener = async_track_state_change_event(
                    self.hass, [row["entity_id"] for row in rows], target_changed)
            self.async_write_ha_state()

        self.async_on_remove(clear_target_listener)
        self.async_on_remove(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_changed))
        registry_changed(None)


TerncyEntity.NEW["sensor.key.button_led_mode"] = TerncyLedMode
TerncyEntity.NEW["sensor.key.button_led_targets"] = TerncyLedTargets
