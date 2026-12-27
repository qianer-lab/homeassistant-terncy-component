"""Real HA switch component/entity and device registry + TLS MQTT loopback."""
import asyncio
import datetime
import logging
import tempfile
import unittest
from types import MappingProxyType
from unittest.mock import patch

from aiohttp import web
from homeassistant.components import switch, button
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from custom_components.terncy import switch as terncy_switch, event as terncy_event
from custom_components.terncy import binary_sensor as terncy_binary_sensor, sensor as terncy_sensor, button as terncy_button
from custom_components.terncy.core.gateway import TerncyGateway
from custom_components.terncy.binding import ButtonBindings
from custom_components.terncy.hass.entity import TerncyEntity
from test_mqtt_led import Broker, EID, HUB, USER, make_cert


class NativeLedServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_dynamic_native_switch_registry_and_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            hass.config_entries = ConfigEntries(hass, {})
            registry = er.async_get(hass)
            devices = dr.async_get(hass)
            await registry.async_load()
            await devices.async_load()
            ctx, pin = make_cert(directory)
            broker = Broker()
            key1, key2, key3, key4 = [EID[:-2] + f"{n:02}" for n in range(1,5)]
            broker.registers.update({key:0 for key in (key1,key2,key3,key4)})
            target = registry.async_get_or_create("light","fixture","led-ui-target",suggested_object_id="led_ui_target")
            hass.states.async_set(target.entity_id,"off",{"friendly_name":"Fixture target"})
            independent = {k:{"gateway_id":HUB,"mode":"independent","no_native_led_binding_confirmed":True} for k in (key1,key2)}
            follow = {"gateway_id":HUB,"mode":"follow","no_native_led_binding_confirmed":True,
                "targets":[target.entity_id],"target_registry_ids":{target.entity_id:target.id},"sync_led":False,"single_press":True}

            app = web.Application()
            app.router.add_get("/ws/mqtt", broker.handler)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx).start()
            port = runner.addresses[0][1]
            entry = ConfigEntry(
                domain="terncy", entry_id="native-led", unique_id=HUB,
                title="Loopback gateway", source="user", version=1, minor_version=1,
                state=ConfigEntryState.LOADED,
                data={"host":"127.0.0.1", "port":port, "identifier":HUB,
                      "username":USER, "token":"synthetic"},
                options={"enable_mqtt_led":True, "mqtt_led_cert_sha256":pin,
                         "button_led_bindings":{**independent,key4:follow}},
                discovery_keys=MappingProxyType({}), subentries_data=None)
            hass.config_entries._entries[entry.entry_id] = entry
            # The real Core switch component registers switch.turn_on/off.
            await switch.async_setup(hass,{})
            await button.async_setup(hass,{})
            platforms = []
            for domain, setup in (("switch",terncy_switch.async_setup_entry),("event",terncy_event.async_setup_entry),
                ("binary_sensor",terncy_binary_sensor.async_setup_entry),("sensor",terncy_sensor.async_setup_entry),("button",terncy_button.async_setup_entry)):
                platform = EntityPlatform(hass=hass, logger=logging.getLogger(__name__),
                    domain=domain, platform_name="terncy", platform=None,
                    scan_interval=datetime.timedelta(seconds=30), entity_namespace=None)
                platform.config_entry=entry
                platforms.append(platform)
                await setup(hass,entry,platform._async_schedule_add_entities_for_entry)
            gw = TerncyGateway(hass, entry)
            gw.api._connection=object()  # only legacy transport simulated; no relay I/O
            devices.async_get_or_create(config_entry_id=entry.entry_id,
                identifiers={("terncy",HUB)},name="Gateway",manufacturer="Terncy")
            services=[{"id":k,"name":f"Key {i}","profile":2,"attributes":[{"attr":"on","value":0}]} for i,k in enumerate((key1,key2,key3,key4),1)]
            record={"id":EID[:-2]+"00","name":"Panel","model":"TERNCY-WS10-D4","version":10,"online":True,"services":services}
            async def until(predicate):
                async with asyncio.timeout(4):
                    while not predicate():
                        await asyncio.sleep(.01)
            manager = None
            try:
                gw.setup_device(record,services)
                unsupported="9988776655443322-01"
                unsupported_service={"id":unsupported,"name":"Plug","profile":2,"attributes":[{"attr":"on","value":0}]}
                gw.setup_device({"id":unsupported[:-2]+"00","name":"Plug","model":"TERNCY-PLUG","version":1,"online":True,"services":[unsupported_service]},[unsupported_service])
                await hass.async_block_till_done()
                relay_ids={k:registry.async_get_entity_id("switch","terncy",k) for k in (key1,key2)}
                self.assertTrue(all(relay_ids.values()))
                self.assertTrue(all(registry.async_get_entity_id("switch","terncy",k+"_button_led") is None for k in (key1,key2)))
                gw._led.route(HUB,"127.0.0.1",port)
                await until(lambda: all(gw.button_led_supported(k) and registry.async_get_entity_id("switch","terncy",k+"_button_led") for k in (key1,key2)))
                led_ids={k:registry.async_get_entity_id("switch","terncy",k+"_button_led") for k in (key1,key2)}
                await until(lambda: all(hass.states.get(v) is not None for v in led_ids.values()))
                await until(lambda: all(registry.async_get_entity_id("binary_sensor","terncy",k+"_button_led_status") for k in (key1,key2,key3,key4)))
                status_ids={k:registry.async_get_entity_id("binary_sensor","terncy",k+"_button_led_status") for k in (key1,key2,key3,key4)}
                mode_id=registry.async_get_entity_id("sensor","terncy",key4+"_button_led_mode")
                targets_id=registry.async_get_entity_id("sensor","terncy",key4+"_button_led_targets")
                cancel_id=registry.async_get_entity_id("button","terncy",key4+"_button_led_cancel")
                await until(lambda: all(hass.states.get(x) for x in [*status_ids.values(),mode_id,targets_id,cancel_id]))
                for k in (key1,key2,key3,key4):
                    dev=devices.async_get_device(identifiers={("terncy",k)})
                    self.assertEqual(registry.async_get(status_ids[k]).device_id,dev.id)
                    self.assertEqual(hass.states.get(status_ids[k]).state,"off")
                self.assertEqual(registry.async_get(mode_id).entity_category.value,"diagnostic")
                self.assertEqual(registry.async_get(targets_id).entity_category.value,"diagnostic")
                self.assertEqual(registry.async_get(cancel_id).entity_category.value,"config")
                self.assertEqual(hass.states.get(mode_id).state,"follow")
                self.assertEqual(hass.states.get(targets_id).state,"Fixture target")
                self.assertIsNone(registry.async_get_entity_id("switch","terncy",key3+"_button_led"))
                dormant = registry.async_get_entity_id("switch","terncy",key4+"_button_led")
                self.assertIsNotNone(dormant)
                self.assertEqual(hass.states.get(dormant).state, "unavailable")
                self.assertIsNone(registry.async_get_entity_id("binary_sensor","terncy",unsupported+"_button_led_status"))
                original_count=len(platforms[0].entities)
                self.assertEqual(len(set(led_ids.values())),2)
                self.assertIn("Panel · Key 1", hass.states.get(led_ids[key1]).name)
                self.assertIn("Panel · Key 2", hass.states.get(led_ids[key2]).name)
                user_entity=registry.async_get(led_ids[key1])
                registry.async_update_entity(led_ids[key1], name="Fixture custom indicator")
                await hass.async_block_till_done()
                self.assertEqual(registry.async_get(led_ids[key1]).name,"Fixture custom indicator")
                self.assertEqual(registry.async_get(led_ids[key1]).id,user_entity.id)
                self.assertNotIn("write",broker.log)
                for k,entity_id in led_ids.items():
                    await hass.services.async_call("switch","turn_on",{"entity_id":entity_id},blocking=True)
                    self.assertEqual(broker.registers[k],1)
                    self.assertEqual([x for x,v in broker.registers.items() if v], [k])
                    self.assertEqual(hass.states.get(entity_id).state,"on")
                    self.assertEqual(hass.states.get(status_ids[k]).state,"on")
                    await hass.services.async_call("switch","turn_off",{"entity_id":entity_id},blocking=True)
                    self.assertEqual(broker.registers[k],0)
                    self.assertEqual(hass.states.get(entity_id).state,"off")
                    self.assertEqual(hass.states.get(status_ids[k]).state,"off")
                    self.assertEqual(hass.states.get(relay_ids[k]).state,"off")
                before=broker.log.count("write")
                # Explicit device-page assignment never sends a physical write.
                enable=registry.async_get_entity_id("button","terncy",key3+"_button_led_enable")
                self.assertIsNotNone(enable)
                await hass.services.async_call("button","press",{"entity_id":enable},blocking=True)
                self.assertEqual(entry.options["button_led_bindings"][key3]["mode"],"independent")
                self.assertEqual(broker.log.count("write"),before)
                # Restore fixture's original mode before checking factory behavior.
                current=dict(entry.options["button_led_bindings"])
                current.pop(key3)
                hass.config_entries.async_update_entry(entry,options={**entry.options,"button_led_bindings":current})
                gw._led_state_update(key3,gw._led_state.get(key3))
                # Factory and follow are visible/read-only. Unknown is not OFF.
                gw._led_state_update(key3,None)
                self.assertEqual(hass.states.get(status_ids[key3]).state,"unavailable")
                broker.registers[key3]=1
                await platforms[2].entities[status_ids[key3]].async_update_ha_state(force_refresh=True)
                self.assertEqual(hass.states.get(status_ids[key3]).state,"on")
                broker.registers[key3]=0
                await platforms[2].entities[status_ids[key3]].async_update_ha_state(force_refresh=True)
                self.assertEqual(hass.states.get(status_ids[key3]).state,"off")
                broker.registers[key4]=1
                await platforms[2].entities[status_ids[key4]].async_update_ha_state(force_refresh=True)
                self.assertEqual(hass.states.get(status_ids[key4]).state,"on")
                broker.registers[key4]=0
                await platforms[2].entities[status_ids[key4]].async_update_ha_state(force_refresh=True)
                registry.async_update_entity(target.entity_id,new_entity_id="light.renamed_fixture")
                hass.states.async_set("light.renamed_fixture","off",{"friendly_name":"Renamed target"})
                await until(lambda:hass.states.get(targets_id).state=="Renamed target")
                registry.async_remove("light.renamed_fixture")
                replacement=registry.async_get_or_create("light","fixture","unrelated",suggested_object_id="renamed_fixture")
                hass.states.async_set(replacement.entity_id,"on",{"friendly_name":"Unrelated target"})
                await until(lambda:hass.states.get(targets_id).attributes.get("unresolved_count")==1)
                self.assertNotIn("Unrelated target",hass.states.get(targets_id).state)
                await hass.services.async_call("button","press",{"entity_id":cancel_id},blocking=True)
                self.assertNotIn(key4,entry.options["button_led_bindings"])
                self.assertIn(key1,entry.options["button_led_bindings"])
                self.assertEqual(hass.states.get(mode_id).state,"factory")
                self.assertEqual(hass.states.get(targets_id).state,"—")
                self.assertEqual(registry.async_get_entity_id("binary_sensor","terncy",key4+"_button_led_status"),status_ids[key4])
                self.assertEqual(broker.log.count("write"),before)
                # Real Core timer, real native LED entity, response-only broker.
                # External physical state changes have no unsolicited push.
                before_writes=broker.log.count("write")
                broker.registers[key1]=1
                manager=ButtonBindings(hass,gw,entry)
                with patch("custom_components.terncy.binding.RECONCILE_INTERVAL", datetime.timedelta(seconds=.10)):
                    manager.start()
                await until(lambda: hass.states.get(led_ids[key1]).state=="on")
                self.assertEqual(hass.states.get(led_ids[key2]).state,"off")
                self.assertEqual(hass.states.get(relay_ids[key1]).state,"off")
                broker.registers[key1]=0
                broker.registers[key2]=1
                await until(lambda: hass.states.get(led_ids[key1]).state=="off" and hass.states.get(led_ids[key2]).state=="on")
                broker.registers[key2]=0
                await until(lambda: hass.states.get(led_ids[key2]).state=="off")
                self.assertEqual(broker.log.count("write"),before_writes)
                await manager.stop()
                manager=None
                gw.setup_device(record,services)
                await hass.async_block_till_done()
                self.assertEqual(len(platforms[0].entities),original_count)
                # Lose MQTT proof; HA reports unavailable and does not write.
                await gw._led.stop()
                await until(lambda: all(hass.states.get(v).state=="unavailable" for v in (*led_ids.values(),*status_ids.values())))
                writes=broker.log.count("write")
                # Core intentionally skips an unavailable target without invoking its setter.
                await hass.services.async_call("switch","turn_on",{"entity_id":led_ids[key1]},blocking=True)
                self.assertEqual(broker.log.count("write"),writes)
                gw._led.route(HUB,"127.0.0.1",port)
                await until(lambda: all(hass.states.get(v).state=="off" for v in led_ids.values()))
                self.assertEqual(len(platforms[0].entities),original_count)
                self.assertEqual({k:registry.async_get_entity_id("switch","terncy",k) for k in relay_ids},relay_ids)
                self.assertEqual({k:registry.async_get_entity_id("switch","terncy",k+"_button_led") for k in led_ids},led_ids)
                self.assertEqual({k:registry.async_get_entity_id("binary_sensor","terncy",k+"_button_led_status") for k in status_ids},status_ids)
                # An earlier user action queued on the MQTT write lock must
                # not run after offline -> online and renewed proof.
                async with gw._led.lock:
                    queued = asyncio.create_task(gw.async_set_button_led(key1,True))
                    await asyncio.sleep(.02)
                    gw._on_offline([{"id":record["id"]}])
                    self.assertFalse(gw.button_led_supported(key1))
                    self.assertEqual(hass.states.get(led_ids[key1]).state,"unavailable")
                    gw.setup_device(record,services)
                    await until(lambda: gw.button_led_supported(key1))
                self.assertFalse(await queued)
                self.assertEqual(broker.log.count("write"),writes)
                gw.setup_device({**record,"model":"TERNCY-PLUG"},services)
                await until(lambda: all(hass.states.get(v).state=="unavailable" for v in (*led_ids.values(),*status_ids.values())))
                self.assertFalse(gw.button_led_supported(key1))
                self.assertEqual(broker.log.count("write"),writes)
            finally:
                if manager:
                    await manager.stop()
                await gw._led.stop()
                gw.api._connection=None
                for platform in platforms:
                    await platform.async_reset()
                TerncyEntity.ADD.pop(entry.entry_id+".switch",None)
                for domain in ("event","binary_sensor","sensor","button"):
                    TerncyEntity.ADD.pop(entry.entry_id+"."+domain,None)
                await runner.cleanup()
