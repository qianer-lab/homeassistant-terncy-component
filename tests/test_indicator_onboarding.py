"""Selective repeatable LED onboarding, synthetic devices and actual Core options form."""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from custom_components.terncy.binding import BINDINGS, ENABLE, UNBOUND_CONFIRMED
from custom_components.terncy.config_flow import (
    TerncyConfigFlow, eligible_indicator_endpoints, batch_indicator_options,
)


def fixture():
    opts = {ENABLE: True, "unrelated": "keep", BINDINGS: {
        "follow":{"mode":"follow","gateway_id":"fixture","targets":["light.fixture"]},
        "independent":{"mode":"independent","gateway_id":"fixture",UNBOUND_CONFIRMED:True},
    }}
    modes = {"a":"factory","b":"factory","read_only":"factory","offline":"factory",
             "follow":"follow","independent":"independent"}
    gw=SimpleNamespace(unique_id="fixture",parsed_devices={x:object() for x in modes},
        button_led_mode=lambda x:modes[x],button_led_can_write=lambda x:x!="read_only",
        button_led_available=lambda x:x!="offline",led_button_label=lambda x:"Panel · "+x)
    return opts,modes,gw


class IndicatorOnboardingTests(unittest.IsolatedAsyncioTestCase):
    def test_selection_does_not_claim_other_or_existing_endpoints(self):
        opts,modes,gw=fixture()
        offered=eligible_indicator_endpoints(gw,opts)
        self.assertEqual(offered,["a","b"])
        changed=batch_indicator_options(gw,opts,["b"],True,offered)
        self.assertEqual(changed[BINDINGS]["b"],{"mode":"independent","gateway_id":"fixture",UNBOUND_CONFIRMED:True})
        self.assertNotIn("b",opts[BINDINGS])
        self.assertNotIn("a",changed[BINDINGS])
        self.assertEqual(changed[BINDINGS]["follow"],opts[BINDINGS]["follow"])
        self.assertEqual(changed["unrelated"],"keep")
        modes["b"]="independent"
        modes["new"]="factory"
        gw.parsed_devices["new"]=object()
        fresh=eligible_indicator_endpoints(gw,changed)
        self.assertEqual(fresh,["a","new"])
        later=batch_indicator_options(gw,changed,["new"],True,fresh)
        self.assertIn("new",later[BINDINGS])
        self.assertNotIn("a",later[BINDINGS])
        for requested in (["read_only"],["offline"],["follow"],["b"],["new","new"],[]):
            with self.assertRaises(ValueError):
                batch_indicator_options(gw,changed,requested,True,fresh)
        with self.assertRaises(ValueError):
            batch_indicator_options(gw,changed,["new"],True,offered)
        with self.assertRaises(ValueError):
            batch_indicator_options(gw,changed,["new"],False,fresh)

    async def test_actual_options_flow_selected_only(self):
        opts,_,gw=fixture()
        with tempfile.TemporaryDirectory() as path:
            hass=HomeAssistant(path)
            fake=Mock(spec=config_entries.ConfigEntry)
            fake.entry_id,fake.domain,fake.options,fake.data="bench","terncy",opts,{}
            hass.config_entries=Mock(spec=config_entries.ConfigEntries)
            hass.config_entries.async_get_known_entry.return_value=fake
            await dr.async_get(hass).async_load()
            hass.data["terncy"]={"bench":gw}
            flow=TerncyConfigFlow.async_get_options_flow(fake)
            flow.hass,flow.handler=hass,fake.entry_id
            form=await flow.async_step_enable_indicators()
            self.assertEqual(form["step_id"],"enable_indicators")
            failed=await flow.async_step_enable_indicators({"endpoints":["a"],UNBOUND_CONFIRMED:False})
            self.assertEqual(failed["errors"][UNBOUND_CONFIRMED],"check_native_binding")
            result=await flow.async_step_enable_indicators({"endpoints":["a"],UNBOUND_CONFIRMED:True})
            self.assertEqual(result["type"],"create_entry")
            self.assertIn("a",result["data"][BINDINGS])
            self.assertNotIn("b",result["data"][BINDINGS])
            self.assertEqual(result["data"][BINDINGS]["follow"],opts[BINDINGS]["follow"])
            self.assertNotIn("a",opts[BINDINGS])


if __name__ == "__main__":
    unittest.main()
