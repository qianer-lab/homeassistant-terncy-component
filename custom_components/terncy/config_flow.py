"""Config flow for Terncy integration."""

import logging
import uuid
from typing import Any

import terncy
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, OptionsFlow
from homeassistant.const import (
    CONF_DEVICE,
    CONF_HOST,
    CONF_PORT,
    MAJOR_VERSION,
    MINOR_VERSION,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import device_registry as dr, entity_registry as er, selector

from .binding import BINDINGS, ENABLE, FOLLOW, MODES, UNBOUND_CONFIRMED, allowed_target, resolved_targets
from .binding_migration import (MigrationError, prepare, stage_native_automations,
    rollback_preview, rollback_migration)

from .const import (
    CONF_EXPORT_DEVICE_GROUPS,
    CONF_EXPORT_SCENES,
    CONF_IP,
    CONF_NAME,
    DOMAIN,
    TERNCY_HUB_SVC_NAME,
)
from .hub_monitor import TerncyHubManager
from .core.certificate import configured_route, inspect_public_leaf

if (MAJOR_VERSION, MINOR_VERSION) >= (2025, 2):
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
else:
    from homeassistant.components.zeroconf import ZeroconfServiceInfo

_LOGGER = logging.getLogger(__name__)


def eligible_indicator_endpoints(gateway, options):
    """Only current, proved, writable, unassigned indicators; never guess native ownership."""
    if gateway is None or options.get(ENABLE) is not True:
        return []
    stored = options.get(BINDINGS, {})
    if not isinstance(stored, dict):
        return []
    eligible = []
    for eid in gateway.parsed_devices:
        old = stored.get(eid)
        if ((old is None or (isinstance(old, dict) and old.get("mode") == "factory"))
                and gateway.button_led_mode(eid) == "factory"
                and gateway.button_led_can_write(eid)
                and gateway.button_led_available(eid)):
            eligible.append(eid)
    return sorted(eligible)


def batch_indicator_options(gateway, options, endpoints, confirmed, offered):
    """Atomic local options only. No LED/network write or gateway-native unbinding."""
    if confirmed is not True:
        raise ValueError("confirmation")
    if (not isinstance(endpoints, list) or not endpoints
            or any(not isinstance(e, str) for e in endpoints)
            or len(set(endpoints)) != len(endpoints)
            or not set(endpoints) <= set(offered)
            or not set(endpoints) <= set(eligible_indicator_endpoints(gateway, options))):
        raise ValueError("selection")
    bindings = dict(options.get(BINDINGS, {}))
    for eid in endpoints:
        bindings[eid] = {
            "mode": "independent", "gateway_id": gateway.unique_id,
            UNBOUND_CONFIRMED: True,
        }
    return {**options, BINDINGS: bindings}


async def _start_discovery(mgr):
    await mgr.start_discovery()


def _get_discovered_devices(mgr):
    return {} if mgr is None else mgr.hubs


def _get_terncy_instance(flow):
    return flow.terncy


class TerncyConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Terncy."""

    VERSION = 1
    CONNECTION_CLASS = config_entries.CONN_CLASS_LOCAL_PUSH

    def __init__(self):
        """Initialize the config flow."""
        self._discovered_devices = {}

        self.username = "ha_user_" + uuid.uuid4().hex[0:5]
        self.client_id = "homeass_nbhQ43"
        self.identifier = ""
        self.name = ""
        self.host = ""
        self.port = 443
        self.token = ""
        self.token_id = 0
        self.context = {}
        self.terncy = terncy.Terncy(
            self.client_id,
            self.identifier,
            self.host,
            self.port,
            self.username,
            "VALID_TOKEN_NOT_ACQUIRED",
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Handle the initial step."""
        _LOGGER.debug("async_step_user: %s", user_input)
        devices_name = {}
        mgr = TerncyHubManager.instance(self.hass)
        if user_input is not None and CONF_DEVICE in user_input:
            devid = user_input[CONF_DEVICE]
            hub = _get_discovered_devices(mgr)[devid]
            self.identifier = devid
            self.name = hub[CONF_NAME]
            self.host = hub[CONF_IP]
            self.port = hub[CONF_PORT]
            _LOGGER.debug("construct Terncy obj for %s %s", self.name, self.host)
            self.terncy = terncy.Terncy(
                self.client_id, self.identifier, self.host, self.port, self.username, ""
            )
            return self.async_show_form(
                step_id="begin_pairing",
                description_placeholders={"name": self.name},
            )

        for devid, hub in _get_discovered_devices(mgr).items():
            devices_name[devid] = hub[CONF_NAME]

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE): vol.In(devices_name)}),
        )

    async def async_step_begin_pairing(self, user_input=None):
        """Start pairing process for the next available protocol."""
        _LOGGER.debug("async_step_begin_pairing: %s", user_input)
        if self.unique_id is None:
            await self.async_set_unique_id(self.identifier)
            self._abort_if_unique_id_configured(updates={CONF_HOST: self.host})
        ternobj = _get_terncy_instance(self)
        if self.token == "":
            _LOGGER.warning("request a new token form terncy %s", self.identifier)
            code, token_id, token, state = await ternobj.request_token(
                self.username, "HA User"
            )
            self.token = token
            self.token_id = token_id
            self.terncy.token = token
        ternobj = _get_terncy_instance(self)
        code, state = await ternobj.check_token_state(self.token_id, self.token)
        if code != 200:
            _LOGGER.warning("current token invalid, clear it")
            self.token = ""
            self.token_id = 0
            errors = {}
            errors["base"] = "need_new_auth"
            return self.async_show_form(
                step_id="begin_pairing",
                description_placeholders={"name": self.name},
                errors=errors,
            )
        if state == terncy.TokenState.APPROVED.value:
            _LOGGER.warning("token valid, create entry for %s", self.identifier)
            return self.async_create_entry(
                title=self.name,
                data={
                    "identifier": self.identifier,
                    "username": self.username,
                    "token": self.token,
                    "token_id": self.token_id,
                    "host": self.host,
                    "port": self.port,
                },
            )
        errors = {}
        errors["base"] = "invalid_auth"
        return self.async_show_form(
            step_id="begin_pairing",
            description_placeholders={"name": self.name},
            errors=errors,
        )

    async def async_step_confirm(self, user_input=None):
        """Handle user-confirmation of discovered node."""
        _LOGGER.debug("async_step_confirm: %s", user_input)
        if user_input is not None:
            return await self.async_step_begin_pairing()
        return self.async_show_form(
            step_id="confirm", description_placeholders={"name": self.name}
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo):
        """Prepare configuration for a discovered Terncy device."""
        _LOGGER.debug("async_step_zeroconf: %s", discovery_info)
        identifier = discovery_info.name
        identifier = identifier.replace("." + TERNCY_HUB_SVC_NAME, "")
        await self.async_set_unique_id(identifier)
        self._abort_if_unique_id_configured(updates={CONF_HOST: discovery_info.host})

        properties = discovery_info.properties
        _LOGGER.debug(properties)
        if not properties or CONF_NAME not in properties:
            _LOGGER.warning("invalid discovery properties %s", DOMAIN)
            return await self.async_step_confirm()
        name = properties[CONF_NAME]
        self.context["identifier"] = self.unique_id
        self.context["title_placeholders"] = {"name": name}
        self.identifier = identifier
        self.name = name
        self.host = discovery_info.host
        self.port = discovery_info.port
        self.terncy.ip = self.host
        self.terncy.port = self.port
        mgr = TerncyHubManager.instance(self.hass)
        _LOGGER.debug("start discovery engine of domain %s", DOMAIN)
        await _start_discovery(mgr)
        return await self.async_step_confirm()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return OptionsFlowHandler(config_entry)


class OptionsFlowHandler(OptionsFlow):
    def __init__(self, config_entry: ConfigEntry):
        """Initialize options flow."""
        if (MAJOR_VERSION, MINOR_VERSION) < (2024, 12):
            self.config_entry = config_entry

    async def async_step_init(self, user_input=None) -> FlowResult:
        # New LED ownership is on each device page. The legacy editor is kept
        # only when old follow assignments still need review or migration.
        menu = ["settings", "certificate", "enable_indicators", "migrate_bindings", "rollback_bindings"]
        if any(isinstance(cfg, dict) and cfg.get("mode") == FOLLOW
                for cfg in self.config_entry.options.get(BINDINGS, {}).values()):
            menu.append("button")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_enable_indicators(self, user_input=None) -> FlowResult:
        """Repeatable selection for new devices, separate from legacy migration."""
        gateway = self._gateway
        options = self.config_entry.options
        if options.get(ENABLE) is not True:
            return self.async_abort(reason="enable_led_first")
        if gateway is None:
            return self.async_abort(reason="gateway_not_ready")
        available = eligible_indicator_endpoints(gateway, options)
        if not available:
            return self.async_abort(reason="no_unassigned_indicators")
        errors = {}
        if user_input is not None:
            if getattr(self, "_indicator_gateway", None) is not gateway:
                errors["endpoints"] = "indicator_selection_changed"
            else:
                try:
                    updated = batch_indicator_options(gateway, options,
                        user_input.get("endpoints"), user_input.get(UNBOUND_CONFIRMED),
                        getattr(self, "_indicator_offered", ()))
                except ValueError as error:
                    if str(error) == "confirmation":
                        errors[UNBOUND_CONFIRMED] = "check_native_binding"
                    else:
                        errors["endpoints"] = "indicator_selection_changed"
                else:
                    return self.async_create_entry(title="", data=updated)
        self._indicator_gateway = gateway
        self._indicator_offered = tuple(available)
        reg = dr.async_get(self.hass)
        choices = []
        for eid in available:
            device = reg.async_get_device(identifiers={(DOMAIN, eid)})
            label = gateway.led_button_label(eid)
            if device and device.name_by_user:
                label = f"{device.name_by_user} · {label}"
            choices.append({"value": eid, "label": label})
        return self.async_show_form(step_id="enable_indicators", errors=errors,
            description_placeholders={"count": str(len(available))},
            data_schema=vol.Schema({
                vol.Required("endpoints", default=[]): selector.SelectSelector({
                    "options": choices, "multiple": True, "mode": "dropdown"}),
                vol.Required(UNBOUND_CONFIRMED, default=False): bool,
            }))

    async def async_step_migrate_bindings(self, user_input=None) -> FlowResult:
        errors = {}
        try:
            if user_input is None:
                self._migration_snapshot = prepare(self.hass, self.config_entry, self._gateway)
                if not self._migration_snapshot[0]:
                    return self.async_abort(reason="no_follow_bindings")
            elif user_input.get("confirm_migration") is True:
                snapshot = getattr(self, "_migration_snapshot", None)
                if snapshot is None:
                    raise MigrationError("Migration preview missing")
                options = await stage_native_automations(
                    self.hass, self.config_entry, self._gateway, snapshot
                )
                return self.async_create_entry(title="", data=options)
            else:
                errors["confirm_migration"] = "confirm_migration_required"
        except Exception as error:
            # Never log the user's local names, IDs or generated automation.
            _LOGGER.warning("LED binding migration stopped (%s)", type(error).__name__)
            return self.async_abort(reason="binding_migration_failed")
        return self.async_show_form(
            step_id="migrate_bindings",
            description_placeholders={"count": str(len(self._migration_snapshot[0]))},
            data_schema=vol.Schema({vol.Required("confirm_migration", default=False): bool}),
            errors=errors,
        )

    async def async_step_rollback_bindings(self, user_input=None) -> FlowResult:
        try:
            if user_input is None:
                self._rollback_snapshot = rollback_preview(self.config_entry, self._gateway)
                if not self._rollback_snapshot:
                    return self.async_abort(reason="no_migrated_bindings")
            elif user_input.get("confirm_migration") is True:
                snapshot = getattr(self, "_rollback_snapshot", None)
                options = await rollback_migration(self.hass, self.config_entry, self._gateway, snapshot)
                return self.async_create_entry(title="", data=options)
        except Exception as error:
            _LOGGER.warning("LED binding rollback stopped (%s)", type(error).__name__)
            return self.async_abort(reason="binding_rollback_failed")
        return self.async_show_form(
            step_id="rollback_bindings",
            description_placeholders={"count": str(len(self._rollback_snapshot))},
            data_schema=vol.Schema({vol.Required("confirm_migration", default=False): bool}),
        )

    async def async_step_settings(self, user_input=None) -> FlowResult:
        options = self.config_entry.options
        keys = (CONF_EXPORT_DEVICE_GROUPS, CONF_EXPORT_SCENES, ENABLE)
        if user_input is not None:
            # Updating ordinary flags never changes stored TLS trust.
            return self.async_create_entry(title="", data={**options, **{
                key:user_input[key] for key in keys if key in user_input
            }})
        return self.async_show_form(
            step_id="settings", data_schema=vol.Schema({
                vol.Required(CONF_EXPORT_DEVICE_GROUPS, default=options.get(CONF_EXPORT_DEVICE_GROUPS, True)): bool,
                vol.Required(CONF_EXPORT_SCENES, default=options.get(CONF_EXPORT_SCENES, False)): bool,
                vol.Required(ENABLE, default=options.get(ENABLE, False)): bool,
            }),
        )

    async def async_step_certificate(self, user_input=None) -> FlowResult:
        # Native HA options flow endpoint is administrator-only.
        return self.async_show_menu(step_id="certificate",
            menu_options=["certificate_inspect", "certificate_ca", "certificate_manual"])

    def _certificate_snapshot(self):
        return configured_route(self.config_entry.data), self.config_entry.options.get("mqtt_led_cert_sha256", "")

    @staticmethod
    def _route_description(route):
        hub, address, port = route
        return {"gateway":hub, "route":f"{address}:{port}"}

    async def async_step_certificate_inspect(self, user_input=None) -> FlowResult:
        errors = {}
        try:
            route, previous = self._certificate_snapshot()
        except (ValueError, TypeError):
            return self.async_abort(reason="certificate_route_invalid")
        if user_input is not None:
            if user_input.get("inspect_now") is not True:
                errors["inspect_now"] = "certificate_inspect_required"
            else:
                # Do not carry earlier consent or a previous inspection.
                self._certificate_review = None
                try:
                    leaf = await inspect_public_leaf(route)
                except Exception as exc:
                    _LOGGER.debug("Public certificate inspection failed (%s)", type(exc).__name__)
                    errors["base"] = "certificate_inspect_failed"
                else:
                    self._certificate_review = (route, previous, leaf)
                    return await self.async_step_certificate_confirm()
        return self.async_show_form(step_id="certificate_inspect", errors=errors,
            description_placeholders=self._route_description(route),
            data_schema=vol.Schema({vol.Required("inspect_now", default=False):bool}))

    async def async_step_certificate_confirm(self, user_input=None) -> FlowResult:
        review = getattr(self, "_certificate_review", None)
        if review is None:
            return self.async_abort(reason="certificate_review_required")
        route, previous, leaf = review
        errors = {}
        if user_input is not None:
            if (user_input.get("verification_method") not in ("trusted_fingerprint", "physical_gateway")
                    or user_input.get("confirm_trust") is not True):
                errors["confirm_trust"] = "certificate_verification_required"
            else:
                try:
                    if self._certificate_snapshot() != (route, previous):
                        raise ValueError("saved route or pin changed")
                    current = await inspect_public_leaf(route)
                    if (current.fingerprint != leaf.fingerprint
                            or self._certificate_snapshot() != (route, previous)):
                        raise ValueError("review no longer matches")
                except Exception as exc:
                    _LOGGER.debug("Public certificate review invalidated (%s)", type(exc).__name__)
                    self._certificate_review = None
                    return self.async_abort(reason="certificate_review_changed")
                self._certificate_review = None
                return self.async_create_entry(title="", data={**self.config_entry.options,
                    "mqtt_led_cert_sha256":leaf.fingerprint})
        return self.async_show_form(step_id="certificate_confirm", errors=errors,
            description_placeholders={**self._route_description(route),
                "fingerprint":leaf.fingerprint, "subject":leaf.subject, "issuer":leaf.issuer,
                "not_before":leaf.not_before, "not_after":leaf.not_after,
                "dns_names":leaf.dns_names, "previous":previous or "—"},
            data_schema=vol.Schema({
                vol.Required("verification_method"): selector.SelectSelector({
                    "options":["trusted_fingerprint","physical_gateway"],
                    "translation_key":"certificate_verification", "mode":"dropdown"}),
                vol.Required("confirm_trust",default=False):bool,
            }))

    async def async_step_certificate_ca(self, user_input=None) -> FlowResult:
        errors = {}
        if user_input is not None:
            if user_input.get("confirm_ca") is True:
                # No pin means the existing authenticated CA/hostname check;
                # never an unverified TLS connection or fallback.
                return self.async_create_entry(title="", data={**self.config_entry.options,
                    "mqtt_led_cert_sha256":""})
            errors["confirm_ca"] = "certificate_verification_required"
        return self.async_show_form(step_id="certificate_ca", errors=errors,
            data_schema=vol.Schema({vol.Required("confirm_ca",default=False):bool}))

    async def async_step_certificate_manual(self, user_input=None) -> FlowResult:
        errors = {}
        if user_input is not None:
            value = user_input.get("mqtt_led_cert_sha256", "")
            value = value.strip().replace(":", "").lower() if isinstance(value,str) else ""
            if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
                errors["mqtt_led_cert_sha256"] = "invalid_pin"
            elif user_input.get("confirm_trust") is not True:
                errors["confirm_trust"] = "certificate_verification_required"
            else:
                return self.async_create_entry(title="", data={**self.config_entry.options,
                    "mqtt_led_cert_sha256":value})
        return self.async_show_form(step_id="certificate_manual", errors=errors,
            data_schema=vol.Schema({
                vol.Required("mqtt_led_cert_sha256", default=self.config_entry.options.get("mqtt_led_cert_sha256", "")):str,
                vol.Required("confirm_trust",default=False):bool,
            }))

    @property
    def _gateway(self):
        return self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)

    async def async_step_button(self, user_input=None) -> FlowResult:
        gateway = self._gateway
        if self.config_entry.options.get(ENABLE) is not True:
            return self.async_abort(reason="enable_led_first")
        if gateway is None:
            return self.async_abort(reason="gateway_not_ready")
        stored = self.config_entry.options.get(BINDINGS, {})
        # Include stale stored entries for explicit removal, never new writes.
        eids = sorted(set(stored) | {
            eid for eid in gateway.parsed_devices
            if gateway.button_led_supported(eid)
            or getattr(gateway, "button_led_readable", lambda _: False)(eid)
        })
        if not eids:
            return self.async_abort(reason="no_supported_buttons")
        if user_input is not None and user_input.get("endpoint") in eids:
            self._endpoint = user_input["endpoint"]
            return await self.async_step_binding()
        reg = dr.async_get(self.hass)
        choices = [{"value": "__refresh__", "label": "↻ Refresh / 刷新当前 Attr41 探测结果"}]
        verified = pending = offline = 0
        for eid in eids:
            dev = reg.async_get_device(identifiers={(DOMAIN, eid)})
            name = (dev.name_by_user or dev.name) if dev else None
            label = f"{name} ({eid})" if name else eid
            if not getattr(gateway, "button_led_online", lambda _: True)(eid):
                label += " [offline / 离线]"
                offline += 1
            elif not gateway.button_led_supported(eid):
                label += " [Attr41 pending]"
                if getattr(gateway, "button_led_historical", lambda _: False)(eid):
                    label += " [prior proof / 历史已验证]"
                pending += 1
            else:
                verified += 1
                if not getattr(gateway, "button_led_can_write", gateway.button_led_supported)(eid):
                    label += " [Attr41 read-only / 只读已验证]"
            choices.append({"value": eid, "label": label})
        return self.async_show_form(step_id="button",
            description_placeholders={"verified": str(verified), "pending": str(pending), "offline": str(offline)},
            data_schema=vol.Schema({
            vol.Required("endpoint"): selector.SelectSelector({"options": choices, "mode": "dropdown"}),
        }))

    async def async_step_binding(self, user_input=None) -> FlowResult:
        opts = self.config_entry.options
        bindings = dict(opts.get(BINDINGS, {}))
        eid = self._endpoint
        prev = bindings.get(eid, {})
        errors = {}
        if user_input is not None:
            mode = user_input.get("mode")
            targets = user_input.get("targets", [])
            gw = self._gateway
            if mode not in MODES:
                errors["mode"] = "invalid_mode"
            elif mode != "factory" and (gw is None or not getattr(gw, "button_led_can_write", gw.button_led_supported)(eid)):
                errors["base"] = "unsupported_button"
            elif mode != "factory" and user_input.get(UNBOUND_CONFIRMED) is not True:
                errors[UNBOUND_CONFIRMED] = "check_native_binding"
            elif mode == FOLLOW and (
                not isinstance(targets, list) or not 1 <= len(targets) <= 32
                or not all(allowed_target(self.hass, t) for t in targets)
            ):
                errors["targets"] = "invalid_targets"
            elif mode == FOLLOW and not (user_input.get("single_press") or user_input.get("sync_led")):
                errors["base"] = "choose_action"
            else:
                if mode == "factory":
                    bindings.pop(eid, None)
                elif mode == "independent":
                    bindings[eid] = {"mode": mode, "gateway_id": gw.unique_id, UNBOUND_CONFIRMED: True}
                else:
                    bindings[eid] = {
                        "mode": mode, "gateway_id": gw.unique_id, UNBOUND_CONFIRMED: True,
                        "targets": list(dict.fromkeys(targets)),
                        "target_registry_ids": {t: er.async_get(self.hass).async_get(t).id for t in targets},
                        "aggregate": user_input.get("aggregate", "any"),
                        "single_press": user_input.get("single_press") is True,
                        "sync_led": user_input.get("sync_led") is True,
                        "invert_led": user_input.get("invert_led") is True,
                    }
                return self.async_create_entry(title="", data={**opts, BINDINGS: bindings})
        values = user_input if user_input is not None else {**prev, "targets": resolved_targets(self.hass, prev) or []}
        excluded = [
            state.entity_id for domain in ("light", "switch") for state in self.hass.states.async_all(domain)
            if not allowed_target(self.hass, state.entity_id)
        ]
        return self.async_show_form(
            step_id="binding", description_placeholders={"endpoint": eid}, errors=errors,
            data_schema=vol.Schema({
                vol.Required("mode", default=values.get("mode", "factory")): selector.SelectSelector(
                    {"options": list(MODES), "translation_key": "led_mode", "mode": "dropdown"}
                ),
                # Do not pre-check the user's statement when editing a saved endpoint.
                vol.Optional(UNBOUND_CONFIRMED, default=(user_input or {}).get(UNBOUND_CONFIRMED) is True): bool,
                vol.Optional("targets", default=values.get("targets", [])): selector.EntitySelector({
                    "domain": ["light", "switch"], "multiple": True, "exclude_entities": excluded,
                }),
                vol.Required("aggregate", default=values.get("aggregate", "any")): selector.SelectSelector(
                    {"options": ["any", "all"], "translation_key": "led_aggregate", "mode": "dropdown"}
                ),
                vol.Required("single_press", default=values.get("single_press", False)): bool,
                vol.Required("sync_led", default=values.get("sync_led", False)): bool,
                vol.Required("invert_led", default=values.get("invert_led", False)): bool,
            }),
        )
