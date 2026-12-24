"""Actual official terncy SDK A/B + Core gateway reconnect (loopback only)."""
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
from terncy.event import Connected, Disconnected
from custom_components.terncy import event as _event, switch as _switch
from custom_components.terncy.core.gateway import TerncyGateway
from custom_components.terncy.hub_monitor import TerncyHubManager
from custom_components.terncy.device_trigger import async_attach_trigger
from custom_components.terncy.const import ACTION_SINGLE_PRESS, CONF_IP
from test_mqtt_led import make_cert, EID, HUB, USER

async def until(pred, timeout=8):
    async with asyncio.timeout(timeout):
        while not pred():
            await asyncio.sleep(.01)

class Server:
    def __init__(self):
        self.connections=[]
        self.requests=[]
        self.mqtt_hits=0

    async def legacy(self, req):
        ws=web.WebSocketResponse(compress=True)
        await ws.prepare(req)
        assert ws.compress
        self.connections.append(ws)
        async for msg in ws:
            assert msg.type==WSMsgType.TEXT
            body=msg.json()
            self.requests.append(body)
            if body["intent"] != "sync":
                continue
            kind=body["type"]
            data={"room":[{"id":"area-0001","name":"Fixture room"}],
                  "device":[{"id":EID[:-2]+"00","name":"Panel","model":"TERNCY-WS10-D4","version":10,
                   "online":True,"services":[{"id":EID,"name":"Key","profile":2,"attributes":[{"attr":"on","value":0}]}]}]}
            reply={"rspId":body["reqId"],"entities":data.get(kind,[])}
            # Preserve official SDK's normal send-then-register API; simulate
            # network latency rather than replacing the native transport.
            await asyncio.sleep(.02)
            if ws.closed:
                break
            try:
                if kind in ("room","device"):
                    await ws.send_bytes(json.dumps(reply).encode())
                else:
                    await ws.send_json(reply)
            except ConnectionResetError:
                break
        return ws

    async def mqtt(self, req):
        self.mqtt_hits+=1
        return web.Response(status=503)

    async def press(self):
        await self.connections[-1].send_bytes(json.dumps({"intent":"event","type":"keyPressed","entities":[{"id":EID,"attributes":[{"times":1}]}]}).encode())

async def serve(stack,ctx):
    stub=Server()
    app=web.Application()
    app.router.add_get("/ws/json",stub.legacy)
    app.router.add_get("/ws/mqtt",stub.mqtt)
    runner=web.AppRunner(app)
    await runner.setup()
    stack.push_async_callback(runner.cleanup)
    await web.TCPSite(runner,"127.0.0.1",0,ssl_context=ctx).start()
    return stub,runner.addresses[0][1]

async def direct_sdk(ctx, expected):
    async with AsyncExitStack() as stack:
        stub,port=await serve(stack,ctx)
        sdk=Terncy("offline",HUB,"127.0.0.1",port,USER,"synthetic")
        events=[]
        sdk.register_event_handler(lambda _,event:events.append(event))
        session=asyncio.create_task(sdk.start())
        await until(lambda:sdk.is_connected())
        response=await sdk.get_entities("room",True)
        assert response["rsp"]["entities"][0]["id"]=="area-0001"
        await stub.connections[-1].close()
        await session
        assert isinstance(events[0],Connected)
        if expected=="0.4.1":
            assert sdk.is_connected() and not any(isinstance(e,Disconnected) for e in events)
            print("EXPECTED REPRO SDK 0.4.1: compressed binary sync passes; normal close retains stale connection, no Disconnected")
        else:
            assert not sdk.is_connected() and isinstance(events[-1],Disconnected)
            print("PASS SDK 0.4.2: same compressed binary sync; normal close clears connection and emits Disconnected")
        await sdk.stop()

async def gateway_reconnect(ctx,pin):
    async with AsyncExitStack() as stack:
        stub,port=await serve(stack,ctx)
        hass=HomeAssistant("/nonexistent/terncy-m2-fixture")
        tasks=[]
        def spawn(h,c,*args):
            task=asyncio.create_task(c)
            tasks.append(task)
            return task
        entry=NS(entry_id="fixture",unique_id=HUB,title="Fixture",
            options={"enable_mqtt_led":True,"mqtt_led_cert_sha256":pin},
            data={"host":"127.0.0.1","port":port,"identifier":HUB,"username":USER,"token":"synthetic"},
            async_on_unload=lambda cb:None,async_create_task=spawn,async_create_background_task=spawn)
        physical=NS(id="fixture-id",identifiers={("terncy",EID)})
        with (patch.object(TerncyHubManager,"instance",return_value=NS(hubs={HUB:{CONF_IP:"127.0.0.1","port":port}})),
              patch.object(dr,"async_get",return_value=NS(async_get_device=lambda **_:physical,async_get=lambda _:physical,async_get_or_create=Mock())),
              patch("custom_components.terncy.core.gateway.ha_add_entity") as add):
            gw=TerncyGateway(hass,entry)
            assert type(gw.api) is Terncy
            hass.data["terncy"]={entry.entry_id:gw}
            actions=[]
            @callback
            def service(call):
                actions.append(call.data["entity_id"])
            hass.services.async_register("light","turn_on",service)
            async def action(variables,context):
                await hass.services.async_call("light","turn_on",{"entity_id":"light.fixture"},blocking=True,context=context)
            unsub=await async_attach_trigger(hass,{"device_id":"fixture-id","type":ACTION_SINGLE_PRESS},action,{"trigger_data":{},"variables":{}})
            gw.start()
            try:
                await until(lambda:EID in gw.parsed_devices and len(stub.requests)>=4 and not gw.api._pending_requests)
                entities_created=add.call_count
                assert entities_created and gw.is_connected
                await stub.press()
                await until(lambda:len(actions)==1)
                await stub.connections[-1].close()
                await until(lambda:len(stub.connections)==2 and gw.is_connected and len(stub.requests)>=8 and not gw.api._pending_requests)
                await stub.press()
                await until(lambda:len(actions)==2)
                assert add.call_count==entities_created
                stub.connections[-1]._req.transport.abort()
                await until(lambda:len(stub.connections)==3 and gw.is_connected and len(stub.requests)>=12 and not gw.api._pending_requests)
                await stub.press()
                await until(lambda:len(actions)==3)
                assert add.call_count==entities_created
                await gw.set_attribute(EID,"on",1)
                await until(lambda:any(x.get("intent")=="execute" for x in stub.requests))
                assert gw.api.ip=="127.0.0.1" and gw.api.port==port and not gw._led_up
                print("PASS SDK 0.4.2 native Core clean/abnormal reconnect, original key automation and relay execute; registry not duplicated; MQTT failure isolated")
                # Stop while the old reconnect delay is pending. This can expose
                # a remaining integration-level lifecycle issue, not SDK wire I/O.
                await stub.connections[-1].close()
                await until(lambda:not gw.is_connected)
                await asyncio.sleep(.1)
                await gw.stop()
                count=len(stub.connections)
                await asyncio.sleep(2.4)
                assert len(stub.connections)==count and not gw.is_connected, "queued reconnect survived explicit stop"
                print("PASS explicit stop cancels delayed reconnect")
            finally:
                await gw.stop()
                unsub()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)

async def main():
    expected=version("terncy")
    assert expected in ("0.4.1","0.4.2")
    with TemporaryDirectory() as directory:
        ctx,pin=make_cert(directory)
        await direct_sdk(ctx,expected)
        if expected=="0.4.2":
            await gateway_reconnect(ctx,pin)

if __name__=="__main__":
    asyncio.run(main())
