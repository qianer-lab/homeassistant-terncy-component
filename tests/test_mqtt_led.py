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
        self.registers = {}
        self.code = 0
        self.read_code = 0
        self.reject_auth = False
        self.ignore = False
        self.mute = False
        self.mute_reads = set()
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
                eid = a[1].decode()
                assert (eid == EID or eid in self.registers) and a[2] == 41 and env[3] == USER.encode()
                self.log.append("write" if write else "read")
                if self.mute or (not write and eid in self.mute_reads):
                    continue
                if write and not self.code and not self.ignore:
                    if eid in self.registers:
                        self.registers[eid] = a[3]
                    else:
                        self.register = a[3]
                value = self.registers.get(eid, self.register)
                d = (
                    (w.vi(1, self.code) if self.code else b"")
                    if write
                    else (w.vi(1, self.read_code) if self.read_code else (w.vi(2, value) if value else b""))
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
        g.logger = Mock()
        g.api = self.api
        g.config_entry = SimpleNamespace(
            entry_id="one",
            options={
                "enable_mqtt_led": True,
                "mqtt_led_cert_sha256": self.pin,
                "button_led_bindings": {
                    EID: {"gateway_id": HUB, "mode": "independent", "no_native_led_binding_confirmed": True}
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
        g.add_led_listener(EID, lambda attrs: self.observed.append(attrs[0]["value"]))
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

    async def test_manual_write_requires_current_per_key_native_clearance(self):
        b, _ = await self.go()
        b.log.clear()
        cfg = self.g.config_entry.options["button_led_bindings"][EID]
        for subst in (None, 1, "true", False):
            cfg.pop("no_native_led_binding_confirmed", None)
            if subst is not None:
                cfg["no_native_led_binding_confirmed"] = subst
            self.assertEqual(self.g.button_led_mode(EID), "factory")
            self.assertFalse(await self.g.async_set_button_led(EID, True))
        cfg["no_native_led_binding_confirmed"] = True
        async with self.ch.lock:
            queued = asyncio.create_task(self.g.async_set_button_led(EID, True))
            await asyncio.sleep(.02)
            self.assertFalse(queued.done())
            cfg.pop("no_native_led_binding_confirmed")
        self.assertFalse(await queued)
        self.assertNotIn("write", b.log)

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
        self.assertNotIn(None, self.observed[-2:])
        b.register = 1
        await b.event(None)
        await self.until(lambda: self.observed[-1] is True)
        # Absent value alone could also mean one. No relay writes in this test.
        self.assertNotIn("write", b.log)

    async def test_missing_value_failed_read_becomes_unknown_but_not_off(self):
        b, _ = await self.go()
        b.register = 1
        await b.event(1)
        await self.until(lambda: self.observed[-1] is True)
        b.mute_reads.add(EID)
        with patch("custom_components.terncy.core.led_channel.LIMIT", .06):
            await b.event(None)
            await asyncio.sleep(.025)
            self.assertIs(self.observed[-1],True)
            await self.until(lambda: self.observed[-1] is None)
        self.assertNotIn("write",b.log)
        b.mute_reads.clear()
        b.register = 0
        self.assertIs(await self.g.async_get_button_led(EID),False)
        self.assertIs(self.observed[-1], False)

    async def test_slow_unrelated_periodic_read_must_not_delay_led_write(self):
        b, _ = await self.go()
        other = EID[:-2] + "03"
        b.registers[other] = 1
        self.g._led_caps[other] = (True, True)
        self.g._led_online.add(other)
        self.g.config_entry.options["button_led_bindings"][other] = {
            "gateway_id":HUB,"mode":"independent","no_native_led_binding_confirmed":True,
        }
        b.mute_reads.add(other)
        b.log.clear()
        with patch("custom_components.terncy.core.led_channel.LIMIT",1.2):
            poll = asyncio.create_task(self.g.async_poll_button_led(other))
            await self.until(lambda: b.log.count("read") == 1)
            self.assertFalse(poll.done())
            # True means actual ACK + independent readback, not an optimistic value.
            try:
                self.assertTrue(await asyncio.wait_for(self.g.async_set_button_led(EID,True),.45))
                self.assertFalse(poll.done())
                self.assertEqual(b.register,1)
                self.assertEqual(b.registers[other],1)
            finally:
                await poll

    async def test_independent_poll_only_reads_and_revokes_queued_work(self):
        b, _ = await self.go()
        b.log.clear()
        b.register = 1
        self.assertIs(await self.g.async_poll_button_led(EID), True)
        self.assertIs(self.observed[-1], True)
        b.register = 0
        self.assertIs(await self.g.async_poll_button_led(EID), False)
        self.assertIs(self.observed[-1], False)
        self.assertEqual(b.log, ["read", "read"])

        async with self.ch.endpoint_lock(EID):
            queued = asyncio.create_task(self.g.async_poll_button_led(EID))
            await asyncio.sleep(.02)
            self.assertFalse(queued.done())
            self.g.config_entry.options["button_led_bindings"].clear()
        self.assertIsNone(await queued)
        self.assertEqual(b.log, ["read", "read"])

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
        self.assertEqual(capability("TERNCY-WS10-D4", 10, 2, EID), (True, False))
        for model, fw, endpoint in [
            ("TERNCY-WS10-D4", 3, EID),
            ("TERNCY-WS10-D4", 10, EID[:-1] + "1"),
            ("TERNCY-WS04-D3", 10, EID[:-1] + "3"),
        ]:
            self.assertEqual(capability(model, fw, 2, endpoint), (True, False))
        self.assertEqual(capability("TERNCY-WS10-D4", 10, 4, EID), (False, False))

    async def test_dynamic_read_proof_for_known_and_unknown_family(self):
        # Simulated actual endpoint -- no command is issued in Factory mode.
        g = self.g
        g.config_entry.options["button_led_bindings"] = {}
        g._led_models[EID] = ("device", "TERNCY-WS10-D4", "10")
        g._led_caps[EID] = (True, False)
        b, _ = await self.go()
        await self.until(lambda: g.button_led_supported(EID))
        self.assertNotIn("write", b.log)
        self.assertFalse(await g.async_set_button_led(EID, True))
        # User explicitly selects independent control.
        g.config_entry.options["button_led_bindings"][EID] = {"gateway_id": HUB, "mode": "independent", "no_native_led_binding_confirmed": True}
        self.assertTrue(await g.async_set_button_led(EID, True))
        self.assertTrue(await g.async_set_button_led(EID, False))
        # Unknown family must show explicit read value, never omitted zero
        # or wrong/unrelated report. A positive observed read qualifies.
        g._led_models[EID] = ("device", "TERNCY-WS99-D4", "1")
        g._led_caps[EID] = (True, False)
        g._led_probe(EID)
        await self.until(lambda: EID not in g._led_probes)
        self.assertFalse(g.button_led_supported(EID))
        self.assertFalse(await g.async_set_button_led(EID, True))
        await b.event(1, "event/another-hub")
        self.assertFalse(g.button_led_supported(EID))
        b.register = 1
        await b.event(1)
        await self.until(lambda: g.button_led_supported(EID))
        self.assertTrue(await g.async_set_button_led(EID, False))

    def test_bs01_g3_excluded_from_indicator_probes(self):
        g = self.g
        g._led_up = True
        with patch.object(g, "_led_probe") as probe:
            for profile, key in zip((2, 4, 6), ("01", "02", "03")):
                eid = "0011223344556677-" + key
                self.assertEqual(capability("TERNCY-BS01-G3", 1, profile, eid), (False, False))
                g._led_device_seen("TERNCY-BS01-G3", {"id": "fixture-excluded", "version": 1},
                                   {"id": eid, "profile": profile}, True)
                self.assertFalse(g.button_led_readable(eid))
                self.assertFalse(g.button_led_supported(eid))
                self.assertNotIn(eid, g._led_online)
                self.assertNotIn(eid, g._led_probes)
                self.assertNotIn(eid, g._led_probe_retry)
            probe.assert_not_called()

    async def test_all_switch_read_only_discovery_other_bs(self):
        g = self.g
        b, _ = await self.go()
        model = "TERNCY-BS99-FIXTURE"
        keys = [EID[:-2] + n for n in ("01", "02", "03")]
        profiles = (2, 4, 6)
        b.log.clear()
        for i, (key, profile) in enumerate(zip(keys, profiles)):
            self.assertEqual(capability(model, 1, profile, key), (True, False))
            b.registers[key] = 0 if i == 1 else 1
            g._led_device_seen(model, {"id": "fixture-bs-other", "version": 1},
                               {"id": key, "profile": profile}, True)
        await self.until(lambda: g.button_led_supported(keys[0]) and g.button_led_supported(keys[2]))
        await self.until(lambda: keys[1] in g._led_probe_retry)
        self.assertFalse(g.button_led_supported(keys[1]))
        self.assertTrue(all(key in g._led_probe_only for key in keys))
        self.assertIn("read", b.log)
        # An omitted scalar cannot prove a new model until an explicit read.
        b.registers[keys[1]] = 1
        g._led_probe(keys[1], urgent=True)
        await self.until(lambda: all(g.button_led_supported(key) for key in keys))
        for key in keys:
            self.assertFalse(g.button_led_can_write(key))
            g.config_entry.options["button_led_bindings"][key] = {
                "gateway_id": HUB, "mode": "independent", "no_native_led_binding_confirmed": True}
            self.assertEqual(g.button_led_mode(key), "factory")
            self.assertFalse(await g.async_set_button_led(key, True))
        self.assertNotIn("write", b.log)
        self.assertEqual(capability("TERNCY-WS88-X", 1, 4, keys[0]), (True, False))
        self.assertEqual(capability("TERNCY-BUTTON", 1, 6, keys[0]), (True, False))
        self.assertEqual(capability(model, 1, 1, keys[0]), (False, False))
        self.assertEqual(capability(model, 1, 5, keys[0]), (False, False))
        self.assertEqual(capability(model, 1, 6, EID[:-2] + "00"), (False, False))

    async def test_proof_persists_exact_identity_but_needs_fresh_typed_read(self):
        from homeassistant.core import HomeAssistant
        from custom_components.terncy.core.led_proof import LedProofs
        g = self.g
        g.hass = HomeAssistant(self.tmp.name)
        await g._led_load_proofs()
        key = EID[:-2] + "02"
        g._led_online = {key}
        g._led_caps.clear()
        identity = ("fixture-device", "TERNCY-WS99-D4", "1")
        g._led_models[key] = identity
        g._led_caps[key] = (True, False)
        b, p = await self.server()
        self.addAsyncCleanup(self.ch.stop)
        b.registers[key] = 1
        self.ch.route(HUB, "127.0.0.1", p)
        await self.until(lambda: g.button_led_supported(key))
        self.assertTrue(g._led_proofs.proved(key, identity))
        await g._led_stop_safe()
        # New Store/gateway session, same exact physical identity. The old
        # on-state must never be restored or authorize a write by itself.
        g._led_proofs = LedProofs(HUB, self.pin)
        await g._led_load_proofs()
        self.assertTrue(g._led_proofs.proved(key, identity))
        self.assertFalse(g._led_proofs.proved(key, ("fixture-device","TERNCY-WS99-D4","2")))
        self.assertFalse(g._led_proofs.proved(key[:-2]+"01", identity))
        for gateway, pin, entry in (("box-fixture-other",self.pin,"one"), (HUB,"different-pin","one"), (HUB,self.pin,"other-entry")):
            wrong = LedProofs(gateway,pin)
            await wrong.load(g.hass,entry)
            self.assertFalse(wrong.proved(key,identity))
        self.assertFalse(g._led_proofs.proved(key,("fixture-device","TERNCY-WS99-D4",None)))
        self.assertFalse(g.button_led_supported(key))
        self.assertIsNone(g._led_state[key])
        b.registers[key] = 0
        b.read_code = 41
        with patch("custom_components.terncy.core.led_gateway.PROBE_RETRY", (.12, .12, .12)):
            self.ch.route(HUB, "127.0.0.1", p)
            await self.until(lambda: key in g._led_probe_retry)
            self.assertFalse(g.button_led_supported(key))
            self.assertFalse(await g.async_set_button_led(key, True))
            b.read_code = 0  # typed success with omitted scalar zero
            await self.until(lambda: g.button_led_supported(key))
        self.assertIs(g._led_state[key],False)
        self.assertNotIn("write",b.log)
        # Version change removes old history. Omitted zero is not newly
        # sufficient, even though that endpoint previously qualified.
        g._led_device_seen("TERNCY-WS99-D4", {"id":"fixture-device","version":"2"},
                           {"id":key,"profile":2},True)
        await self.until(lambda: key in g._led_probe_retry)
        self.assertFalse(g.button_led_supported(key))
        self.assertFalse(g._led_proofs.proved(key, identity))
        self.assertFalse(await g.async_set_button_led(key, True))
        # True offline never keeps retrying or pretends to be pending.
        g._led_offline(key)
        self.assertFalse(g.button_led_online(key))
        self.assertNotIn(key,g._led_probe_retry)
        self.assertFalse(g.button_led_available(key))
        await g._led_stop_safe()

    async def test_exact_ws04_d2_off_read_and_reload_no_factory_write(self):
        g = self.g
        g.config_entry.options["button_led_bindings"] = {}
        g._led_online.clear()
        g._led_caps.clear()
        b,p = await self.server()
        self.addAsyncCleanup(self.ch.stop)
        keys = [EID[:-2]+n for n in ("01","02")]
        for k in keys:
            g._led_models[k] = ("fixture-panel","TERNCY-WS04-D2","1")
            g._led_caps[k] = capability("TERNCY-WS04-D2",1,2,k)
            g._led_online.add(k)
            b.registers[k] = 0
        # Initially both actual LEDs dark, typed read responses omit zero.
        self.ch.route(HUB,"127.0.0.1",p)
        await self.until(lambda: all(g.button_led_supported(k) for k in keys))
        self.assertTrue(all(g._led_state[k] is False for k in keys))
        self.assertEqual(capability("TERNCY-WS04-D2",1,2,EID), (False,False))
        for k in keys:
            self.assertFalse(await g.async_set_button_led(k, True))
        await self.ch.stop()
        self.assertTrue(all(not g.button_led_supported(k) for k in keys))
        b.read_code = 41
        with patch("custom_components.terncy.core.led_gateway.PROBE_RETRY", (.10,.15,.2)):
            self.ch.route(HUB,"127.0.0.1",p)
            await self.until(lambda: all(k in g._led_probe_retry for k in keys))
            self.assertTrue(all(not g.button_led_supported(k) for k in keys))
            b.read_code = 0
            await self.until(lambda: all(g.button_led_supported(k) for k in keys))
        self.assertTrue(all(g._led_state[k] is False for k in keys))
        self.assertNotIn("write",b.log)

    async def test_sanitized_model_diagnostic_distinguishes_explicit_omitted_error(self):
        g=self.g
        b,_=await self.go()
        g._led_models[EID]=("fixture-device","TERNCY-WS04-D2","1")
        with self.assertLogs("custom_components.terncy.core.led_channel",level="DEBUG") as lines:
            b.register=1
            self.assertIs(await g.async_get_button_led(EID),True)
            b.register=0
            self.assertIs(await g.async_get_button_led(EID),False)
            b.read_code=41
            self.assertIsNone(await g.async_get_button_led(EID))
            b.mute_reads.add(EID)
            self.assertIsNone(await g.async_get_button_led(EID,timeout=.05))
        joined="\n".join(lines.output)
        for result in ("kind=42 result=explicit_1","kind=42 result=omitted_zero",
                       "kind=42 result=typed_error_or_invalid","kind=none result=timeout"):
            self.assertIn("model=TERNCY-WS04-D2 "+result,joined)
        for private in (HUB,EID,USER,self.api.token,"fixture-device"):
            self.assertNotIn(private,joined)
        self.assertNotIn("write",b.log)

    async def test_bulk_probe_prioritizes_bound_key_and_excludes_offline(self):
        g = self.g
        g._led_caps.clear()
        g._led_online.clear()
        b,p = await self.server()
        self.addAsyncCleanup(self.ch.stop)
        # Six unbound unknown-family endpoints fail; bound known-family key
        # is deliberately last in snapshot order. One extra key is offline.
        for n in range(6):
            key = f"abcdef12340000{n:02x}-01"
            b.registers[key] = 0
            b.mute_reads.add(key)
            g._led_models[key] = ("fixture-"+str(n),"TERNCY-WS04-D2","1")
            g._led_caps[key] = (True,False)
            if n != 5:
                g._led_online.add(key)
        offline = "abcdef1234000005-01"
        g._led_models[EID] = ("fixture-bound","TERNCY-WS10-D4","10")
        g._led_online.add(EID)
        g._led_caps[EID] = (True,False)
        with patch("custom_components.terncy.core.led_channel.LIMIT", .6):
            self.ch.route(HUB,"127.0.0.1",p)
            async with asyncio.timeout(.45):
                while not g.button_led_supported(EID):
                    await asyncio.sleep(.005)
            self.assertFalse(g.button_led_online(offline))
            self.assertNotIn(offline,g._led_probes)
            self.assertNotIn(offline,g._led_probe_retry)
            self.assertFalse(any(g.button_led_supported(k) for k in b.registers))
        self.assertNotIn("write",b.log)

    async def test_long_pending_retries_and_reload_only_read(self):
        g = self.g
        g._led_models[EID] = ("fixture-device", "TERNCY-WS10-D4", "10")
        g._led_caps[EID] = (True,False)
        b,p = await self.server()
        self.addAsyncCleanup(self.ch.stop)
        b.mute_reads.add(EID)
        with (patch("custom_components.terncy.core.led_channel.LIMIT", .03),
              patch("custom_components.terncy.core.led_gateway.PROBE_RETRY", (.10,.15,.20))):
            self.ch.route(HUB,"127.0.0.1",p)
            await self.until(lambda: EID in g._led_probe_retry)
            self.assertFalse(g.button_led_supported(EID))
            self.assertEqual(b.log.count("read"),3)
            b.mute_reads.clear()
            await self.until(lambda: g.button_led_supported(EID))
            self.assertIs(g._led_state[EID],False)
        self.assertNotIn("write",b.log)

    async def test_reconnect_probe_retries_lost_response_without_writes(self):
        g = self.g
        g.config_entry.options["button_led_bindings"] = {}
        g._led_models[EID] = ("fixture-device", "TERNCY-WS10-D4", "10")
        g._led_caps[EID] = (True, False)
        b, p = await self.server()
        b.mute_reads.add(EID)
        self.addAsyncCleanup(self.ch.stop)
        with patch("custom_components.terncy.core.led_channel.LIMIT",.06):
            self.ch.route(HUB,"127.0.0.1",p)
            await self.until(lambda: b.log.count("read") == 1)
            await asyncio.sleep(.10)
            self.assertFalse(g.button_led_supported(EID))
            b.mute_reads.clear()
            await self.until(lambda: g.button_led_supported(EID))
        self.assertGreaterEqual(b.log.count("read"),2)
        self.assertNotIn("write",b.log)

    async def test_all_known_keys_are_independently_writable_after_reads(self):
        g = self.g
        g.config_entry.options["button_led_bindings"] = {}
        g._led_caps.clear()
        g._led_online.clear()
        keys = {}
        for prefix, model, count in (("0011223344556677", "TERNCY-WS10-D4", 4), ("1122334455667788", "TERNCY-WS04-D3", 3)):
            for n in range(1, count + 1):
                eid = f"{prefix}-{n:02}"
                keys[eid] = 0
                g._led_models[eid] = (prefix, model, "10")
                g._led_caps[eid] = capability(model, "10", 2, eid)
                g._led_online.add(eid)
        b, p = await self.server()
        b.registers.update(keys)
        self.addAsyncCleanup(self.ch.stop)
        self.ch.route(HUB, "127.0.0.1", p)
        await self.until(lambda: all(g.button_led_supported(eid) for eid in keys))
        self.assertEqual(b.log.count("read"), len(keys))
        self.assertNotIn("write", b.log)
        for eid in keys:
            g.config_entry.options["button_led_bindings"][eid] = {"gateway_id": HUB, "mode": "independent", "no_native_led_binding_confirmed": True}
            ent = TerncyButtonLed(g, eid, TerncySwitchDescription(key="button_led",sub_key="button_led"), [])
            ent._attr_available = True
            self.assertEqual(ent.unique_id, eid + "_button_led")
            await ent.async_turn_on()
            self.assertEqual([k for k,v in b.registers.items() if v], [eid])
            await ent.async_turn_off()
            self.assertFalse(any(b.registers.values()))

    def test_every_key_candidate_but_never_preapproved(self):
        for model, count in (("TERNCY-WS01-D1", 1), ("TERNCY-WS02-D2", 2), ("TERNCY-WS04-D3", 3), ("TERNCY-WS10-D4", 4)):
            for n in range(1, count + 1):
                self.assertEqual(capability(model, 10, 2, EID[:-2] + f"{n:02}"), (True, False))
        for model in ("TERNCY-PLUG", "TERNCY-DIAL", "TERNCY-RELAY", None):
            self.assertEqual(capability(model, 10, 2, EID), (False, False))
        self.assertEqual(capability("TERNCY-WS04-D3", 10, 2, EID), (False, False))
        self.assertEqual(capability("TERNCY-WS10-D4", 10, 2, EID[:-2] + "00"), (False, False))
        body = w.ld(2, b"correlation") + w.ld(42, b"")
        self.assertEqual(w.result(body), ("correlation", 42, 0))
        self.assertEqual(w.result(body, explicit_read=True), ("correlation", 42, None))
        bad = w.ld(2, b"correlation") + w.ld(42, w.vi(3, 1))
        with self.assertRaises(ValueError):
            w.result(bad)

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
