"""Native, local-only removal of an explicitly authorized HA LED binding."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from .binding import BINDINGS, ENABLE, UNBOUND_CONFIRMED, led_mode
from .hass.entity import TerncyEntity

async def async_setup_entry(hass, entry, async_add_entities):
    TerncyEntity.ADD[f"{entry.entry_id}.button"] = async_add_entities

class TerncyLedCancel(TerncyEntity, ButtonEntity):
    @property
    def available(self):
        return self.gateway.button_led_mode(self.eid) != "factory"

    def update_state(self, attrs):
        if self.hass:
            self.async_write_ha_state()

    async def async_added_to_hass(self):
        self.async_on_remove(self.gateway.add_led_listener(self.eid, self.update_state))

    async def async_press(self):
        entry = self.gateway.config_entry
        opts = dict(entry.options)
        bindings = dict(opts.get(BINDINGS, {}))
        if (self.hass.config_entries.async_get_entry(entry.entry_id) is not entry
                or self.gateway.button_led_mode(self.eid) == "factory"
                or led_mode(bindings.get(self.eid), self.gateway.unique_id) == "factory"):
            raise HomeAssistantError("No authorized local LED binding to cancel")
        bindings.pop(self.eid)
        # Existing update listener reloads options and the coordinator rechecks
        # current options before I/O. Never send a LED/relay command here.
        self.hass.config_entries.async_update_entry(entry, options={**opts, BINDINGS:bindings})
        self.gateway._led_state_update(self.eid, self.gateway._led_state.get(self.eid))

TerncyEntity.NEW["button.key.button_led_cancel"] = TerncyLedCancel


class TerncyLedEnable(TerncyEntity, ButtonEntity):
    """The device-page action explicitly assigns a free indicator to HA."""

    @property
    def available(self):
        entry = self.gateway.config_entry
        old = entry.options.get(BINDINGS, {}).get(self.eid)
        return (entry.options.get(ENABLE) is True
                and (old is None or (isinstance(old, dict) and old.get("mode") == "factory"))
                and self.gateway.button_led_mode(self.eid) == "factory"
                and self.gateway.button_led_supported(self.eid)
                and self.gateway.button_led_available(self.eid))

    def update_state(self, attrs):
        if self.hass:
            self.async_write_ha_state()

    async def async_added_to_hass(self):
        self.async_on_remove(self.gateway.add_led_listener(self.eid, self.update_state))

    async def async_press(self):
        entry = self.gateway.config_entry
        if (not self.available
                or self.hass.config_entries.async_get_entry(entry.entry_id) is not entry):
            raise HomeAssistantError("Indicator cannot be assigned to HA")
        opts = dict(entry.options)
        bindings = dict(opts.get(BINDINGS, {}))
        bindings[self.eid] = {
            "mode":"independent", "gateway_id":self.gateway.unique_id,
            UNBOUND_CONFIRMED:True,
        }
        # This explicit device configuration action only changes HA ownership,
        # never a gateway-native binding and never a physical LED or relay.
        self.hass.config_entries.async_update_entry(entry, options={**opts, BINDINGS:bindings})
        self.gateway._led_state_update(self.eid, self.gateway._led_state.get(self.eid))


TerncyEntity.NEW["button.key.button_led_enable"] = TerncyLedEnable
