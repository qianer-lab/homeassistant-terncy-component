"""Real HA switch component/entity and device registry + TLS MQTT loopback."""
import asyncio
import datetime
import logging
import tempfile
import unittest
from types import MappingProxyType
from unittest.mock import patch

from aiohttp import web
from homeassistant.components import switch
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from custom_components.terncy import switch as terncy_switch, event as terncy_event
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
            key1, key2 = EID[:-2] + "01", EID[:-2] + "02"
            broker.registers.update({key1: 0, key2: 0})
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
                         "button_led_bindings":{k:{"gateway_id":HUB,"mode":"independent","no_native_led_binding_confirmed":True} for k in (key1,key2)}},
                discovery_keys=MappingProxyType({}), subentries_data=None)
            hass.config_entries._entries[entry.entry_id] = entry
            # The real Core switch component registers switch.turn_on/off.
            await switch.async_setup(hass,{})
            platforms = []
            for domain, setup in (("switch",terncy_switch.async_setup_entry),("event",terncy_event.async_setup_entry)):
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
            services=[{"id":k,"name":f"Key {i}","profile":2,"attributes":[{"attr":"on","value":0}]} for i,k in enumerate((key1,key2),1)]
            record={"id":EID[:-2]+"00","name":"Panel","model":"TERNCY-WS10-D4","version":10,"online":True,"services":services}
            async def until(predicate):
                async with asyncio.timeout(4):
                    while not predicate():
                        await asyncio.sleep(.01)
            manager = None
            try:
                gw.setup_device(record,services)
                await hass.async_block_till_done()
                relay_ids={k:registry.async_get_entity_id("switch","terncy",k) for k in (key1,key2)}
                self.assertTrue(all(relay_ids.values()))
                self.assertTrue(all(registry.async_get_entity_id("switch","terncy",k+"_button_led") is None for k in (key1,key2)))
                gw._led.route(HUB,"127.0.0.1",port)
                await until(lambda: all(gw.button_led_supported(k) and registry.async_get_entity_id("switch","terncy",k+"_button_led") for k in (key1,key2)))
                led_ids={k:registry.async_get_entity_id("switch","terncy",k+"_button_led") for k in (key1,key2)}
                await until(lambda: all(hass.states.get(v) is not None for v in led_ids.values()))
                original_count=len(platforms[0].entities)
                self.assertEqual(len(set(led_ids.values())),2)
                self.assertNotIn("write",broker.log)
                for k,entity_id in led_ids.items():
                    await hass.services.async_call("switch","turn_on",{"entity_id":entity_id},blocking=True)
                    self.assertEqual(broker.registers[k],1)
                    self.assertEqual([x for x,v in broker.registers.items() if v], [k])
                    self.assertEqual(hass.states.get(entity_id).state,"on")
                    await hass.services.async_call("switch","turn_off",{"entity_id":entity_id},blocking=True)
                    self.assertEqual(broker.registers[k],0)
                    self.assertEqual(hass.states.get(entity_id).state,"off")
                    self.assertEqual(hass.states.get(relay_ids[k]).state,"off")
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
                await until(lambda: all(hass.states.get(v).state=="unavailable" for v in led_ids.values()))
                writes=broker.log.count("write")
                # Core intentionally skips an unavailable target without invoking its setter.
                await hass.services.async_call("switch","turn_on",{"entity_id":led_ids[key1]},blocking=True)
                self.assertEqual(broker.log.count("write"),writes)
                gw._led.route(HUB,"127.0.0.1",port)
                await until(lambda: all(hass.states.get(v).state=="off" for v in led_ids.values()))
                self.assertEqual(len(platforms[0].entities),original_count)
                self.assertEqual({k:registry.async_get_entity_id("switch","terncy",k) for k in relay_ids},relay_ids)
                self.assertEqual({k:registry.async_get_entity_id("switch","terncy",k+"_button_led") for k in led_ids},led_ids)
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
                await until(lambda: all(hass.states.get(v).state=="unavailable" for v in led_ids.values()))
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
                TerncyEntity.ADD.pop(entry.entry_id+".event",None)
                await runner.cleanup()
