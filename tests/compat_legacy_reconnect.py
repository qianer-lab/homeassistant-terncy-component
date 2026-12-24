"""Real HA event bus and actual SDK WS connection; synthetic loopback only."""
import asyncio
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
from custom_components.terncy.core.gateway import TerncyGateway
from custom_components.terncy.hub_monitor import TerncyHubManager
from custom_components.terncy.const import CONF_DEVID, CONF_IP, TERNCY_EVENT_SVC_ADD, TERNCY_EVENT_SVC_UPDATE, TERNCY_EVENT_SVC_REMOVE
from test_mqtt_led import make_cert, EID, HUB, USER

async def until(predicate):
    async with asyncio.timeout(12):
        while not predicate():
            await asyncio.sleep(.01)

class Server:
    def __init__(self):
        self.connections = []
        self.requests = []
        self.ignore_ping = False

    async def handler(self, req):
        ws = web.WebSocketResponse(autoping=False)
        await ws.prepare(req)
        self.connections.append(ws)
        async for msg in ws:
            if msg.type == WSMsgType.PING:
                if not self.ignore_ping:
                    await ws.pong(msg.data)
                continue
            if msg.type != WSMsgType.TEXT:
                continue
            content = msg.json()
            self.requests.append(content)
            if content.get("intent") == "sync":
                await ws.send_json({"rspId": content["reqId"], "entities": []})
        return ws

    async def press(self):
        await self.connections[-1].send_json({"intent":"event","type":"keyPressed","entities":[{"id":EID,"attributes":[{"times":1}]}]})

async def server(stack, ctx):
    instance=Server()
    app=web.Application()
    app.router.add_get("/ws/json",instance.handler)
    runner=web.AppRunner(app)
    await runner.setup()
    stack.push_async_callback(runner.cleanup)
    await web.TCPSite(runner,"127.0.0.1",0,ssl_context=ctx).start()
    return instance, runner.addresses[0][1]

async def main():
    async with AsyncExitStack() as stack:
        directory=stack.enter_context(TemporaryDirectory())
        ctx, _= make_cert(directory)
        first,p1=await server(stack,ctx)
        second,p2=await server(stack,ctx)
        # Direct reproduction verifies upstream SDK close semantics.
        sdk=Terncy("offline", HUB, "127.0.0.1",p1,USER,"synthetic")
        events=[]
        sdk.register_event_handler(lambda _, e:events.append(e))
        session=asyncio.create_task(sdk.start())
        await until(lambda:sdk.is_connected())
        await first.connections[-1].close()
        await session
        assert not sdk.is_connected(), "normal close leaves stale connected flag"
        assert len(events)==2 and isinstance(events[0],Connected) and isinstance(events[-1],Disconnected)
        print("PASS SDK clean close emits Disconnected and clears connection")

        hass=HomeAssistant("/nonexistent/terncy-synthetic-only")
        callbacks=[]
        entry=NS(entry_id="bench", unique_id=HUB,title="Synthetic",
            options={}, data={"host":"127.0.0.1","port":p1,"identifier":HUB,"username":USER,"token":"synthetic"},
            async_on_unload=callbacks.append, async_create_task=lambda h,c:asyncio.create_task(c),
            async_create_background_task=lambda h,c,n:asyncio.create_task(c))
        device=NS(id="fixture-id")
        # No discovery initially; config fallback must start real connection.
        with patch.object(TerncyHubManager,"instance",return_value=NS(hubs={})), patch.object(dr,"async_get",return_value=NS(async_get_device=lambda **_: device)):
            gw=TerncyGateway(hass,entry)
            assert gw._led is None
            received=[]
            @callback
            def capture(event): received.append(dict(event.data))
            unsub=hass.bus.async_listen("terncy_pressed",capture)
            gw.LEGACY_PING_INTERVAL = .2
            gw.LEGACY_PONG_TIMEOUT = .2
            gw.start()
            try:
                await until(lambda:len(first.connections)==2 and gw.is_connected)
                await first.press()
                await until(lambda:len(received)==1)
                assert received[0]=={"device_id":"fixture-id","source":EID,"click_times":1}
                # Duplicate mDNS and temporary removal must not tear down a healthy session.
                for event in (TERNCY_EVENT_SVC_ADD,TERNCY_EVENT_SVC_UPDATE,TERNCY_EVENT_SVC_REMOVE):
                    hass.bus.async_fire(event,{CONF_DEVID:HUB,CONF_IP:"127.0.0.1","port":p1})
                await asyncio.sleep(.1)
                assert len(first.connections)==2 and gw.is_connected
                # Close and advertise updated port. Old path only honored LED-enabled UPDATE.
                await first.connections[-1].close()
                hass.bus.async_fire(TERNCY_EVENT_SVC_UPDATE,{CONF_DEVID:HUB,CONF_IP:"127.0.0.1","port":p2})
                await until(lambda:len(second.connections)==1 and gw.is_connected)
                await second.press()
                await until(lambda:len(received)==2)
                # Abnormal close, same route, no fresh discovery packet.
                second.connections[-1]._req.transport.abort()
                await until(lambda:len(second.connections)==2 and gw.is_connected)
                await second.press()
                await until(lambda:len(received)==3)
                assert all(r.get("intent") == "sync" for r in second.requests) and len(second.requests) >= 4 and len(received)==3
                # Retain a live TCP session but intentionally suppress pong.
                second.ignore_ping=True
                await until(lambda:len(second.connections)==3)
                second.ignore_ping=False
                await second.press()
                await until(lambda:len(received)==4)
                print("PASS missing pong triggers automatic reconnect, no reload")
                print("PASS configured address, duplicate/remove ignored, clean + abnormal recovery, real HA legacy event restored without reload")
            finally:
                await gw.stop()
                unsub()
                for cb in callbacks: cb()
            assert not gw.is_connected and gw._legacy_task is None
            await asyncio.sleep(.1)
            assert len(second.connections)==3
            print("PASS explicit unload cancels recovery; no replay")

if __name__ == "__main__":
    asyncio.run(main())
