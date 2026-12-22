"""Base entity."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .thermostat import SmartThermostat


class OTGThermostatEntity(Entity):
    """Shares the device and the update listener."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _live = False  # also updated by every gateway state, not only by control steps

    def __init__(self, thermostat: SmartThermostat, key: str) -> None:
        self.thermostat = thermostat
        entry = thermostat.entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="OTGateway Smart Thermostat",
            manufacturer="OTGateway (Laxilef) + Home Assistant",
            model="Self-tuning weather-compensated controller",
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.thermostat.add_listener(self.async_write_ha_state, self._live))
