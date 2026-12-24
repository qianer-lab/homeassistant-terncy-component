"""Native Home Assistant 2025.4.2 smoke tests, local fake endpoints, no radio access."""

import asyncio
import importlib.util
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "requires installed HA Core")
class NativeCoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_configure_then_follow_external_light(self):
        from homeassistant.core import HomeAssistant, callback
        from homeassistant.data_entry_flow import FlowResultType
        from homeassistant.helpers import device_registry as dr, entity_registry as er

        from custom_components.terncy.binding import BINDINGS, ENABLE, ButtonBindings
        from custom_components.terncy.config_flow import OptionsFlowHandler

        # Core, selector validation, state machine, event bus and service dispatch
        # are real. Never create an external HA connection, MQTT socket, or relay.
        hass = HomeAssistant("/nonexistent/terncy-offline-test")
        eid = "button-04"
        entry = NS(entry_id="cfg", options={ENABLE:True,"preserve":42})
        gateway = NS(unique_id="fake-hub",is_connected=True, parsed_devices={eid:object()},
                     button_led_supported=lambda e: e == eid,
                     async_get_button_led=AsyncMock(return_value=False),
                     async_set_button_led=AsyncMock(return_value=True))
        hass.data["terncy"] = {entry.entry_id:gateway}
        hass.states.async_set("light.external","off")
        calls = []

        @callback
        def light_on(call):
            calls.append(call.data["entity_id"])
            hass.states.async_set("light.external","on",context=call.context)

        hass.services.async_register("light","turn_on",light_on)
        device = NS(id="physical",config_entries={"cfg"},name="Panel",name_by_user=None)
        with (
            patch.object(dr,"async_get",return_value=NS(async_get_device=lambda **_:device)),
            patch.object(er,"async_get",return_value=NS(async_get=lambda key: NS(entity_id="light.external", id="reg1", platform="test", disabled_by=None) if key in ("reg1", "light.external") else None)),
            patch.object(OptionsFlowHandler,"config_entry",new=property(lambda _:entry)),
        ):
            flow = OptionsFlowHandler(entry)
            flow.hass = hass
            flow.handler, flow.flow_id = entry.entry_id, "test-flow"
            menu = await flow.async_step_init()
            self.assertEqual(menu["type"],FlowResultType.MENU)
            self.assertIn("button",menu["menu_options"])
            settings = await flow.async_step_settings()
            self.assertIn("mqtt_led_cert_sha256", (await flow.async_step_settings({
                **settings["data_schema"]({}), "mqtt_led_cert_sha256":"invalid",
            }))["errors"])
            select = await flow.async_step_button()
            edit = await flow.async_step_button(select["data_schema"]({"endpoint":eid}))
            submitted = edit["data_schema"]({
                "mode":"follow", "targets":["light.external"],
                "sync_led":True,"single_press":True,
            })
            for mode in ("follow", "independent"):
                denied = await flow.async_step_binding({**submitted, "mode": mode})
                self.assertEqual(denied["type"], FlowResultType.FORM)
                self.assertEqual(denied["errors"]["no_native_led_binding_confirmed"], "check_native_binding")
            factory = await flow.async_step_binding({"mode": "factory"})
            self.assertNotIn(eid, factory["data"][BINDINGS])
            submitted["no_native_led_binding_confirmed"] = True
            saved = await flow.async_step_binding(submitted)
            self.assertEqual(saved["type"],FlowResultType.CREATE_ENTRY)
            entry.options = saved["data"]
            self.assertEqual(entry.options["preserve"],42)
            self.assertIs(entry.options[BINDINGS][eid]["no_native_led_binding_confirmed"], True)
            self.assertEqual(entry.options[BINDINGS][eid]["aggregate"],"any")
            coordinator = ButtonBindings(hass,gateway,entry)
            coordinator.start()
            try:
                hass.bus.async_fire("terncy_led_button_pressed",{
                    "source":eid, "click_times":1, "device_id":"physical", "gateway_id":"fake-hub", "entry_id":"cfg",
                })
                await hass.async_block_till_done()
                await asyncio.sleep(.25)
                await hass.async_block_till_done()
                self.assertEqual(calls,[["light.external"]])
                gateway.async_set_button_led.assert_awaited_once_with(eid,True)
            finally:
                await coordinator.stop()
            hass.bus.async_fire("terncy_led_button_pressed",{
                "source":eid, "click_times":1, "device_id":"physical", "gateway_id":"fake-hub", "entry_id":"cfg",
            })
            await hass.async_block_till_done()
            self.assertEqual(len(calls),1)

    async def test_core_registry_rename_remove_and_reused_name(self):
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import entity_registry as er
        from custom_components.terncy.binding import BINDINGS, ENABLE, ButtonBindings

        hass = HomeAssistant("/nonexistent/terncy-offline-registry")
        reg = er.async_get(hass)
        # Use the full real registry/event bus; only its persistence is in-memory.
        with (patch.object(reg._store, "async_load", new=AsyncMock(return_value=None)),
              patch.object(reg, "async_schedule_save")):
            await reg.async_load()
            item = reg.async_get_or_create("light","bench","fixture-1",suggested_object_id="desk")
            hass.states.async_set("light.desk","off")
            entry=NS(entry_id="cfg", options={ENABLE:True,BINDINGS:{"ep4":{
                "mode":"follow", "gateway_id":"hub1", "no_native_led_binding_confirmed":True, "sync_led":True, "targets":["light.desk"],
                "target_registry_ids":{"light.desk":item.id},
            }}})
            gateway=NS(unique_id="hub1",is_connected=True,button_led_supported=lambda _:True,
                       async_get_button_led=AsyncMock(return_value=False),
                       async_set_button_led=AsyncMock(return_value=True))
            manager=ButtonBindings(hass,gateway,entry)
            manager.start()
            try:
                renamed=reg.async_update_entity("light.desk",new_entity_id="light.renamed")
                self.assertEqual(renamed.id,item.id)
                hass.states.async_remove("light.desk")
                hass.states.async_set("light.renamed","on")
                await hass.async_block_till_done()
                await asyncio.sleep(.16)
                gateway.async_set_button_led.assert_awaited_once_with("ep4",True)
                reg.async_remove("light.renamed")
                hass.states.async_remove("light.renamed")
                replacement=reg.async_get_or_create("light","bench","fixture-2",suggested_object_id="desk")
                self.assertNotEqual(replacement.id,item.id)
                hass.states.async_set("light.desk","on")
                await hass.async_block_till_done()
                await asyncio.sleep(.16)
                gateway.async_set_button_led.assert_awaited_once()
                self.assertIsNone(reg.async_get(item.id))
            finally:
                await manager.stop()

    async def test_reauthorization_only_reloads_changed_identity_after_retiring_old_session(self):
        from unittest.mock import Mock
        from custom_components.terncy import entry_update_listener, async_setup_entry
        from homeassistant.exceptions import ConfigEntryError

        order = []
        async def stop_bindings(): order.append("unsubscribed")
        async def stop_gateway(): order.append("old-session-stopped")
        async def reload(entry_id): order.append(("reload",entry_id))
        cfg = NS(enabled=False, config={}, cert_pin="", stop=stop_bindings)
        original = dict(identifier="alpha", username="lab", token="synthetic-A", host="192.0.2.10")
        entry = NS(entry_id="one", unique_id="alpha", data=dict(original), options={})
        gw = NS(logger=Mock(), unique_id="alpha", api=NS(username="lab",token="synthetic-A"),
                button_bindings=cfg, stop=stop_gateway, export_scenes=False, export_device_groups=True)
        hass = NS(data={"terncy":{"one":gw}}, config_entries=NS(async_reload=reload))
        entry.data["host"] = "192.0.2.33"
        await entry_update_listener(hass,entry)
        self.assertEqual(order,[])
        for field, value in (("username","replacement"),("token","synthetic-B"),("identifier","other-hub")):
            entry.data = {**original,field:value}
            await entry_update_listener(hass,entry)
            self.assertEqual(order,["unsubscribed","old-session-stopped",("reload","one")])
            order.clear()
        self.assertNotIn("synthetic",str(gw.logger.mock_calls))
        with self.assertRaises(ConfigEntryError):
            await async_setup_entry(hass,entry)  # mismatched ID, no network setup
