"""Offline real HA Core -> Terncy gateway -> MQTT wire cross-contract regression.

No network, no relay. A tiny response-only broker implements Attr41; optional
unsolicited reports reproduce the 1 -> omission sequence seen in the field.
"""
import asyncio
from pathlib import Path
import sys
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.terncy.config_flow import TerncyConfigFlow
from custom_components.terncy.binding import BINDINGS, ButtonBindings
from custom_components.terncy.core.gateway import TerncyGateway
from custom_components.terncy.switch import TerncyWallSwitch, TerncyButtonLed
from custom_components.terncy.hass.entity_descriptions import TerncySwitchDescription
from test_mqtt_led import Broker, EID, HUB, USER, make_cert
from aiohttp import web
from tempfile import TemporaryDirectory
from contextlib import AsyncExitStack


async def wait_for(pred):
    async with asyncio.timeout(3):
        while not pred():
            await asyncio.sleep(.01)


async def run_server(stack, ip, ctx):
    broker=Broker()
    app=web.Application()
    app.router.add_get("/ws/mqtt", broker.handler)
    runner=web.AppRunner(app)
    await runner.setup()
    stack.push_async_callback(runner.cleanup)
    await web.TCPSite(runner, ip, 0, ssl_context=ctx).start()
    return broker,runner.addresses[0][1]

async def run():
    async with AsyncExitStack() as stack:
        temp=stack.enter_context(TemporaryDirectory())
        ctx,pin=make_cert(temp)
        original,port=await run_server(stack,"127.0.0.1",ctx)
        await exercise(stack,ctx,pin,original,port)

async def exercise(stack,ctx,pin,original,port):
    hass=HomeAssistant("/nonexistent/terncy-synthetic-only")
    entry = NS(entry_id="bench", unique_id=HUB, title="Synthetic",
               options={"export_device_groups":False, "export_scenes":True, "other_option":"retain"},
               data={"host":"192.0.2.2","port":443,"identifier":HUB,"username":USER,"token":"unit-placeholder"},
               async_on_unload=lambda cb: None, async_create_task=lambda h,c:asyncio.create_task(c),
               async_create_background_task=lambda h,c,n:asyncio.create_task(c))
    device = NS(id="fixture-id",config_entries={"bench"},name="Panel",name_by_user=None)
    registry = NS(id="reg1",entity_id="light.bench",platform="external",disabled_by=None)
    hass.config_entries = Mock(spec=config_entries.ConfigEntries)
    hass.config_entries.async_get_known_entry.return_value = entry
    with (patch.object(dr,"async_get",return_value=NS(async_get_device=lambda **_:device)),
          patch.object(er,"async_get",return_value=NS(async_get=lambda k:registry if k in ("reg1","light.bench") else None)),
         ):
        default = TerncyGateway(hass, entry)
        assert default._led is None and not await default.async_set_button_led(EID, True)
        assert original.log == []

        flow = TerncyConfigFlow.async_get_options_flow(entry)
        flow.hass,flow.flow_id,flow.handler=hass,"unified-flow",entry.entry_id
        settings = await flow.async_step_settings()
        entry.options = (await flow.async_step_settings(settings["data_schema"]({
            "enable_mqtt_led":True,
        })))["data"]
        manual = await flow.async_step_certificate_manual()
        entry.options = (await flow.async_step_certificate_manual(manual["data_schema"]({
            "mqtt_led_cert_sha256":":".join(pin[i:i+2] for i in range(0,64,2)), "confirm_trust":True,
        })))["data"]
        assert entry.options["mqtt_led_cert_sha256"]==pin

        gw = TerncyGateway(hass,entry)
        hass.data["terncy"] = {entry.entry_id:gw}
        gw.api._connection = object()
        gw._led_caps = {EID:(True,True), "000000000000cafe-03":(True,False)}
        gw._led_online = set(gw._led_caps)
        gw.parsed_devices = {k:Mock() for k in gw._led_caps}
        old = TerncyWallSwitch(gw,EID,TerncySwitchDescription(key="wall_switch"),[])
        led = TerncyButtonLed(gw,EID,TerncySwitchDescription(key="button_led",sub_key="button_led"),[])
        assert old.unique_id==EID and led.unique_id==EID+"_button_led"
        gw.api.set_attribute = AsyncMock(side_effect=AssertionError("legacy relay must not be called"))

        hass.states.async_set("light.bench","off")
        calls,legacy_presses=[],[]
        @callback
        def control(call):
            calls.append(call.service)
            assert call.data["entity_id"]==["light.bench"]
            hass.states.async_set("light.bench","on" if call.service=="turn_on" else "off",context=call.context)
        for service in ("turn_on","turn_off"):
            hass.services.async_register("light",service,control)
        @callback
        def keep(event):
            legacy_presses.append(dict(event.data))
        unsub = hass.bus.async_listen("terncy_pressed",keep)

        choose = await flow.async_step_button()
        supported = next(iter(choose["data_schema"].schema.values())).config["options"]
        assert [opt["value"] for opt in supported]==["__refresh__",*sorted([EID, "000000000000cafe-03"])]
        assert any("pending" in opt["label"] for opt in supported)
        assert choose["description_placeholders"]=={"verified":"1","pending":"1","offline":"0"}
        gw._led_online.discard("000000000000cafe-03")
        fresh = await flow.async_step_button({"endpoint":"__refresh__"})
        assert fresh["description_placeholders"]=={"verified":"1","pending":"0","offline":"1"}
        assert any("offline" in opt["label"] for opt in next(iter(fresh["data_schema"].schema.values())).config["options"])
        gw._led_online.add("000000000000cafe-03")
        edit = await flow.async_step_button({"endpoint":EID})
        entry.options = (await flow.async_step_binding(edit["data_schema"]({
            "mode":"follow","targets":["light.bench"],"single_press":True,"sync_led":True,
            "no_native_led_binding_confirmed":True,
        })))["data"]
        assert entry.options[BINDINGS][EID]["gateway_id"]==HUB
        assert entry.options["other_option"]=="retain" and not entry.options["export_device_groups"] and entry.options["export_scenes"]
        manager=ButtonBindings(hass,gw,entry)
        manager.start()
        try:
            await asyncio.sleep(.10)
            assert not original.log
            gw._led.route(HUB,"127.0.0.1",port)
            await wait_for(lambda: gw._led_up and original.log==["connect","read"])
            assert gw._led.tls.fingerprint==bytes.fromhex(pin)

            t0=monotonic()
            # No Attr41 push, button press, or actuator call needed to mirror
            # changes made by the separate HA integration in either direction.
            hass.states.async_set("light.bench","on")
            await wait_for(lambda: manager.stats["confirmed"]==1)
            delay_ms=(monotonic()-t0)*1000
            assert original.register==1 and original.log==["connect","read","read","write","read"] and calls==[]
            hass.states.async_set("light.bench","off")
            await wait_for(lambda: manager.stats["confirmed"]==2)
            assert original.register==0 and calls==[]
            print(f"PASS external HA on/off without any Attr41 push; fake confirmation {delay_ms:.0f} ms")

            # Replay the shape of the real field observation. Absence isn't 'off':
            # sometimes the independent read is still on, then test actual off.
            before_writes=original.log.count("write")
            original.register=1
            await original.event(1)
            await wait_for(lambda: gw._led_state.get(EID) is True)
            for regval in (1,0):
                original.register=regval
                before_reads=original.log.count("read")
                await original.event(None)
                await wait_for(lambda: original.log.count("read")>before_reads and gw._led_state.get(EID) is bool(regval))
            assert original.log.count("write")==before_writes and calls==[]
            print("PASS real-format #8 report -> observed only; omitted Attr41 read back as on AND off, no blind write")

            gw._on_key_pressed([{"id":EID,"attributes":[{"times":1}]}])
            await wait_for(lambda: manager.stats["confirmed"]==3)
            assert calls==["turn_on"] and original.register==1
            assert legacy_presses==[{"source":EID,"device_id":"fixture-id","click_times":1}]
            assert not await gw.async_set_button_led("000000000000cafe-03",True)
            gw.api.set_attribute.assert_not_awaited()
            print("PASS original press event shape, scoped binding, no relay, read-only endpoint refuses writes")

            await gw._led.stop()
            before=len(original.log)
            for value in ("off","on","off"):
                hass.states.async_set("light.bench",value)
            await asyncio.sleep(.15)
            assert len(original.log)==before
            second,port2=await run_server(stack,"127.0.0.2",ctx)
            second.register=1
            gw._led.route(HUB,"127.0.0.2",port2)
            await wait_for(lambda: manager.stats["confirmed"]==4)
            assert gw.api.ip=="192.0.2.2" and gw.api.port==443  # MQTT never changes SDK route
            assert gw._led.tls.fingerprint==bytes.fromhex(pin)
            assert second.register==0 and second.log==["connect","read","write","read"]
            assert len(original.log)==before and calls==["turn_on"]
            print("PASS reconnect same gateway ID at new address -> independent read, latest target wins")
            await manager.stop()
            n=len(second.log)
            hass.states.async_set("light.bench","on")
            await asyncio.sleep(.15)
            assert len(second.log)==n
            print("PASS unload cancels listeners; no legacy relay writes")
        finally:
            await manager.stop()
            unsub()
            await gw._led.stop()

if __name__=="__main__":
    asyncio.run(run())
