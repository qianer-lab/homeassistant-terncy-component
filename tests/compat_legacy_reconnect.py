"""Real HA event bus and actual SDK WS connection; synthetic loopback only."""
import asyncio
import json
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
from custom_components.terncy.hub_monitor import TerncyHubManager, TerncyZCListener
from custom_components.terncy.device_trigger import async_attach_trigger
from custom_components.terncy.core.legacy_channel import LegacyTerncy
from custom_components.terncy.const import ACTION_SINGLE_PRESS, ACTION_DOUBLE_PRESS, ACTION_TRIPLE_PRESS, ACTION_LONG_PRESS, ACTION_ROTATION, CONF_DEVID, CONF_IP, TERNCY_EVENT_SVC_ADD, TERNCY_EVENT_SVC_UPDATE, TERNCY_EVENT_SVC_REMOVE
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
        self.ignore_sync = False
        self.fail_types = set()
        self.enumerations = {}
        self.binary_types = {"room", "device"}
        self.compressed_connections = []

    async def handler(self, req):
        # The upstream websockets client offers permessage-deflate; negotiate
        # compression with both clients and assert decoded query contract.
        assert req.query["username"] == USER and req.query["token"] == "synthetic"
        assert req.query["clientId"]
        ws = web.WebSocketResponse(autoping=False, compress=True)
        await ws.prepare(req)
        self.connections.append(ws)
        self.compressed_connections.append(bool(ws.compress))
        async for msg in ws:
            if msg.type == WSMsgType.PING:
                if not self.ignore_ping:
                    await ws.pong(msg.data)
                continue
            if msg.type != WSMsgType.TEXT:
                continue
            content = msg.json()
            self.requests.append(content)
            if content.get("intent") == "sync" and not self.ignore_sync:
                kind=content["type"]
                if kind in self.fail_types:
                    self.fail_types.remove(kind)
                    continue
                reply = {"rspId":content["reqId"], "entities":self.enumerations.get(kind,[])}
                if kind in self.binary_types:
                    # Malformed binary and unrelated valid response must not
                    # consume the registered waiter; valid binary JSON does.
                    await ws.send_bytes(b"\xff")
                    await ws.send_bytes(json.dumps({"rspId":"unrelated","entities":[]}).encode())
                    await ws.send_bytes(json.dumps(reply).encode())
                else:
                    await ws.send_json(reply)
        return ws

    async def press(self, binary=False):
        payload = {"intent":"event","type":"keyPressed","entities":[{"id":EID,"attributes":[{"times":1}]}]}
        if binary:
            await self.connections[-1].send_bytes(json.dumps(payload).encode())
        else:
            await self.connections[-1].send_json(payload)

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
    old_record={CONF_IP:"127.0.0.1","port":443}
    manager=NS(hubs={HUB:old_record},hass=NS(bus=Mock()))
    discovery=TerncyZCListener(manager)
    blank=NS(addresses=[],port=443,properties={})
    zconf=Mock()
    zconf.get_service_info.return_value=blank
    service="_websocket._tcp.local."
    discovery.update_service(zconf,service,HUB+"."+service)
    assert manager.hubs[HUB] is old_record
    with patch("custom_components.terncy.hub_monitor.time.sleep") as sleep:
        discovery.add_service(zconf,service,HUB+"."+service)
        assert sleep.call_count==2 and manager.hubs[HUB] is old_record
    assert not manager.hass.bus.fire.called
    print("PASS original 1.0.62 blank mDNS retention and bounded retries")
    async with AsyncExitStack() as stack:
        directory=stack.enter_context(TemporaryDirectory())
        ctx, pin= make_cert(directory)
        first,p1=await server(stack,ctx)
        second,p2=await server(stack,ctx)
        # Wrong-certificate endpoint must receive no HTTP upgrade or secret.
        wrongdir=stack.enter_context(TemporaryDirectory())
        wrongctx, _ = make_cert(wrongdir)
        untrusted,pbad=await server(stack,wrongctx)
        unpinned=LegacyTerncy("offline",HUB,"127.0.0.1",p1,USER,"synthetic")
        unpinned.ip,unpinned.port="127.0.0.1",pbad
        await unpinned.start()
        assert not untrusted.connections and unpinned.accepted_endpoint == ("127.0.0.1",p1)
        pinned=LegacyTerncy("offline",HUB,"127.0.0.1",p1,USER,"synthetic",pin=pin)
        pinned.ip,pinned.port="127.0.0.1",pbad
        await pinned.start()
        assert not untrusted.connections and pinned.accepted_endpoint == ("127.0.0.1",p1)
        print("PASS no-pin CA rejects untrusted migration; wrong pin rejects before HTTP upgrade")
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
            options={"mqtt_led_cert_sha256":pin}, data={"host":"127.0.0.1","port":p1,"identifier":HUB,"username":USER,"token":"synthetic"},
            async_on_unload=callbacks.append, async_create_task=lambda h,c:asyncio.create_task(c),
            async_create_background_task=lambda h,c,n:asyncio.create_task(c))
        device=NS(id="fixture-id",identifiers={("terncy",EID)})
        # No discovery initially; config fallback must start real connection.
        with patch.object(TerncyHubManager,"instance",return_value=NS(hubs={})), patch.object(dr,"async_get",return_value=NS(async_get_device=lambda **_: device, async_get=lambda _: device, async_get_or_create=Mock())), patch("custom_components.terncy.core.gateway.ha_add_entity") as add_entity:
            gw=TerncyGateway(hass,entry)
            assert gw._led is None
            assert gw._via_gateway_kwargs()=={"via_device": ("terncy",HUB)}
            with patch("custom_components.terncy.core.gateway.MAJOR_VERSION",2026), patch("custom_components.terncy.core.gateway.MINOR_VERSION",8):
                gw.device_id="gateway-reg-id"
                assert gw._via_gateway_kwargs()=={"via_device_id":"gateway-reg-id"}
            received=[]
            services=[]
            @callback
            def light_service(call): services.append(call.data["entity_id"])
            hass.services.async_register("light","turn_on",light_service)
            async def action(variables, context):
                await hass.services.async_call("light","turn_on",{"entity_id":"light.fixture"},blocking=True,context=context)
            unsub_trigger=await async_attach_trigger(hass, {"device_id":"fixture-id","type":ACTION_SINGLE_PRESS}, action, {"trigger_data":{}, "variables":{}})
            @callback
            def capture(event): received.append(dict(event.data))
            unsub=hass.bus.async_listen("terncy_pressed",capture)
            # Initial room/device/group/scene query failures are on one healthy
            # WSS, not recoveries caused by reconnect. Use realistic rspId/entities.
            first.fail_types={"device","devicegroup","scene"}
            first.enumerations={
                "room":[{"id":"area-0001","name":"Fixture room"}],
                "device":[{"id":"fixture-00","model":"TEST","services":[{"id":"fixture-01","name":"Fixture device","profile":1,"attributes":[{"attr":"on","value":1}]}]}],
                "devicegroup":[{"id":"fixture-group","name":"Fixture group","model":"DeviceGroup","profile":1,"attributes":[{"attr":"on","value":0}]}],
                "scene":[{"id":"scene-000001","name":"Fixture scene","on":1,"actions":[{"id":"fixture-01","attr":"on","value":1}]}],
            }
            second.enumerations=first.enumerations
            entry.options["export_scenes"]=True
            gw.export_scenes=True
            gw.LEGACY_SYNC_TIMEOUT=.1
            gw.LEGACY_SYNC_RETRY=(.05,.1,.2)
            gw.LEGACY_RETRY_MIN = .1
            gw.LEGACY_RETRY_MAX = .4
            gw.LEGACY_PING_INTERVAL = .2
            gw.LEGACY_PONG_TIMEOUT = .2
            gw.start()
            try:
                await until(lambda:len(first.connections)==2 and gw.is_connected)
                await until(lambda:gw._legacy_refresh is not None and gw._legacy_refresh.done())
                assert gw.room_data=={"area-0001":"Fixture room"}
                assert len(first.connections)==2 and all(first.compressed_connections)
                for kind in ("device","devicegroup","scene"):
                    assert [r["type"] for r in first.requests].count(kind)==2
                assert not gw._legacy_refresh.exception()
                assert add_entity.call_count == 3 and len(gw.parsed_devices)==2 and len(gw.scenes)==1
                created=[call.args[-1] for call in add_entity.call_args_list]
                assert len({e.unique_id for e in created})==3
                assert all(e.available for e in created)
                for entity in created:
                    await entity.async_added_to_hass()
                assert sum(len(v) for v in gw._listeners.values())==3
                print("PASS same healthy WSS: device/group/scene transient read failures recovered with bounded retry")
                print("PASS compressed TEXT/BINARY JSON responses, malformed binary and unmatched correlation ignored")
                await first.press(binary=True)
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
                await second.press(binary=True)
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
                await until(lambda:len(received)==4 and len(services)==4)
                assert services == ["light.fixture"]*4
                # Pending sync request must be removed on explicit cancellation,
                # and disconnect wakes remaining waiter without replaying request.
                await until(lambda:gw._legacy_refresh is not None and gw._legacy_refresh.done())
                second.ignore_sync=True
                pending=asyncio.create_task(gw.api.get_entities("device", True))
                await until(lambda:bool(gw.api._pending_requests))
                pending.cancel()
                await asyncio.gather(pending,return_exceptions=True)
                assert not gw.api._pending_requests
                pending=asyncio.create_task(gw.api.get_entities("device", True))
                await until(lambda:bool(gw.api._pending_requests))
                await second.connections[-1].close()
                outcome=(await asyncio.gather(pending,return_exceptions=True))[0]
                assert isinstance(outcome,ConnectionError) and not gw.api._pending_requests
                second.ignore_sync=False
                await until(lambda:len(second.connections)==4 and gw.is_connected)
                await until(lambda:gw._legacy_refresh is not None and gw._legacy_refresh.done())
                assert not gw._legacy_refresh.exception() and all(second.compressed_connections)
                # Reused/wrong endpoint after a valid migration: no upgrade,
                # preserve last authenticated route and no extra automation action.
                await second.connections[-1].close()
                hass.bus.async_fire(TERNCY_EVENT_SVC_UPDATE,{CONF_DEVID:HUB,CONF_IP:"127.0.0.1","port":pbad})
                await until(lambda:len(second.connections)==5 and gw.is_connected)
                await until(lambda:gw._legacy_refresh is not None and gw._legacy_refresh.done())
                assert add_entity.call_count==3 and sum(len(v) for v in gw._listeners.values())==3 and all(e.available for e in created)
                assert not untrusted.connections and len(services)==4
                print("PASS actual native device trigger and service dispatch, pending cleanup and rejected discovery fallback")
                variant_unsubs=[]
                variants=[]
                try:
                    for kind in (ACTION_DOUBLE_PRESS,ACTION_TRIPLE_PRESS,ACTION_LONG_PRESS,ACTION_ROTATION):
                        async def variant_action(variables, context, kind=kind):
                            variants.append(kind)
                            await hass.services.async_call("light","turn_on",{"entity_id":"light.fixture"},blocking=True,context=context)
                        variant_unsubs.append(await async_attach_trigger(hass, {"device_id":"fixture-id","type":kind}, variant_action, {"trigger_data":{}, "variables":{}}))
                    for kind, payload in (
                        (ACTION_DOUBLE_PRESS,{"type":"keyPressed","entities":[{"id":EID,"attributes":[{"times":2}]}]}),
                        (ACTION_TRIPLE_PRESS,{"type":"keyPressed","entities":[{"id":EID,"attributes":[{"times":3}]}]}),
                        (ACTION_LONG_PRESS,{"type":"keyLongPressed","entities":[{"id":EID}]}),
                        (ACTION_ROTATION,{"type":"rotation","entities":[{"id":EID}]}),
                    ):
                        await second.connections[-1].send_json({"intent":"event",**payload})
                        await until(lambda:kind in variants)
                    await until(lambda:len(services)==8)
                    assert variants==[ACTION_DOUBLE_PRESS,ACTION_TRIPLE_PRESS,ACTION_LONG_PRESS,ACTION_ROTATION]
                finally:
                    for unsub_variant in variant_unsubs:
                        unsub_variant()
                print("PASS existing single/double/triple/long/rotation native device automation service path")
                print("PASS missing pong triggers automatic reconnect, no reload")
                print("PASS configured address, duplicate/remove ignored, clean + abnormal recovery, real HA legacy event restored without reload")
            finally:
                await gw.stop()
                unsub()
                unsub_trigger()
                for cb in callbacks: cb()
            assert not gw.is_connected and gw._legacy_task is None
            await asyncio.sleep(.1)
            assert len(second.connections)==5
            print("PASS explicit unload cancels recovery; no replay")

if __name__ == "__main__":
    asyncio.run(main())
