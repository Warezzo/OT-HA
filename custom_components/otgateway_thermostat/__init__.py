"""OTGateway Smart Thermostat: self-tuning weather-compensated control for Laxilef OTGateway."""

from __future__ import annotations

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.storage import Store

from .const import (
    CONF_EMITTER,
    CONF_MAX_BOOST,
    CONF_MAX_FLOW,
    DEFAULTS,
    DOMAIN,
    EMITTER_UNDERFLOOR,
    PLATFORMS,
    STORE_VERSION,
)
from .thermostat import SmartThermostat, entry_value

type OTGThermostatConfigEntry = ConfigEntry[SmartThermostat]


async def async_migrate_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> bool:
    """1.1 -> 1.2: underfloor got its own defaults; existing installations keep the values they run with."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        options = dict(entry.options)
        if entry_value(entry, CONF_EMITTER) == EMITTER_UNDERFLOOR:
            for key in (CONF_MAX_FLOW, CONF_MAX_BOOST):
                options.setdefault(key, DEFAULTS[key])
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> bool:
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT is not available yet")  # Home Assistant tries again by itself
    thermostat = SmartThermostat(hass, entry)
    entry.runtime_data = thermostat
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await thermostat.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        thermostat = entry.runtime_data
        await thermostat.async_stop(fallback=not hass.is_stopping and not thermostat.reloading)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> None:
    """Delete the learned data when the integration is removed."""
    await Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()


async def _async_reload(hass: HomeAssistant, entry: OTGThermostatConfigEntry) -> None:
    """Options saved: the new instance takes over at once, so no fallback command in between."""
    entry.runtime_data.reloading = True
    await hass.config_entries.async_reload(entry.entry_id)
