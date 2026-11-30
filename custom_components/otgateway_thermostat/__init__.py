"""OTGateway Smart Thermostat: self-tuning weather-compensated control for Laxilef OTGateway."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import PLATFORMS
from .thermostat import SmartThermostat

type OTGThermostatConfigEntry = ConfigEntry[SmartThermostat]


async def async_setup_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> bool:
    thermostat = SmartThermostat(hass, entry)
    entry.runtime_data = thermostat
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await thermostat.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop(fallback=not hass.is_stopping)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> None:
    """Delete the learned data when the integration is removed."""
    from homeassistant.helpers.storage import Store

    from .const import DOMAIN, STORE_VERSION

    await Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()


async def _async_reload(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
