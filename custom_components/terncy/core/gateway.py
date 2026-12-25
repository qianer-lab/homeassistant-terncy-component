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
    TERNCY_EVENT_SVC_UPDATE,
    TERNCY_HUB_ID_PREFIX,
    TERNCY_MANU_NAME,
)
from ..hass.add_entities import create_entity, ha_add_entity
from ..hass.entity import TerncyEntity
from ..hass.entity_descriptions import TerncyEntityDescription, TerncySwitchDescription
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


from .led_gateway import GatewayLed, capability
from .legacy_channel import LegacyTerncy


class TerncyGateway(GatewayLed):
    """Represents a Terncy Gateway."""

    LEGACY_RETRY_MIN = 2
    LEGACY_RETRY_MAX = 30
    LEGACY_PING_INTERVAL = 30
    LEGACY_PONG_TIMEOUT = 10
    LEGACY_SYNC_TIMEOUT = 5
    LEGACY_SYNC_RETRY = (.5, 1, 2)

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry):
        self.hass = hass
        self.config_entry = config_entry

        self._stopped = False
        self._legacy_task = None
        self._legacy_refresh = None
        self._name_refresh = None
        self._name_refresh_pending: set[str] = set()
        self._legacy_route = None
        self._legacy_last_route = None
        self._legacy_wakeup = asyncio.Event()
        self._legacy_disconnected = asyncio.Event()
        self._legacy_connected = False
        self.device_id: str | None = None

        self.parsed_devices: dict[str, TerncyDevice] = {}  # key: eid
        self._listeners: dict[str, set[Callable[[list[AttrValue]], None]]] = {}
        self.room_data: dict[str, str] = {}  # room_id: room_name
        self.scenes: dict[str, TerncyEntity] = {}  # 场景实体们

        self.name = config_entry.title
        self.mac = format_mac(config_entry.unique_id.replace(TERNCY_HUB_ID_PREFIX, ""))
        ip = config_entry.data[CONF_HOST]
        self.api = LegacyTerncy(
            HA_CLIENT_ID,
            config_entry.data["identifier"],
            ip,
            config_entry.data[CONF_PORT],
            config_entry.data[CONF_USERNAME],
            config_entry.data[CONF_TOKEN],
            pin=config_entry.options.get("mqtt_led_cert_sha256", ""),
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

        config_entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, on_hass_stop)
        )

    def start(self):
        """One supervisor owns the legacy connection independently of LED."""
        tern = self.api
        if self._legacy_task is not None and not self._legacy_task.done():
            return
        self._stopped = False

        @callback
        def discovered(event: Event):
            if self._stopped or event.data.get(CONF_DEVID) != self.unique_id:
                return
            ip = event.data.get(CONF_IP)
            port = event.data.get(CONF_PORT, tern.port)
            if not ip or not isinstance(port, int) or not 1 <= port <= 65535:
                return
            if self._led:
                self._led.route(self.unique_id, ip, port)
            # DNS-SD supplies a tentative route only; it is accepted only
            # after actual TLS identity verification on the JSON connection.
            self._legacy_route = (ip, port)
            if not self.is_connected:
                self._legacy_wakeup.set()

        @callback
        def removed(event: Event):
            # mDNS disappearance is not proof the JSON socket has failed.
            # Retain the last working route and keep the supervisor alive.
            if event.data.get(CONF_DEVID) == self.unique_id:
                self.logger.debug("mDNS record removed; retaining connection")

        for event_type, listener in (
            (TERNCY_EVENT_SVC_ADD, discovered),
            (TERNCY_EVENT_SVC_UPDATE, discovered),
            (TERNCY_EVENT_SVC_REMOVE, removed),
        ):
            self.config_entry.async_on_unload(
                self.hass.bus.async_listen(event_type, listener)
            )
        records = TerncyHubManager.instance(self.hass).hubs.get(self.unique_id)
        if records and records.get(CONF_IP):
            self._legacy_route = (
                records[CONF_IP], records.get(CONF_PORT, tern.port)
            )
        tern.register_event_handler(self.terncy_event_handler)
        self._legacy_task = self.async_create_background_task(
            self._legacy_supervisor(), "Legacy JSON supervisor"
        )

    def _legacy_unavailable(self):
        self._led_online.clear()
        for device in self.parsed_devices.values():
            device.set_available(False)
        for entity in self.scenes.values():
            entity.set_available(False)
        if self._legacy_refresh is not None:
            self._legacy_refresh.cancel()
            self._legacy_refresh = None
        if self._name_refresh is not None:
            self._name_refresh.cancel()
            self._name_refresh = None
        self._name_refresh_pending.clear()

    async def _legacy_supervisor(self):
        """Retry on all session endings; never replay actions or run two sockets."""
        delay = self.LEGACY_RETRY_MIN
        while not self._stopped:
            tern = self.api
            # A new candidate is tried once; failed TLS leaves the last
            # accepted route intact. New endpoints never use no-pin bypass.
            target = self._legacy_route or self._legacy_last_route or tern.configured_endpoint
            self._legacy_route = None
            tern.ip, tern.port = target
            if self._led and self._led.endpoint is None and tern.ip:
                self._led.route(self.unique_id, tern.ip, tern.port)
            self._legacy_wakeup.clear()
            if tern.ip:
                # start() stays in the socket receive loop until disconnected.
                self._legacy_disconnected.clear()
                self._legacy_connected = False
                session = asyncio.create_task(tern.start())
                disconnected = asyncio.create_task(self._legacy_disconnected.wait())
                try:
                    while not session.done():
                        done, _ = await asyncio.wait(
                            {session, disconnected}, timeout=self.LEGACY_PING_INTERVAL,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if done:
                            break
                        ws = tern._connection
                        if ws is not None:
                            delay = self.LEGACY_RETRY_MIN
                            # A half-open TCP connection may never emit a close
                            # event. Verify protocol liveness without device writes.
                            async with asyncio.timeout(self.LEGACY_PONG_TIMEOUT):
                                await (await ws.ping())
                    if session.done():
                        await session
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Do not log exception strings that could include the URL/token.
                    self.logger.warning("Legacy JSON session failed (%s)", type(exc).__name__)
                finally:
                    disconnected.cancel()
                    session.cancel()
                    await asyncio.gather(session, disconnected, return_exceptions=True)
                    await tern.stop()
                    self._legacy_unavailable()
                    self._legacy_last_route = tern.accepted_endpoint
                    if self._legacy_connected:
                        delay = self.LEGACY_RETRY_MIN
                    if target != tern.accepted_endpoint:
                        self.logger.warning("Discovered legacy route not verified; retaining last route. Verify gateway certificate or configured address.")
            if self._stopped:
                break
            try:
                await asyncio.wait_for(self._legacy_wakeup.wait(), timeout=delay)
            except TimeoutError:
                pass
            delay = min(self.LEGACY_RETRY_MAX, delay * 2)

    async def stop(self):
        self._stopped = True
        if self._legacy_task is not None:
            self._legacy_task.cancel()
            await asyncio.gather(self._legacy_task, return_exceptions=True)
            self._legacy_task = None
        self._legacy_unavailable()
        if self._led:
            await self._led.stop()
        await self.api.stop()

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
            self._legacy_connected = True
            if self._led and self._led.endpoint is None:
                self._led.route(self.unique_id, self.api.ip, self.api.port)
            if self._legacy_refresh is not None:
                self._legacy_refresh.cancel()
            self._legacy_refresh = self.async_create_task(self.async_refresh_devices())

        elif isinstance(event, Disconnected):
            self.logger.warning("Disconnected: %s", self.unique_id)
            self._legacy_disconnected.set()
            self._legacy_unavailable()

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

                if self._led and times == 1 and self.button_led_supported(eid):
                    self.hass.bus.async_fire(
                        "terncy_led_button_pressed",
                        {
                            "entry_id": self.config_entry.entry_id,
                            "gateway_id": self.unique_id,
                            "source": eid,
                            "click_times": times,
                            "device_id": device_entry.id,
                        },
                    )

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
                self.setup_device(device_data, svc_list, update_names=False)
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
                    if self.button_led_readable(eid):
                        self._led_revoke(eid)
                    self._led_caps.pop(eid, None)
                    self._led_models.pop(eid, None)
                    self._led_state.pop(eid, None)
                    self._led_online.discard(eid)

    def _on_entity_updated(self, msg_data: EntityUpdatedMsgData):
        self.logger.debug("EVENT: entityUpdated: %s", msg_data)
        for item in msg_data:
            if item["type"] == "scene":
                self.setup_scene(item)
            elif item["type"] == "device":
                # An update event may contain only a parent name or an incomplete
                # service record. Re-read names rather than treating missing fields
                # as empty or replaying device/LED setup on a partial event.
                self._queue_name_refresh()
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
                    self._led_online.discard(device.eid)
                    if self.button_led_readable(device.eid):
                        self._led_revoke(device.eid)
                    device.set_available(False)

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

    def _via_gateway_kwargs(self) -> dict:
        """Choose the registry API supported by the running HA version."""
        if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 8):
            return {"via_device_id": self.device_id}
        return {"via_device": (DOMAIN, self.unique_id)}

    # endregion

    # region Setup

    def add_device(self, eid: str, device: TerncyDevice):
        self.parsed_devices[eid] = device

    def setup_device_group(self, device_group_data: DeviceGroupData):
        # noinspection PyTypeChecker
        self.setup_device(device_group_data, [device_group_data])

    @staticmethod
    def _reported_name(device_data, svc):
        """Resolve display metadata, never use missing names to reset the registry."""
        name = svc.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
        parent = device_data.get("name")
        if isinstance(parent, str) and parent.strip():
            return f"{parent.strip()}-{svc['id'][-2:]}"
        return None

    def _own_registry_device(self, registry, eid):
        item = registry.async_get_device(identifiers={(DOMAIN, eid)})
        if item is not None and getattr(item, "config_entries", ()) == {self.config_entry.entry_id}:
            return item
        return None

    def _sync_registry_name(self, registry, eid, name):
        """Update only integration-owned display name. HA keeps name_by_user."""
        if name is not None:
            item = self._own_registry_device(registry, eid)
            if item is not None and item.name != name:
                registry.async_update_device(item.id, name=name)

    def _queue_name_refresh(self):
        session = self.api._connection
        if not self._same_refresh_session(session):
            return
        self._name_refresh_pending.add("device")
        if self._name_refresh is None or self._name_refresh.done():
            self._name_refresh = self.async_create_task(self._async_refresh_names(session))

    async def _async_refresh_names(self, session):
        # Connection refresh owns initial device creation; only names of existing
        # devices are touched here. Coalesce repeated notifications.
        # Core can eagerly start entry tasks; yield one tick to collect a burst.
        await asyncio.sleep(0)
        initial = self._legacy_refresh
        if initial is not None and not initial.done():
            try:
                await asyncio.shield(initial)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.debug("Initial sync failed before name refresh (%s)", type(exc).__name__)
        while self._name_refresh_pending and self._same_refresh_session(session):
            self._name_refresh_pending.clear()
            records = await self._fetch_data("device", session)
            if not self._same_refresh_session(session):
                return
            if records is None:
                continue
            registry = dr.async_get(self.hass)
            for record in records:
                services = record.get("services")
                if not isinstance(services, list):
                    continue
                for svc in services:
                    if not isinstance(svc, dict) or not isinstance(svc.get("id"), str):
                        continue
                    eid = svc["id"]
                    device = self.parsed_devices.get(eid)
                    if device is not None and device.did == record["id"]:
                        self._sync_registry_name(registry, eid, self._reported_name(record, svc))

    def setup_device(self, device_data: PhysicalDeviceData, svc_list: list[SvcData], *, update_names=True):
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
            name = self._reported_name(device_data, svc)
            attributes = svc.get("attributes", [])

            caps = capability(
                model, device_data.get("version"), svc.get("profile"), eid
            )
            previously_online = eid in self._led_online
            identity = (did, model, str(device_data.get("version")))
            same_model = self._led_models.get(eid) == identity
            changed = not previously_online or not same_model or not self.button_led_readable(eid)
            if self.button_led_readable(eid) and (changed or not online or not caps[0]):
                self._led_revoke(eid)
            if caps[0]:
                if changed:
                    self._led_caps[eid] = caps
                self._led_models[eid] = identity
            else:
                self._led_caps.pop(eid, None)
                self._led_models.pop(eid, None)
            if caps[0] and online:
                self._led_online.add(eid)
            else:
                self._led_online.discard(eid)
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
                        stored = device_registry.async_get_device(identifiers=identifiers)
                        registry_name = name if name is not None else (eid if stored is None else UNDEFINED)
                        if stored is not None and (not update_names or self._own_registry_device(device_registry, eid) is None):
                            registry_name = UNDEFINED
                        device_registry.async_get_or_create(
                            config_entry_id=self.config_entry.entry_id,
                            connections={(CONNECTION_ZIGBEE, eid)},
                            identifiers=identifiers,
                            manufacturer=TERNCY_MANU_NAME,
                            model=model,
                            name=registry_name,
                            sw_version=sw_version,
                            hw_version=hw_version,
                            suggested_area=suggested_area,
                            **self._via_gateway_kwargs(),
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

            # Existing devices keep their entity IDs, manual name and area.
            # Newly registered devices already have the current name.
            if update_names:
                self._sync_registry_name(device_registry, eid, name)

            # update states
            device.set_available(online)
            device.update_state(attributes)
            if caps[0] and online and self._led_up and (changed or not self.button_led_supported(eid)):
                self._led_probe(eid)

    def _ensure_led_entity(self, eid):
        device = self.parsed_devices.get(eid)
        if device is None or self.button_led_mode(eid) != "independent":
            return
        if any(entity.entity_description.key == "button_led" for entity in device.entities):
            return
        entity = create_entity(self, eid, TerncySwitchDescription(
            key="button_led", sub_key="button_led", name="Button indicator",
            icon="mdi:led-on", value_attr="terncyButtonLed"), [])
        entity._attr_device_info = DeviceInfo(identifiers={(DOMAIN, eid)})
        device.entities.append(entity)
        ha_add_entity(self.hass, self.config_entry, entity)

    def _same_refresh_session(self, session):
        return not self._stopped and session is not None and self.api._connection is session

    async def _fetch_data(self, ent_type: str, session) -> list | None:
        """Retry only read-only sync for this exact connection; never replay writes."""
        for attempt, delay in enumerate((*self.LEGACY_SYNC_RETRY, None), start=1):
            if not self._same_refresh_session(session):
                return None
            try:
                response = await self.api.get_entities(
                    ent_type, True, timeout=self.LEGACY_SYNC_TIMEOUT
                )
                if not self._same_refresh_session(session):
                    return None
                entities = response.get("rsp", {}).get("entities")
                if not isinstance(entities, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    for item in entities
                ):
                    raise ValueError("invalid sync response")
                if attempt > 1:
                    self.logger.info("Legacy %s enumeration recovered", ent_type)
                return entities
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._same_refresh_session(session):
                    return None
                self.logger.warning(
                    "Legacy %s enumeration attempt %d failed (%s)%s",
                    ent_type, attempt, type(exc).__name__,
                    "; retries exhausted" if delay is None else "; retrying",
                )
                if delay is None:
                    return None
                await asyncio.sleep(delay)
        return None

    async def async_refresh_devices(self):
        """Reconcile each phase once after a valid response on the current session."""
        self.logger.debug("Fetching data...")
        session = self.api._connection
        lang = self.hass.config.language
        default_rooms = DEFAULT_ROOMS.get(lang, DEFAULT_ROOMS.get("en"))

        rooms = await self._fetch_data("room", session)
        if not self._same_refresh_session(session):
            return
        if rooms is not None:
            self.room_data = {
                room["id"]: room.get("name") or default_rooms.get(room["id"], "")
                for room in rooms
            }

        devices = await self._fetch_data("device", session)
        if not self._same_refresh_session(session):
            return
        if devices is not None:
            for device_data in devices:
                self.setup_device(device_data, device_data.get("services") or [])

        device_groups = await self._fetch_data("devicegroup", session)
        if not self._same_refresh_session(session):
            return
        if self.export_device_groups and device_groups is not None:
            for device_group_data in device_groups:
                self.setup_device_group(device_group_data)

        scenes = await self._fetch_data("scene", session)
        if not self._same_refresh_session(session):
            return
        if self.export_scenes and scenes is not None:
            device_registry = dr.async_get(self.hass)
            device_registry.async_get_or_create(
                config_entry_id=self.config_entry.entry_id,
                identifiers={(DOMAIN, f"{self.unique_id}_scenes")},
                manufacturer=TERNCY_MANU_NAME,
                model="TERNCY-SCENE",
                name="TERNCY-SCENE",
                **self._via_gateway_kwargs(),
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
