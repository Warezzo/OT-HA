"""What must survive a restart, a reload and a backup."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    mock_restore_cache,
)

from custom_components.otgateway_thermostat import backup
from custom_components.otgateway_thermostat.const import DOMAIN

from .test_integration import DATA, PREFIX, SETTINGS, STATE, _setup

PRESENCE = {"presence_enabled": True, "persons": ["person.carlo"], "away_delay_min": 15, "preset_away": 16.0}


async def _setup_with(hass, mqtt_mock, options, entry_id=None):
    hass.states.async_set("sensor.room", "19.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.outdoor", "8", {"unit_of_measurement": "°C", "device_class": "temperature"})
    kwargs = {"entry_id": entry_id} if entry_id else {}
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, options=options, unique_id=PREFIX, **kwargs)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(STATE), retain=True)
    async_fire_mqtt_message(hass, f"{PREFIX}/settings", json.dumps(SETTINGS), retain=True)
    await hass.async_block_till_done()
    return entry


async def test_pre_backup_writes_latest_learning(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    entry = await _setup(hass, mqtt_mock)
    t = entry.runtime_data
    await t.async_step()
    await t.async_flush()
    key = f"{DOMAIN}.{entry.entry_id}"
    t.controller.params.gain = 7.0
    t.heat_model.record(0.8, 8.0)
    await t.async_step()  # within the save interval: nothing written yet
    assert hass_storage[key]["data"]["params"]["gain"] != 7.0

    await backup.async_pre_backup(hass)
    await backup.async_post_backup(hass)
    data = hass_storage[key]["data"]
    assert data["params"]["gain"] == 7.0 and data["heat_up"]["episodes"] == 1


async def test_away_delay_survives_restart(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    """House empty for 30 min before a restart: away applies at once, the 15 min delay does not start over."""
    hass.states.async_set("person.carlo", "not_home")
    entry_id = "persistence_test"
    hass_storage[f"{DOMAIN}.{entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry_id}",
        "data": {"empty_since": (dt_util.utcnow() - timedelta(minutes=30)).isoformat()},
    }
    entry = await _setup_with(hass, mqtt_mock, PRESENCE, entry_id=entry_id)
    t = entry.runtime_data
    await t.async_set_hvac_mode("auto")
    assert t.reason == "away" and t.target == 16.0


async def test_away_delay_kept_across_reload(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    hass.states.async_set("person.carlo", "not_home")
    entry = await _setup_with(hass, mqtt_mock, PRESENCE)
    await entry.runtime_data.async_set_hvac_mode("auto")
    assert entry.runtime_data.reason == "manual"  # delay not over yet

    freezer.tick(timedelta(minutes=10))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=6))
    t = hass.config_entries.async_get_entry(entry.entry_id).runtime_data
    await t.async_step()
    assert t.reason == "away"  # 16 min since the house emptied, not 6


async def test_someone_home_after_restart_clears_stored_empty_since(
    hass: HomeAssistant, mqtt_mock, hass_storage
) -> None:
    hass.states.async_set("person.carlo", "home")
    entry_id = "persistence_test"
    hass_storage[f"{DOMAIN}.{entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry_id}",
        "data": {"empty_since": (dt_util.utcnow() - timedelta(hours=3)).isoformat()},
    }
    entry = await _setup_with(hass, mqtt_mock, PRESENCE, entry_id=entry_id)
    t = entry.runtime_data
    assert t._snapshot()["empty_since"] is None
    hass.states.async_set("person.carlo", "not_home")
    await hass.async_block_till_done()
    await t.async_set_hvac_mode("auto")
    assert t.reason == "manual"  # the old empty period does not count


def _restore_override(hass, created):
    """Climate state before a restart: auto with an override for 3 more hours."""
    attrs = {
        "temperature": 23.0, "manual_target": 20.0, "override_target": 23.0,
        "override_until": (dt_util.utcnow() + timedelta(hours=3)).isoformat(),
    }
    if created is not None:
        attrs["override_created"] = created.isoformat()
    mock_restore_cache(hass, [State("climate.otgateway_smart_thermostat", "auto", attrs)])


async def _empty_house_restart(hass, mqtt_mock, hass_storage, created):
    hass.states.async_set("person.carlo", "not_home")
    entry_id = "persistence_test"
    hass_storage[f"{DOMAIN}.{entry_id}"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.{entry_id}",
        "data": {"empty_since": (dt_util.utcnow() - timedelta(hours=2)).isoformat()},
    }
    _restore_override(hass, created)
    entry = await _setup_with(hass, mqtt_mock, PRESENCE, entry_id=entry_id)
    t = entry.runtime_data
    await t.async_step()
    return t


async def test_override_made_at_home_stays_dropped_after_a_restart(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    """Made before the house emptied: a restart must not turn it into one made while away."""
    t = await _empty_house_restart(hass, mqtt_mock, hass_storage, dt_util.utcnow() - timedelta(hours=3))
    assert t.override is not None and t.override.target == 23.0
    assert t.reason == "away" and t.target == 16.0


async def test_override_made_while_away_survives_a_restart(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    t = await _empty_house_restart(hass, mqtt_mock, hass_storage, dt_util.utcnow() - timedelta(minutes=10))
    assert t.reason == "override" and t.target == 23.0
    state = hass.states.get("climate.otgateway_smart_thermostat")
    assert dt_util.parse_datetime(state.attributes["override_created"]) == t.override.created


async def test_override_from_an_older_version_counts_as_made_at_home(
    hass: HomeAssistant, mqtt_mock, hass_storage
) -> None:
    t = await _empty_house_restart(hass, mqtt_mock, hass_storage, None)
    assert t.reason == "away"


async def test_one_person_away_and_one_unavailable_is_not_an_empty_house(hass: HomeAssistant, mqtt_mock) -> None:
    hass.states.async_set("person.carlo", "not_home")
    hass.states.async_set("person.anna", "unavailable")
    entry = await _setup_with(hass, mqtt_mock, {**PRESENCE, "persons": ["person.carlo", "person.anna"]})
    t = entry.runtime_data
    await t.async_set_hvac_mode("auto")
    assert t.presence.anyone_home is None and t.reason == "manual"
    assert t._snapshot()["empty_since"] is None


async def test_cooling_model_is_saved_restored_and_reset(hass: HomeAssistant, mqtt_mock, hass_storage) -> None:
    entry_id = "persistence_test"
    key = f"{DOMAIN}.{entry_id}"
    hass_storage[key] = {
        "version": 1, "minor_version": 1, "key": key,
        "data": {"cooling": {"rates": [None, 0.025, None], "episodes": 1, "counts": [0, 1, 0],
                             "last": {"hours": 6.0, "time_constant": 40.0}}},
    }
    entry = await _setup_with(hass, mqtt_mock, {}, entry_id=entry_id)
    t = entry.runtime_data
    await t.async_step()
    assert t.house_time_constant == 40.0
    sensor = hass.states.get("sensor.otgateway_smart_thermostat_house_time_constant")
    assert sensor is not None and float(sensor.state) == 40.0
    assert sensor.attributes["episodes"] == 1 and sensor.attributes["last_episode"]["time_constant"] == 40.0
    assert sensor.attributes["cooling_rate_now"] == pytest.approx(0.28, abs=0.01)  # (19 - 8) / 40

    await t.async_flush()
    assert hass_storage[key]["data"]["cooling"]["rates"][1] == 0.025
    await t.async_reset_learning(curve=False, heat_up=True)
    assert t.house_time_constant is None


async def test_night_with_heating_off_teaches_the_time_constant(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    hass.states.async_set("sun.sun", "below_horizon")
    entry = await _setup_with(hass, mqtt_mock, {})
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps({**STATE, "slave": {**STATE["slave"], "flame": False}}))
    await hass.async_block_till_done()
    t = entry.runtime_data
    await t.async_set_hvac_mode("off")
    room = 19.0
    for _ in range(4 * 12):  # 4 h, a step every 5 min, the room falls 0.25 °C/h
        freezer.tick(timedelta(minutes=5))
        room -= 0.25 / 12
        hass.states.async_set("sensor.room", f"{room:.1f}", {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.outdoor", "8", {"unit_of_measurement": "°C"})
        await hass.async_block_till_done()
        await t.async_step()
    assert t.cooling_model.episodes == 0  # still in the episode (1 h settle + 3 h)
    await t.async_set_hvac_mode("heat")  # heating again: the episode ends
    assert t.cooling_model.episodes == 1
    assert t.cooling_model.last["hours"] == pytest.approx(3.0, abs=0.1)
    assert t.house_time_constant == pytest.approx(10.4 / 0.25, rel=0.1)  # mean room - outdoor / rate
