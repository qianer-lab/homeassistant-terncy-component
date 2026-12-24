"""Against a clean upstream 1.0.60 checkout, verify its behavior with newer options.

Usage: python tests/compat_rollback_v1060.py /path/to/clean/v1.0.60/checkout
No data from a real HA instance is loaded or written.
"""
import asyncio
from importlib.metadata import version
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import Mock

baseline = Path(sys.argv[1]).resolve()
sha = "a22a45de4e97f077892593ec573712b51042a749"
git = ["git", "-C", str(baseline)]
assert subprocess.check_output([*git,"rev-parse","HEAD"],text=True).strip() == sha
assert not subprocess.check_output(
    [*git, "status","--porcelain","--","custom_components/terncy"], text=True
).strip(), "Baseline component has local changes"
assert version("homeassistant") == "2025.4.2" and version("terncy") == "0.4.1"
sys.path.insert(0, str(baseline))
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from custom_components.terncy import entry_update_listener
from custom_components.terncy.config_flow import TerncyConfigFlow

async def test():
    with tempfile.TemporaryDirectory() as tmp:
        hass = HomeAssistant(tmp)
        entry = Mock(spec=config_entries.ConfigEntry)
        entry.domain, entry.entry_id, entry.unique_id = "terncy", "synthetic", "lab-hub"
        legacy = {"export_device_groups": False, "export_scenes": True}
        entry.options = dict(legacy, enable_mqtt_led=True, button_led_bindings={
            "fake-01":{"mode":"follow", "targets":["light.lab"]}})
        original = entry.options.copy()
        hass.config_entries = Mock(spec=config_entries.ConfigEntries)
        hass.config_entries.async_get_known_entry.return_value = entry
        gw = Mock()
        gw.export_device_groups, gw.export_scenes = False, True
        hass.data["terncy"] = {entry.entry_id:gw}
        await entry_update_listener(hass, entry)
        hass.config_entries.async_reload.assert_not_called()
        assert entry.options == original
        flow = TerncyConfigFlow.async_get_options_flow(entry)
        flow.hass, flow.handler = hass, entry.entry_id
        form = await flow.async_step_init()
        assert form["type"] == "form"
        assert form["data_schema"]({}) == legacy
        saved = await flow.async_step_init(legacy)
        assert saved["data"] == legacy and "button_led_bindings" not in saved["data"]
        print("PASS v1.0.60 ignores extra options; prior export flags still apply")
        print("PASS old options form only saves known keys (do not resave after downgrade)")
asyncio.run(test())
