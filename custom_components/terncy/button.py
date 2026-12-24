"""Native, local-only removal of an explicitly authorized HA LED binding."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from .binding import BINDINGS, led_mode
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
