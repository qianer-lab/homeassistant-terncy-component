"""Supervised legacy JSON wire client; preserve SDK pairing API, not its unsafe migration."""
import asyncio
import ipaddress
import json
import logging
import secrets

import aiohttp
from terncy import Terncy
from terncy.event import Connected, Disconnected, EventMessage
from yarl import URL

from .led_channel import open_session

_LOG = logging.getLogger(__name__)
_MAX = 8 * 1024 * 1024


class LegacySocket:
    def __init__(self, ws):
        self.ws = ws
        self.pongs = {}

    async def ping(self):
        data = secrets.token_bytes(8)
        fut = asyncio.get_running_loop().create_future()
        self.pongs[data] = fut
        try:
            await self.ws.ping(data)
        except BaseException:
            self.pongs.pop(data, None)
            fut.cancel()
            raise
        return fut

    def pong(self, data):
        if (fut := self.pongs.pop(bytes(data), None)) is not None:
            if not fut.done():
                fut.set_result(None)

    async def close(self):
        for fut in self.pongs.values():
            if not fut.done():
                fut.cancel()
        self.pongs.clear()
        await self.ws.close()


class LegacyTerncy(Terncy):
    """Only an exact pre-existing endpoint may retain the old no-pin behavior.

    Every dynamically discovered endpoint is authenticated on the actual
    HTTP-upgrade TLS connection before a credential-bearing request is sent.
    """

    def __init__(self, *args, pin=""):
        super().__init__(*args)
        self.configured_endpoint = (self.ip, self.port)
        self.accepted_endpoint = self.configured_endpoint
        self.pin = aiohttp.Fingerprint(bytes.fromhex(pin)) if pin else None
        self._pending_requests = {}

    @property
    def route(self):
        return self.ip, self.port

    async def _start_websocket(self):
        end = self.route
        counts = dict(text=0, binary=0, malformed=0, matched=0, unmatched=0, events=0, pings=0)
        if not end[0]:
            return
        try:
            # Only exact configured route has old legacy no-pin compatibility.
            # A verified migrated route remains verified on every reconnect.
            migration = end != self.configured_endpoint
            if self.pin or migration:
                host = self.dev_id + ".local"
                ipaddress.ip_address(end[0])
                session = open_session(host, end[0])
                tls = self.pin or True
            else:
                host = end[0]
                trace = aiohttp.TraceConfig()
                async def reject_redirect(*_):
                    raise ValueError("unexpected legacy redirect")
                trace.on_request_redirect.append(reject_redirect)
                session = aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), trace_configs=[trace])
                tls = False
            url = URL.build(scheme="wss", host=host, port=end[1], path="/ws/json").with_query({
                "clientId": self.client_id, "username": self.username, "token": self.token,
            })
            async with session:
                # aiohttp checks CA or fingerprint before HTTP upgrade. Reject
                # redirects on both routes so credentials never follow redirects.
                async with asyncio.timeout(12):
                    ws = await session.ws_connect(url, ssl=tls, autoping=False, max_msg_size=_MAX, compress=15)
                self._connection = LegacySocket(ws)
                self.accepted_endpoint = end
                if self._event_handler:
                    self._event_handler(self, Connected())
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.PING:
                        await ws.pong(msg.data)
                    elif msg.type == aiohttp.WSMsgType.PONG:
                        self._connection.pong(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        # Upstream websockets yields either str or bytes; both
                        # are accepted by json.loads, including binary JSON.
                        counts["text" if msg.type == aiohttp.WSMsgType.TEXT else "binary"] += 1
                        try:
                            obj = json.loads(msg.data)
                        except (ValueError, TypeError):
                            counts["malformed"] += 1
                            continue
                        if not isinstance(obj, dict):
                            counts["malformed"] += 1
                            continue
                        reply = obj.get("rspId")
                        if isinstance(reply, str):
                            fut = self._pending_requests.get(reply)
                            if fut and not fut.done():
                                counts["matched"] += 1
                                fut.set_result(obj)
                            else:
                                counts["unmatched"] += 1
                        if obj.get("intent") == "event" and self._event_handler:
                            counts["events"] += 1
                            self._event_handler(self, EventMessage(obj))
                        elif obj.get("intent") == "ping":
                            counts["pings"] += 1
                            await ws.send_str('{"intent":"pong"}')
                    else:
                        if msg.type == aiohttp.WSMsgType.ERROR:
                            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # URL query includes credentials; never log exception text.
            _LOG.warning("Legacy connection rejected/closed (%s)", type(exc).__name__)
        finally:
            # Do not log payloads, IDs, URL/query, username, or token.
            _LOG.info("Legacy JSON session frame counts: %s", counts)
            socket, self._connection = self._connection, None
            for fut in self._pending_requests.values():
                if not fut.done():
                    fut.set_result(None)
            self._pending_requests.clear()
            if socket:
                await socket.close()
            if self._event_handler:
                self._event_handler(self, Disconnected())

    async def _request(self, data, wait_result=False, timeout=5):
        socket = self._connection
        if socket is None:
            raise ConnectionError("legacy gateway unavailable")
        request_id = secrets.token_hex(4)
        data["reqId"] = request_id
        fut = None
        try:
            if wait_result:
                fut = asyncio.get_running_loop().create_future()
                self._pending_requests[request_id] = fut
            # Register before send; immediate reply is not lost. No I/O replay.
            await socket.ws.send_json(data)
            if fut:
                async with asyncio.timeout(timeout):
                    result = await fut
                if result is None or self._connection is not socket:
                    raise ConnectionError("legacy response session ended")
                return {"rsp": result}
        finally:
            if self._pending_requests.get(request_id) is fut:
                self._pending_requests.pop(request_id, None)
            if fut and not fut.done():
                fut.cancel()

    async def get_entities(self, ent_type, wait_result=False, timeout=5):
        return await self._request({"intent":"sync", "type":ent_type}, wait_result, timeout)

    async def set_attribute(self, ent_id, attr, attr_val, method, wait_result=False, timeout=5):
        return await self.set_attributes(ent_id, [{"attr":attr, "value":attr_val}], method, wait_result, timeout)

    async def set_attributes(self, ent_id, attrs, method, wait_result=False, timeout=5):
        return await self._request({"intent":"execute", "entities":[{"id":ent_id,
            "attributes":[{"attr":av["attr"],"value":av["value"],"method":method} for av in attrs]}]}, wait_result, timeout)
