"""What must survive a restart, a reload and a backup."""

from __future__ import annotations

import json
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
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
