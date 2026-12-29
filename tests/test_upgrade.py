"""An update never changes what a user has set or what the thermostat has learned.

``saved_data/VERSION.json`` holds what each released version left on disk
(written by ``make_saved_data.py``).  Every file is loaded here with the
current code.  A failure means that an update would change existing
installations: fix the code (for example with a migration that keeps the old
value), not the file.
"""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
)

from custom_components.otgateway_thermostat.const import DOMAIN
from custom_components.otgateway_thermostat.thermostat import entry_value

from .make_saved_data import CLIMATE, gateway_online, set_states

FILES = sorted((pathlib.Path(__file__).parent / "saved_data").glob("*.json"))
SAVED = {f"{path.stem}-{case}": saved for path in FILES for case, saved in json.loads(path.read_text()).items()}

# stored values that no longer exist, by path: only what never had an effect
# (feeds_indoor: 0.7.4 only, not a setting nor something learned)
RETIRED = {"params.samples", "feeds_indoor"}
# readings, not settings: they are renewed at every step
VOLATILE = {"room", "outdoor"}


def _changes(old: Any, new: Any, path: str = "") -> list[str]:
    """Values of ``old`` missing or different in ``new``; additions are fine."""
    if path in RETIRED | VOLATILE:
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        return [c for k, v in old.items() for c in _changes(v, new.get(k), f"{path}.{k}" if path else k)]
    return [] if old == new else [f"{path}: {old!r} -> {new!r}"]


def test_there_is_saved_data() -> None:
    assert len(FILES) >= 5


@pytest.mark.parametrize("name", SAVED)
async def test_update_keeps_everything(hass: HomeAssistant, mqtt_mock, hass_storage, freezer, name: str) -> None:
    saved = copy.deepcopy(SAVED[name])
    freezer.move_to(saved["saved_at"])
    set_states(hass)
    climate = saved["climate"]
    mock_restore_cache(hass, [State(CLIMATE, climate["state"], climate["attributes"])])
    key = f"{DOMAIN}.saved"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": copy.deepcopy(saved["store"])}
    entry = MockConfigEntry(
        domain=DOMAIN, data=saved["data"], options=saved["options"], unique_id=saved["data"]["prefix"],
        entry_id="saved", minor_version=saved["minor_version"],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # what the user has set, and every default the installation was running with
    assert _changes(saved["data"], dict(entry.data)) == []
    assert _changes(saved["options"], dict(entry.options)) == []
    assert _changes(saved["in_use"], {option: entry_value(entry, option) for option in saved["in_use"]}) == []

    # no entity disappears (dashboards and automations use them)
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert set(saved["unique_ids"]) <= {e.unique_id for e in entities}

    # what has been learned, as loaded and as written back
    assert entry.runtime_data.controller.state.integral == saved["store"]["integral"]
    await entry.runtime_data.async_flush()
    assert _changes(saved["store"], hass_storage[key]["data"]) == []

    # mode, temperature, preset and a temporary change
    await gateway_online(hass)
    restored = hass.states.get(CLIMATE)
    assert restored.state == climate["state"]
    for attribute in ("manual_target", "temperature", "preset_mode", "override_target", "override_until"):
        assert restored.attributes.get(attribute) == climate["attributes"].get(attribute), attribute
