"""Only an in-process TLS/WebSocket test hub; no LAN deployment or real devices."""

import asyncio
import datetime as dt
import hashlib
import ipaddress
import ssl
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from homeassistant.exceptions import HomeAssistantError
from custom_components.terncy.core import led_wire as w
from custom_components.terncy.core.led_channel import LedChannel
from custom_components.terncy.core.led_gateway import capability
from custom_components.terncy.core.gateway import TerncyGateway
from custom_components.terncy.hass.entity_descriptions import TerncySwitchDescription
from custom_components.terncy.switch import TerncyButtonLed

EID = "0011223344556677-04"
HUB = "box-xx-test"
USER = "offline-test"


def make_cert(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HUB + ".local")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=2))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(HUB + ".local")]), False
        )
        .sign(key, hashes.SHA256())
    )
    keyfile = Path(folder) / "key.pem"
    certfile = Path(folder) / "cert.pem"
    keyfile.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile, keyfile)
    return ctx, cert.fingerprint(hashes.SHA256()).hex()


class Broker:
    def __init__(self):
        self.log = []
        self.register = 0
        self.code = 0
        self.reject_auth = False
        self.ignore = False
        self.mute = False
        self.socket = None

    async def handler(self, req):
        ws = web.WebSocketResponse(protocols=("mqtt",))
        await ws.prepare(req)
        self.socket = ws
        async for msg in ws:
            k, b, _ = w.unpack(msg.data)
            if k == 0x10:
                self.log.append("connect")
                assert b"xy_sbk_bhrt7gl97qq1" in b
                await ws.send_bytes(
                    w.packet(0x20, b"\0\5" if self.reject_auth else b"\0\0")
                )
            elif k == 0x82:
                await ws.send_bytes(w.packet(0x90, b"\0\1\1\1"))
            elif k == 0xC0:
                await ws.send_bytes(b"\xd0\0")
            elif k == 0x32:
                off = 2 + int.from_bytes(b[:2], "big")
                assert b[2:off] == ("message/" + HUB).encode()
                env = {f: v for f, t, v in w.fields(b[off + 2 :])}
                write = 63 in env
                a = {f: v for f, t, v in w.fields(env[63 if write else 41])}
                assert a[1] == EID.encode() and a[2] == 41 and env[3] == USER.encode()
                self.log.append("write" if write else "read")
                if self.mute:
                    continue
                if write and not self.code and not self.ignore:
                    self.register = a[3]
                d = (
                    (w.vi(1, self.code) if self.code else b"")
                    if write
                    else (w.vi(2, self.register) if self.register else b"")
                )
                for corr, kind in [
                    (b"stale", 64 if write else 42),
                    (env[1], 42 if write else 64),
                    (env[1], 64 if write else 42),
                ]:
                    await ws.send_bytes(
                        w.packet(
                            0x30,
                            w.string("message/" + USER) + w.ld(2, corr) + w.ld(kind, d),
                        )
                    )
        return ws

    async def event(self, val, topic=None):
        attr = w.vi(1, 41) + (w.vi(2, val) if val is not None else b"")
        await self.socket.send_bytes(
            w.packet(
                0x30,
                w.string(topic or "event/" + HUB)
                + w.ld(8, w.ld(1, EID.encode()) + w.ld(2, attr)),
            )
        )


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx, self.pin = make_cert(self.tmp.name)
        self.api = SimpleNamespace(
            dev_id=HUB,
            username=USER,
            token="offline-placeholder",
            is_connected=lambda: True,
        )
        self.pending = []
        self.observed = []
        self.e = asyncio.Event()
        self.g = object.__new__(TerncyGateway)
        g = self.g
        g.hass = Mock()
        g.api = self.api
        g.config_entry = SimpleNamespace(
            entry_id="one",
            options={
                "enable_mqtt_led": True,
                "mqtt_led_cert_sha256": self.pin,
                "button_led_bindings": {
                    EID: {"gateway_id": HUB, "mode": "independent"}
                },
            },
        )

        def spawn(c, *args):
            task = asyncio.create_task(c)
            self.pending.append(task)
            return task

        g.async_create_task = g.async_create_background_task = spawn
        g._stopped = False
        g._led_init()
        self.ch = g._led
        g._led_caps[EID] = (True, True)
        g._led_online.add(EID)
        g.update_listeners = lambda eid, attrs: self.observed.append(attrs[0]["value"])
        g._led_discovered = self.e.set

    async def server(self, ip="127.0.0.1", ctx=None):
        b = Broker()
        app = web.Application()
        app.router.add_get("/ws/mqtt", b.handler)
        r = web.AppRunner(app)
        await r.setup()
        site = web.TCPSite(r, ip, 0, ssl_context=ctx or self.ctx)
        await site.start()
        self.addAsyncCleanup(r.cleanup)
        port = r.addresses[0][1]
        return b, port

    async def go(self):
        b, p = await self.server()
        self.addAsyncCleanup(self.ch.stop)
        self.ch.route(HUB, "127.0.0.1", p)
        await asyncio.wait_for(self.e.wait(), 2)
        await self.until(lambda: self.observed and self.observed[-1] is False)
        return b, p

    async def until(self, check):
        async with asyncio.timeout(2):
            while not check():
                await asyncio.sleep(0.005)

    async def test_actual_switch_ha_api_and_wire(self):
        b, _ = await self.go()
        b.log.clear()
        ent = TerncyButtonLed(
            self.g,
            EID,
            TerncySwitchDescription(key="button_led", sub_key="button_led"),
            [],
        )
        ent._attr_available = True
        self.assertEqual(ent.unique_id, EID + "_button_led")
        await ent.async_turn_on()
        await ent.async_turn_off()
        self.assertEqual(b.log, ["write", "read", "write", "read"])
        self.assertFalse(hasattr(self.api, "set_attribute"))
        self.assertEqual(self.observed[-2:], [True, False])

    async def test_nonzero_ack_or_read_mismatch_not_success(self):
        b, _ = await self.go()
        b.code = 41
        b.log.clear()
        self.assertFalse(await self.g.async_set_button_led(EID, True))
        self.assertEqual(b.log, ["write"])
        b.code = 0
        b.ignore = True
        with patch("custom_components.terncy.core.led_channel.READBACK", (0, 0)):
            self.assertFalse(await self.g.async_set_button_led(EID, True))

    async def test_missing_value_requests_independent_read(self):
        b, _ = await self.go()
        b.register = 1
        await b.event(1)
        await self.until(lambda: self.observed[-1] is True)
        n = b.log.count("read")
        b.register = 0
        await b.event(None)
        await self.until(lambda: self.observed[-1] is False and b.log.count("read") > n)
        self.assertIn(None, self.observed[-2:])
        b.register = 1
        await b.event(None)
        await self.until(lambda: self.observed[-1] is True)
        # Absent value alone could also mean one. No relay writes in this test.
        self.assertNotIn("write", b.log)

    async def test_wrong_hub_topic_and_owned_options(self):
        b, _ = await self.go()
        await b.event(1, "event/another-hub")
        await asyncio.sleep(0.03)
        self.assertIs(self.observed[-1], False)
        self.g.config_entry.options["button_led_bindings"][EID]["gateway_id"] = (
            "another-hub"
        )
        self.assertFalse(await self.g.async_set_button_led(EID, True))
        self.assertNotIn("write", b.log)

    async def test_ip_migration_cancel_stale_io(self):
        old, p = await self.go()
        old.mute = True
        op = asyncio.create_task(self.g.async_set_button_led(EID, True))
        await self.until(lambda: "write" in old.log)
        other, p2 = await self.server("127.0.0.2")
        self.addAsyncCleanup(self.ch.stop)
        self.e.clear()
        gen = self.ch.generation
        self.ch.route("different-id", "127.0.0.2", p2)
        self.ch.route(HUB, "127.0.0.1", p)
        self.assertEqual(gen, self.ch.generation)
        self.ch.route(HUB, "127.0.0.2", p2)
        self.assertFalse(await asyncio.wait_for(op, 1))
        await asyncio.wait_for(self.e.wait(), 2)
        self.assertTrue(await self.g.async_set_button_led(EID, True))
        self.assertEqual(old.log.count("write"), 1)
        self.assertEqual(other.log.count("write"), 1)

    async def test_wrong_cert_sends_no_credentials(self):
        b, p = await self.server()
        self.ch.tls = __import__("aiohttp").Fingerprint(b"\xa0" * 32)
        with self.assertRaises(__import__("aiohttp").ServerFingerprintMismatch):
            await self.ch._session(self.ch.generation, ("127.0.0.1", p))
        self.assertEqual(b.log, [])
        self.assertFalse(self.e.is_set())

    async def test_connack_denial_never_ready(self):
        b, p = await self.server()
        b.reject_auth = True
        with self.assertRaises(ValueError):
            await self.ch._session(self.ch.generation, ("127.0.0.1", p))
        self.assertEqual(b.log, ["connect"])
        self.assertFalse(self.e.is_set())

    async def test_rpc_timeout_and_cleanup(self):
        b, _ = await self.go()
        b.mute = True
        with patch("custom_components.terncy.core.led_channel.LIMIT", 0.03):
            self.assertIsNone(await self.g.async_get_button_led(EID))
        self.assertFalse(self.ch.pending)

    def test_profiles(self):
        self.assertEqual(capability("TERNCY-WS10-D4", 10, 2, EID), (True, True))
        for model, fw, endpoint in [
            ("TERNCY-WS10-D4", 3, EID),
            ("TERNCY-WS10-D4", 10, EID[:-1] + "1"),
            ("TERNCY-WS04-D3", 10, EID[:-1] + "3"),
        ]:
            self.assertEqual(capability(model, fw, 2, endpoint), (True, False))
        self.assertEqual(capability("TERNCY-WS10-D4", 10, 4, EID), (False, False))

    def test_suback_connack_and_bounds(self):
        for bad in (b"", b"\1\0", b"\0\1", b"\0\5"):
            with self.assertRaises(ValueError):
                w.connack(0x20, bad)
        for bad in (b"\0\1\1", b"\0\1\x80\1", b"\0\2\1\1"):
            with self.assertRaises(ValueError):
                w.suback(0x90, bad)
        with self.assertRaises(ValueError):
            w.unpack(b"\x30\xff\xff\xff\xff")
        with self.assertRaises(ValueError):
            list(w.fields(b"\x12\xfe\x01"))
