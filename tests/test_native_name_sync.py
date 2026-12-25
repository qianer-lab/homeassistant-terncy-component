"""Offline HA Core 2025.4.2 registry name reconciliation."""
import tempfile
import unittest
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.terncy.core.gateway import TerncyGateway


HUB = "box-10-20-30-40-50-60"
DID = "000000000000beef-00"
EID = DID[:-2] + "03"
ENTRY = "names"


def config_entry(entry_id, hub):
    return ConfigEntry(
        domain="terncy", entry_id=entry_id, unique_id=hub,
        title="Synthetic gateway", source="user", version=1, minor_version=1,
        state=ConfigEntryState.LOADED,
        data={"host":"192.0.2.1", "port":443, "identifier":hub,
              "username":"synthetic", "token":"no-network"},
        options={}, discovery_keys=MappingProxyType({}), subentries_data=None,
    )


def snapshot(parent="演示面板", child=""):
    service = {"id":EID, "name":child, "profile":2,
               "attributes":[{"attr":"on","value":0}]}
    return {"id":DID, "type":"device", "name":parent,
            "model":"TERNCY-WS10-D4", "version":10, "online":True,
            "services":[service]}


class NativeNameSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_and_event_names_without_identity_or_manual_override_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            hass = HomeAssistant(directory)
            hass.config_entries = ConfigEntries(hass, {})
            entry = config_entry(ENTRY,HUB)
            hass.config_entries._entries[ENTRY] = entry
            devices = dr.async_get(hass)
            entities = er.async_get(hass)
            await devices.async_load()
            await entities.async_load()
            devices.async_get_or_create(config_entry_id=ENTRY,
                identifiers={("terncy", HUB)}, name="Gateway")
            gw = TerncyGateway(hass, entry)
            session = object()
            gw.api._connection = session
            # Exercise actual setup_device and real Core registry; simulate only
            # the entity platform callbacks. No relay/MQTT or radio is contacted.
            def setup(record):
                gw.setup_device(record, record["services"])
            def device():
                return devices.async_get_device(identifiers={("terncy", EID)})
            with (
                patch("custom_components.terncy.core.gateway.create_entity", side_effect=lambda *_:Mock()),
                patch("custom_components.terncy.core.gateway.ha_add_entity") as add,
                patch.object(gw.api,"set_attribute",new=AsyncMock()) as write,
            ):
                setup(snapshot())
                d = device()
                self.assertEqual(d.name, "演示面板-03")
                device_id = d.id
                e = entities.async_get_or_create("switch","terncy",EID,
                    device_id=d.id, config_entry=entry, suggested_object_id="old_switch",
                    has_entity_name=True)
                entities.async_update_entity(e.entity_id, name="手工实体示例")
                devices.async_update_device(d.id, name_by_user="手工设备示例", area_id="manual-room")
                calls = add.call_count
                setup(snapshot(parent="模拟新名称"))
                self.assertEqual(device().name, "模拟新名称-03")
                setup(snapshot(parent="Parent", child="示例按键"))
                self.assertEqual(device().name, "示例按键")
                setup(snapshot(parent=" ", child=None))
                self.assertEqual(device().name, "示例按键")
                partial = snapshot(parent="不完整事件")
                del partial["services"][0]["name"]
                gw._on_entity_available([partial])
                self.assertEqual(device().name, "示例按键")
                self.assertEqual(add.call_count, calls)
                # Device event itself isn't a name snapshot; use read-only refresh.
                # Two notifications coalesce to one fetch, no runtime setup or LED work.
                with patch.object(gw, "_fetch_data",new=AsyncMock(return_value=[snapshot("演示改名后", "")])) as fetch, \
                     patch.object(gw, "setup_device") as untouched:
                    gw._on_entity_updated([{"id":DID,"type":"device","name":"partial"}])
                    gw._on_entity_updated([{"id":DID,"type":"device","name":"partial2"}])
                    await gw._name_refresh
                    fetch.assert_awaited_once_with("device",session)
                    untouched.assert_not_called()
                self.assertEqual(device().name, "演示改名后-03")
                # Failed or empty authoritative reads never erase an existing name.
                with patch.object(gw,"_fetch_data",new=AsyncMock(return_value=None)):
                    gw._on_entity_updated([{"id":DID,"type":"device"}])
                    await gw._name_refresh
                self.assertEqual(device().name,"演示改名后-03")
                # First setup after reload preserves stored name when fields absent.
                gw.parsed_devices.clear()
                record=snapshot(None,None)
                del record["name"]
                del record["services"][0]["name"]
                setup(record)
                self.assertEqual(device().name,"演示改名后-03")
                self.assertEqual(device().id,device_id)
                self.assertEqual(device().name_by_user,"手工设备示例")
                self.assertEqual(device().area_id,"manual-room")
                current=entities.async_get(e.entity_id)
                self.assertEqual((current.id,current.unique_id,current.entity_id,current.name),
                                 (e.id,EID,e.entity_id,"手工实体示例"))
                write.assert_not_awaited()

                # Ambiguous registry ownership: no overwriting another gateway.
                other = config_entry("other","box-10-20-30-40-50-61")
                hass.config_entries._entries[other.entry_id]=other
                devices.async_update_device(device_id,add_config_entry_id=other.entry_id)
                setup(snapshot("Should not alter shared device"))
                self.assertEqual(device().name,"演示改名后-03")
            gw.api._connection = None
            await hass.async_block_till_done()
