"""Limits, bad values, start and reload, privacy: findings of the 0.6.1 review."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    mock_restore_cache,
)

from custom_components.otgateway_thermostat.const import (
    DOMAIN,
    INPUT_WAIT_S,
    MAX_STEP_FAILURES,
)
from custom_components.otgateway_thermostat.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .test_integration import (
    DATA,
    PREFIX,
    SETTINGS,
    STATE,
    _heating_cmds,
    _published,
    _setup,
)

_spec = importlib.util.spec_from_file_location(
    "controller_safety",
    pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "otgateway_thermostat" / "controller.py",
)
c = importlib.util.module_from_spec(_spec)
sys.modules["controller_safety"] = c
_spec.loader.exec_module(c)

CLIMATE = "climate.otgateway_smart_thermostat"
TEMP = {"unit_of_measurement": "°C", "device_class": "temperature"}
# the gateway as this integration leaves it: regulators off, heating paused
PAUSED = {**SETTINGS, "equitherm": {"enabled": False}, "pid": {"enabled": False},
          "heating": {**SETTINGS["heating"], "enabled": False}}
SCHEDULE = {"schedule_enabled": True, "schedule_entity": "schedule.home", "preset_comfort": 21.0, "preset_eco": 17.0}


async def _boot(hass, room="19.5", outdoor="8", options=None, data=DATA, state=STATE, settings=PAUSED, stored=None,
                hass_storage=None):
    """Start the integration with whatever the entities report now; the gateway then answers."""
    if room is not None:
        hass.states.async_set("sensor.room", room, TEMP)
    hass.states.async_set("sensor.outdoor", outdoor, TEMP)
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=options or {}, unique_id=PREFIX)
    if stored is not None:
        key = f"{DOMAIN}.{entry.entry_id}"
        hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": stored}
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(state))
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(settings))
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "online")
    await hass.async_block_till_done()
    return entry


def _state(**heating):
    return {**STATE, "slave": {**STATE["slave"], "heating": {**STATE["slave"]["heating"], **heating}}}


def _issue(hass, entry, key):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


def _inp(now, room=20.0, outdoor=5.0, target=20.0, **kw):
    kw.setdefault("min_flow_temp", 30.0)
    return c.ControlInput(now=now, enabled=True, target=target, room_temp=room, outdoor_temp=outdoor, **kw)


# ---- maximum flow


@pytest.mark.parametrize(("maximum", "boiler_min"), [(45.0, 75), (35.0, 40)])
async def test_maximum_flow_is_never_exceeded(hass: HomeAssistant, mqtt_mock, maximum, boiler_min) -> None:
    entry = await _boot(hass, room="17", outdoor="-5", options={"max_flow_temp": maximum}, state=_state(minTemp=boiler_min))
    for _ in range(3):
        await entry.runtime_data.async_step()
    assert max(cmd["target"] for cmd in _heating_cmds(mqtt_mock)) == maximum
    issue = _issue(hass, entry, "flow_limits")
    assert issue is not None and issue.translation_placeholders == {"min": str(boiler_min), "max": f"{maximum:g}"}

    # a sane value from the boiler clears the warning
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(_state(minTemp=30)))
    await hass.async_block_till_done()
    await entry.runtime_data.async_step()
    assert _issue(hass, entry, "flow_limits") is None


# ---- values that are not numbers


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
async def test_bad_outdoor_value_does_not_break_the_control(hass: HomeAssistant, mqtt_mock, bad) -> None:
    entry = await _boot(hass, room="19.9")
    t = entry.runtime_data
    hass.states.async_set("sensor.outdoor", bad, TEMP)
    await t.async_step()
    assert t.outdoor_temp is None and t._failures == 0
    hass.states.async_set("sensor.outdoor", "8", TEMP)
    await t.async_step()
    assert t.outdoor_temp == 8.0 and t._failures == 0
    assert t.controller.state.outdoor_att == pytest.approx(8.0)


async def test_bad_room_value_is_a_dropout(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass, room="19.9")
    hass.states.async_set("sensor.room", "nan", TEMP)
    await entry.runtime_data.async_step()
    assert entry.runtime_data.room_temp == 19.9


async def test_bad_gateway_values_are_ignored(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass)
    t = entry.runtime_data
    raw = json.dumps(STATE).replace('"minTemp": 40', '"minTemp": NaN').replace('"currentTemp": 46', '"currentTemp": 1e999')
    async_fire_mqtt_message(hass, f"{PREFIX}/state", raw)
    await hass.async_block_till_done()
    await t.async_step()
    assert t.hub.boiler_min_flow is None and t.hub.flow_temp is None
    assert t._flow_limits()[0] == 40.0 and t._failures == 0  # the last good minimum


async def test_service_refuses_a_temperature_that_is_not_a_number(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass)
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_target(float("nan"))
    assert entry.runtime_data.manual_target == 20.0


@pytest.mark.parametrize("params", [
    {"gain": None, "offset": 0.0}, {"gain": 4.0, "offset": None}, {"gain": "4"}, {"gain": 4.0, "low_load_raise": True},
])
async def test_damaged_store_is_ignored(hass: HomeAssistant, mqtt_mock, hass_storage, params) -> None:
    """0.6.1 could write a gain of null: the controller then failed at every step, restart after restart."""
    entry = await _boot(hass, stored={"params": params, "integral": None}, hass_storage=hass_storage)
    t = entry.runtime_data
    assert t.controller.params.gain == pytest.approx(3.4936, abs=1e-3)  # design point
    assert t._failures == 0 and t.output is not None


async def test_repeated_failures_leave_the_boiler_on_the_curve(hass: HomeAssistant, mqtt_mock, caplog) -> None:
    entry = await _boot(hass, room="20.8", outdoor="0")
    t = entry.runtime_data
    await t.async_step()
    assert _heating_cmds(mqtt_mock)[-1]["enabled"] is False
    n = len(_heating_cmds(mqtt_mock))
    with patch.object(t.controller, "step", side_effect=ValueError("boom")):
        for _ in range(MAX_STEP_FAILURES - 1):
            await t.async_step()
        assert len(_heating_cmds(mqtt_mock)) == n
        for _ in range(3):
            await t.async_step()
    assert _heating_cmds(mqtt_mock)[n:] == [{"enabled": True, "target": 55.0}]  # once, not at every step
    assert caplog.text.count("Control step failed") == 1
    await t.async_step()  # works again: its own command goes out although it equals the last one it sent
    assert _heating_cmds(mqtt_mock)[-1]["enabled"] is False and t._failures == 0


async def test_room_and_outdoor_in_fahrenheit(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass, data={**DATA, "outdoor_sensor": "weather.home"})
    hass.states.async_set("sensor.room", "68", {**TEMP, "unit_of_measurement": "°F"})
    hass.states.async_set("weather.home", "sunny", {"temperature": 41, "temperature_unit": "°F"})
    await entry.runtime_data.async_step()
    assert entry.runtime_data.room_temp == 20.0 and entry.runtime_data.outdoor_temp == 5.0


# ---- start, reload and stop


async def test_start_waits_for_the_room_sensor(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """A sensor still unavailable after a restart must not light the burner on the curve alone."""
    entry = await _boot(hass, room="unavailable")
    t = entry.runtime_data
    await t.async_step()
    assert _heating_cmds(mqtt_mock) == [] and t.output is None
    freezer.tick(timedelta(seconds=INPUT_WAIT_S + 1))
    await t.async_step()
    assert t.output.mode == "no_sensor" and _heating_cmds(mqtt_mock)[-1]["enabled"] is True


async def test_off_is_obeyed_while_waiting(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass, room="unavailable")
    await entry.runtime_data.async_set_hvac_mode("off")
    assert _heating_cmds(mqtt_mock)[-1]["enabled"] is False


@pytest.mark.parametrize(("age_min", "expected"), [(5, 19.5), (89, 19.5), (91, None)])
async def test_last_room_reading_survives_a_restart(hass: HomeAssistant, mqtt_mock, hass_storage, age_min, expected) -> None:
    hass.states.async_set("schedule.home", "off")
    seen = (dt_util.utcnow() - timedelta(minutes=age_min)).isoformat()
    entry = await _boot(hass, room="unavailable", options=SCHEDULE, stored={"room": {"temp": 19.5, "seen": seen}},
                        hass_storage=hass_storage)
    assert entry.runtime_data.room_temp == expected
    if expected is not None:  # eco 17 °C, room at 19.5: the burner stays off
        assert _heating_cmds(mqtt_mock)[-1]["enabled"] is False


async def test_room_reading_is_stored_when_stopping(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    entry = await _boot(hass, room="19.5")
    await entry.runtime_data.async_flush()
    room = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["room"]
    assert room["temp"] == 19.5 and dt_util.parse_datetime(room["seen"]) is not None


@pytest.mark.parametrize(("age_min", "setpoint"), [(5, 41.0), (179, 41.0), (181, 50.0)])
async def test_last_outdoor_reading_survives_a_restart(
    hass: HomeAssistant, mqtt_mock, hass_storage, freezer, age_min, setpoint
) -> None:
    """The outdoor sensor comes back after the first command, which must not ask for hot water in mild weather."""
    seen = (dt_util.utcnow() - timedelta(minutes=age_min)).isoformat()
    stored = {"params": {"gain": 4.5}, "integral": 0.0, "outdoor": {"temp": 14.2, "seen": seen}}
    entry = await _boot(hass, room="19.8", outdoor="unavailable", options={"max_flow_temp": 50.0}, stored=stored,
                        hass_storage=hass_storage)
    t = entry.runtime_data
    assert _heating_cmds(mqtt_mock)[-1]["target"] == setpoint
    # it is not a live reading: nothing is learned from it
    assert t.outdoor_temp is None and t.controller.state.learning == "no_outdoor"
    # and its time is not renewed: another restart does not make it younger
    await t.async_flush()
    kept = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["outdoor"]
    assert kept == ({"temp": 14.2, "seen": seen} if age_min < 180 else None)
    # the sensor is back
    hass.states.async_set("sensor.outdoor", "13", TEMP)
    await t.async_step()
    assert t.outdoor_temp == 13.0 and t.controller.state.last_outdoor == 13.0


@pytest.mark.parametrize("bad", [None, 12, {}, {"temp": None, "seen": "x"}, {"temp": 5.0, "seen": "2026-12-29T10:00:00"}])
async def test_damaged_outdoor_reading_is_ignored(hass: HomeAssistant, mqtt_mock, hass_storage, bad) -> None:
    entry = await _boot(hass, outdoor="unavailable", stored={"outdoor": bad}, hass_storage=hass_storage)
    assert entry.runtime_data.controller.state.last_outdoor is None and entry.runtime_data.output is not None


async def test_stored_outdoor_reading_needs_an_outdoor_sensor(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    """Without a sensor nothing would ever replace it."""
    data = {k: v for k, v in DATA.items() if k != "outdoor_sensor"}
    stored = {"outdoor": {"temp": 14.2, "seen": dt_util.utcnow().isoformat()}}
    entry = await _boot(hass, data=data, stored=stored, hass_storage=hass_storage)
    assert entry.runtime_data.controller.state.last_outdoor is None


async def test_start_waits_for_the_schedule_then_holds_eco(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """Without its schedule the thermostat used the manual temperature (21 °C here) with no warning."""
    mock_restore_cache(hass, [State(CLIMATE, "auto", {"manual_target": 21.0})])
    entry = await _boot(hass, room="19.5", options=SCHEDULE)
    t = entry.runtime_data
    assert _heating_cmds(mqtt_mock) == [] and _issue(hass, entry, "schedule_missing") is None
    freezer.tick(timedelta(seconds=INPUT_WAIT_S + 1))
    await t.async_step()
    assert t.target == 17.0 and _heating_cmds(mqtt_mock)[-1]["enabled"] is False
    assert _issue(hass, entry, "schedule_missing") is not None
    hass.states.async_set("schedule.home", "on")
    await t.async_step()
    assert t.target == 21.0 and _issue(hass, entry, "schedule_missing") is None


async def test_short_schedule_dropout_keeps_the_period(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    hass.states.async_set("schedule.home", "on")
    entry = await _boot(hass, options=SCHEDULE)
    t = entry.runtime_data
    freezer.tick(timedelta(hours=1))
    await t.async_step()
    hass.states.async_set("schedule.home", "unavailable")
    await t.async_step()
    assert t.target == 21.0
    freezer.tick(timedelta(seconds=INPUT_WAIT_S + 1))
    await t.async_step()
    assert t.target == 17.0


async def test_saving_options_does_not_light_the_burner(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass, room="22", outdoor="5")
    assert _heating_cmds(mqtt_mock)[-1]["enabled"] is False
    n = len(_heating_cmds(mqtt_mock))
    hass.config_entries.async_update_entry(entry, options={"kp": 5.0})
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE))
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(PAUSED))
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "online")
    await hass.async_block_till_done()
    assert entry.runtime_data.cfg.kp == 5.0
    assert all(cmd["enabled"] is False for cmd in _heating_cmds(mqtt_mock)[n:])


async def test_nothing_is_sent_after_the_stop_command(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass, room="22", outdoor="5")
    t = entry.runtime_data
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    fallback = _heating_cmds(mqtt_mock)[-1]
    assert fallback["enabled"] is True
    n = len(_heating_cmds(mqtt_mock))
    t.hub.forget_sent()
    await t.async_step()
    assert len(_heating_cmds(mqtt_mock)) == n


async def test_setup_is_retried_when_mqtt_is_not_ready(hass: HomeAssistant, mqtt_mock) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    entry.add_to_hass(hass)
    with patch("custom_components.otgateway_thermostat.mqtt.async_wait_for_mqtt_client", return_value=False):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert await hass.config_entries.async_unload(entry.entry_id)


# ---- emitters


async def _choose_emitter(hass, emitter):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.otgateway_thermostat.config_flow._probe_gateway", return_value=True):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"prefix": PREFIX, "indoor_sensor": "sensor.room", "outdoor_sensor": "sensor.outdoor", "emitter": emitter},
        )


@pytest.mark.parametrize(("emitter", "design", "maximum"), [("radiators", 55.0, 65.0), ("underfloor", 35.0, 45.0)])
async def test_setup_proposes_values_for_the_emitter(hass: HomeAssistant, mqtt_mock, emitter, design, maximum) -> None:
    result = await _choose_emitter(hass, emitter)
    defaults = {k.schema: k.default() for k in result["data_schema"].schema}
    assert defaults == {"design_outdoor_temp": 0.0, "design_flow_temp": design, "max_flow_temp": maximum}


async def test_new_underfloor_stays_cool(hass: HomeAssistant, mqtt_mock) -> None:
    data = {**DATA, "emitter": "underfloor", "design_flow_temp": 35.0}
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=PREFIX, minor_version=2)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.runtime_data.cfg.max_flow_temp == 45.0 and entry.runtime_data.cfg.max_boost == 5.0


@pytest.mark.parametrize(("emitter", "options", "expected"), [
    ("underfloor", {}, {"max_flow_temp": 65.0, "max_boost": 20.0}),
    ("underfloor", {"max_flow_temp": 40.0}, {"max_flow_temp": 40.0, "max_boost": 20.0}),
    ("radiators", {}, {}),
])
async def test_existing_installations_keep_their_values(hass: HomeAssistant, mqtt_mock, emitter, options, expected) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={**DATA, "emitter": emitter}, options=options, unique_id=PREFIX)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert dict(entry.options) == expected and entry.minor_version == 2


async def test_changing_the_emitter_proposes_its_values_once(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "control"})
    user = {k.schema: k.description["suggested_value"] for k in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**user, "emitter": "underfloor"})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "emitter_changed"}
    shown = {k.schema: k.description["suggested_value"] for k in result["data_schema"].schema}
    assert (shown["design_flow_temp"], shown["max_flow_temp"], shown["max_boost"]) == (35.0, 45.0, 5.0)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**shown, "max_flow_temp": 40.0})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.cfg.max_flow_temp == 40.0


@pytest.mark.parametrize("prefix", ["+", "home/#", "/"])
async def test_prefix_with_wildcards_is_refused(hass: HomeAssistant, mqtt_mock, prefix) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"prefix": prefix, "indoor_sensor": "sensor.room", "outdoor_sensor": "sensor.outdoor", "emitter": "radiators"},
    )
    assert result["errors"] == {"prefix": "invalid_prefix"}


# ---- user interface, gateway traffic, privacy


async def test_mode_change_drops_the_preset_of_an_override(hass: HomeAssistant, mqtt_mock) -> None:
    hass.states.async_set("schedule.home", "on")
    entry = await _boot(hass, options=SCHEDULE)
    t = entry.runtime_data
    await t.async_set_preset("eco")
    assert t.preset == "eco" and t.target == 17.0
    await t.async_set_hvac_mode("heat")
    assert t.preset is None
    await t.async_set_preset("sleep")
    await t.async_set_hvac_mode("off")
    assert t.preset == "sleep"  # still the manual temperature of heat mode
    await t.async_set_hvac_mode("auto")
    assert t.preset is None and t.target == 21.0


async def test_gateway_regulators_are_disabled_in_one_message(hass: HomeAssistant, mqtt_mock) -> None:
    await _setup(hass, mqtt_mock)
    sent = _published(mqtt_mock, f"{PREFIX}/settings/set")
    assert len(sent) == 1
    assert sent[0]["equitherm"] == {"enabled": False} and sent[0]["pid"] == {"enabled": False}
    assert sent[0]["heating"]["turbo"] is False and sent[0]["heating"]["enabled"] is True


async def test_gateway_messages_update_only_what_follows_them(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    calls: list[str] = []
    t.add_listener(lambda: calls.append("step"))
    t.add_listener(lambda: calls.append("live"), live=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/sensors/heating_temp", json.dumps({"value": 40}))
    await hass.async_block_till_done()
    assert calls == []
    async_fire_mqtt_message(hass, f"{PREFIX}/sensors/modulation_level", json.dumps({"value": 50}))
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE))
    await hass.async_block_till_done()
    assert calls == ["live", "live"]
    assert float(hass.states.get("sensor.otgateway_smart_thermostat_estimated_boiler_power").state) == 11.25
    await t.async_step()
    assert calls == ["live", "live", "step", "live"]


async def test_diagnostics_hide_people_and_credentials(hass: HomeAssistant, mqtt_mock) -> None:
    hass.states.async_set("person.mario", "not_home", {"latitude": 45.1, "longitude": 9.6})
    entry = await _boot(
        hass, options={"presence_enabled": True, "persons": ["person.mario"], "away_delay_min": 0},
        settings={**PAUSED, "mqtt": {"user": "carol", "password": "pw1", "server": "10.0.0.2", "port": 1883},
                  "portal": {"login": "root", "authKey": "pw2"}, "wifiSSID": "home-net"},
    )
    entry.runtime_data._read_presence()
    data = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(data, default=str)
    for private in ("mario", "carol", "pw1", "pw2", "10.0.0.2", "root", "home-net", '"away"'):
        assert private not in text
    presence = data["runtime"]["presence"]
    assert presence["anyone_home"] == presence["empty_since"] == "**REDACTED**"
    # what a bug report needs is still there
    assert data["runtime"]["gateway_settings"]["mqtt"]["port"] == 1883
    assert data["runtime"]["gateway_settings"]["heating"] == PAUSED["heating"]
    assert data["runtime"]["config"]["min_flow_temp"] and data["entry_data"]["indoor_sensor"] == "sensor.room"


async def test_nothing_is_learned_while_the_boiler_is_out(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _boot(hass)
    t = entry.runtime_data
    assert t.hub.heat_available
    for state in ({**STATE["slave"], "connected": False}, {**STATE["slave"], "fault": {"active": True, "code": 4}}):
        async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps({**STATE, "slave": state}))
        await hass.async_block_till_done()
        await t.async_step()
        assert not t.hub.heat_available and t.controller.state.learning.value == "boiler_unavailable"
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE))
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "offline")
    await hass.async_block_till_done()
    assert not t.hub.heat_available
    # firmware that does not report the connection
    t.hub.online, t.hub.state = True, {"slave": {}}
    assert t.hub.heat_available


# ---- controller


def test_integral_holds_during_a_boiler_outage() -> None:
    def outage(**kw):
        h = c.HeatingController(c.ControllerConfig())
        for i in range(960):
            h.step(_inp(i * 30.0, room=20.0 - 0.8 * i / 960, flame=False, **kw))
        return h.state.integral

    assert outage() > 2.0
    assert outage(heat_available=False, fault=True) == 0.0


def test_slow_relight_after_a_pause_is_not_cycling() -> None:
    """The controller paused the burner; the flame of the run before must not make a slow relight a stop."""
    h = c.HeatingController(c.ControllerConfig(design_flow_temp=60.0))
    t = 0.0

    def go(minutes, room, flame, flow):
        nonlocal t
        for _ in range(int(minutes * 2)):
            h.step(_inp(t, room=room, outdoor=0.0, flame=flame, flow_temp=flow))
            t += 30.0

    go(30, 20.0, True, 58)
    for _ in range(6):
        go(13, 20.05, True, 58)
        go(11, 20.45, False, 48)
        go(6, 20.05, False, 46)
        assert not h.state.modulating_stops
    assert h.params.low_load_threshold == 0.0


def test_boost_does_not_limit_the_room_correction() -> None:
    def requested(room, integral=0.0, **cfg):
        h = c.HeatingController(c.ControllerConfig(learning_enabled=False, **cfg))
        h.state.integral = integral
        for i in range(60):
            out = h.step(_inp(i * 30.0, room=room))
        return out.requested_flow - out.curve_flow

    # no boost: the room still counts
    assert 1.5 < requested(19.5, max_boost=0.0) < 3.0
    # a small boost does not cap P + I ...
    assert requested(19.5, integral=11.0, max_boost=10.0) == pytest.approx(13.0, abs=0.5)
    # ... which has its own limit, and the boost still acts when P + I is small
    assert requested(16.0, integral=12.0, max_boost=5.0) == 20.0
    assert requested(19.3, max_boost=10.0) == pytest.approx(10.0)


def test_integral_still_frozen_at_full_boost() -> None:
    h = c.HeatingController(c.ControllerConfig(max_boost=10.0))
    for i in range(120):
        h.step(_inp(i * 30.0, room=19.2))
    assert h.state.integral == 0.0
