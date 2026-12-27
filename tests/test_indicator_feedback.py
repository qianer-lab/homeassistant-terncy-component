"""M3 feedback-only semantics on real HA Core; all gateways and entities synthetic."""
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS, MappingProxyType
import unittest
from unittest.mock import AsyncMock

import voluptuous as vol
from homeassistant import loader
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.terncy.binding import target_state
from custom_components.terncy.binding_migration import _install_blueprint, MigrationError
from custom_components.terncy.native_binding import register_native_binding_service


class FeedbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hass = h = HomeAssistant(self.tmp.name)
        loader.async_setup(h)
        h.config_entries = ConfigEntries(h, {})
        self.reg = er.async_get(h)
        devreg = dr.async_get(h)
        await self.reg.async_load()
        await devreg.async_load()
        entry = ConfigEntry(domain="terncy", entry_id="fixture-entry", unique_id="fixture-hub",
            title="Fixture", source="user", version=1, minor_version=1,
            state=ConfigEntryState.LOADED, data={}, options={},
            discovery_keys=MappingProxyType({}), subentries_data=None)
        h.config_entries._entries[entry.entry_id] = entry
        dev = devreg.async_get_or_create(config_entry_id=entry.entry_id,
            identifiers={("terncy", "fixture-endpoint")}, name="Fixture key")
        self.indicator = self.reg.async_get_or_create("switch", "terncy", "fixture-endpoint_button_led",
            config_entry=entry, device_id=dev.id, suggested_object_id="fixture_led").entity_id
        self.cover = self.register("cover", "fixture_blind", platform="terncy")
        self.fan = self.register("fan", "fixture_fan")
        self.light = self.register("light", "fixture_light")
        self.binary = self.register("binary_sensor", "fixture_contact")
        self.helper = self.register("input_boolean", "fixture_helper")
        self.measured = False
        async def measure(_):
            return self.measured
        async def write(_, value):
            self.measured = value
            return True
        self.gateway = NS(config_entry=entry, unique_id=entry.unique_id,
            button_led_mode=lambda _: "independent", button_led_available=lambda _: True,
            button_led_can_write=lambda _: True, async_get_button_led=AsyncMock(side_effect=measure),
            async_set_button_led=AsyncMock(side_effect=write))
        h.data["terncy"] = {entry.entry_id: self.gateway}
        h.states.async_set(self.indicator, "off")
        register_native_binding_service(h)
        self.actuations = []
        @callback
        def act(call):
            self.actuations.append((call.domain, call.service))
        for d, names in (("cover", ("open_cover", "close_cover", "stop_cover")),
                         ("fan", ("turn_on", "turn_off", "toggle")),
                         ("light", ("turn_on", "turn_off")),
                         ("input_boolean", ("turn_on", "turn_off"))):
            for name in names:
                h.services.async_register(d, name, act)

    def register(self, domain, slug, platform="fixture"):
        return self.reg.async_get_or_create(domain, platform, slug, suggested_object_id=slug).entity_id

    async def follow(self, targets, **data):
        await self.hass.services.async_call("terncy", "native_indicator_feedback",
            {"indicator": self.indicator, "targets": targets, **data}, blocking=True)

    async def test_actual_blueprint_cover_moves_to_terminal_and_never_actuates_sources(self):
        h = self.hass
        _install_blueprint(h, feedback_only=True)
        h.states.async_set(self.cover, "closed")
        row = {"id": "m3_fixture", "alias": "M3 fixture", "use_blueprint": {
            "path": "terncy/indicator_feedback.yaml",
            "input": {"indicator": self.indicator, "targets": [self.cover]}}}
        self.assertTrue(await async_setup_component(h, "automation", {"automation": [row]}))
        await h.async_start()
        await h.async_block_till_done()
        self.assertEqual(h.states.get("automation.m3_fixture").state, "on")
        self.gateway.async_set_button_led.reset_mock()
        try:
            for state, level, writes in (("opening", False, 0), ("open", True, 1),
                    ("closing", True, 1), ("unknown", True, 1), ("unavailable", True, 1),
                    ("closed", False, 2)):
                h.states.async_set(self.cover, state)
                await h.async_block_till_done()
                self.assertIs(self.measured, level, state)
                self.assertEqual(self.gateway.async_set_button_led.await_count, writes, state)
            h.bus.async_fire("terncy_led_button_pressed", {"source": "fixture-endpoint", "click_times": 1})
            await h.async_block_till_done()
            self.assertEqual(self.actuations, [])
        finally:
            await h.async_stop(force=True)

    async def test_multi_target_three_valued_and_inversion(self):
        h = self.hass
        for agg, c, f, want in [
            ("any","closed","off",False), ("any","opening","off",None), ("any","closing","on",True),
            ("all","open","on",True), ("all","closing","on",None), ("all","opening","off",False),
            ("any","unavailable","off",None), ("all","open","unknown",None),
        ]:
            h.states.async_set(self.cover,c)
            h.states.async_set(self.fan,f)
            ids={e:self.reg.async_get(e).id for e in (self.cover,self.fan)}
            cfg={"aggregate":agg,"targets":[self.cover,self.fan],"target_registry_ids":ids}
            self.assertIs(target_state(h,cfg,feedback=True),want)
            self.assertIsNone(target_state(h,cfg,for_control=True,feedback=True))
            self.measured = want if want is not None else True
            self.gateway.async_set_button_led.reset_mock()
            await self.follow([self.cover,self.fan],aggregate=agg,invert_led=True)
            self.assertEqual(self.gateway.async_set_button_led.await_count, 0 if want is None else 1)
        self.assertEqual(self.actuations, [])

    async def test_control_is_separate_and_unrecognized_or_redacted_sources_cannot_write(self):
        h = self.hass
        h.states.async_set(self.fan,"on")
        with self.assertRaises((vol.Invalid, HomeAssistantError)):
            await self.follow([self.fan],press=True)
        # The old service cannot use new feedback-only domains for press or state mirroring.
        await h.services.async_call("terncy","native_indicator_binding",{
            "indicator":self.indicator,"targets":[self.fan],"press":True,
            "entry_id":"fixture-entry","gateway_id":"fixture-hub","endpoint":"fixture-endpoint",
            "device_id":self.reg.async_get(self.indicator).device_id},blocking=True)
        await h.services.async_call("terncy","native_indicator_binding",{
            "indicator":self.indicator,"targets":[self.fan]},blocking=True)
        bad = self.register("sensor","fixture_number")
        h.states.async_set(bad, "1")
        await self.follow([bad])
        await self.follow([self.indicator])
        h.states.async_set(self.fan,"on",{"entity_id":[self.light]})
        await self.follow([self.fan])
        self.gateway.async_set_button_led.assert_not_awaited()
        self.assertEqual(self.actuations, [])

    async def test_movement_during_read_and_persisted_source_identity(self):
        h=self.hass
        h.states.async_set(self.cover,"open")
        async def movement(_):
            h.states.async_set(self.cover,"closing")
            return False
        self.gateway.async_get_button_led.side_effect = movement
        await self.follow([self.cover])
        self.gateway.async_set_button_led.assert_not_awaited()
        self.gateway.async_get_button_led.side_effect = None
        self.gateway.async_get_button_led.return_value = False
        h.states.async_set(self.cover,"open")
        await self.follow([self.cover], target_registry_ids={self.cover:"not-the-real-id"})
        self.gateway.async_set_button_led.assert_not_awaited()

    async def test_binary_helpers_and_unwritable_indicators(self):
        h=self.hass
        h.states.async_set(self.binary,"off")
        h.states.async_set(self.helper,"on")
        await self.follow([self.binary,self.helper])
        self.gateway.async_set_button_led.assert_awaited_once_with("fixture-endpoint", True)
        self.gateway.button_led_can_write=lambda _:False
        h.states.async_set(self.helper,"off")
        await self.follow([self.binary,self.helper])
        self.assertTrue(self.measured)
        self.assertEqual(self.actuations, [])

    async def test_independent_blueprint_install_preserves_edits(self):
        h=self.hass
        _install_blueprint(h)
        old=Path(h.config.path("blueprints","automation","terncy","indicator.yaml"))
        old.write_text("# my customized blueprint\n")
        _install_blueprint(h,feedback_only=True)
        new=old.with_name("indicator_feedback.yaml")
        self.assertIn("native_indicator_feedback",new.read_text())
        _install_blueprint(h,feedback_only=True)
        new.write_text("# edited M3\n")
        with self.assertRaises(MigrationError):
            _install_blueprint(h,feedback_only=True)
        self.assertEqual(old.read_text(),"# my customized blueprint\n")
        self.assertEqual(new.read_text(),"# edited M3\n")
