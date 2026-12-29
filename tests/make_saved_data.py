"""Writes tests/saved_data/VERSION.json: what this version leaves on disk.

    pytest tests/make_saved_data.py

Run it when a release adds an option or stores something new, after the version
in the manifest has been raised, and commit the file.  ``test_upgrade.py`` loads every file with the current code.  Never edit
or regenerate the file of a version already released.
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
)

from custom_components.otgateway_thermostat.config_flow import OTGThermostatConfigFlow
from custom_components.otgateway_thermostat.const import DEFAULTS, DOMAIN
from custom_components.otgateway_thermostat.thermostat import entry_value

from .test_integration import PREFIX, SETTINGS, STATE

TESTS = pathlib.Path(__file__).parent
MANIFEST = TESTS.parent / "custom_components" / DOMAIN / "manifest.json"
CLIMATE = "climate.otgateway_smart_thermostat"
SAVED_AT = "2026-12-22T19:00:00+00:00"

RADIATORS = {
    "prefix": PREFIX, "indoor_sensor": "sensor.room", "outdoor_sensor": "sensor.outdoor",
    "emitter": "radiators", "design_outdoor_temp": -2.0, "design_flow_temp": 52.0,
}
UNDERFLOOR = {**RADIATORS, "emitter": "underfloor", "design_flow_temp": 38.0}
# every option, away from its default
ALL_OPTIONS = {
    "emitter": "underfloor", "design_outdoor_temp": -5.0, "design_flow_temp": 41.0, "modulation_sensor": "modulation",
    "min_flow_temp": 28.0, "max_flow_temp": 48.0, "boiler_min_kw": 3.5, "boiler_max_kw": 24.0,
    "low_load_enabled": False, "cycle_period_min": 50.0, "min_on_time_min": 14.0, "min_off_time_min": 11.0,
    "learning_enabled": False, "kp": 5.0, "integral_time_min": 100.0, "max_boost": 8.0, "prediction_horizon_min": 40.0,
    "preset_comfort": 21.5, "preset_eco": 17.0, "preset_sleep": 17.5, "preset_away": 15.0,
    "schedule_enabled": True, "schedule_entity": "schedule.home", "override_until_next_event": False, "override_hours": 3.0,
    "preheat_enabled": True, "preheat_max_lead_min": 120.0, "preheat_margin_min": 5.0, "default_heat_rate": 0.7,
    "presence_enabled": True, "persons": ["person.one"], "away_delay_min": 20.0, "presence_in_heat_mode": True,
    "arrival_enabled": True, "arrival_max_distance_km": 12.0, "arrival_min_speed_kmh": 15.0, "arrival_margin_min": 6.0,
}
CASES = {"radiators": (RADIATORS, {}), "underfloor": (UNDERFLOOR, {}), "all_options": (RADIATORS, ALL_OPTIONS)}
LEARNED = {
    "gain": 4.27, "offset": 1.5, "low_load_raise": 3.0, "low_load_threshold": 6.0, "low_load_run_overshoot": 2.0,
    "low_load_bias": 4.0, "low_load_learned_seconds": 14400.0,
    "learned_seconds": 30000.0, "outdoor_min": 1.0, "outdoor_max": 12.0, "last_learned": 1790000000.0,
}


def set_states(hass: HomeAssistant) -> None:
    temperature = {"unit_of_measurement": "°C", "device_class": "temperature"}
    hass.states.async_set("sensor.room", "19.5", temperature)
    hass.states.async_set("sensor.outdoor", "5", temperature)
    hass.states.async_set("schedule.home", "off", {"next_event": "2026-12-23T06:00:00+00:00"})
    hass.states.async_set("person.one", "not_home")


async def gateway_online(hass: HomeAssistant) -> None:
    """The thermostat is unavailable, without attributes, until the gateway answers."""
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE))
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(SETTINGS))
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "online")
    await hass.async_block_till_done()


@pytest.mark.parametrize("case", CASES)
async def test_write(hass: HomeAssistant, mqtt_mock, hass_storage, freezer, case: str) -> None:
    assert set(ALL_OPTIONS) >= set(DEFAULTS), "add the new options to ALL_OPTIONS"
    data, options = CASES[case]
    options = {key: value for key, value in options.items() if key in DEFAULTS or key in ("schedule_entity", "persons")}
    freezer.move_to(SAVED_AT)
    set_states(hass)
    minor_version = getattr(OTGThermostatConfigFlow, "MINOR_VERSION", 1)
    entry = MockConfigEntry(
        domain=DOMAIN, data=data, options=options, unique_id=data["prefix"], entry_id="saved", minor_version=minor_version
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await gateway_online(hass)

    t = entry.runtime_data
    for key, value in LEARNED.items():
        if hasattr(t.controller.params, key):
            setattr(t.controller.params, key, value)
    t.controller.state.integral = 2.2
    if hasattr(t.controller.state, "bias_in_integral"):
        t.controller.state.bias_in_integral = 1.5
    for rate, outdoor, gap in ((0.8, 3.0, 2.0), (0.9, 4.0, 4.0), (1.1, 8.0, 2.0), (1.2, 9.0, 3.0), (1.0, 7.0, 4.0)):
        t.heat_model.record(rate, outdoor, gap, gap / rate)
    t.cooling_model.record(0.02, 6.0)
    await t.async_set_hvac_mode("heat")
    await t.async_set_target(20.5)
    if case == "underfloor":
        await t.async_set_preset("sleep")
    if case == "all_options":
        await t.async_set_hvac_mode("auto")
        await t.async_set_target(22.5)  # an override, made while away: it is kept
    await hass.async_block_till_done()

    state = hass.states.get(CLIMATE)
    assert state.attributes["manual_target"] == (18.0 if case == "underfloor" else 20.5)
    result: dict[str, Any] = {
        "saved_at": SAVED_AT,
        "minor_version": entry.minor_version,
        "data": dict(entry.data),
        "options": dict(entry.options),
        # the value in use for every option, also where it is only a default
        "in_use": {key: entry_value(entry, key) for key in DEFAULTS},
        "climate": {"state": state.state, "attributes": dict(state.attributes)},
        "unique_ids": sorted(e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), "saved")),
    }
    assert await hass.config_entries.async_unload(entry.entry_id)
    result["store"] = hass_storage[f"{DOMAIN}.saved"]["data"]

    path = TESTS / "saved_data" / f"{json.loads(MANIFEST.read_text())['version']}.json"
    cases = json.loads(path.read_text()) if path.exists() else {}
    cases[case] = result
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(cases, indent=1, sort_keys=True, default=str) + "\n")
