"""Binary sensor platform support for Terncy."""

import logging

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .hass.entity import TerncyEntity
from .hass.entity_descriptions import TerncyBinarySensorDescription
from .types import AttrValue
from .utils import get_attr_value

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
):
    TerncyEntity.ADD[f"{entry.entry_id}.binary_sensor"] = async_add_entities


class TerncyBinarySensor(TerncyEntity, BinarySensorEntity):
    """Represents a Terncy Binary Sensor."""

    entity_description: TerncyBinarySensorDescription

    def update_state(self, attrs: list[AttrValue]):
        """Update terncy state."""
        # _LOGGER.debug("%s <= %s", self.eid, attrs)
        if (
            value := get_attr_value(attrs, self.entity_description.value_attr)
        ) is not None:
            self._attr_is_on = self.entity_description.value_map.get(value)
            if self.hass:
                self.async_write_ha_state()


TerncyEntity.NEW["binary_sensor"] = TerncyBinarySensor


class TerncyLedStatus(TerncyEntity, BinarySensorEntity):
    """Read-only actual indicator; no desired-state synthesis or relay listener."""

    _attr_is_on = None
    _attr_should_poll = True

    async def async_update(self):
        # Independent mode already has the existing coordinator's 30s refresh.
        # Factory/follow may otherwise miss external updates with no push.
        if self.gateway.button_led_mode(self.eid) != "independent":
            await self.gateway.async_poll_button_led(self.eid, status_only=True)

    @property
    def available(self):
        return (self.gateway.button_led_available(self.eid)
                and self.gateway.button_led_supported(self.eid)
                and type(self._attr_is_on) is bool)

    def update_state(self, attrs):
        for item in attrs:
            if item.get("attr") == "terncyButtonLed":
                value = item.get("value")
                self._attr_is_on = value if type(value) is bool else None
                if self.hass:
                    self.async_write_ha_state()

    async def async_added_to_hass(self):
        self.async_on_remove(self.gateway.add_led_listener(self.eid, self.update_state))
        self.update_state([{"attr":"terncyButtonLed", "value":self.gateway._led_state.get(self.eid)}])


TerncyEntity.NEW["binary_sensor.key.button_led_status"] = TerncyLedStatus
