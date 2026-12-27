"""Stage native HA automations before releasing old integration-owned follow rules.

The caller previews and explicitly applies a batch. No gateway or target write is
performed by migration. Existing authorizations and registry identities persist.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
from pathlib import Path
import re
import tempfile
import os

import yaml
from homeassistant.components.automation.config import async_validate_config_item
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util.file import write_utf8_file_atomic

from .binding import BINDINGS, ENABLE, FOLLOW, UNBOUND_CONFIRMED, led_mode, resolved_targets
from .const import DOMAIN
from .native_binding import resolve_indicator

BLUEPRINT = "terncy/indicator.yaml"
BACKUP = "native_indicator_migration_backup"
_LOCK_KEY = "terncy_native_indicator_migration_lock"


class MigrationError(Exception):
    """Migration stopped without releasing legacy ownership."""


def automation_id(entry_id, eid):
    return "terncy_led_" + hashlib.sha256((entry_id + "\x00" + eid).encode()).hexdigest()[:32]


def prepare(hass, entry, gateway):
    """Resolve all old follow records into deterministic native automation rows."""
    if not entry.options.get(ENABLE) or gateway is None:
        raise MigrationError("LED integration not available")
    config = entry.options.get(BINDINGS, {})
    if not isinstance(config, dict):
        raise MigrationError("Invalid existing binding data")
    registry = er.async_get(hass)
    rows, changes = [], {}
    for eid, cfg in sorted(config.items()):
        if led_mode(cfg, gateway.unique_id) != FOLLOW:
            continue
        targets = resolved_targets(hass, cfg)
        if not targets or not gateway.button_led_can_write(eid):
            raise MigrationError("One or more old assignments cannot be resolved")
        led_id = registry.async_get_entity_id("switch", DOMAIN, eid + "_button_led")
        indicator = resolve_indicator(hass, led_id) if led_id else None
        if not indicator or indicator[:2] != (gateway, eid):
            raise MigrationError("Indicator entity is not ready")
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, eid)})
        if device is None:
            raise MigrationError("Button device is not ready")
        if cfg.get("aggregate", "any") not in ("any", "all"):
            raise MigrationError("Unsupported old aggregation")
        if not (cfg.get("sync_led") is True or cfg.get("single_press") is True):
            raise MigrationError("No old action")
        # Native automation IDs are stable across retries but contain no raw device ID.
        auto_id = automation_id(entry.entry_id, eid)
        name = device.name_by_user or device.name or "Terncy"
        rows.append({
            "id": auto_id,
            "alias": f"{name} · LED 状态联动",
            "description": "Migrated from local Terncy HA binding",
            "use_blueprint": {
                "path": BLUEPRINT,
                "input": {
                    "indicator": led_id,
                    "targets": targets,
                    "target_registry_ids": {t: registry.async_get(t).id for t in targets},
                    "aggregate": cfg.get("aggregate", "any"),
                    "invert_led": cfg.get("invert_led") is True,
                    "sync_led": cfg.get("sync_led") is True,
                    "single_press": cfg.get("single_press") is True,
                    "entry_id": entry.entry_id,
                    "gateway_id": gateway.unique_id,
                    "endpoint": eid,
                    "device_id": device.id,
                },
            },
        })
        changes[eid] = deepcopy(cfg)
    return rows, changes


def next_options(options, changes):
    """Keep the authorization, hand off following to native automations."""
    result = deepcopy(dict(options))
    old = result.get(BINDINGS, {})
    backup = result.setdefault(BACKUP, {})
    if not isinstance(backup, dict):
        raise MigrationError("Invalid migration backup")
    for eid, cfg in changes.items():
        if old.get(eid) != cfg:
            raise MigrationError("Binding changed during preview")
        if eid in backup and backup[eid] != cfg:
            raise MigrationError("Existing migration backup differs")
        backup[eid] = deepcopy(cfg)
        old[eid] = {"mode": "independent", "gateway_id": cfg["gateway_id"], UNBOUND_CONFIRMED: True}
    return result


def _parse(text):
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise MigrationError("Existing automation YAML cannot be safely appended") from exc
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise MigrationError("Existing automation YAML is not a list")
    return value


def append_rows(original, rows):
    """Append only missing rows; refuse collisions and preserve every old byte possible."""
    current = _parse(original)
    by_id = {}
    for row in current:
        if "id" in row:
            identifier = str(row["id"])
            if identifier in by_id:
                raise MigrationError("Duplicate automation IDs in existing file")
            by_id[identifier] = row
    pending = []
    for row in rows:
        candidate = by_id.get(row["id"])
        if candidate is not None and candidate != row:
            raise MigrationError("A native automation with this ID has been edited")
        if candidate is None:
            pending.append(row)
    if not pending:
        return original
    block = yaml.safe_dump(pending, allow_unicode=True, sort_keys=False)
    # Default HA file may be an explicit empty list. Preserve plain non-empty
    # list file verbatim and reject other formats instead of rewriting user YAML.
    if not current and re.fullmatch(r"\s*\[\]\s*", original):
        combined = block
    else:
        combined = original + ("\n" if original and not original.endswith("\n") else "") + block
    if _parse(combined) != current + pending:
        raise MigrationError("Append would change existing automations")
    return combined


def _read_file(path):
    if path.is_symlink():
        raise MigrationError("Symlinked automation config is not supported for automatic migration")
    return path.read_bytes().decode("utf-8") if path.exists() else ""


def _install_blueprint(hass, *, feedback_only=False):
    # A separate path lets existing migrated automations and edited local
    # blueprints keep their exact behavior and original service.
    filename = "indicator_feedback.yaml" if feedback_only else "indicator.yaml"
    src = Path(__file__).parent / "blueprints" / filename
    target = Path(hass.config.path("blueprints", "automation", "terncy", filename))
    content = src.read_text(encoding="utf-8")
    if target.exists():
        if _read_file(target) != content:
            raise MigrationError("An edited blueprint already exists; not overwriting it")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation: no overwrite if the user imports concurrently.
    try:
        with target.open("x", encoding="utf-8") as handle:
            handle.write(content)
    except FileExistsError:
        if _read_file(target) != content:
            raise MigrationError("Blueprint changed during migration")


def _stage(hass, rows):
    path = Path(hass.config.path("automations.yaml"))
    original = _read_file(path)
    combined = append_rows(original, rows)
    if combined == original:
        return
    # Backup is local, exclusive and not exposed to the public repository.
    fd, backup = tempfile.mkstemp(prefix="terncy-automations-", suffix=".yaml.bak",
                                  dir=hass.config.config_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(original)
    if _read_file(path) != original:
        raise MigrationError("Automations changed while preparing; retry from preview")
    write_utf8_file_atomic(str(path), combined)


async def stage_native_automations(hass, entry, gateway, snapshot):
    """Return replacement options only after HA has loaded all staged automations."""
    lock = hass.data.setdefault(_LOCK_KEY, asyncio.Lock())
    async with lock:
        rows, changes = prepare(hass, entry, gateway)
        if not rows:
            raise MigrationError("No existing follow assignments")
        if (rows, changes) != snapshot:
            raise MigrationError("Assignments changed during preview")
        original_options = deepcopy(dict(entry.options))
        replacement = next_options(original_options, changes)
        await hass.async_add_executor_job(_install_blueprint, hass)
        for row in rows:
            validated = await async_validate_config_item(hass, row["id"], deepcopy(row))
            if validated is None:
                raise MigrationError("HA did not validate generated automation")
        await hass.async_add_executor_job(_stage, hass, rows)
        # Native reload uses specific IDs, avoiding a blanket automation reload.
        # While they load, legacy FOLLOW still owns the endpoint and the native
        # service returns without I/O.
        for row in rows:
            await hass.services.async_call("automation", "reload", {"id": row["id"]}, blocking=True)
        reg = er.async_get(hass)
        for row in rows:
            entity_id = reg.async_get_entity_id("automation", "automation", row["id"])
            state = hass.states.get(entity_id) if entity_id else None
            if state is not None and state.state == "off":
                # A reverted and unchanged automation can be safely re-enabled;
                # existing legacy ownership prevents it from acting until commit.
                await hass.services.async_call("automation", "turn_on", {"entity_id": entity_id}, blocking=True)
                state = hass.states.get(entity_id)
            if state is None or state.state != "on":
                raise MigrationError("Generated automation is not enabled; old bindings kept")
        if dict(entry.options) != original_options or prepare(hass, entry, gateway) != snapshot:
            raise MigrationError("Bindings changed during HA reload")
        return replacement


def rollback_preview(entry, gateway):
    if gateway is None:
        raise MigrationError("Gateway not loaded")
    existing = dict(entry.options.get(BINDINGS, {}))
    backup = entry.options.get(BACKUP, {})
    return {
        eid: deepcopy(cfg) for eid, cfg in backup.items()
        if led_mode(cfg, gateway.unique_id) == FOLLOW
        and led_mode(existing.get(eid), gateway.unique_id) == "independent"
    }


async def rollback_migration(hass, entry, gateway, snapshot):
    """Disable only confirmed native rows before restoring their original modes."""
    async with hass.data.setdefault(_LOCK_KEY, asyncio.Lock()):
        if not snapshot or rollback_preview(entry, gateway) != snapshot:
            raise MigrationError("Backup changed during rollback preview")
        original = deepcopy(dict(entry.options))
        rows = await hass.async_add_executor_job(
            lambda: _parse(_read_file(Path(hass.config.path("automations.yaml"))))
        )
        index = {str(row.get("id")): row for row in rows}
        reg = er.async_get(hass)
        enabled = []
        # Validate the complete batch before disabling even one native automation.
        for eid in snapshot:
            ident = automation_id(entry.entry_id, eid)
            row = index.get(ident)
            if row is not None:
                bp = row.get("use_blueprint", {})
                args = bp.get("input", {})
                if (bp.get("path") != BLUEPRINT or args.get("entry_id") != entry.entry_id
                        or args.get("endpoint") != eid):
                    raise MigrationError("Native automation has been repurposed")
            entity_id = reg.async_get_entity_id("automation", "automation", ident)
            state = hass.states.get(entity_id) if entity_id else None
            if state is not None and state.state == "on":
                enabled.append(entity_id)
            elif state is not None and state.state != "off":
                raise MigrationError("Native automation state is not confirmed")
        disabled = []
        try:
            for entity_id in enabled:
                disabled.append(entity_id)
                await hass.services.async_call("automation", "turn_off",
                    {"entity_id":entity_id, "stop_actions":True}, blocking=True)
                if hass.states.get(entity_id).state != "off":
                    raise MigrationError("Native automation still enabled")
            if dict(entry.options) != original:
                raise MigrationError("Options changed during rollback")
        except Exception:
            # Legacy ownership has not changed. Restore the prior native enable
            # state if a later step fails; never remove or rewrite automation rows.
            for entity_id in disabled:
                try:
                    await hass.services.async_call("automation", "turn_on",
                        {"entity_id": entity_id}, blocking=True)
                except Exception:
                    pass
            raise
        result = deepcopy(original)
        result[BINDINGS].update(snapshot)
        return result
