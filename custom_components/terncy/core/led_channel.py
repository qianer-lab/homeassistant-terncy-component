"""MQTT-over-WSS side channel for indicator state; no real relay commands."""

import asyncio
import contextlib
import ipaddress
import logging
import re
import secrets
import socket
import time
import uuid

import aiohttp
from yarl import URL

from . import led_wire as wire

_LOG = logging.getLogger(__name__)
LIMIT = 6
READBACK = (0, 0.35, 0.8, 1.85)


class HubResolver(aiohttp.abc.AbstractResolver):
    """Use a discovered address for routing, a stable name for TLS verification."""

    def __init__(self, hostname, ip):
        self.host, self.ip = hostname, ipaddress.ip_address(ip)

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host != self.host:
            raise OSError("unexpected gateway host")
        return [
            dict(
                hostname=host,
                host=str(self.ip),
                port=port,
                family=socket.AF_INET6 if self.ip.version == 6 else socket.AF_INET,
                proto=socket.IPPROTO_TCP,
                flags=socket.AI_NUMERICHOST,
            )
        ]

    async def close(self):
        pass


def open_session(host, ip):
    async def reject_redirect(*_):
        raise ValueError("unexpected gateway redirect")

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            resolver=HubResolver(host, ip), use_dns_cache=False
        ),
        trace_configs=[trace],
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
    )


class LedChannel:
    def __init__(self, api, pin, report, ready, spawn):
        self.api = api
        self.hub = api.dev_id
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,63}", self.hub):
            raise ValueError("invalid hub ID")
        self.tls = aiohttp.Fingerprint(bytes.fromhex(pin)) if pin else True
        self.report, self.ready, self.spawn = report, ready, spawn
        self.task = self.ws = self.endpoint = None
        self.generation = self.pid = 0
        self.pending = {}
        self.revisions = {}
        # Writes stay globally serialized. A background read of another
        # endpoint must not occupy the write queue; per-key locks preserve
        # read/write ordering for the same physical indicator.
        self.lock = asyncio.Lock()
        self._endpoint_locks = {}
        self.poll_slots = asyncio.Semaphore(2)

    def endpoint_lock(self, eid):
        return self._endpoint_locks.setdefault(eid, asyncio.Lock())

    def _drop(self):
        self.ws = None
        self.revisions.clear()
        for f, _, _, _ in self.pending.values():
            if not f.done():
                f.set_result(None)
        self.pending.clear()

    def route(self, hub, host, port):
        if hub != self.hub or type(port) is not int or not 1 <= port <= 65535:
            return
        try:
            end = (str(ipaddress.ip_address(host)), port)
        except ValueError:
            return
        if end == self.endpoint and self.task and not self.task.done():
            return
        self.generation += 1
        self._drop()
        if self.task:
            self.task.cancel()
        self.endpoint = end
        self.ready(False)
        self.task = self.spawn(self._run(self.generation, end), "Terncy LED transport")

    def pause(self):
        # Retire old MQTT work synchronously on the original JSON disconnect;
        # never alter the SDK's connection or delay its normal reconnect.
        self.generation += 1
        self.endpoint = None
        self._drop()
        task, self.task = self.task, None
        if task:
            task.cancel()
        self.ready(False)
        return task

    async def stop(self):
        task = self.pause()
        if task:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self, gen, end):
        delay = 2
        while gen == self.generation:
            since = time.monotonic()
            try:
                await self._session(gen, end)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOG.warning(
                    "LED channel unavailable (%s); retrying", type(exc).__name__
                )
            finally:
                if gen == self.generation:
                    self._drop()
                    self.ready(False)
            if gen != self.generation:
                return
            if time.monotonic() - since > 60:
                delay = 2
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def _session(self, gen, end):
        host = self.hub + ".local"
        usr = self.api.username
        if (
            not usr
            or not self.api.token
            or any(c in usr for c in ("#", "+", "/", "\0"))
        ):
            raise ValueError("missing authorized gateway identity")
        async with open_session(host, end[0]) as session:
            url = URL.build(scheme="wss", host=host, port=end[1], path="/ws/mqtt")
            async with asyncio.timeout(12):
                ws = await session.ws_connect(
                    url,
                    ssl=self.tls,
                    protocols=("mqtt", "mqttv3.1", "mqttv3.11"),
                    max_msg_size=wire.MAX,
                )
            buf = bytearray()

            async def recv():
                while True:
                    p = wire.unpack(buf)
                    if p:
                        t, b, size = p
                        del buf[:size]
                        return t, b
                    m = await ws.receive()
                    if m.type != aiohttp.WSMsgType.BINARY:
                        raise OSError("closed")
                    buf.extend(m.data)
                    if len(buf) > 2 * wire.MAX:
                        raise ValueError("oversize")

            try:
                async with asyncio.timeout(12):
                    if gen != self.generation:
                        return
                    await ws.send_bytes(
                        wire.connect(
                            "xy_sbk_bhrt7gl97qq1" + secrets.token_hex(3),
                            usr,
                            self.api.token,
                        )
                    )
                    wire.connack(*(await recv()))
                    await ws.send_bytes(wire.subscribe(usr, self.hub))
                    while True:
                        k, b = await recv()
                        if k >> 4 != 3:
                            wire.suback(k, b)
                            break
                        await self._publish(ws, k, b, usr, gen, False)
                if gen != self.generation:
                    return
                self.ws = ws
                self.ready(True)
                last_pong = time.monotonic()
                ping_at = time.monotonic() + 30
                while gen == self.generation:
                    now = time.monotonic()
                    if now - last_pong > 75:
                        raise TimeoutError
                    if now >= ping_at:
                        await ws.send_bytes(b"\xc0\x00")
                        ping_at = now + 30
                    try:
                        async with asyncio.timeout(
                            min(75 - (now - last_pong), ping_at - now)
                        ):
                            k, b = await recv()
                    except TimeoutError:
                        continue
                    if k == 0xD0 and not b:
                        last_pong = time.monotonic()
                    elif k >> 4 == 3:
                        await self._publish(ws, k, b, usr, gen, True)
            finally:
                await ws.close()

    async def _publish(self, ws, k, b, usr, gen, deliver):
        if len(b) < 2:
            raise ValueError("missing topic")
        off = 2 + int.from_bytes(b[:2], "big")
        if not 2 < off <= len(b):
            raise ValueError("bad topic")
        topic = b[2:off].decode()
        qos = (k >> 1) & 3
        if qos == 1:
            if len(b) < off + 2:
                raise ValueError("missing packet ID")
            await ws.send_bytes(wire.packet(0x40, b[off : off + 2]))
            off += 2
        elif qos != 0:
            raise ValueError("invalid MQTT QoS")
        if not deliver or gen != self.generation or ws is not self.ws:
            return
        if topic == "message/" + usr:
            corr, kind, value = wire.result(b[off:])
            if p := self.pending.get(corr):
                f, expected, explicit_read, model = p
                if not f.done() and kind in (10, expected):
                    diagnostics = expected == 42 and model is not None and _LOG.isEnabledFor(logging.DEBUG)
                    if kind == 42 and (explicit_read or diagnostics):
                        _, _, strict = wire.result(b[off:], explicit_read=True)
                        if diagnostics:
                            category = ("explicit_1" if strict == 1 else "explicit_0" if strict == 0
                                        else "omitted_zero" if value == 0 else "typed_error_or_invalid")
                            _LOG.debug("Attr41 diagnostic model=%s kind=42 result=%s", model, category)
                        if explicit_read:
                            value = strict
                    elif diagnostics and kind == 10:
                        _LOG.debug("Attr41 diagnostic model=%s kind=10 result=error_result", model)
                    f.set_result(value if value in (0, 1) else None)
        elif topic == "event/" + self.hub:
            for eid, value in wire.reports(b[off:]):
                if self.report(eid, value, push=True):
                    self.revisions[eid] = self.revisions.get(eid, 0) + 1

    async def _rpc(self, eid, value, *, explicit_read=False, timeout=None, diagnostic_model=None):
        ws = self.ws
        gen = self.generation
        if ws is None or ws.closed or len(self.pending) >= 32:
            return None
        corr = str(uuid.uuid4())
        self.pid = self.pid % 65535 + 1
        f = asyncio.get_running_loop().create_future()
        model = diagnostic_model if (value is None and isinstance(diagnostic_model, str)
            and re.fullmatch(r"TERNCY-WS[A-Z0-9-]{1,48}", diagnostic_model)) else None
        self.pending[corr] = (f, 42 if value is None else 64, explicit_read, model)
        try:
            async with asyncio.timeout(LIMIT if timeout is None else min(LIMIT, timeout)):
                await ws.send_bytes(
                    wire.request(
                        corr, self.api.username, self.hub, eid, value, self.pid
                    )
                )
                v = await f
                return v if gen == self.generation and ws is self.ws else None
        except (TimeoutError, OSError, RuntimeError) as exc:
            if model is not None:
                result = "timeout" if isinstance(exc, TimeoutError) else "transport_error"
                _LOG.debug("Attr41 diagnostic model=%s kind=none result=%s", model, result)
            return None
        finally:
            self.pending.pop(corr, None)

    async def read(self, eid, *, explicit_read=False, timeout=None, diagnostic_model=None):
        gen = self.generation
        rev = self.revisions.get(eid, 0)
        v = await self._rpc(eid, None, explicit_read=explicit_read, timeout=timeout, diagnostic_model=diagnostic_model)
        if (
            v not in (0, 1)
            or gen != self.generation
            or self.revisions.get(eid, 0) != rev
        ):
            return None
        v = bool(v)
        self.report(eid, v)
        return v

    async def write(self, eid, val, *, eligible=lambda: True):
        gen = self.generation
        async with self.lock, self.endpoint_lock(eid):
            ws = self.ws
            if (not eligible() or gen != self.generation or ws is None
                or await self._rpc(eid, val) != 0):
                return False
            for delay in READBACK:
                if delay:
                    await asyncio.sleep(delay)
                if not eligible() or gen != self.generation or ws is not self.ws:
                    return False
                if await self.read(eid) is val and eligible():
                    return True
            return False
