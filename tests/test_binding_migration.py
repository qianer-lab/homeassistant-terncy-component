"""Native blueprint migration uses synthetic fixtures; no external HA connection."""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntries
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant import loader

from custom_components.terncy.binding import BINDINGS, ENABLE, UNBOUND_CONFIRMED, led_mode
from custom_components.terncy.binding_migration import (
    MigrationError, append_rows, prepare, next_options, stage_native_automations, BACKUP,
    rollback_preview, rollback_migration, automation_id,
)
from custom_components.terncy.native_binding import register_native_binding_service


class FileMigrationTests(unittest.TestCase):
    def test_preserve_and_idempotence(self):
        original = "# existing custom note\n- id: existing\n  alias: Original\n  triggers: []\n"
        row = {"id": "new", "alias": "New"}
        out = append_rows(original, [row])
        self.assertTrue(out.startswith(original))
        self.assertEqual(append_rows(out, [row]), out)
        with self.assertRaises(MigrationError):
            append_rows(out, [{"id":"new", "alias":"Changed"}])
        with self.assertRaises(MigrationError):
            append_rows("automation: []", [row])
        self.assertIn("id: new", append_rows("[]\n", [row]))

    def test_ownership_and_exact_backup(self):
        follow = {"mode": "follow", "gateway_id": "fixture-hub", UNBOUND_CONFIRMED: True,
                  "targets": ["light.fixture"], "target_registry_ids": {"light.fixture":"opaque"},
                  "aggregate":"all", "invert_led":True, "single_press":True, "sync_led":True}
        factory = {"mode":"factory"}
        opts = {ENABLE:True,BINDINGS:{"ep":follow,"factory":factory},"unrelated":True}
        migrated = next_options(opts, {"ep":follow})
        self.assertEqual(migrated[BINDINGS]["ep"]["mode"],"independent")
        self.assertEqual(migrated[BACKUP]["ep"],follow)
        self.assertEqual(migrated[BINDINGS]["factory"],factory)
        self.assertTrue(migrated["unrelated"])
        self.assertEqual(opts[BINDINGS]["ep"],follow)
        with self.assertRaises(MigrationError):
            next_options(opts, {"ep": {**follow, "single_press":False}})


class NativeMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_rollback_preflights_every_row_and_restores_partial_failure(self):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            hass=HomeAssistant(tmp)
            reg=er.async_get(hass)
            await reg.async_load()
            gateway=NS(unique_id="synthetic-hub")
            base={"mode":"follow","gateway_id":gateway.unique_id,UNBOUND_CONFIRMED:True}
            independent={**base,"mode":"independent"}
            entry=NS(entry_id="synthetic-entry", options={BINDINGS:{"a":independent,"b":independent},
                BACKUP:{"a":base,"b":base}})
            rows=[]; entities=[]
            for endpoint in ("a","b"):
                identifier=automation_id(entry.entry_id,endpoint)
                entities.append(reg.async_get_or_create("automation","automation",identifier,
                    suggested_object_id=f"test_{endpoint}").entity_id)
                rows.append({"id":identifier,"use_blueprint":{"path":"terncy/indicator.yaml",
                    "input":{"entry_id":entry.entry_id,"endpoint":endpoint}}})
                hass.states.async_set(entities[-1],"on")
            file=Path(tmp)/"automations.yaml"
            rows[1]["use_blueprint"]["path"]="other.yaml"
            file.write_text(yaml.safe_dump(rows))
            calls=[]
            @callback
            def off(call):
                entity=call.data["entity_id"]
                calls.append(("off",entity))
                if entity == entities[1]:
                    raise RuntimeError("fixture failure")
                hass.states.async_set(entity,"off")
            @callback
            def on(call):
                entity=call.data["entity_id"]
                calls.append(("on",entity))
                hass.states.async_set(entity,"on")
            hass.services.async_register("automation","turn_off",off)
            hass.services.async_register("automation","turn_on",on)
            snapshot=rollback_preview(entry,gateway)
            with self.assertRaises(MigrationError):
                await rollback_migration(hass,entry,gateway,snapshot)
            self.assertEqual(calls,[])
            rows[1]["use_blueprint"]["path"]="terncy/indicator.yaml"
            file.write_text(yaml.safe_dump(rows))
            with self.assertRaises(RuntimeError):
                await rollback_migration(hass,entry,gateway,snapshot)
            self.assertTrue(all(hass.states.get(x).state=="on" for x in entities))
            self.assertEqual(entry.options[BINDINGS]["a"]["mode"],"independent")

    async def test_ha_automation_stage_legacy_handoff_and_press(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            original = "# original automation\n- id: unrelated\n  alias: Unrelated\n  triggers: []\n  actions: []\n"
            (path / "automations.yaml").write_text(original)
            (path / "configuration.yaml").write_text("automation: !include automations.yaml\n")
            hass = HomeAssistant(tmp)
            loader.async_setup(hass)
            hass.config_entries = ConfigEntries(hass,{})
            reg = er.async_get(hass)
            devreg = dr.async_get(hass)
            await reg.async_load()
            await devreg.async_load()
            # Device registry accepts a fixture config entry; no gateway connection.
            from homeassistant.config_entries import ConfigEntry, ConfigEntryState
            from types import MappingProxyType
            entry = ConfigEntry(domain="terncy",entry_id="fixture-entry",unique_id="fixture-hub",
                title="Synthetic gateway",source="user",version=1,minor_version=1,
                state=ConfigEntryState.LOADED,data={},options={ENABLE:True},
                discovery_keys=MappingProxyType({}),subentries_data=None)
            hass.config_entries._entries[entry.entry_id] = entry
            device = devreg.async_get_or_create(config_entry_id=entry.entry_id,identifiers={("terncy","fixture-endpoint")},name="Fixture key")
            target = reg.async_get_or_create("light","fixture","target",suggested_object_id="fixture_lamp")
            second = reg.async_get_or_create("switch","fixture","target2",suggested_object_id="fixture_switch")
            indicator = reg.async_get_or_create("switch","terncy","fixture-endpoint_button_led",
                config_entry=entry,device_id=device.id,suggested_object_id="fixture_indicator")
            relay = reg.async_get_or_create("switch","terncy","fixture-endpoint",
                config_entry=entry,device_id=device.id,suggested_object_id="fixture_relay")
            hass.states.async_set(target.entity_id,"off")
            hass.states.async_set(second.entity_id,"off")
            hass.states.async_set(indicator.entity_id,"unavailable")
            cfg = {"mode":"follow","gateway_id": entry.unique_id,UNBOUND_CONFIRMED:True,
                "targets":[target.entity_id,second.entity_id],
                "target_registry_ids":{target.entity_id:target.id,second.entity_id:second.id},
                "aggregate":"any","invert_led":False,"single_press":True,"sync_led":True}
            hass.config_entries.async_update_entry(entry,options={ENABLE:True,BINDINGS:{"fixture-endpoint":cfg}})
            gw = NS(config_entry=entry,unique_id=entry.unique_id,button_led_supported=lambda _:True,button_led_can_write=lambda _:True,
                button_led_available=lambda _:True,button_led_mode=lambda ep:led_mode(entry.options[BINDINGS].get(ep), entry.unique_id),
                async_get_button_led=AsyncMock(return_value=False),async_set_button_led=AsyncMock(return_value=True))
            hass.data["terncy"]={entry.entry_id:gw}
            register_native_binding_service(hass)
            calls = []
            @callback
            def on(call):
                calls.append(tuple(call.data["entity_id"]))
                for entity_id in call.data["entity_id"]:
                    hass.states.async_set(entity_id,"on")
            hass.services.async_register("light","turn_on",on)
            hass.services.async_register("switch","turn_on",on)
            # Real HA automation component including blueprint validation and reload.
            self.assertTrue(await async_setup_component(hass,"automation",{"automation":[]}))
            await hass.async_start()
            gw.button_led_can_write = lambda _:False
            with self.assertRaises(MigrationError):
                prepare(hass,entry,gw)
            gw.button_led_can_write = lambda _:True
            rows, changes = prepare(hass,entry,gw)
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]["use_blueprint"]["input"]["targets"],[target.entity_id,second.entity_id])
            replacement = await stage_native_automations(hass,entry,gw,(rows,changes))
            self.assertTrue((path/"automations.yaml").read_text().startswith(original))
            self.assertEqual(len(list(path.glob("terncy-automations-*.yaml.bak"))),1)
            self.assertEqual(gw.button_led_mode("fixture-endpoint"),"follow")
            gw.async_set_button_led.assert_not_awaited()
            auto_id=reg.async_get_entity_id("automation","automation",rows[0]["id"])
            self.assertIsNotNone(auto_id)
            # Native automation is staged but does nothing until old ownership changes.
            hass.states.async_set(target.entity_id,"on")
            await hass.async_block_till_done()
            gw.async_set_button_led.assert_not_awaited()
            hass.config_entries.async_update_entry(entry,options=replacement)
            hass.states.async_set(indicator.entity_id,"off")
            await hass.async_block_till_done()
            gw.async_set_button_led.assert_awaited_with("fixture-endpoint",True)
            # Read-only indicator proof does not authorize native writes.
            gw.async_set_button_led.reset_mock()
            gw.button_led_can_write = lambda _:False
            await hass.services.async_call("terncy","native_indicator_binding",
                {"indicator":indicator.entity_id,"targets":[target.entity_id,second.entity_id]},blocking=True)
            gw.async_set_button_led.assert_not_awaited()
            gw.button_led_can_write = lambda _:True
            # A transient read failure in the native service does not wait
            # for the blueprint's 30-second periodic trigger.
            gw.async_get_button_led.reset_mock()
            gw.async_set_button_led.reset_mock()
            gw.async_get_button_led.side_effect=[None,False]
            await hass.services.async_call("terncy","native_indicator_binding",
                {"indicator":indicator.entity_id,"targets":[target.entity_id,second.entity_id]},blocking=True)
            self.assertEqual(gw.async_get_button_led.await_count,2)
            gw.async_set_button_led.assert_awaited_once_with("fixture-endpoint",True)
            gw.async_get_button_led.side_effect=None
            # Actual HA blueprint event invokes the old press behavior once.
            hass.states.async_set(target.entity_id,"off")
            hass.bus.async_fire("terncy_led_button_pressed",{
                "entry_id":entry.entry_id,"gateway_id":entry.unique_id,"source":"fixture-endpoint",
                "device_id":device.id,"click_times":1})
            await hass.async_block_till_done()
            self.assertCountEqual(calls,[(target.entity_id,),(second.entity_id,)])
            # No mistaken relay selection.
            with self.assertRaises(Exception):
                await hass.services.async_call("terncy","native_indicator_binding",
                    {"indicator":relay.entity_id,"targets":[target.entity_id]},blocking=True)
            restored = await rollback_migration(hass,entry,gw,rollback_preview(entry,gw))
            self.assertEqual(hass.states.get(auto_id).state,"off")
            hass.config_entries.async_update_entry(entry,options=restored)
            self.assertEqual(entry.options[BINDINGS]["fixture-endpoint"],cfg)
            self.assertTrue((path/"automations.yaml").read_text().startswith(original))
            # Re-run is safe, same automation ID, no additional rows.
            result2=await stage_native_automations(hass,entry,gw,prepare(hass,entry,gw))
            self.assertEqual(result2[BINDINGS]["fixture-endpoint"]["mode"],"independent")
            self.assertEqual(reg.async_get_entity_id("automation","automation",rows[0]["id"]),auto_id)
            self.assertEqual((path/"automations.yaml").read_text().count(rows[0]["id"]),1)
            await hass.async_stop(force=True)
