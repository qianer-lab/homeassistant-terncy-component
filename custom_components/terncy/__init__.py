"""The Terncy integration."""

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_TOKEN, CONF_USERNAME, Platform
from homeassistant.exceptions import ConfigEntryError
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceEntry

from .binding import BINDINGS, ENABLE, ButtonBindings
from .const import (
    CONF_EXPORT_DEVICE_GROUPS,
    CONF_EXPORT_SCENES,
    DOMAIN,
    HAS_EVENT_PLATFORM,
    TERNCY_MANU_NAME,
)
from .core.gateway import TerncyGateway
from .hub_monitor import TerncyHubManager

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.COVER,
    # Platform.EVENT,  # >=2023.8
    Platform.LIGHT,
    Platform.SENSOR,
    Platform.SWITCH,
]
if HAS_EVENT_PLATFORM:
    PLATFORMS.append(Platform.EVENT)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Terncy integration."""
    # _LOGGER.debug("async_setup %s", config)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Terncy from a config entry."""
    _LOGGER.debug("async_setup_entry %s", entry.unique_id)
    if entry.unique_id and entry.unique_id != entry.data["identifier"]:
        raise ConfigEntryError("Gateway identifier does not match its existing config entry")
    hass.data.setdefault(DOMAIN, {})

    entry.async_on_unload(entry.add_update_listener(entry_update_listener))

    hub_manager = TerncyHubManager.instance(hass)
    await hub_manager.start_discovery()

    gateway = TerncyGateway(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = gateway

    # first create gateway device
    device_registry = dr.async_get(hass)
    gateway_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(CONNECTION_NETWORK_MAC, gateway.mac)},
        identifiers={(DOMAIN, gateway.unique_id)},
        manufacturer=TERNCY_MANU_NAME,
        name=gateway.name,
    )

    gateway.device_id = gateway_device.id
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    gateway.start()
    gateway.button_bindings = ButtonBindings(hass, gateway, entry)
    gateway.button_bindings.start()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""

    gateway: TerncyGateway = hass.data[DOMAIN].get(entry.entry_id)
    if not gateway:
        _LOGGER.error("gateway not found! entry_id:%s")
        return False

    gateway.logger.info("Unload.")
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await gateway.button_bindings.stop()
        await gateway.stop()
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    # reference: https://developers.home-assistant.io/docs/device_registry_index/#removing-devices
    _LOGGER.debug("[%s] Remove device: %s", config_entry.unique_id, device_entry.id)
    return True


async def entry_update_listener(hass: HomeAssistant, entry: ConfigEntry):
    # https://developers.home-assistant.io/docs/config_entries_options_flow_handler/#signal-updates
    gateway: TerncyGateway = hass.data[DOMAIN][entry.entry_id]
    gateway.logger.debug("[%s] Entry updated", entry.unique_id)
    # The legacy client copies credentials at construction. Drop the old
    # identity/session before reload so queued presses and MQTT RPCs cannot
    # cross an explicit reauthorization boundary; do not log credential values.
    # DHCP routing alone is handled in-place by the gateway's discovery path.
    if (
        entry.data["identifier"] != gateway.unique_id
        or entry.data[CONF_USERNAME] != gateway.api.username
        or entry.data[CONF_TOKEN] != gateway.api.token
    ):
        await gateway.button_bindings.stop()
        await gateway.stop()
        await hass.config_entries.async_reload(entry.entry_id)
        return
    if (
        entry.options.get(CONF_EXPORT_DEVICE_GROUPS, True)
        != gateway.export_device_groups
        or entry.options.get(CONF_EXPORT_SCENES, False) != gateway.export_scenes
        or (entry.options.get(ENABLE) is True) != gateway.button_bindings.enabled
        or entry.options.get(BINDINGS, {}) != gateway.button_bindings.config
        or entry.options.get("mqtt_led_cert_sha256", "") != gateway.button_bindings.cert_pin
    ):
        await hass.config_entries.async_reload(entry.entry_id)
