"""Climate entity."""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import OTGThermostatConfigEntry
from .entity import OTGThermostatEntity
from .thermostat import PRESET_KEYS

PRESET_NONE = "none"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OTGThermostatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([OTGClimate(entry.runtime_data)])


class OTGClimate(OTGThermostatEntity, ClimateEntity, RestoreEntity):
    """Room thermostat that drives the boiler flow setpoint."""

    _attr_name = None
    _attr_translation_key = "thermostat"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_preset_modes = [PRESET_NONE, *PRESET_KEYS]
    _attr_min_temp = 5.0
    _attr_max_temp = 28.0
    _attr_target_temperature_step = 0.1

    def __init__(self, thermostat) -> None:
        super().__init__(thermostat, "climate")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            t = self.thermostat
            t.hvac_on = last.state != HVACMode.OFF
            if (temp := last.attributes.get(ATTR_TEMPERATURE)) is not None:
                with suppress(TypeError, ValueError):
                    t.target = float(temp)
            preset = last.attributes.get("preset_mode")
            t.preset = preset if preset in PRESET_KEYS else None

    @property
    def available(self) -> bool:
        return self.thermostat.hub.has_data

    @property
    def hvac_mode(self) -> HVACMode:
        return HVACMode.HEAT if self.thermostat.hvac_on else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction:
        t = self.thermostat
        if not t.hvac_on:
            return HVACAction.OFF
        if t.hub.flame and not t.hub.dhw_active and t.output and t.output.heating_enabled:
            return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def current_temperature(self) -> float | None:
        return self.thermostat.room_temp

    @property
    def target_temperature(self) -> float:
        return self.thermostat.target

    @property
    def preset_mode(self) -> str:
        return self.thermostat.preset or PRESET_NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        t = self.thermostat
        out = t.output
        p = t.controller.params
        return {
            "control_mode": out.mode if out else None,
            "requested_flow": round(out.requested_flow, 1) if out and out.requested_flow is not None else None,
            "flow_setpoint": out.flow_setpoint if out else None,
            "duty": round(out.duty, 2) if out and out.duty is not None else None,
            "room_trend": round(out.room_trend, 2) if out and out.room_trend is not None else None,
            "room_predicted": round(out.room_predicted, 2) if out and out.room_predicted is not None else None,
            "outdoor_temperature": t.outdoor_temp,
            "curve_gain": round(p.gain, 3),
            "curve_offset": round(p.offset, 2),
            "low_load_raise": p.low_load_raise,
        }

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self.thermostat.async_set_hvac(hvac_mode == HVACMode.HEAT)

    async def async_turn_on(self) -> None:
        await self.thermostat.async_set_hvac(True)

    async def async_turn_off(self) -> None:
        await self.thermostat.async_set_hvac(False)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.thermostat.async_set_target(temp)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self.thermostat.async_set_preset(None if preset_mode == PRESET_NONE else preset_mode)
