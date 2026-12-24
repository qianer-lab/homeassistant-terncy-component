"""Actual HA OptionsFlowManager + local TLS-only fixture, no real gateway."""
import asyncio
import tempfile
import unittest
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from custom_components.terncy.config_flow import TerncyConfigFlow
from custom_components.terncy.core.certificate import configured_route
from test_mqtt_led import make_cert, HUB, USER


class CertificateEnrollmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_guided_flow_no_credentials_cancel_persist_and_mismatch(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as second:
            hass = HomeAssistant(directory)
            hass.config_entries = ConfigEntries(hass,{})
            first_ctx, first_pin = make_cert(directory)
            second_ctx, second_pin = make_cert(second)
            context = [first_ctx]
            sni = []
            payloads = []
            def select_cert(conn, hostname, _):
                sni.append(hostname)
                conn.context = context[0]
            first_ctx.set_servername_callback(select_cert)

            async def tls_only(reader, writer):
                try:
                    async with asyncio.timeout(2):
                        payloads.append(await reader.read(1024))
                finally:
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_server(tls_only, "127.0.0.1", 0, ssl=first_ctx)
            port=server.sockets[0].getsockname()[1]
            original_pin="ab"*32
            original_options={"enable_mqtt_led":True,"other_option":"preserved","mqtt_led_cert_sha256":original_pin,
                "button_led_bindings":{"key":{"gateway_id":HUB,"mode":"independent","no_native_led_binding_confirmed":True}}}
            entry=ConfigEntry(domain="terncy",entry_id="cert-fixture",unique_id=HUB,title="Fixture",
                source="user",version=1,minor_version=1,state=ConfigEntryState.LOADED,
                data={"identifier":HUB,"host":"127.0.0.1","port":port,"username":USER,"token":"must-never-be-sent"},
                options=original_options,discovery_keys=MappingProxyType({}),subentries_data=None)
            hass.config_entries._entries[entry.entry_id]=entry
            manager=hass.config_entries.options

            async def menu():
                result=await manager.async_init(entry.entry_id)
                self.assertEqual(result["type"],FlowResultType.MENU)
                return result["flow_id"]

            async def choose(fid,step):
                return await manager.async_configure(fid, {"next_step_id":step})

            async def start_review():
                fid=await menu()
                await choose(fid,"certificate")
                await choose(fid,"certificate_inspect")
                return fid

            async def confirm(fid, verified=True):
                return await manager.async_configure(fid,{"verification_method":"trusted_fingerprint","confirm_trust":verified})

            try:
                with patch("homeassistant.config_entries._async_get_flow_handler", new=AsyncMock(return_value=TerncyConfigFlow)):
                    # Opening options or ordinary settings makes no network call.
                    fid=await menu()
                    result=await choose(fid,"settings")
                    self.assertNotIn("mqtt_led_cert_sha256",result["data_schema"]({}))
                    self.assertEqual((await manager.async_configure(fid,result["data_schema"]({})))["type"],FlowResultType.CREATE_ENTRY)
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],original_pin)
                    self.assertEqual(sni,[])

                    # Inspect is opt-in, and cancelling review changes nothing.
                    fid=await start_review()
                    denied=await manager.async_configure(fid,{"inspect_now":False})
                    self.assertEqual(denied["errors"]["inspect_now"],"certificate_inspect_required")
                    self.assertEqual(sni,[])
                    review=await manager.async_configure(fid,{"inspect_now":True})
                    self.assertEqual(review["step_id"],"certificate_confirm")
                    self.assertEqual(review["description_placeholders"]["fingerprint"],first_pin)
                    self.assertEqual(review["description_placeholders"]["gateway"],HUB)
                    self.assertEqual(review["description_placeholders"]["previous"],original_pin)
                    self.assertEqual(len(sni),1)
                    manager.async_abort(fid)
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],original_pin)

                    # Exact review is persisted by real HA flow manager only after confirmation.
                    fid=await start_review()
                    await manager.async_configure(fid,{"inspect_now":True})
                    denied=await confirm(fid,False)
                    self.assertEqual(denied["errors"]["confirm_trust"],"certificate_verification_required")
                    self.assertEqual(len(sni),2)
                    saved=await confirm(fid)
                    self.assertEqual(saved["type"],FlowResultType.CREATE_ENTRY)
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],first_pin)
                    self.assertEqual(entry.options["button_led_bindings"],original_options["button_led_bindings"])
                    self.assertEqual(entry.options["other_option"],"preserved")
                    self.assertEqual(len(sni),3)

                    # Present a different public certificate during review; then
                    # swap it before confirmation. Never update the currently trusted pin.
                    context[0]=second_ctx
                    fid=await start_review()
                    review=await manager.async_configure(fid,{"inspect_now":True})
                    self.assertEqual(review["description_placeholders"]["fingerprint"],second_pin)
                    context[0]=first_ctx
                    result=await confirm(fid)
                    self.assertEqual(result["type"],FlowResultType.ABORT)
                    self.assertEqual(result["reason"],"certificate_review_changed")
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],first_pin)
                    self.assertEqual(len(sni),5)

                    # A changed configured route invalidates review before any alternate host is contacted.
                    fid=await start_review()
                    await manager.async_configure(fid,{"inspect_now":True})
                    hass.config_entries.async_update_entry(entry,data={**entry.data,"host":"127.0.0.2"})
                    result=await confirm(fid)
                    self.assertEqual(result["reason"],"certificate_review_changed")
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],first_pin)
                    self.assertEqual(len(sni),6)
                    hass.config_entries.async_update_entry(entry,data={**entry.data,"host":"127.0.0.1"})

                    # Inspection timeout cannot change stored trust or lead
                    # to a confirmation form.
                    fid=await start_review()
                    with patch("custom_components.terncy.config_flow.inspect_public_leaf",
                               new=AsyncMock(side_effect=TimeoutError)):
                        failed=await manager.async_configure(fid,{"inspect_now":True})
                    self.assertEqual(failed["errors"]["base"],"certificate_inspect_failed")
                    self.assertEqual(failed["step_id"],"certificate_inspect")
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],first_pin)
                    manager.async_abort(fid)

                    # The advanced and CA methods require explicit confirmation too.
                    fid=await menu()
                    await choose(fid,"certificate")
                    await choose(fid,"certificate_manual")
                    invalid=await manager.async_configure(fid,{"mqtt_led_cert_sha256":"bad","confirm_trust":True})
                    self.assertEqual(invalid["errors"]["mqtt_led_cert_sha256"],"invalid_pin")
                    denied=await manager.async_configure(fid,{"mqtt_led_cert_sha256":second_pin,"confirm_trust":False})
                    self.assertEqual(denied["errors"]["confirm_trust"],"certificate_verification_required")
                    manager.async_abort(fid)
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],first_pin)

                    fid=await menu()
                    await choose(fid,"certificate")
                    await choose(fid,"certificate_ca")
                    denied=await manager.async_configure(fid,{"confirm_ca":False})
                    self.assertEqual(denied["errors"]["confirm_ca"],"certificate_verification_required")
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],first_pin)
                    saved=await manager.async_configure(fid,{"confirm_ca":True})
                    self.assertEqual(saved["type"],FlowResultType.CREATE_ENTRY)
                    self.assertEqual(entry.options["mqtt_led_cert_sha256"],"")
                    self.assertEqual(entry.options["button_led_bindings"],original_options["button_led_bindings"])
                    self.assertEqual(len(sni),6)

                async with asyncio.timeout(3):
                    while len(payloads)<len(sni):
                        await asyncio.sleep(.01)
                self.assertEqual(sni,[HUB+".local"]*6)
                self.assertEqual(payloads,[b""]*6)  # No application bytes, credentials or HTTP.
            finally:
                server.close()
                await server.wait_closed()

    def test_route_is_saved_numeric_address_not_user_url(self):
        for data in ({"identifier":"fake.local/path","host":"127.0.0.1","port":443},
                     {"identifier":HUB,"host":"https://127.0.0.1","port":443},
                     {"identifier":HUB,"host":"0.0.0.0","port":443},
                     {"identifier":HUB,"host":"127.0.0.1","port":True}):
            with self.assertRaises(ValueError):
                configured_route(data)
