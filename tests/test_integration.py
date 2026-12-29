"""Integration tests with a mocked MQTT broker."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
)

from custom_components.otgateway_thermostat.climate import OTGClimate
from custom_components.otgateway_thermostat.const import (
    DOMAIN,
    FEEDBACK_RESEND_S,
    ROOM_SENSOR_STALE_S,
    default_value,
)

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


def _heating_cmds(mqtt_mock):
    return [p["heating"] for p in _published(mqtt_mock, f"{PREFIX}/settings/set") if "heating" in p]


def _hub_settings_are(hass, settings) -> bool:
    """What the hub holds now (a dropped MQTT message would leave the old settings)."""
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    return entry.runtime_data.hub.settings == settings


async def _confirm_sent(hass, mqtt_mock):
    """The gateway reports back what we sent last (regulators off)."""
    sent = _published(mqtt_mock, f"{PREFIX}/settings/set")[-1]["heating"]
    settings = {**SETTINGS, "equitherm": {"enabled": False}, "pid": {"enabled": False},
                "heating": {**SETTINGS["heating"], **sent}}
    # A broker delivers live updates to existing subscribers with retain=0 (Home Assistant
    # drops a second retained message on a topic it is already subscribed to).
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(settings))
    await hass.async_block_till_done()
    assert _hub_settings_are(hass, settings)
    return settings


async def test_setup_takes_control_and_sends_setpoint(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    await entry.runtime_data.async_step()
    await hass.async_block_till_done()

    sent = _published(mqtt_mock, f"{PREFIX}/settings/set")
    assert any(p.get("equitherm", {}).get("enabled") is False and p.get("pid", {}).get("enabled") is False for p in sent)
    heating_cmds = [p["heating"] for p in sent if "target" in p.get("heating", {})]
    # room 19.5 for a 20.0 target, 14 °C outdoor: curve 33.9 °C + warm-up boost 16 °C
    assert heating_cmds[-1]["enabled"] is True
    assert heating_cmds[-1]["target"] == 50.0

    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state is not None
    assert state.state == "heat"
    assert state.attributes["current_temperature"] == 19.5
    assert state.attributes["control_mode"] == "warm_up"
    assert state.attributes["warm_up_boost"] == 16.0

    # the gateway reports power min 0 (unknown): the configured 2.5 kW minimum is used, flame at 0 %
    power = hass.states.get("sensor.otgateway_smart_thermostat_estimated_boiler_power")
    assert power is not None and float(power.state) == 2.5


async def test_climate_names_work_on_every_home_assistant(hass: HomeAssistant, mqtt_mock, caplog) -> None:
    """Home Assistant 2026.11 renamed some climate fields: no deprecation warning, same values under both names."""
    # Home Assistant checks the names when a class is defined, also those inherited: repeat the
    # check made at import. Versions before 2026.11 have no check, the weekly CI run has it.
    type("Subclass", (OTGClimate,), {"__module__": OTGClimate.__module__})
    assert "deprecated" not in caplog.text

    entry = await _setup(hass, mqtt_mock)
    entity = OTGClimate(entry.runtime_data)
    assert entity._attr_native_temperature_unit == entity._attr_temperature_unit == "°C"
    assert entity.native_current_temperature == entity.current_temperature == 19.5
    assert entity.native_target_temperature == entity.target_temperature == 20.0

    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state.attributes["current_temperature"] == 19.5
    assert state.attributes["temperature"] == 20.0
    assert "deprecated" not in caplog.text


async def test_turn_off_disables_heating(hass: HomeAssistant, mqtt_mock) -> None:
    await _setup(hass, mqtt_mock)
    await hass.services.async_call("climate", "set_hvac_mode",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "hvac_mode": "off"},
                                   blocking=True)
    await hass.async_block_till_done()
    sent = [p["heating"] for p in _published(mqtt_mock, f"{PREFIX}/settings/set") if "enabled" in p.get("heating", {})]
    assert sent[-1]["enabled"] is False


async def test_no_duplicate_writes(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    entry = await _setup(hass, mqtt_mock, outdoor="0")
    t = entry.runtime_data
    await t.async_step()
    n1 = len(_published(mqtt_mock, f"{PREFIX}/settings/set"))
    await _confirm_sent(hass, mqtt_mock)
    assert not t.hub.regulators_enabled  # the confirmation really reached the hub
    for _ in range(5):
        await t.async_step()
    # past the feedback re-send interval too: nothing differs, so nothing is re-sent
    freezer.tick(timedelta(seconds=FEEDBACK_RESEND_S + 10))
    await t.async_step()
    assert len(_published(mqtt_mock, f"{PREFIX}/settings/set")) == n1


async def test_config_flow(hass: HomeAssistant, mqtt_mock) -> None:
    hass.states.async_set("sensor.room", "20", {"unit_of_measurement": "°C", "device_class": "temperature"})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    user = {k: DATA[k] for k in ("prefix", "indoor_sensor", "outdoor_sensor", "emitter")}
    curve = {"design_outdoor_temp": 0.0, "design_flow_temp": 55.0, "max_flow_temp": 60.0}

    with patch("custom_components.otgateway_thermostat.config_flow._probe_gateway", return_value=False):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {**user, "prefix": "wrong"})
    assert result["errors"] == {"prefix": "no_gateway"}

    with patch("custom_components.otgateway_thermostat.config_flow._probe_gateway", return_value=True), \
         patch("custom_components.otgateway_thermostat.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user)
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "curve"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], curve)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {**user, **curve}
    assert result["result"].minor_version == 2


async def test_forms_give_the_tags_of_the_field_help(hass: HomeAssistant, mqtt_mock) -> None:
    """The translations hold only the texts of the "❓" help: a form without the tags would show {help}."""
    await _setup(hass, mqtt_mock)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.otgateway_thermostat.config_flow._probe_gateway", return_value=True):
        curve = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {**{k: DATA[k] for k in ("indoor_sensor", "outdoor_sensor", "emitter")}, "prefix": "other"}
        )
    assert curve["step_id"] == "curve"

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    options = await hass.config_entries.options.async_init(entry.entry_id)
    control = await hass.config_entries.options.async_configure(options["flow_id"], {"next_step_id": "control"})
    values = {key.schema: default_value(key.schema, "underfloor") for key in control["data_schema"].schema}
    changed = await hass.config_entries.options.async_configure(
        options["flow_id"], {**values, "outdoor_sensor": "sensor.outdoor", "emitter": "underfloor"}
    )
    assert changed["errors"] == {"base": "emitter_changed"}

    for language in ("en", "it"):
        for flow_type, step in (("config", flow), ("config", curve), ("options", control), ("options", changed)):
            texts = await async_get_translations(hass, language, flow_type, {DOMAIN})
            prefix = f"component.{DOMAIN}.{flow_type}.step.{step['step_id']}.data_description."
            fields = [key.schema for key in step["data_schema"].schema]
            helped = 0
            for field in fields:
                text = texts.get(prefix + field, "").format(**step["description_placeholders"])
                helped += "<details><summary>" in text
                assert text.count("<details>") == text.count("</summary>") == text.count("</details>"), (field, text)
            assert helped == (len(fields) if flow_type == "config" else 5)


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
    start = dt_util.parse_datetime(state.attributes["preheat_start"])
    assert start is not None and start <= dt_util.utcnow()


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


@pytest.mark.parametrize(("integral", "expected"), [(11.8, "upper limit"), (-11.8, "lower limit"), (3.0, None)])
async def test_integral_warning_says_which_way(hass: HomeAssistant, mqtt_mock, integral: float, expected) -> None:
    entry = await _setup(hass, mqtt_mock)
    entry.runtime_data.controller.state.integral = integral
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "learning"})
    warning = result["description_placeholders"]["integral_warning"]
    assert (expected in warning) if expected else warning == ""


async def test_reset_boiler_adaptation_is_an_action_not_an_option(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    t.controller.params.low_load_threshold = 9.0
    t.controller.params.gain = 7.0
    await t._async_save(force=True)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "learning"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"learning_enabled": True, "reset_boiler": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "reset_boiler" not in result["data"]
    await hass.async_block_till_done()
    t = hass.config_entries.async_get_entry(entry.entry_id).runtime_data
    assert t.controller.params.low_load_threshold == 0.0
    assert t.controller.params.gain == 7.0  # the curve is kept

    # learned again, then a reload: no second reset
    t.controller.params.low_load_threshold = 4.0
    await t._async_save(force=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.async_get_entry(entry.entry_id).runtime_data.controller.params.low_load_threshold == 4.0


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


# ---- safety paths and gateway feedback


async def test_ha_stop_leaves_boiler_on_the_curve(hass: HomeAssistant, mqtt_mock) -> None:
    """Without Home Assistant the boiler must keep heating on the plain curve (no boost, no cycling)."""
    entry = await _setup(hass, mqtt_mock, outdoor="0")
    t = entry.runtime_data
    await t.async_step()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    # design point: 55 °C at 0 °C outdoor for a 20 °C room
    assert _heating_cmds(mqtt_mock)[-1] == {"enabled": True, "target": 55.0}


async def test_unload_leaves_boiler_on_the_curve(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock, outdoor="0")
    await entry.runtime_data.async_step()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _heating_cmds(mqtt_mock)[-1] == {"enabled": True, "target": 55.0}


async def test_stop_in_off_mode_keeps_heating_off(hass: HomeAssistant, mqtt_mock) -> None:
    await _setup(hass, mqtt_mock, outdoor="0")
    await hass.services.async_call("climate", "set_hvac_mode",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "hvac_mode": "off"},
                                   blocking=True)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert _heating_cmds(mqtt_mock)[-1]["enabled"] is False


async def test_gateway_back_online_gets_the_command_again(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    await entry.runtime_data.async_step()
    await _confirm_sent(hass, mqtt_mock)
    before = _heating_cmds(mqtt_mock)
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "offline")
    await hass.async_block_till_done()
    assert _heating_cmds(mqtt_mock) == before
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "online")
    await hass.async_block_till_done()
    after = _heating_cmds(mqtt_mock)
    assert len(after) == len(before) + 1
    assert after[-1]["target"] == before[-1]["target"]


async def test_gateway_drift_is_corrected_but_rate_limited(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """Target changed from the gateway web page: re-sent, but not more often than every FEEDBACK_RESEND_S."""
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    await t.async_step()
    settings = await _confirm_sent(hass, mqtt_mock)
    sent = t.output.flow_setpoint
    settings["heating"]["target"] = sent + 7
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(settings))
    await hass.async_block_till_done()
    n = len(_heating_cmds(mqtt_mock))

    freezer.tick(timedelta(seconds=FEEDBACK_RESEND_S - 30))
    await t.async_step()
    assert len(_heating_cmds(mqtt_mock)) == n

    freezer.tick(timedelta(seconds=40))
    await t.async_step()
    cmds = _heating_cmds(mqtt_mock)
    assert len(cmds) == n + 1
    assert cmds[-1]["target"] == t.output.flow_setpoint != sent + 7


async def test_presets_set_the_manual_target(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    await hass.services.async_call("climate", "set_preset_mode",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "preset_mode": "eco"},
                                   blocking=True)
    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state.attributes["preset_mode"] == "eco"
    assert state.attributes["temperature"] == 19.0  # default eco preset
    assert t.manual_target == 19.0 and t.override is None

    # a manual change leaves the preset
    await hass.services.async_call("climate", "set_temperature",
                                   {"entity_id": "climate.otgateway_smart_thermostat", "temperature": 20.5},
                                   blocking=True)
    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert state.attributes["preset_mode"] == "none" and state.attributes["temperature"] == 20.5


async def test_silent_room_sensor_falls_back_to_the_curve(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    entry = await _setup(hass, mqtt_mock, outdoor="0")
    t = entry.runtime_data
    await t.async_step()
    assert t.mode == "warm_up"
    freezer.tick(timedelta(seconds=ROOM_SENSOR_STALE_S - 60))
    await t.async_step()
    assert t.room_temp == 19.5
    freezer.tick(timedelta(seconds=120))
    await t.async_step()
    assert t.room_temp is None
    assert t.mode == "no_sensor"
    assert t.output.heating_enabled and t.output.flow_setpoint == 55.0  # plain curve at the design point


async def test_room_sensor_dropout_keeps_the_last_reading(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    # a wireless sensor briefly "unavailable" must not run the boiler on the
    # curve alone while the room is above target
    entry = await _setup(hass, mqtt_mock, room="21.5", outdoor="0")
    t = entry.runtime_data
    await t.async_step()
    assert not t.output.heating_enabled
    freezer.tick(timedelta(minutes=10))
    hass.states.async_set("sensor.room", "unavailable")
    await hass.async_block_till_done()
    await t.async_step()
    assert t.room_temp == 21.5
    assert t.mode != "no_sensor" and not t.output.heating_enabled
    # still gone when the reading is as old as a silent sensor may be
    freezer.tick(timedelta(seconds=ROOM_SENSOR_STALE_S))
    await t.async_step()
    assert t.room_temp is None and t.mode == "no_sensor"
    # back again: a fresh reading is used at once
    hass.states.async_set("sensor.room", "20.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    await hass.async_block_till_done()
    await t.async_step()
    assert t.room_temp == 20.0


async def test_burner_starts_counted_without_hot_water(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data

    async def state(flame: bool, dhw: bool = False) -> None:
        data = json.loads(json.dumps(STATE))
        data["slave"]["flame"] = flame
        data["slave"]["dhw"]["active"] = dhw
        async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(data))
        await hass.async_block_till_done()

    for flame in (False, True, False, True):
        await state(flame)
    assert t.starts_last_hour == 2
    await state(False, dhw=True)
    await state(True, dhw=True)  # hot water: not a heating start
    assert t.starts_last_hour == 2
    await t.async_step()
    assert hass.states.get("sensor.otgateway_smart_thermostat_burner_starts_last_hour").state == "2"


async def test_short_hot_water_draw_between_steps_reaches_the_controller(hass: HomeAssistant, mqtt_mock) -> None:
    """A draw shorter than the control interval (washing hands) must not look like the burner cycling."""
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    await t.async_step()
    assert t.controller.state.dhw_seen_at < 0

    async def state(flame: bool, dhw: bool = False) -> None:
        data = json.loads(json.dumps(STATE))
        data["slave"]["flame"] = flame
        data["slave"]["dhw"]["active"] = dhw
        async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(data))
        await hass.async_block_till_done()

    await state(True, dhw=True)
    await state(False)  # draw over before the next step; the burner pauses
    await t.async_step()
    seen = t.controller.state.dhw_seen_at
    assert seen > 0
    await t.async_step()  # nothing new: not reported again
    assert t.controller.state.dhw_seen_at == seen


async def test_power_from_gateway_limits(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    data = json.loads(json.dumps(STATE))
    data["slave"]["power"] = {"min": 3.5, "max": 24}
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(data))
    async_fire_mqtt_message(hass, f"{PREFIX}/sensors/modulation_level", json.dumps({"value": 50, "connected": True}))
    await hass.async_block_till_done()
    assert entry.runtime_data.power_kw == 13.75


async def test_learned_data_restored_and_clamped(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
        "data": {"params": {"gain": 4.5, "offset": 30.0, "low_load_raise": 2.0},
                 "integral": 99.0, "boiler_min_flow": 38.0},
    }
    hass.states.async_set("sensor.room", "20", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    t = entry.runtime_data
    assert t.controller.params.gain == 4.5
    assert t.controller.params.offset == 12.0  # clamped
    assert t.controller.params.low_load_raise == 2.0
    assert t.controller.state.integral == t.cfg.integral_limit
    assert t._boiler_min_seen == 38.0


async def test_store_from_0_5_loads_in_classic_low_load(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    """0.5.x stored one low-load raise of up to 20 °C and no threshold: classic low load, raise clamped."""
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
        "data": {"params": {"gain": 3.0, "offset": 0.0, "samples": 5, "low_load_raise": 20.0,
                            "learned_seconds": 0.0, "outdoor_min": None, "outdoor_max": None,
                            "last_learned": None}},
    }
    hass.states.async_set("sensor.room", "20", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    p = entry.runtime_data.controller.params
    assert p.low_load_raise == entry.runtime_data.cfg.low_load_max_raise
    assert p.low_load_threshold == 0.0 and p.low_load_run_overshoot == 0.0  # not burner-limited


async def test_unknown_stored_format_is_ignored(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
        "data": {"params": {"gain": 4.5, "future_field": 1}},
    }
    hass.states.async_set("sensor.room", "20", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.controller.params.gain == pytest.approx(3.4936, abs=1e-3)  # design point


async def test_paused_heating_does_not_rewrite_the_target(hass: HomeAssistant, mqtt_mock) -> None:
    """Every settings/set is a flash write: with heating disabled a moving setpoint is not sent."""
    entry = await _setup(hass, mqtt_mock)
    hub = entry.runtime_data.hub

    def last() -> dict:
        cmd = _heating_cmds(mqtt_mock)[-1]
        return {"enabled": cmd["enabled"], "target": cmd["target"]}

    await hub.async_apply(True, 45.0)
    await hub.async_apply(False, 45.0)
    assert last() == {"enabled": False, "target": 45.0}
    n = len(_heating_cmds(mqtt_mock))
    for value in (44.0, 47.0, 41.0):  # e.g. a burner-limited run flow that follows the request
        assert not await hub.async_apply(False, value)
    assert len(_heating_cmds(mqtt_mock)) == n
    # the new value goes out with the enable, in one write
    assert await hub.async_apply(True, 47.0)
    assert last() == {"enabled": True, "target": 47.0}
    assert len(_heating_cmds(mqtt_mock)) == n + 1
    # switching off keeps the target too
    assert await hub.async_apply(False, 40.0)
    assert last() == {"enabled": False, "target": 47.0}


async def test_manual_minimum_flow_respects_the_gateway_minimum(hass: HomeAssistant, mqtt_mock) -> None:
    """Minimum flow set in the options below the gateway's own minimum: plan with the gateway's.

    The gateway clamps every command to its minimum, so a lower floor made the
    low-load duty assume a flow the boiler never gets.
    """
    hass.states.async_set("sensor.room", "20.9", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", "16", {"unit_of_measurement": "°C", "device_class": "temperature"})
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options={"min_flow_temp": 30.0}, unique_id=PREFIX)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    settings = {**SETTINGS, "heating": {**SETTINGS["heating"], "minTemp": 35}}
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE), retain=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(settings), retain=True)
    await hass.async_block_till_done()
    t = entry.runtime_data
    assert t._flow_limits()[0] == 35.0
    for _ in range(3):
        await t.async_step()
    assert t.output.floor_flow >= 35.0
    targets = [p["heating"]["target"] for p in _published(mqtt_mock, f"{PREFIX}/settings/set") if "target" in p.get("heating", {})]
    assert targets and min(targets) >= 35
