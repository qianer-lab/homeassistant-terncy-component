import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import ForwardRef

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_HOST,
    CONF_PORT,
    CONF_TOKEN,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    MAJOR_VERSION,
    MINOR_VERSION,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    CONNECTION_ZIGBEE,
    format_mac,
)

if (MAJOR_VERSION, MINOR_VERSION) >= (2023, 9):
    from homeassistant.helpers.device_registry import DeviceInfo
else:
    from homeassistant.helpers.entity import DeviceInfo

from homeassistant.helpers.typing import UNDEFINED
from terncy import Terncy
from terncy.event import Connected, Disconnected, EventMessage

from .device import TerncyDevice
from ..const import (
    ACTION_LONG_PRESS,
    ACTION_PRESSED,
    ACTION_ROTATION,
    ACTION_SINGLE_PRESS,
    CONF_DEVID,
    CONF_EXPORT_DEVICE_GROUPS,
    CONF_EXPORT_SCENES,
    CONF_IP,
    DEFAULT_ROOMS,
    DOMAIN,
    EVENT_DATA_CLICK_TIMES,
    EVENT_DATA_SOURCE,
    EVENT_ENTITY_BUTTON_EVENTS,
    HA_CLIENT_ID,
    TERNCY_EVENT_SVC_ADD,
    TERNCY_EVENT_SVC_REMOVE,
    TERNCY_HUB_ID_PREFIX,
    TERNCY_MANU_NAME,
)
from ..hass.add_entities import create_entity, ha_add_entity
from ..hass.entity import TerncyEntity
from ..hass.entity_descriptions import (TerncyEntityDescription, TerncySwitchDescription,
    TerncyBinarySensorDescription, TerncySensorDescription, EntityCategory)
from homeassistant.const import Platform
from .led_gateway import GatewayLed, capability
from ..hub_monitor import TerncyHubManager
from ..profiles import PROFILES
from ..types import (
    AttrValue,
    DeviceGroupData,
    EntityAvailableMsgData,
    EntityCreatedMsgData,
    EntityUpdatedMsgData,
    KeyPressedMsgData,
    PhysicalDeviceData,
    ReportMsgData,
    RoomData,
    SceneData,
    SimpleMsgData,
    SvcData,
)

SetupHandler = Callable[
    [
        ForwardRef("TerncyGateway"),
        set[tuple[str, str]],  # device_identifiers
        str,  # eid
        list[TerncyEntityDescription],
        list[AttrValue],  # attributes
    ],
    list[TerncyEntity],
]


def _reported_device_name(device_data, svc, *, allow_missing_child=False):
    """Use a nonempty service name, otherwise the existing parent/EID format.

    A missing service name for an existing device is not a rename. An explicit
    blank service name permits the parent fallback, as in the original code.
    """
    name = svc.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    if name is not None and not isinstance(name, str):
        return None
    if "name" not in svc and not allow_missing_child:
        return None
    parent_name = device_data.get("name")
    if isinstance(parent_name, str) and parent_name.strip():
        return f"{parent_name.strip()}-{svc['id'][-2:]}"
    return None


def _led_label(device_data, svc):
    """Local default indicator label, distinct from gateway and child names."""
    eid = svc["id"]
    parent = device_data.get("name")
    child = svc.get("name")
    parent = parent.strip() if isinstance(parent, str) else ""
    child = child.strip() if isinstance(child, str) else ""
    if parent and child and child != parent:
        return child if child.startswith(parent) else f"{parent} · {child}"
    if parent:
        return f"{parent} · {eid[-2:]}"
    return f"{child} · {eid[-7:]}" if child else eid


class TerncyGateway(GatewayLed):
    """Represents a Terncy Gateway."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry):
        self.hass = hass
        self.config_entry = config_entry

        self._stopped = False
        self._name_refresh_task = None
        self._name_refresh_pending = False
        self._name_refresh_generation = 0
        self._name_refresh_discover = False
        self._led_labels = {}

        self.parsed_devices: dict[str, TerncyDevice] = {}  # key: eid
        self._listeners: dict[str, set[Callable[[list[AttrValue]], None]]] = {}
        self.room_data: dict[str, str] = {}  # room_id: room_name
        self.scenes: dict[str, TerncyEntity] = {}  # 场景实体们

        self.name = config_entry.title
        self.mac = format_mac(config_entry.unique_id.replace(TERNCY_HUB_ID_PREFIX, ""))
        ip = config_entry.data[CONF_HOST]
        self.api = Terncy(
            HA_CLIENT_ID,
            config_entry.data["identifier"],
            ip,
            config_entry.data[CONF_PORT],
            config_entry.data[CONF_USERNAME],
            config_entry.data[CONF_TOKEN],
        )
        self.logger = logging.getLogger(f"{__name__}.{ip}")
        self._led_init()

        # region 配置项
        self.export_device_groups = config_entry.options.get(
            CONF_EXPORT_DEVICE_GROUPS, True
        )
        self.export_scenes = config_entry.options.get(CONF_EXPORT_SCENES, False)

        # endregion

        async def on_hass_stop(event: Event):
            """Stop push updates when hass stops."""
            self.logger.debug("on_hass_stop")
            await self.stop()

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_hass_stop)

    def start(self):
        tern = self.api
        self._stopped = False

        def on_terncy_svc_add(event: Event):
            """Terncy service found handler"""
            dev_id = event.data[CONF_DEVID]
            if dev_id != tern.dev_id:
                return

            self.logger.debug("Found terncy service: %s %s", dev_id, event.data)
            ip = event.data[CONF_IP]
            if ip == "":
                self.logger.warning(
                    "dev %s's ip address is not valid. %s", dev_id, event.data
                )
                return
            if not tern.is_connected():
                tern.ip = ip
                self.logger = logging.getLogger(f"{__name__}.{ip}")
                self.logger.debug("Start connecting %s", dev_id)
                self._stopped = False
                self.async_create_background_task(self.api.start(), "Start")

        def on_terncy_svc_remove(event: Event):
            """Terncy service stop handler"""
            dev_id = event.data[CONF_DEVID]
            if dev_id != tern.dev_id:
                return

            self.logger.debug("on_terncy_svc_remove %s", event.data[CONF_DEVID])
            self.async_create_task(self.stop())

        self.hass.bus.async_listen(TERNCY_EVENT_SVC_ADD, on_terncy_svc_add)
        self.hass.bus.async_listen(TERNCY_EVENT_SVC_REMOVE, on_terncy_svc_remove)

        hub_manager = TerncyHubManager.instance(self.hass)
        if (txt_records := hub_manager.hubs.get(tern.dev_id)) and not self.is_connected:
            tern.ip = txt_records[CONF_IP]
            self.logger.debug("Start connection to %s", tern.dev_id)
            self.async_create_background_task(self.api.start(), "Start")

        tern.register_event_handler(self.terncy_event_handler)

    async def stop(self):
        self._stopped = True
        self._name_refresh_pending = False
        self._name_refresh_discover = False
        self._name_refresh_generation += 1
        await self.api.stop()
        await self._led_stop_safe()

    async def reconnect(self):
        """Terncy service retry connection handler"""
        if self._stopped:
            self.logger.debug("service stopped, don't retry")
            return

        await asyncio.sleep(2)
        # The original SDK 0.4.2 emits Disconnected on clean close; an
        # explicit stop/unload may occur while the delayed retry is sleeping.
        if self._stopped:
            return
        if self.is_connected:
            self.logger.warning("service is still connected while retry")
            return

        self.logger.warning("Start reconnecting...")
        await self.api.start()

    @property
    def unique_id(self):
        return self.api.dev_id  # box-12-34-56-78-90-ab

    @property
    def is_connected(self):
        return self.api.is_connected()

    def add_listener(
        self, eid: str, listener: Callable[[list[AttrValue]], None]
    ) -> CALLBACK_TYPE:
        @callback
        def remove_listener() -> None:
            # self.logger.debug("remove_listener %s", eid)
            if eid in self._listeners:
                self._listeners[eid].discard(listener)

        # self.logger.debug("add_listener %s", eid)
        self._listeners.setdefault(eid, set()).add(listener)

        return remove_listener

    def update_listeners(self, eid: str, data: list[AttrValue]):
        # self.logger.debug("STATE: %s <= %s", eid, data)
        if eid in self._listeners:
            for listener in self._listeners[eid]:
                listener(data)
        # else:
        #     self.logger.debug("no listener for %s", eid)

    async def set_attribute(self, eid: str, attr: str, value, method=0):
        await self.api.set_attribute(eid, attr, value, method)
        self.update_listeners(eid, [{"attr": attr, "value": value}])

    async def set_attributes(self, eid: str, attrs: list[AttrValue], method=0):
        await self.api.set_attributes(eid, attrs, method)
        self.update_listeners(eid, attrs)

    # region Event handlers

    def terncy_event_handler(self, api: Terncy, event):
        """Handle event from terncy system."""

        if isinstance(event, EventMessage):
            msg = event.msg
            # self.logger.debug("EventMessage: %s", msg)
            if "entities" not in msg:
                self.logger.warning("'entities' not found in message!")
                return

            msg_data = msg.get("entities", [])
            event_type = msg.get("type")
            if event_type == "report":
                self._on_report(msg_data)
            elif event_type == "keyPressed":
                self._on_key_pressed(msg_data)
            elif event_type == "keyLongPressed":
                self._on_key_long_pressed(msg_data)
            elif event_type == "rotation":
                self._on_rotation(msg_data)
            elif event_type == "entityAvailable":
                self._on_entity_available(msg_data)
            elif event_type == "entityDeleted":
                self._on_entity_deleted(msg_data)
            elif event_type == "entityCreated":
                self._on_entity_created(msg_data)
            elif event_type == "entityUpdated":
                self._on_entity_updated(msg_data)
            elif event_type == "offline":
                self._on_offline(msg_data)
            elif event_type is None:
                self.logger.debug("event type is None, ignore. %s", msg)
            else:
                self.logger.warning(
                    "unsupported event type: %s, entities: %s",
                    event_type,
                    msg_data,
                )

        elif isinstance(event, Connected):
            self.logger.info("Connected: %s", self.unique_id)
            self.async_create_task(self.async_refresh_devices())
            self._led_safe(self._led_connected)

        elif isinstance(event, Disconnected):
            self.logger.warning("Disconnected: %s", self.unique_id)
            self._name_refresh_pending = False
            self._name_refresh_discover = False
            self._name_refresh_generation += 1
            for device in self.parsed_devices.values():
                device.set_available(False)
            self._led_safe(self._led_disconnected)
            if not self._stopped:
                self.async_create_background_task(self.reconnect(), "Reconnect")

        else:
            self.logger.warning("Unknown Event: %s", event)

    def _on_report(self, msg_data: ReportMsgData):
        self.logger.debug("EVENT: report: %s", msg_data)
        for id_attributes in msg_data:
            eid = id_attributes.get("id")
            attributes = id_attributes.get("attributes", [])
            self.update_listeners(eid, attributes)

    def _on_key_pressed(self, msg_data: KeyPressedMsgData):
        self.logger.debug("EVENT: keyPressed: %s", msg_data)
        device_registry = dr.async_get(self.hass)
        for entity_data in msg_data:
            if "attributes" not in entity_data:
                continue
            eid = entity_data["id"]
            times = entity_data["attributes"][0]["times"]
            if 1 <= times <= 9:
                event_type = EVENT_ENTITY_BUTTON_EVENTS[times]
            else:
                # never here
                event_type = ACTION_SINGLE_PRESS
            if device := self.parsed_devices.get(eid):
                device.trigger_event(event_type, {EVENT_DATA_CLICK_TIMES: times})
            if device_entry := device_registry.async_get_device(
                identifiers={(DOMAIN, eid)}
            ):
                self.hass.bus.async_fire(
                    f"{DOMAIN}_{ACTION_PRESSED}",
                    {
                        CONF_DEVICE_ID: device_entry.id,
                        EVENT_DATA_SOURCE: eid,
                        EVENT_DATA_CLICK_TIMES: times,
                    },
                )
                if times == 1:
                    self._led_safe(self._led_pressed, eid, device_entry.id)

    def _on_key_long_pressed(self, msg_data: SimpleMsgData):
        self.logger.debug("EVENT: keyLongPressed: %s", msg_data)
        device_registry = dr.async_get(self.hass)
        for item in msg_data:
            eid = item["id"]
            if device := self.parsed_devices.get(eid):
                device.trigger_event(ACTION_LONG_PRESS)
            if device_entry := device_registry.async_get_device(
                identifiers={(DOMAIN, eid)}
            ):
                self.hass.bus.async_fire(
                    f"{DOMAIN}_{ACTION_LONG_PRESS}",
                    {
                        CONF_DEVICE_ID: device_entry.id,
                        EVENT_DATA_SOURCE: eid,
                    },
                )

    def _on_rotation(self, msg_data: SimpleMsgData):
        self.logger.debug("EVENT: rotation: %s", msg_data)
        device_registry = dr.async_get(self.hass)
        for item in msg_data:
            eid = item["id"]
            if device := self.parsed_devices.get(eid):
                device.trigger_event(ACTION_ROTATION)
            if device_entry := device_registry.async_get_device(
                identifiers={(DOMAIN, eid)}
            ):
                self.hass.bus.async_fire(
                    f"{DOMAIN}_{ACTION_ROTATION}",
                    {
                        CONF_DEVICE_ID: device_entry.id,
                        EVENT_DATA_SOURCE: eid,
                    },
                )

    def _on_entity_available(self, msg_data: EntityAvailableMsgData):
        self.logger.debug("EVENT: entityAvailable: %s", msg_data)
        for device_data in msg_data:
            if device_data["type"] == "device":
                svc_list = device_data.get("services", [])
                self.setup_device(device_data, svc_list)
            elif device_data["type"] == "token":
                # do nothing
                pass
            else:
                self.logger.warning(
                    "entityAvailable: **UNSUPPORTED TYPE**: %s", device_data
                )

    def _on_entity_deleted(self, msg_data: SimpleMsgData):
        self.logger.debug("EVENT: entityDeleted: %s", msg_data)
        device_registry = dr.async_get(self.hass)
        for item in msg_data:
            did = item["id"]  # did or scene_id
            if did.startswith("scene-"):
                if scene := self.scenes.get(did):
                    scene.set_available(False)
                    self.scenes.pop(did)
                    er.async_get(self.hass).async_remove(scene.entity_id)
            else:
                will_delete: dict[str, TerncyDevice] = {
                    eid: device
                    for eid, device in self.parsed_devices.items()
                    if did == device.did
                }
                for eid, device in will_delete.items():
                    device.set_available(False)
                    if device_entry := device_registry.async_get_device(
                        identifiers={(DOMAIN, eid)}
                    ):
                        device_registry.async_remove_device(device_entry.id)
                        self.logger.debug(
                            "removed device_entry: %s %s",
                            device_entry.id,
                            device_entry.name,
                        )
                    self.parsed_devices.pop(eid)
                    self._led_labels.pop(eid, None)
                    self._led_safe(self._led_forget, eid)

    def _on_entity_updated(self, msg_data: EntityUpdatedMsgData):
        self.logger.debug("EVENT: entityUpdated: %s", msg_data)
        for item in msg_data:
            if item["type"] == "scene":
                self.setup_scene(item)
            elif item["type"] == "device":
                self._schedule_name_refresh(discover=True)
            elif item["type"] == "user":
                self.logger.debug("type user, ignore.")
            else:
                self.logger.info(
                    "entityUpdated: **UNSUPPORTED TYPE**: %s",
                    item,
                )

    def _on_entity_created(self, msg_data: EntityCreatedMsgData):
        self.logger.debug("EVENT: entityCreated: %s", msg_data)
        for item in msg_data:
            if item["type"] == "scene":
                self.setup_scene(item)
            elif item["type"] == "devicegroup":
                self.setup_device_group(item)
            elif item["type"] == "device":
                self._schedule_name_refresh(discover=True)
            else:
                self.logger.debug(
                    "entityCreated: **UNSUPPORTED TYPE**: %s",
                    item,
                )

    def _on_offline(self, msg_data: SimpleMsgData):
        self.logger.debug("EVENT: offline: %s", msg_data)
        for device_data in msg_data:
            did = device_data["id"]
            for device in self.parsed_devices.values():
                if did == device.did:
                    device.set_available(False)
                    self._led_safe(self._led_offline, device.eid)

    # endregion

    # region Helpers

    @callback
    def async_create_task(self, target: Coroutine):
        return self.config_entry.async_create_task(self.hass, target)

    @callback
    def async_create_background_task(self, target: Coroutine, name: str):
        if (MAJOR_VERSION, MINOR_VERSION) >= (2023, 3):
            return self.config_entry.async_create_background_task(
                self.hass, target, name
            )
        else:
            return asyncio.create_task(target)

    # endregion

    # region Setup

    def add_device(self, eid: str, device: TerncyDevice):
        self.parsed_devices[eid] = device

    def setup_device_group(self, device_group_data: DeviceGroupData):
        # noinspection PyTypeChecker
        self.setup_device(device_group_data, [device_group_data])

    def _owns_name_entry(self, entry) -> bool:
        """Never update a device shared with or owned by another config entry."""
        return (
            entry is not None
            and getattr(entry, "config_entries", None) == {self.config_entry.entry_id}
        )

    def _sync_device_name(self, registry, eid, name) -> None:
        """Update only integration-provided device metadata, never user names/IDs."""
        if name is None:
            return
        entry = registry.async_get_device(identifiers={(DOMAIN, eid)})
        if self._owns_name_entry(entry) and entry.name != name:
            registry.async_update_device(entry.id, name=name)

    def _schedule_name_refresh(self, *, discover=False) -> None:
        """A device update may be partial; request an authoritative read instead."""
        if self._stopped or not self.is_connected:
            return
        self._name_refresh_pending = True
        self._name_refresh_discover |= discover
        if self._name_refresh_task is None or self._name_refresh_task.done():
            self._name_refresh_task = self.async_create_task(self._async_refresh_names())

    async def _async_refresh_names(self) -> None:
        """Refresh names and discover missing endpoints; never replay existing states."""
        while self._name_refresh_pending:
            self._name_refresh_pending = False
            discover = self._name_refresh_discover
            self._name_refresh_discover = False
            if self._stopped or not self.is_connected:
                return
            generation = self._name_refresh_generation
            try:
                devices = await self._fetch_data("device")
            except Exception as exc:
                self.logger.debug("Device name refresh failed (%s)", type(exc).__name__)
                continue
            if (
                self._stopped or not self.is_connected
                or generation != self._name_refresh_generation
                or not isinstance(devices, list)
            ):
                continue
            registry = dr.async_get(self.hass)
            for data in devices:
                if not isinstance(data, dict) or not isinstance(data.get("services"), list):
                    continue
                missing = []
                for svc in data["services"]:
                    if not isinstance(svc, dict) or not isinstance(svc.get("id"), str):
                        continue
                    eid = svc["id"]
                    device = self.parsed_devices.get(eid)
                    if device is not None and device.did == data.get("id"):
                        self._sync_device_name(registry, eid, _reported_device_name(data, svc))
                        self._remember_led_label(data, svc)
                    elif device is None and discover and isinstance(data.get("id"), str):
                        missing.append(svc)
                if missing:
                    try:
                        self.setup_device(data, missing)
                    except Exception as exc:
                        self.logger.debug("New endpoint discovery failed (%s)", type(exc).__name__)

    def _remember_led_label(self, data, svc):
        eid = svc["id"]
        # Partial snapshots must not clear an already known label.
        if eid not in self._led_labels or (isinstance(data.get("name"), str) and data["name"].strip()):
            self._led_labels[eid] = _led_label(data, svc)

    def led_button_label(self, eid):
        return self._led_labels.get(eid, eid)

    def _indicator_name(self, eid):
        suffix = "指示灯" if self.hass.config.language.startswith("zh") else "Button indicator"
        return f"{self.led_button_label(eid)} · {suffix}"

    def setup_device(self, device_data: PhysicalDeviceData, svc_list: list[SvcData]):
        """Got device data, create devices if not exist or update states."""

        model = device_data.get("model")
        self.logger.debug("setup %s: %s", model, svc_list)

        did = device_data["id"]
        sw_version = (
            str(device_data.get("version")) if "version" in device_data else UNDEFINED
        )
        hw_version = (
            str(device_data.get("hwVersion"))
            if "hwVersion" in device_data
            else UNDEFINED
        )
        online = device_data.get("online", True)

        suggested_area = UNDEFINED

        if device_room := device_data.get("room"):
            if device_room_name := self.room_data.get(device_room):
                suggested_area = device_room_name

        device_registry = dr.async_get(self.hass)

        if did == self.unique_id:
            # update gateway details, because gateway has no svc_list
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                connections={(CONNECTION_NETWORK_MAC, self.mac)},
                identifiers={(DOMAIN, self.unique_id)},
                manufacturer=TERNCY_MANU_NAME,
                model=model,
                name=self.name,
                sw_version=sw_version,
                hw_version=hw_version,
                suggested_area=suggested_area,
            )

        for svc in svc_list:
            eid = svc["id"]
            self._remember_led_label(device_data, svc)
            name = _reported_device_name(device_data, svc)
            attributes = svc.get("attributes", [])

            device = self.parsed_devices.get(eid)
            if not device:
                # self.logger.debug("New device: %s %s", did, eid)

                profile = svc.get("profile")
                device = TerncyDevice(did, eid, profile)

                if profile in PROFILES:
                    if svc_room := svc.get("room"):
                        if svc_room_name := self.room_data.get(svc_room):
                            suggested_area = svc_room_name
                    attrs = [a["attr"] for a in attributes]
                    descriptions = [
                        description
                        for description in PROFILES.get(profile)
                        if (
                            not description.required_attrs
                            or set(description.required_attrs).issubset(attrs)
                        )
                    ]
                    if len(descriptions) > 0:
                        identifiers = {(DOMAIN, eid)}
                        existing = device_registry.async_get_device(identifiers=identifiers)
                        if existing is None:
                            name = _reported_device_name(
                                device_data, svc, allow_missing_child=True
                            ) or eid
                        elif not self._owns_name_entry(existing) or name is None:
                            # A reload with missing names must not reset existing metadata.
                            name = UNDEFINED
                        device_registry.async_get_or_create(
                            config_entry_id=self.config_entry.entry_id,
                            connections={(CONNECTION_ZIGBEE, eid)},
                            identifiers=identifiers,
                            manufacturer=TERNCY_MANU_NAME,
                            model=model,
                            name=name,
                            sw_version=sw_version,
                            hw_version=hw_version,
                            suggested_area=suggested_area,
                            via_device=(DOMAIN, self.unique_id),
                        )
                        self.add_device(eid, device)
                        for description in descriptions:
                            entity = create_entity(self, eid, description, attributes)
                            entity._attr_device_info = DeviceInfo(
                                identifiers=identifiers
                            )
                            ha_add_entity(self.hass, self.config_entry, entity)
                            device.entities.append(entity)
                else:
                    self.logger.debug(
                        "[%s] Unsupported profile:%d %s", eid, profile, attributes
                    )

            else:
                self._sync_device_name(device_registry, eid, name)

            # update states
            device.set_available(online)
            device.update_state(attributes)
            self._led_safe(self._led_device_seen, model, device_data, svc, online)

    def _ensure_led_entity(self, eid):
        # Keep UI entities separate from the original SDK device entity list.
        # Proof is required before adding any LED UI; mode never changes status ID.
        if eid not in self.parsed_devices or not self.button_led_supported(eid):
            return
        descriptions = [
            TerncyBinarySensorDescription(key="button_led_status", sub_key="button_led_status",
                translation_key="button_led_status", icon="mdi:led-on"),
            TerncySensorDescription(key="button_led_mode", sub_key="button_led_mode",
                translation_key="button_led_mode", icon="mdi:cog", entity_category=EntityCategory.DIAGNOSTIC),
            TerncySensorDescription(key="button_led_targets", sub_key="button_led_targets",
                translation_key="button_led_targets", icon="mdi:link-variant", entity_category=EntityCategory.DIAGNOSTIC),
        ]
        if self.button_led_can_write(eid) and self.button_led_mode(eid) == "factory":
            descriptions.append(TerncyEntityDescription(PLATFORM=Platform.BUTTON,
                key="button_led_enable", sub_key="button_led_enable",
                translation_key="button_led_enable", icon="mdi:link-variant", entity_category=EntityCategory.CONFIG))
        if self.button_led_can_write(eid) and self.button_led_mode(eid) != "factory":
            descriptions.append(TerncyEntityDescription(PLATFORM=Platform.BUTTON,
                key="button_led_cancel", sub_key="button_led_cancel",
                translation_key="button_led_cancel", icon="mdi:link-variant-off", entity_category=EntityCategory.CONFIG))
        if self.button_led_can_write(eid) and self.button_led_mode(eid) in ("independent", "follow"):
            descriptions.append(TerncySwitchDescription(key="button_led", sub_key="button_led",
                name=self._indicator_name(eid), has_entity_name=False, icon="mdi:led-on", value_attr="terncyButtonLed"))
        entities = self._led_entities.setdefault(eid, {})
        for description in descriptions:
            if description.key in entities:
                continue
            try:
                entity = create_entity(self, eid, description, [])
                entity._attr_device_info = DeviceInfo(identifiers={(DOMAIN, eid)})
                ha_add_entity(self.hass, self.config_entry, entity)
                entities[description.key] = entity
            except Exception as exc:
                self.logger.warning("LED UI entity ignored failure (%s)", type(exc).__name__)

    async def _fetch_data(self, ent_type: str) -> list:
        response = await self.api.get_entities(ent_type, True)
        if "rsp" not in response:
            self.logger.warning("fetch %s error, response: %s", ent_type, response)
        return response.get("rsp", {}).get("entities", [])

    async def async_refresh_devices(self):
        """Get devices from terncy."""
        self.logger.debug("Fetching data...")

        # room
        lang = self.hass.config.language  # HA>=2022.12
        default_rooms = DEFAULT_ROOMS.get(lang, DEFAULT_ROOMS.get("en"))
        try:
            rooms: list[RoomData] = await self._fetch_data("room")
            self.room_data = {
                room["id"]: room["name"] or default_rooms.get(room["id"], "")
                for room in rooms
            }
            self.logger.debug("ROOM %s: %s", lang, self.room_data)
        except Exception as e:
            self.logger.warning("fetch room error: %s", e)

        # device
        devices: list[PhysicalDeviceData] = await self._fetch_data("device")
        # self.logger.debug("got devices %s", devices)

        for device_data in devices:
            svc_list = device_data.get("services", [])
            self.setup_device(device_data, svc_list)

        # device group
        device_groups: list[DeviceGroupData] = await self._fetch_data("devicegroup")
        # self.logger.debug("got device_groups %s", device_groups)

        if self.export_device_groups:
            for device_group_data in device_groups:
                self.setup_device_group(device_group_data)

        # scene
        scenes: list[SceneData] = await self._fetch_data("scene")
        self.logger.debug("SCENE: %s", scenes)

        if self.export_scenes:
            # 创建一个共用的设备，里面放所有的场景开关
            device_registry = dr.async_get(self.hass)
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, f"{self.unique_id}_scenes")},
                manufacturer=TERNCY_MANU_NAME,
                model="TERNCY-SCENE",
                name="TERNCY-SCENE",
                via_device=(DOMAIN, self.unique_id),
            )
            for scene_data in scenes:
                self.setup_scene(scene_data)

    def setup_scene(self, scene_data: SceneData):
        if not self.export_scenes:
            return

        scene_id = scene_data["id"]

        if len(scene_data.get("actions", [])) == 0:
            # ignore scene without actions
            if entity := self.scenes.get(scene_id):
                # if already exist, disable it
                entity.set_available(False)
            return

        self.logger.debug("setup %s %s", scene_id, scene_data)

        name = scene_data.get("name") or scene_id  # some name is ""
        online = scene_data.get("online", True)

        entity = self.scenes.get(scene_id)
        init_states = [{"attr": "on", "value": scene_data["on"]}]
        if not entity:
            description = TerncySwitchDescription(
                key="scene",
                name=name,
                icon="mdi:palette",
                unique_id_prefix=self.unique_id,  # scene_id不是uuid形式的，加个网关id作前缀
            )
            identifiers = {(DOMAIN, f"{self.unique_id}_scenes")}
            entity = create_entity(self, scene_id, description, init_states)
            entity._attr_device_info = DeviceInfo(identifiers=identifiers)
            ha_add_entity(self.hass, self.config_entry, entity)
            self.scenes[scene_id] = entity
        else:
            entity._attr_name = name

        entity.set_available(online)
        entity.update_state(init_states)

    # endregion
