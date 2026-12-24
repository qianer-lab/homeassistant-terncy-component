"""Native HA 2025.4.2 primitives smoke test; never connects to a real gateway.

Run from the repository root: python tests/compat_ha_2025_4.py
This is not a test of actual RF, relays, UI rendering, or gateway transport.
"""
import asyncio
from importlib.metadata import version
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import event, selector
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.terncy.config_flow import TerncyConfigFlow
from custom_components.terncy.switch import TerncyWallSwitch


async def smoke():
    assert version("homeassistant") == "2025.4.2"
    assert version("terncy") == "0.4.2"
    assert sys.version_info[:2] == (3, 13)
    assert issubclass(TerncyWallSwitch, SwitchEntity)
    assert callable(dr.DeviceRegistry.async_get_or_create)
    assert callable(er.EntityRegistry.async_get_or_create)
    assert callable(config_entries.ConfigEntries.async_forward_entry_setups)
    assert callable(config_entries.ConfigEntries.async_unload_platforms)
    assert callable(config_entries.ConfigEntry.async_on_unload)

    select = selector.EntitySelector(
        selector.EntitySelectorConfig(domain=["light", "switch"], multiple=True)
    )
    assert select(["light.desk", "switch.lamp"]) == ["light.desk", "switch.lamp"]
    for bad in ("light.desk", ["cover.window"]):
        try:
            select(bad)
        except vol.Invalid:
            continue
        raise AssertionError("unexpected selection accepted")
    print("PASS real HA selector: light/switch multi-select + invalid domain/scalar")

    with tempfile.TemporaryDirectory() as path:
        hass = HomeAssistant(path)
        fake = Mock(spec=config_entries.ConfigEntry)
        fake.entry_id, fake.domain, fake.options, fake.data = "bench", "terncy", {}, {}
        hass.config_entries = Mock(spec=config_entries.ConfigEntries)
        hass.config_entries.async_get_known_entry.return_value = fake
        flow = TerncyConfigFlow.async_get_options_flow(fake)
        assert isinstance(flow, config_entries.OptionsFlow)
        flow.hass, flow.handler = hass, fake.entry_id
        result = await flow.async_step_init()
        assert result["type"] in ("form", "menu"), result
        print("PASS integration options entry from HA handler:", result["type"], result["step_id"])

        transitions, clicks, calls = [], [], []
        @callback
        def changed(ev):
            transitions.append((ev.data["entity_id"], ev.data["new_state"].state))

        @callback
        def pressed(ev):
            clicks.append(ev.data["source"])

        @callback
        def switch_service(call):
            calls.append(call.data["entity_id"])

        unsub = event.async_track_state_change_event(hass, ["light.desk"], changed)
        unpress = hass.bus.async_listen("terncy_pressed", pressed)
        hass.services.async_register("switch", "turn_off", switch_service)
        hass.states.async_set("light.desk", "on")
        hass.states.async_set("light.other", "off")
        hass.bus.async_fire("terncy_pressed", {"source": "demo-port-01"})
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.lamp"}, blocking=True)
        await hass.async_block_till_done()
        assert transitions == [("light.desk", "on")], transitions
        assert clicks == ["demo-port-01"] and calls == ["switch.lamp"]
        unsub()
        unpress()
        hass.states.async_set("light.desk", "off")
        hass.bus.async_fire("terncy_pressed", {"source": "demo-port-02"})
        await hass.async_block_till_done()
        assert len(transitions) == 1 and len(clicks) == 1
        print("PASS real HA state/event/service dispatch and listener unsubscription")


if __name__ == "__main__":
    asyncio.run(smoke())
