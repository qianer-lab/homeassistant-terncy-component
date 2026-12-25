"""Offline tests for the HA binding coordinator. No hub, broker or live services."""

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_NS = types.SimpleNamespace


def _load_offline():
    # Execute just the coordinator with HA event/registry doubles. Do not replace
    # a running Home Assistant or load the real integration during discovery.
    import importlib.util
    import re
    from types import ModuleType

    pkg = "terncy_binding_test"
    modules = {n: ModuleType(n) for n in (
        pkg, f"{pkg}.const", "homeassistant", "homeassistant.core",
        "homeassistant.helpers", "homeassistant.helpers.device_registry",
        "homeassistant.helpers.entity_registry", "homeassistant.helpers.event",
    )}
    c = modules[f"{pkg}.const"]
    c.ACTION_PRESSED, c.DOMAIN = "pressed", "terncy"
    c.EVENT_DATA_CLICK_TIMES, c.EVENT_DATA_SOURCE = "click_times", "source"
    core = modules["homeassistant.core"]
    core.callback = lambda fn: fn
    core.valid_entity_id = lambda eid: bool(re.fullmatch(r"[a-z_0-9]+\.[a-z_0-9]+", eid))
    helpers = modules["homeassistant.helpers"]
    helpers.device_registry = modules["homeassistant.helpers.device_registry"]
    helpers.entity_registry = modules["homeassistant.helpers.entity_registry"]
    helpers.device_registry.async_get = lambda h: h.device_registry
    helpers.entity_registry.async_get = lambda h: h.entity_registry
    helpers.entity_registry.EVENT_ENTITY_REGISTRY_UPDATED = "entity_registry_updated"
    ev = modules["homeassistant.helpers.event"]
    ev.async_track_state_change_event = lambda h, ids, cb: h.listen("state", cb)
    ev.async_track_time_interval = lambda h, cb, _interval: h.listen("timer", cb)
    path = Path(__file__).resolve().parents[1] / "custom_components/terncy/binding.py"
    spec = importlib.util.spec_from_file_location(f"{pkg}.binding", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class BindingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.b = _load_offline()
        self.reg = {}
        self.states = {}
        self.listeners = {}
        def listen(key, cb):
            self.listeners[key] = cb
            return lambda: self.listeners.pop(key, None)
        self.hass = _NS(
            listen=listen, bus=_NS(async_listen=listen),
            loop=asyncio.get_running_loop(), async_create_task=asyncio.create_task,
            states=_NS(get=self.states.get),
            entity_registry=_NS(async_get=self.reg.get),
            device_registry=_NS(async_get_device=lambda **_: _NS(id="dev1",config_entries={"entry1"})),
            services=_NS(async_call=AsyncMock()),
        )
        self.gw = _NS(unique_id="hub-1",is_connected=True, button_led_supported=lambda e: e=="ep4",
                      async_get_button_led=AsyncMock(return_value=False),
                      async_poll_button_led=AsyncMock(return_value=False),
                      async_set_button_led=AsyncMock(return_value=True))
        self.options = {"enable_mqtt_led":True, "button_led_bindings":{"ep4":{
            "mode":"follow", "gateway_id":"hub-1", "no_native_led_binding_confirmed": True,
            "target_registry_ids":{"light.lamp":"key1","switch.outlet":"key2"}, "single_press":True, "sync_led":True, "aggregate":"any",
            "targets":["light.lamp", "switch.outlet"]}}}
        self.cfg = self.options["button_led_bindings"]["ep4"]
        for entity_id, key in self.cfg["target_registry_ids"].items():
            self.reg[entity_id] = self.reg[key] = _NS(entity_id=entity_id,id=key,platform="third_party",disabled_by=None)
        self.state("light.lamp","on")
        self.state("switch.outlet","off")
        self.entry = _NS(entry_id="entry1",options=self.options)
        self.instance = None

    def start(self):
        self.instance = self.b.ButtonBindings(self.hass, self.gw, self.entry)
        self.instance.start()
        return self.instance

    def state(self, key, value):
        self.states[key] = _NS(state=value,attributes={})

    def press(self, times=1, source="ep4", device_id="dev1", gateway_id="hub-1", entry_id="entry1"):
        self.listeners["terncy_led_button_pressed"](_NS(context="ctx",
            data={"source":source,"device_id":device_id,"click_times":times,"gateway_id":gateway_id,"entry_id":entry_id}))

    async def asyncTearDown(self):
        if self.instance:
            await self.instance.stop()

    async def test_disabled_has_no_listeners_or_io(self):
        self.options["enable_mqtt_led"]=False
        self.start()
        self.assertEqual(self.listeners,{})
        self.gw.async_get_button_led.assert_not_called()

    async def test_unconfirmed_legacy_options_never_control_or_sync(self):
        for mode in ("independent", "follow"):
            for flag in (None, False, 1, "true"):
                with self.subTest(mode=mode, flag=flag):
                    self.cfg["mode"] = mode
                    self.cfg.pop(self.b.UNBOUND_CONFIRMED, None)
                    if flag is not None:
                        self.cfg[self.b.UNBOUND_CONFIRMED] = flag
                    manager = self.start()
                    self.assertEqual(self.listeners, {})
                    self.assertFalse(manager._ready("ep4"))
                    await manager._act("ep4", None)
                    await manager.stop()
        self.hass.services.async_call.assert_not_called()
        self.gw.async_set_button_led.assert_not_called()

    async def test_factory_does_not_start_polling(self):
        self.cfg["mode"]="factory"
        self.start()
        self.assertEqual(self.listeners,{})
        self.gw.async_poll_button_led.assert_not_called()

    async def test_independent_timer_is_read_only_and_scoped(self):
        self.cfg["mode"]="independent"
        self.options["button_led_bindings"]["ep5"]={
            "mode":"independent","gateway_id":"other-hub","no_native_led_binding_confirmed": True}
        self.start()
        self.assertEqual(set(self.listeners),{"timer"})
        self.gw.async_poll_button_led.assert_not_called()  # gateway probes on connect
        self.listeners["timer"](None)
        await asyncio.sleep(0)
        self.gw.async_poll_button_led.assert_awaited_once_with("ep4")
        self.gw.async_get_button_led.assert_not_called()
        self.gw.async_set_button_led.assert_not_called()
        self.hass.services.async_call.assert_not_called()
        self.gw.is_connected=False
        self.listeners["timer"](None)
        await asyncio.sleep(0)
        self.gw.async_poll_button_led.assert_awaited_once()
        self.gw.is_connected=True
        self.entry.options={"enable_mqtt_led":True,"button_led_bindings":{}}
        self.listeners["timer"](None)
        await asyncio.sleep(0)
        self.gw.async_poll_button_led.assert_awaited_once()

    async def test_independent_slow_poll_does_not_queue_or_survive_unload(self):
        self.cfg["mode"]="independent"
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def slow(_):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        self.gw.async_poll_button_led.side_effect=slow
        self.start()
        self.listeners["timer"](None)
        await asyncio.wait_for(entered.wait(),1)
        for _ in range(100):
            self.listeners["timer"](None)
        await asyncio.sleep(0)
        self.gw.async_poll_button_led.assert_awaited_once()
        await self.instance.stop()
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.listeners,{})
        self.gw.async_set_button_led.assert_not_called()
        self.hass.services.async_call.assert_not_called()

    async def test_start_and_status_events_only_manage_led(self):
        self.start()
        self.listeners["state"](_NS(data={"entity_id":"light.lamp"}))
        await asyncio.sleep(.20)
        self.gw.async_set_button_led.assert_awaited_once_with("ep4",True)
        self.hass.services.async_call.assert_not_called()
        self.gw.async_get_button_led.return_value=True
        self.listeners["timer"](None)
        await asyncio.sleep(.20)
        self.gw.async_set_button_led.assert_awaited_once()

    async def test_disconnected_then_reconnect_and_invert(self):
        self.gw.is_connected=False
        self.cfg.update(aggregate="all",invert_led=True)
        self.start()
        await asyncio.sleep(.20)
        self.gw.async_get_button_led.assert_not_called()
        self.gw.is_connected=True
        self.listeners["terncy_led_ready"](_NS(data={"entry_id":"elsewhere","gateway_id":"hub-1"}))
        await asyncio.sleep(.20)
        self.gw.async_get_button_led.assert_not_called()
        self.listeners["terncy_led_ready"](_NS(data={"entry_id":"entry1","gateway_id":"hub-1"}))
        await asyncio.sleep(.20)
        self.gw.async_set_button_led.assert_awaited_once_with("ep4",True)

    async def test_press_once_explicit_non_relay_targets_only(self):
        self.start()
        for times, source, device in [(2,"ep4","dev1"),(1,"other","dev1"),(1,"ep4","wrong")]:
            self.press(times,source,device)
        await asyncio.sleep(0)
        self.hass.services.async_call.assert_not_called()
        self.press()
        self.press()
        await asyncio.sleep(0)
        self.assertEqual(
            [(c.args,c.kwargs["target"],c.kwargs["context"]) for c in self.hass.services.async_call.await_args_list],
            [(("light","turn_off"),{"entity_id":["light.lamp"]},"ctx"),
             (("switch","turn_off"),{"entity_id":["switch.outlet"]},"ctx")],
        )
        self.press()
        await asyncio.sleep(0)
        self.assertEqual(self.hass.services.async_call.await_count,2)

    async def test_unknown_or_unavailable_never_means_off(self):
        self.state("light.lamp","off")
        for target_state in ("unknown","unavailable"):
            self.state("switch.outlet",target_state)
            self.start()
            self.press()
            await asyncio.sleep(.20)
            self.hass.services.async_call.assert_not_called()
            self.gw.async_set_button_led.assert_not_called()
            await self.instance.stop()

    async def test_no_own_relay_group_or_other_domain_targets(self):
        self.reg["switch.outlet"]=_NS(platform="terncy")
        self.assertFalse(self.b.allowed_target(self.hass,"switch.outlet"))
        self.reg["switch.outlet"]=_NS(platform="group")
        self.assertFalse(self.b.allowed_target(self.hass,"switch.outlet"))
        self.assertFalse(self.b.allowed_target(self.hass,"lock.front"))
        self.start()
        self.press()
        await asyncio.sleep(.20)
        self.hass.services.async_call.assert_not_called()
        self.gw.async_set_button_led.assert_not_called()

    async def test_unload_cancels_scheduled_work_and_listeners(self):
        self.start()
        await self.instance.stop()
        await asyncio.sleep(.20)
        self.assertFalse(self.listeners)
        self.gw.async_get_button_led.assert_not_called()

    async def test_event_burst_delayed_read_uses_latest_state_only(self):
        waiting = asyncio.Event()
        release = asyncio.Event()
        async def read_once(_):
            waiting.set()
            await release.wait()
            return False
        self.gw.async_get_button_led.side_effect = read_once
        self.start()
        await asyncio.wait_for(waiting.wait(),1)
        for i in range(60):
            self.state("light.lamp", "on" if i%2==0 else "off")
            self.listeners["state"](_NS(data={"entity_id":"light.lamp"}))
        await asyncio.sleep(.11)
        release.set()
        await asyncio.sleep(.18)
        self.assertLessEqual(self.gw.async_get_button_led.await_count,2)
        self.gw.async_set_button_led.assert_not_called()
        self.hass.services.async_call.assert_not_called()

    async def test_new_state_while_write_in_flight_converges_in_order(self):
        entered, release = asyncio.Event(), asyncio.Event()
        physical = False
        async def read(_): return physical
        async def write(_, value):
            nonlocal physical
            if value:
                entered.set()
                await release.wait()
            physical = value
            return True
        self.gw.async_get_button_led.side_effect = read
        self.gw.async_set_button_led.side_effect = write
        self.start()
        await asyncio.wait_for(entered.wait(),1)
        self.state("light.lamp","off")
        self.listeners["state"](_NS(data={"entity_id":"light.lamp"}))
        await asyncio.sleep(.12)
        release.set()
        await asyncio.sleep(.20)
        self.assertEqual([c.args[1] for c in self.gw.async_set_button_led.await_args_list],[True,False])
        self.assertEqual(self.instance.stats["confirmed"],2)
        self.assertIsInstance(self.instance.stats["last_confirmed_ms"],int)
        self.assertFalse(physical)
        self.hass.services.async_call.assert_not_called()

    async def test_transient_read_failure_retries_before_periodic_tick(self):
        self.gw.async_get_button_led.side_effect=[None, False]
        self.start()
        await asyncio.sleep(.69)
        self.assertEqual(self.instance.stats["read_failed"],1)
        self.gw.async_get_button_led.assert_awaited()
        self.gw.async_set_button_led.assert_awaited_once_with("ep4",True)

    async def test_uncertain_write_rechecks_fast_without_duplicate(self):
        self.gw.async_get_button_led.side_effect=[False,True]
        self.gw.async_set_button_led.return_value=False
        self.start()
        await asyncio.sleep(.69)
        self.assertEqual(self.instance.stats["write_failed"],1)
        self.assertEqual(self.gw.async_get_button_led.await_count,2)
        self.gw.async_set_button_led.assert_awaited_once_with("ep4",True)

    async def test_failed_write_not_confirmed_or_blindly_replayed(self):
        self.gw.async_set_button_led.return_value = False
        self.start()
        await asyncio.sleep(.18)
        self.assertEqual(self.instance.stats["confirmed"],0)
        self.assertEqual(self.instance.stats["write_failed"],1)
        self.gw.async_get_button_led.return_value=None
        self.listeners["timer"](None)
        await asyncio.sleep(.18)
        self.gw.async_set_button_led.assert_awaited_once()
        self.assertEqual(self.instance.stats["read_failed"],1)
        self.gw.async_get_button_led.return_value=True  # timed-out write did reach gateway
        self.listeners["timer"](None)
        await asyncio.sleep(.18)
        self.gw.async_set_button_led.assert_awaited_once()

    async def test_three_valued_aggregate_short_circuit_not_partial_command(self):
        self.state("switch.outlet","unavailable")
        self.assertIs(self.b.target_state(self.hass,self.cfg),True)
        self.assertIsNone(self.b.target_state(self.hass,self.cfg,for_control=True))
        self.cfg["aggregate"]="all"
        self.assertIsNone(self.b.target_state(self.hass,self.cfg))
        self.state("light.lamp","off")
        self.assertIs(self.b.target_state(self.hass,self.cfg),False)
        self.assertIsNone(self.b.target_state(self.hass,self.cfg,for_control=True))

    async def test_same_endpoint_from_other_gateway_never_controls(self):
        self.start()
        self.press(gateway_id="hub-2")
        self.press(entry_id="entry2")
        self.press(gateway_id="")
        await asyncio.sleep(.01)
        self.hass.services.async_call.assert_not_called()
        self.assertNotIn("terncy_pressed", self.listeners)  # public automation untouched
        self.cfg["gateway_id"]="retired-hub"
        self.press()
        await asyncio.sleep(.12)
        self.hass.services.async_call.assert_not_called()
        self.gw.async_set_button_led.assert_not_called()

    async def test_rename_tracks_registry_identity_and_replacement_cannot_take_over(self):
        self.start()
        obj=self.reg.pop("light.lamp")
        obj.entity_id="light.renamed"
        self.reg["light.renamed"]=obj
        self.states["light.renamed"]=self.states.pop("light.lamp")
        self.reg["light.lamp"]=_NS(entity_id="light.lamp",id="replacement",platform="test",disabled_by=None)
        self.state("light.lamp","off")
        self.listeners["entity_registry_updated"](_NS(data={"action":"update","entity_id":"light.renamed","old_entity_id":"light.lamp"}))
        self.assertIn("light.renamed",self.instance._by_target)
        self.assertNotIn("light.lamp",self.instance._by_target)
        self.press()
        await asyncio.sleep(.02)
        self.assertEqual(self.hass.services.async_call.await_args_list[0].kwargs["target"],{"entity_id":["light.renamed"]})
        self.hass.services.async_call.reset_mock()
        self.reg.pop("key1");self.reg.pop("light.renamed")
        self.listeners["entity_registry_updated"](_NS(data={"action":"remove","entity_id":"light.renamed"}))
        self.instance._last_press.clear()
        self.press()
        await asyncio.sleep(.11)
        self.hass.services.async_call.assert_not_called()
        self.gw.async_set_button_led.assert_not_called()

    async def test_options_revoked_before_reload_blocks_event_and_queued_write(self):
        self.start()
        self.entry.options={"enable_mqtt_led":True,"button_led_bindings":{"ep4":{"mode":"factory"}}}
        self.press()
        await asyncio.sleep(.15)
        self.hass.services.async_call.assert_not_awaited()
        self.gw.async_set_button_led.assert_not_awaited()

    async def test_competing_led_controller_is_not_fought_indefinitely(self):
        self.start()  # simulated read stays false despite confirmed true
        await asyncio.sleep(.12)
        for _ in range(6):
            self.listeners["timer"](None)
            await asyncio.sleep(.10)
        self.assertEqual(self.gw.async_set_button_led.await_count,3)
        self.assertEqual(self.instance.stats["conflicts_paused"],1)
        self.hass.services.async_call.assert_not_awaited()
        self.state("light.lamp","off")
        self.listeners["state"](_NS(data={"entity_id":"light.lamp"}))
        await asyncio.sleep(.12)
        self.state("light.lamp","on")
        self.listeners["state"](_NS(data={"entity_id":"light.lamp"}))
        await asyncio.sleep(.12)
        self.assertEqual(self.gw.async_set_button_led.await_count,4)


    async def test_transition_matching_stale_read_rechecks_before_periodic_tick(self):
        # Initial target ON confirmed; OFF event gets a misleading matching
        # zero from the hub while the physical register remains ON.
        self.gw.async_get_button_led.side_effect = [False, False, True]
        self.start()
        await asyncio.sleep(.16)
        self.state("light.lamp", "off")
        self.listeners["state"](_NS(data={"entity_id":"light.lamp"}))
        await asyncio.sleep(.70)
        self.assertEqual([c.args[1] for c in self.gw.async_set_button_led.await_args_list], [True,False])

    async def test_late_explicit_push_after_matching_noop_read_reconciles_by_read(self):
        self.state("light.lamp", "off")
        self.gw.async_get_button_led.side_effect = [False, True]
        self.start()
        await asyncio.sleep(.16)
        self.listeners["terncy_led_push"](_NS(data={"entry_id":"entry1", "gateway_id":"hub-1", "endpoint":"ep4", "on":True}))
        await asyncio.sleep(.16)
        self.gw.async_set_button_led.assert_awaited_once_with("ep4", False)
        self.assertEqual(self.gw.async_get_button_led.await_count, 2)
