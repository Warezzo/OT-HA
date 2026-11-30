"""Integration tests with a mocked MQTT broker."""

from __future__ import annotations

import json
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
)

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


async def test_options_menu_sections(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "control"})
    assert result["type"] is FlowResultType.FORM
    user = {
        "outdoor_sensor": "sensor.outdoor", "emitter": "radiators", "design_outdoor_temp": 0, "design_flow_temp": 58,
        "min_flow_temp": 0, "max_flow_temp": 65, "low_load_enabled": True, "cycle_period_min": 45,
        "min_on_time_min": 12, "min_off_time_min": 10, "kp": 4,
        "integral_time_min": 120, "max_boost": 20, "prediction_horizon_min": 0,
        "modulation_sensor": "modulation_level", "boiler_min_kw": 2.5, "boiler_max_kw": 20,
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], user)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(entry.entry_id).runtime_data.cfg.design_flow_temp == 58


async def test_schedule_requires_entity(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "schedule"})
    base = {"override_until_next_event": True, "override_hours": 4, "preheat_enabled": True,
            "preheat_max_lead_min": 180, "preheat_margin_min": 10, "default_heat_rate": 1.0}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**base, "schedule_enabled": True})
    assert result["errors"] == {"schedule_entity": "schedule_entity_required"}


async def _setup_with(hass, mqtt_mock, options, room="19.0"):
    hass.states.async_set("sensor.room", room, {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", "8", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options=options, unique_id=PREFIX)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE), retain=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(SETTINGS), retain=True)
    await hass.async_block_till_done()
    return entry


async def test_schedule_auto_mode_and_override(hass: HomeAssistant, mqtt_mock) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    nxt = dt_util.utcnow() + timedelta(hours=2)
    hass.states.async_set("schedule.home", "off", {"next_event": nxt.isoformat()})
    entry = await _setup_with(hass, mqtt_mock, {
        "schedule_enabled": True, "schedule_entity": "schedule.home",
        "preset_comfort": 21.0, "preset_eco": 18.0,
    })
    t = entry.runtime_data
    await t.async_step()
    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state.state == "auto"
    assert "auto" in state.attributes["hvac_modes"]
    assert state.attributes["temperature"] == 18.0
    assert state.attributes["target_reason"] == "schedule_eco"

    hass.states.async_set("schedule.home", "on", {"next_event": nxt.isoformat()})
    await hass.async_block_till_done()
    await t.async_step()
    assert hass.states.get("climate.otgateway_smart_thermostat").attributes["temperature"] == 21.0

    await hass.services.async_call("climate", "set_temperature",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "temperature": 22.5},
                                   blocking=True)
    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state.attributes["target_reason"] == "override"
    assert state.attributes["temperature"] == 22.5
    assert dt_util.parse_datetime(state.attributes["override_until"]) == nxt.replace(microsecond=nxt.microsecond)
    reason = hass.states.get("sensor.otgateway_smart_thermostat_target_reason")
    assert reason.state == "override"


async def test_preheat_starts_before_schedule(hass: HomeAssistant, mqtt_mock) -> None:
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    # room 18, comfort 21, default rate 1 °C/h -> 3 h + 10 min margin; event in 2 h -> pre-heat now
    hass.states.async_set("schedule.home", "off", {"next_event": (dt_util.utcnow() + timedelta(hours=2)).isoformat()})
    entry = await _setup_with(hass, mqtt_mock, {
        "schedule_enabled": True, "schedule_entity": "schedule.home", "preheat_enabled": True,
        "preheat_max_lead_min": 240, "preset_comfort": 21.0, "preset_eco": 18.0,
    }, room="18.0")
    await entry.runtime_data.async_step()
    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state.attributes["target_reason"] == "preheat"
    assert state.attributes["temperature"] == 21.0
    assert hass.states.get("sensor.otgateway_smart_thermostat_next_pre_heat_start") is not None


async def test_presence_away_and_arrival(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    from datetime import timedelta

    hass.config.latitude, hass.config.longitude = 41.73, 12.28
    hass.states.async_set("zone.home", "0", {"latitude": 41.73, "longitude": 12.28, "radius": 100})
    hass.states.async_set("person.carlo", "not_home", {"latitude": 41.90, "longitude": 12.50})
    entry = await _setup_with(hass, mqtt_mock, {
        "presence_enabled": True, "persons": ["person.carlo"], "away_delay_min": 15,
        "arrival_enabled": True, "arrival_max_distance_km": 40, "arrival_min_speed_kmh": 10,
        "preset_away": 16.0,
    }, room="19.5")
    t = entry.runtime_data
    await t.async_set_hvac_mode("auto")
    assert t.reason == "manual"  # nobody home but the delay is not over yet

    freezer.tick(timedelta(minutes=20))
    hass.states.async_set("person.carlo", "not_home", {"latitude": 41.90, "longitude": 12.50, "gps_accuracy": 5})
    await hass.async_block_till_done()
    await t.async_step()
    assert t.reason == "away" and t.target == 16.0

    # heading home at ~50 km/h
    lat, lon = 41.90, 12.50
    for _ in range(6):
        freezer.tick(timedelta(minutes=1))
        lat -= 0.0065
        lon -= 0.0082
        hass.states.async_set("person.carlo", "not_home", {"latitude": lat, "longitude": lon})
        await hass.async_block_till_done()
    await t.async_step()
    assert t.presence.eta_min is not None
    assert t.reason == "arriving" and t.target == 20.0

    hass.states.async_set("person.carlo", "home", {"latitude": 41.73, "longitude": 12.28})
    await hass.async_block_till_done()
    await t.async_step()
    assert t.reason == "manual"

    # auto with presence only (no schedule): a change is the new manual target, not an override
    await hass.services.async_call("climate", "set_temperature",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "temperature": 21.0},
                                   blocking=True)
    assert t.manual_target == 21.0 and t.override is None and t.target == 21.0


async def test_learning_status_page_and_resets(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    await t.async_step()
    t.controller.params.gain = 7.0
    t.heat_model.record(0.8, 8.0)

    sensor = hass.states.get("sensor.otgateway_smart_thermostat_curve_learning")
    assert sensor is not None
    assert "confidence" in sensor.attributes and "curve_at_20" in sensor.attributes
    assert hass.states.get("sensor.otgateway_smart_thermostat_curve_learning_confidence") is not None

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"][0] == "learning"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "learning"})
    assert result["type"] is FlowResultType.FORM
    ph = result["description_placeholders"]
    assert ph["gain"] == "7.00" and "0.80" in ph["rates"] and "°C →" in ph["curve"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"learning_enabled": True, "reset_curve": True, "reset_heat_up": False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "reset_curve" not in result["data"]
    await hass.async_block_till_done()
    t = hass.config_entries.async_get_entry(entry.entry_id).runtime_data
    assert t.controller.params.gain != 7.0  # curve reset to the design point
    assert t.heat_model.episodes == 1  # heat-up model kept


async def test_remove_entry_deletes_learned_data(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    entry = await _setup(hass, mqtt_mock)
    await entry.runtime_data.async_step()
    await entry.runtime_data._async_save(force=True)
    key = f"{DOMAIN}.{entry.entry_id}"
    assert key in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_floor_never_below_boiler_minimum_when_unknown(hass: HomeAssistant, mqtt_mock) -> None:
    """Gateway rebooted: boiler min (ID 49) reads 0, gateway setting is 20 °C -> floor stays 40 °C."""
    hass.states.async_set("sensor.room", "20.9", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", "16", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    state = json.loads(json.dumps(STATE))
    state["slave"]["heating"]["minTemp"] = 0
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(state), retain=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(SETTINGS), retain=True)
    await hass.async_block_till_done()
    t = entry.runtime_data
    assert t._flow_limits()[0] == 40.0
    for _ in range(3):
        await t.async_step()
    targets = [p["heating"]["target"] for p in _published(mqtt_mock, f"{PREFIX}/settings/set") if "target" in p.get("heating", {})]
    assert targets and min(targets) >= 40
