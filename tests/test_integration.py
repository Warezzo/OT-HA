"""Integration tests with a mocked MQTT broker."""

from __future__ import annotations

import json
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_mqtt_message

from custom_components.otgateway_thermostat.const import DOMAIN

PREFIX = "otgateway_abc123"
STATE = {
    "slave": {
        "connected": True, "flame": True,
        "modulation": {"min": 0, "max": 100}, "power": {"min": 0, "max": 20},
        "heating": {"active": True, "minTemp": 40, "maxTemp": 80},
        "dhw": {"active": False, "minTemp": 37, "maxTemp": 60},
        "fault": {"active": False, "code": 0},
    },
    "master": {"heating": {"enabled": True, "currentTemp": 46, "returnTemp": 43, "setpointTemp": 43,
                           "outdoorTemp": 0, "indoorTemp": 0}},
}
SETTINGS = {
    "heating": {"enabled": True, "turbo": False, "target": 43, "minTemp": 20, "maxTemp": 80},
    "equitherm": {"enabled": True}, "pid": {"enabled": True},
}

DATA = {
    "prefix": PREFIX,
    "indoor_sensor": "sensor.room",
    "outdoor_sensor": "sensor.outdoor",
    "emitter": "radiators",
    "design_outdoor_temp": 0.0,
    "design_flow_temp": 55.0,
}


def _published(mqtt_mock, topic):
    return [json.loads(call.args[1]) for call in mqtt_mock.async_publish.call_args_list if call.args[0] == topic]


async def _setup(hass: HomeAssistant, mqtt_mock, room="19.5", outdoor="14"):
    hass.states.async_set("sensor.room", room, {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", outdoor, {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE), retain=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(SETTINGS), retain=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/sensors/modulation_level", json.dumps({"value": 0, "connected": True}))
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "online")
    await hass.async_block_till_done()
    return entry


async def test_setup_takes_control_and_sends_setpoint(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    await entry.runtime_data.async_step()
    await hass.async_block_till_done()

    sent = _published(mqtt_mock, f"{PREFIX}/settings/set")
    assert any(p.get("equitherm", {}).get("enabled") is False and p.get("pid", {}).get("enabled") is False for p in sent)
    heating_cmds = [p["heating"] for p in sent if "target" in p.get("heating", {})]
    assert heating_cmds
    assert heating_cmds[-1]["target"] >= 40  # never below the boiler minimum

    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state is not None
    assert state.state == "heat"
    assert state.attributes["current_temperature"] == 19.5
    assert state.attributes["control_mode"] in ("warm_up", "low_load_on", "low_load_off", "modulating", "satisfied")

    power = hass.states.get("sensor.otgateway_smart_thermostat_estimated_boiler_power")
    assert power is not None and float(power.state) == 2.5  # min power with flame at 0 %


async def test_turn_off_disables_heating(hass: HomeAssistant, mqtt_mock) -> None:
    await _setup(hass, mqtt_mock)
    await hass.services.async_call("climate", "set_hvac_mode",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "hvac_mode": "off"},
                                   blocking=True)
    await hass.async_block_till_done()
    sent = [p["heating"] for p in _published(mqtt_mock, f"{PREFIX}/settings/set") if "enabled" in p.get("heating", {})]
    assert sent[-1]["enabled"] is False


async def test_no_duplicate_writes(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock, outdoor="0")
    t = entry.runtime_data
    await t.async_step()
    n1 = len(_published(mqtt_mock, f"{PREFIX}/settings/set"))
    # gateway confirms what we sent
    sent = _published(mqtt_mock, f"{PREFIX}/settings/set")[-1]["heating"]
    settings = {**SETTINGS, "equitherm": {"enabled": False}, "pid": {"enabled": False},
                "heating": {**SETTINGS["heating"], **sent}}
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(settings), retain=True)
    await hass.async_block_till_done()
    for _ in range(5):
        await t.async_step()
    assert len(_published(mqtt_mock, f"{PREFIX}/settings/set")) == n1


async def test_config_flow(hass: HomeAssistant, mqtt_mock) -> None:
    hass.states.async_set("sensor.room", "20", {"unit_of_measurement": "°C", "device_class": "temperature"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    with patch("custom_components.otgateway_thermostat.config_flow._probe_gateway", return_value=False):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {**DATA, "prefix": "wrong"})
    assert result["errors"] == {"prefix": "no_gateway"}

    with patch("custom_components.otgateway_thermostat.config_flow._probe_gateway", return_value=True), \
         patch("custom_components.otgateway_thermostat.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], DATA)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["prefix"] == PREFIX


async def test_options_flow(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    user = {
        "outdoor_sensor": "sensor.outdoor", "emitter": "radiators", "design_outdoor_temp": 0, "design_flow_temp": 58, "min_flow_temp": 0,
        "max_flow_temp": 65, "low_load_enabled": True, "cycle_period_min": 45, "min_on_time_min": 12,
        "min_off_time_min": 10, "learning_enabled": True, "kp": 4, "integral_time_min": 120, "max_boost": 20, "prediction_horizon_min": 0,
        "modulation_sensor": "modulation_level", "boiler_min_kw": 2.5, "boiler_max_kw": 20,
        "preset_comfort": 21, "preset_eco": 19, "preset_sleep": 18, "preset_away": 16,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(entry.entry_id).runtime_data.cfg.design_flow_temp == 58
