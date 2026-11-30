"""Backup hooks: write the learned data before Home Assistant takes a backup.

The learned data is saved at most every few minutes; flushing it here makes
the backup contain the latest values.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_pre_backup(hass: HomeAssistant) -> None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await entry.runtime_data.async_flush()


async def async_post_backup(hass: HomeAssistant) -> None:
    """Nothing to resume after the backup."""
