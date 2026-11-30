"""Diagnostics download."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import OTGThermostatConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OTGThermostatConfigEntry
) -> dict[str, Any]:
    return {
        "entry_data": dict(entry.data),
        "entry_options": dict(entry.options),
        "runtime": entry.runtime_data.diagnostics(),
    }
