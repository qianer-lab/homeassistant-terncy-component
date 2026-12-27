"""Name synchronization using real HA 2025.4.2 registries, no actual gateway."""
import asyncio
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EID = "000000000000cafe-03"
DID = EID[:-2] + "00"
HUB = "box-00-00-00-00-ca-fe"


def snapshot(parent=None, service=None, missing_service=False):
    endpoint = {"id": EID, "profile": 2, "attributes": [{"attr": "on", "value": 0}]}
    if not missing_service:
        endpoint["name"] = service
    return {
        "id": DID, "type": "device", "model": "TERNCY-WS10-D4",
        "name": parent, "version": 10, "online": True, "services": [endpoint],
    }


@unittest.skipUnless(importlib.util.find_spec("homeassistant"), "requires HA Core")
class NativeNameSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from homeassistant.config_entries import ConfigEntries
        from homeassistant.core import HomeAssistant
        from homeassistant.helpers import device_registry as dr, entity_registry as er
        # Register actual entity classes used by profile 2.
        from custom_components.terncy import event as _event, switch as _switch
        from custom_components.terncy.core.gateway import TerncyGateway

        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.hass = HomeAssistant(self.folder.name)
        self.entry = NS(
            entry_id="name-fixture", domain="terncy", title="Fixture", unique_id=HUB,
            data={"identifier": HUB, "host": "192.0.2.1", "port": 443,
                  "username": "fixture", "token": "placeholder"},
            options={}, subentries={}, pref_disable_new_entities=False, async_on_unload=lambda cb: None,
            async_create_task=lambda hass, coro: asyncio.create_task(coro),
            async_create_background_task=lambda hass, coro, name: asyncio.create_task(coro),
        )
        self.other = NS(entry_id="other", domain="terncy", title="Other", subentries={})
        self.hass.config_entries = Mock(spec=ConfigEntries)
        self.hass.config_entries.async_get_entry.side_effect = {
            self.entry.entry_id: self.entry, self.other.entry_id: self.other
        }.get
        self.hass.config_entries.async_entries.return_value = [self.entry, self.other]
        self.dr = dr.async_get(self.hass)
        self.er = er.async_get(self.hass)
        self._patches = [
            patch.object(self.dr._store, "async_load", new=AsyncMock(return_value=None)),
            patch.object(self.dr, "async_schedule_save"),
            patch.object(self.er._store, "async_load", new=AsyncMock(return_value=None)),
            patch.object(self.er, "async_schedule_save"),
            patch("custom_components.terncy.core.gateway.ha_add_entity"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        # Get the patched function, rather than calling it or starting the patch twice.
        from custom_components.terncy.core import gateway as gateway_module
        self.add_entity = gateway_module.ha_add_entity

        await self.dr.async_load()
        await self.er.async_load()
        self.dr.async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={("terncy", HUB)},
            name="Gateway Fixture",
        )
        self.gateway_class = TerncyGateway
        self.gw = TerncyGateway(self.hass, self.entry)
        self.gw.api.is_connected = Mock(return_value=True)
        self.gw.api.set_attribute = AsyncMock(side_effect=AssertionError("unexpected write"))
        self.gw._led_device_seen = Mock()

    def receive(self, parent=None, service=None, missing_service=False, gateway=None):
        msg = snapshot(parent, service, missing_service)
        (gateway or self.gw).setup_device(msg, msg["services"])
        return self.dr.async_get_device(identifiers={("terncy", EID)})

    async def test_authoritative_snapshot_manual_names_and_entity_ids(self):
        original = self.receive("示例面板", "")
        self.assertEqual(original.name, "示例面板-03")
        self.assertIn(EID, self.gw.parsed_devices)
        entity = self.er.async_get_or_create(
            "switch", "terncy", EID, device_id=original.id,
            config_entry=self.entry, suggested_object_id="old_switch", has_entity_name=True,
        )
        self.er.async_update_entity(entity.entity_id, name="HA 手工实体名")
        self.dr.async_update_device(original.id, name_by_user="HA 手工设备名", area_id="my_area")
        self.hass.states.async_set(entity.entity_id, "off")
        # Live sync: existing runtime device and existing entity identity are kept.
        runtime = self.gw.parsed_devices[EID]
        before_add = self.add_entity.call_count
        updated = self.receive("App 新父名", "独立按键名")
        self.assertEqual(updated.name, "独立按键名")
        self.assertEqual(updated.name_by_user, "HA 手工设备名")
        self.assertEqual(updated.area_id, "my_area")
        self.assertEqual(updated.id, original.id)
        self.assertIs(self.gw.parsed_devices[EID], runtime)
        self.assertEqual(self.add_entity.call_count, before_add)
        old = self.er.async_get(entity.entity_id)
        self.assertEqual((old.id, old.entity_id, old.unique_id, old.name),
                         (entity.id, entity.entity_id, EID, "HA 手工实体名"))
        self.assertEqual(self.hass.states.get(entity.entity_id).state, "off")
        # Empty explicit child name yields parent fallback, but missing child
        # metadata and invalid/empty reports don't reset the known name.
        self.assertEqual(self.receive("App 新父名", "").name, "App 新父名-03")
        self.assertEqual(self.receive("另一个父名", missing_service=True).name, "App 新父名-03")
        self.assertEqual(self.receive("", "").name, "App 新父名-03")
        self.assertEqual(self.receive(None, 12).name, "App 新父名-03")
        # New runtime instance (normal config-entry reload) retains stored name
        # when snapshot omitted it, with same existing registry/device IDs.
        reloaded = self.gateway_class(self.hass, self.entry)
        reloaded._led_device_seen = Mock()
        item = self.receive("", "", gateway=reloaded)
        self.assertEqual((item.id, item.name, item.name_by_user, item.area_id),
                         (original.id, "App 新父名-03", "HA 手工设备名", "my_area"))
        self.assertEqual(self.er.async_get_entity_id("switch", "terncy", EID), entity.entity_id)

    async def test_partial_device_event_reads_only_names(self):
        original = self.receive("Panel", "Service name")
        runtime = self.gw.parsed_devices[EID]
        runtime.update_state = Mock()
        runtime.set_available = Mock()
        self.gw._led_device_seen.reset_mock()
        before_add = self.add_entity.call_count
        self.gw._fetch_data = AsyncMock(return_value=[snapshot("父名称更新", None)])
        # Partial event has no child list, must not apply its guessed name.
        notice = [{"type": "device", "id": DID, "name": "不可信的局部名称"}]
        self.gw._on_entity_updated(notice)
        self.gw._on_entity_updated(notice)
        await self.gw._name_refresh_task
        self.gw._fetch_data.assert_awaited_once_with("device")
        item = self.dr.async_get(original.id)
        self.assertEqual(item.name, "父名称更新-03")
        runtime.update_state.assert_not_called()
        runtime.set_available.assert_not_called()
        self.gw._led_device_seen.assert_not_called()
        self.gw.api.set_attribute.assert_not_awaited()
        self.assertEqual(self.add_entity.call_count, before_add)
        # Gateway timeout/empty response must not clear a working name.
        self.gw._fetch_data = AsyncMock(side_effect=TimeoutError)
        self.gw._on_entity_updated(notice)
        await self.gw._name_refresh_task
        self.assertEqual(self.dr.async_get(original.id).name, "父名称更新-03")

    async def test_new_switch_event_discovers_missing_endpoint_only(self):
        self.receive("Original panel", "Key 1")
        runtime = self.gw.parsed_devices[EID]
        runtime.update_state = Mock()
        runtime.set_available = Mock()
        self.gw._led_device_seen.reset_mock()
        before_add = self.add_entity.call_count
        fresh = snapshot("New panel", "Key 1")
        new_eid = "000000000000beef-01"
        fresh["id"] = new_eid[:-2] + "00"
        fresh["services"][0]["id"] = new_eid
        self.gw._fetch_data = AsyncMock(return_value=[snapshot("Original panel", "Key 1"), fresh])
        notice = [{"type":"device","id":fresh["id"]}]
        self.gw._on_entity_created(notice)
        self.gw._on_entity_created(notice)
        await self.gw._name_refresh_task
        self.gw._fetch_data.assert_awaited_once_with("device")
        self.assertIn(new_eid, self.gw.parsed_devices)
        self.assertEqual(self.gw.led_button_label(new_eid), "New panel · Key 1")
        self.assertEqual(self.gw.led_button_label(EID), "Original panel · Key 1")
        runtime.update_state.assert_not_called()
        runtime.set_available.assert_not_called()
        self.gw._led_device_seen.assert_called_once()
        self.assertGreater(self.add_entity.call_count, before_add)
        self.gw.api.set_attribute.assert_not_awaited()

    async def test_shared_or_disconnected_gateway_is_not_renamed(self):
        original = self.receive("Panel", "Service name")
        shared = self.dr.async_update_device(original.id, add_config_entry_id=self.other.entry_id)
        self.assertEqual(shared.config_entries, {self.entry.entry_id, self.other.entry_id})
        self.assertEqual(self.receive("Other name", "Do not touch").name, "Service name")
        self.gw._fetch_data = AsyncMock(return_value=[snapshot("New", "Do not touch")])
        self.gw._on_entity_updated([{"type": "device", "id": DID}])
        await self.gw._name_refresh_task
        self.assertEqual(self.dr.async_get(original.id).name, "Service name")
        self.gw.api.is_connected.return_value = False
        self.gw._fetch_data.reset_mock()
        self.gw._on_entity_updated([{"type": "device", "id": DID}])
        self.gw._fetch_data.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
