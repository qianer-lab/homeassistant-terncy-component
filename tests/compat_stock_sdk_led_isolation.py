"""Real stock terncy 0.4.2 SDK + mixed binary/deflate WSS, no real network."""
import asyncio
import json
from importlib.metadata import version
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from tempfile import TemporaryDirectory
from contextlib import AsyncExitStack

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp import web, WSMsgType
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from terncy import Terncy
from custom_components.terncy import event as _event, switch as _switch
from custom_components.terncy.core.gateway import TerncyGateway
from custom_components.terncy.hub_monitor import TerncyHubManager
from custom_components.terncy.device_trigger import async_attach_trigger
from custom_components.terncy.const import ACTION_SINGLE_PRESS, CONF_IP
from test_mqtt_led import make_cert, EID, HUB, USER

async def until(pred):
    async with asyncio.timeout(8):
        while not pred():
            await asyncio.sleep(.01)

async def scenario(ctx,pin,mode):
    async with AsyncExitStack() as stack:
        requests, sockets, mqtt_hits = [], [], []
        async def legacy(req):
            ws=web.WebSocketResponse(compress=True)
            await ws.prepare(req)
            assert ws.compress
            sockets.append(ws)
            async for msg in ws:
                assert msg.type==WSMsgType.TEXT
                body=msg.json()
                requests.append(body)
                if body["intent"] != "sync":
                    continue
                kind=body["type"]
                data={"room":[{"id":"area-0001","name":"Room"}],
                      "device":[{"id":EID[:-2]+"00","name":"Panel","model":"TERNCY-WS10-D4","version":10,
                       "online":True,"services":[{"id":EID,"name":"Key","profile":2,"attributes":[{"attr":"on","value":0}]}]}]}
                reply={"rspId":body["reqId"],"entities":data.get(kind,[])}
                # Original SDK registers waiter after send; reproduce normal
                # network response timing rather than modifying that SDK.
                await asyncio.sleep(.02)
                if kind in ("room","device"):
                    await ws.send_bytes(json.dumps(reply).encode())
                else:
                    await ws.send_json(reply)
            return ws
        async def mqtt(req):
            mqtt_hits.append(1)
            return web.Response(status=503)
        app=web.Application()
        app.router.add_get("/ws/json",legacy)
        app.router.add_get("/ws/mqtt",mqtt)
        runner=web.AppRunner(app)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        await web.TCPSite(runner,"127.0.0.1",0,ssl_context=ctx).start()
        port=runner.addresses[0][1]
        hass=HomeAssistant("/nonexistent/terncy-stock-fixture")
        entry=NS(entry_id="stock-test",unique_id=HUB,title="Fixture",
            options={"enable_mqtt_led":True,"mqtt_led_cert_sha256":pin if mode=="503" else ("ab"*32 if mode=="bad-cert" else "invalid")},
            data={"host":"127.0.0.1","port":port,"identifier":HUB,"username":USER,"token":"synthetic"},
            async_on_unload=lambda cb:None,async_create_task=lambda h,c:asyncio.create_task(c),
            async_create_background_task=lambda h,c,n:asyncio.create_task(c))
        physical=NS(id="fixture-id",identifiers={("terncy",EID)})
        with (patch.object(TerncyHubManager,"instance",return_value=NS(hubs={HUB:{CONF_IP:"127.0.0.1","port":port}})),
             patch.object(dr,"async_get",return_value=NS(async_get_device=lambda **_:physical,async_get=lambda _:physical,async_get_or_create=Mock())),
             patch("custom_components.terncy.core.gateway.ha_add_entity") as add):
            gw=TerncyGateway(hass,entry)
            assert type(gw.api) is Terncy
            hass.data["terncy"]={entry.entry_id:gw}
            ordinary, actions=[],[]
            @callback
            def service(call): actions.append(call.data["entity_id"])
            hass.services.async_register("light","turn_on",service)
            async def action(variables,context):
                await hass.services.async_call("light","turn_on",{"entity_id":"light.fixture"},blocking=True,context=context)
            unsub=await async_attach_trigger(hass,{"device_id":"fixture-id","type":ACTION_SINGLE_PRESS},action,{"trigger_data":{},"variables":{}})
            @callback
            def capture(event): ordinary.append(dict(event.data))
            stop_event=hass.bus.async_listen("terncy_pressed",capture)
            gw.start()
            try:
                await until(lambda:EID in gw.parsed_devices and len(requests)>=4)
                assert gw.room_data=={"area-0001":"Room"} and gw.is_connected
                assert gw.api.ip=="127.0.0.1" and gw.api.port==port and len(sockets)==1
                assert not gw.button_led_supported(EID)
                assert not await gw.async_set_button_led(EID,True)
                await sockets[0].send_bytes(json.dumps({"intent":"event","type":"keyPressed","entities":[{"id":EID,"attributes":[{"times":1}]}]}).encode())
                await until(lambda:len(ordinary)==1 and len(actions)==1)
                assert ordinary==[{"device_id":"fixture-id","source":EID,"click_times":1}]
                await gw.set_attribute(EID,"on",1)
                await until(lambda:any(x.get("intent")=="execute" for x in requests))
                execute=[x for x in requests if x.get("intent")=="execute"]
                assert len(execute)==1 and execute[0]["entities"]==[{"id":EID,"attributes":[{"attr":"on","value":1,"method":0}]}]
                await asyncio.sleep(.1)
                assert gw.is_connected and not gw._led_up
                assert len(mqtt_hits)==(1 if mode=="503" else 0)
                assert gw.api.ip=="127.0.0.1" and gw.api.port==port and len(sockets)==1
                print("PASS stock SDK compressed TEXT/BINARY enumeration, native key automation and original relay execute despite MQTT",mode)
            finally:
                await gw.stop()
                unsub()
                stop_event()

async def main():
    assert version("terncy")=="0.4.2"
    with TemporaryDirectory() as folder:
        ctx,pin=make_cert(folder)
        for mode in ("bad-cert","503","invalid-pin"):
            await scenario(ctx,pin,mode)
if __name__=="__main__":
    asyncio.run(main())
