"""Climate entity."""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime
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
from homeassistant.util import dt as dt_util

from . import OTGThermostatConfigEntry
from .entity import OTGThermostatEntity
from .planner import Override
from .thermostat import HVAC_AUTO, HVAC_HEAT, HVAC_OFF, PRESET_KEYS, SmartThermostat

PRESET_NONE = "none"
ATTR_MANUAL_TARGET = "manual_target"
ATTR_OVERRIDE_TARGET = "override_target"
ATTR_OVERRIDE_UNTIL = "override_until"
ATTR_OVERRIDE_CREATED = "override_created"

TO_HA = {HVAC_OFF: HVACMode.OFF, HVAC_HEAT: HVACMode.HEAT, HVAC_AUTO: HVACMode.AUTO}
FROM_HA = {v: k for k, v in TO_HA.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OTGThermostatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([OTGClimate(entry.runtime_data)])


class OTGClimate(OTGThermostatEntity, ClimateEntity, RestoreEntity):
    """Room thermostat that drives the boiler flow setpoint.

    * heat: the temperature set here (manual)
    * auto: schedule and/or presence decide; a change made here is a
      temporary override until the next schedule event
    """

    _attr_name = None
    _live = True
    _attr_translation_key = "thermostat"
    # Home Assistant 2026.11 renamed the unit, current and target temperature to native_*
    # and drops the old names in 2027.11. Provide both: older versions only read the old ones.
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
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
    # values that change every control step stay out of the recorder (sensors have them)
    _unrecorded_attributes = frozenset(
        {
            "control_mode", "requested_flow", "warm_up_boost", "flow_setpoint", "duty", "room_trend", "room_predicted",
            "outdoor_temperature", "heat_up_rate", "curve_gain", "curve_offset", "low_load_raise",
            "low_load_threshold", "arrival_eta_min", "preheat_start",
        }
    )

    def __init__(self, thermostat: SmartThermostat) -> None:
        super().__init__(thermostat, "climate")
        modes = [HVACMode.HEAT, HVACMode.OFF]
        if thermostat.auto_available:
            modes.insert(0, HVACMode.AUTO)
        self._attr_hvac_modes = modes

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None:
            return
        t = self.thermostat
        mode = FROM_HA.get(HVACMode(last.state)) if last.state in TO_HA.values() else None
        if mode == HVAC_AUTO and not t.auto_available:
            mode = HVAC_HEAT
        if mode is not None:
            t.hvac_mode = mode
        attrs = last.attributes
        manual = attrs.get(ATTR_MANUAL_TARGET, attrs.get(ATTR_TEMPERATURE))
        if manual is not None:
            with suppress(TypeError, ValueError):
                value = float(manual)
                if self._attr_min_temp <= value <= self._attr_max_temp:  # false for NaN
                    t.manual_target = value
        if attrs.get(ATTR_OVERRIDE_TARGET) is not None and t.hvac_mode == HVAC_AUTO:
            until = dt_util.parse_datetime(attrs[ATTR_OVERRIDE_UNTIL]) if attrs.get(ATTR_OVERRIDE_UNTIL) else None
            # when it was made decides whether an empty house drops it: keep the
            # original time, never the restart time (that would turn an override
            # made at home into one made while away, and heat the empty house).
            # States from before 0.6 have no time: treat them as made at home.
            created = (
                dt_util.parse_datetime(attrs[ATTR_OVERRIDE_CREATED]) if attrs.get(ATTR_OVERRIDE_CREATED) else None
            )
            if created is None or created.tzinfo is None:
                created = datetime.min.replace(tzinfo=UTC)
            if until is None or until > dt_util.utcnow():
                with suppress(TypeError, ValueError):
                    value = float(attrs[ATTR_OVERRIDE_TARGET])
                    if self._attr_min_temp <= value <= self._attr_max_temp:
                        t.override = Override(value, until, created)
        preset = attrs.get("preset_mode")
        t.preset = preset if preset in PRESET_KEYS else None

    @property
    def available(self) -> bool:
        return self.thermostat.hub.has_data

    @property
    def hvac_mode(self) -> HVACMode:
        return TO_HA[self.thermostat.hvac_mode]

    @property
    def hvac_action(self) -> HVACAction:
        t = self.thermostat
        if t.hvac_mode == HVAC_OFF:
            return HVACAction.OFF
        if t.hub.flame and not t.hub.dhw_active and t.output and t.output.heating_enabled:
            return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def native_current_temperature(self) -> float | None:
        return self.thermostat.room_temp

    @property
    def native_target_temperature(self) -> float:
        return self.thermostat.display_target

    # names before Home Assistant 2026.11 (see _attr_native_temperature_unit)
    current_temperature = native_current_temperature
    target_temperature = native_target_temperature

    @property
    def preset_mode(self) -> str:
        return self.thermostat.preset or PRESET_NONE

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        t = self.thermostat
        out = t.output
        p = t.controller.params
        d = t.decision
        ov = t.override

        def r(value: float | None, digits: int = 1) -> float | None:
            return None if value is None else round(value, digits)

        return {
            "target_reason": d.reason if d else None,
            ATTR_MANUAL_TARGET: t.manual_target,
            ATTR_OVERRIDE_TARGET: ov.target if ov else None,
            ATTR_OVERRIDE_UNTIL: ov.until.isoformat() if ov and ov.until else None,
            ATTR_OVERRIDE_CREATED: ov.created.isoformat() if ov and ov.created else None,
            "preheat_start": d.preheat_start.isoformat() if d and d.preheat_start else None,
            "anyone_home": t.presence.anyone_home,
            "arrival_eta_min": r(t.presence.eta_min, 0),
            "control_mode": out.mode if out else None,
            "requested_flow": r(out.requested_flow) if out else None,
            "warm_up_boost": r(out.boost) if out else None,
            "flow_setpoint": out.flow_setpoint if out else None,
            "duty": r(out.duty, 2) if out else None,
            "room_trend": r(out.room_trend, 2) if out else None,
            "room_predicted": r(out.room_predicted, 2) if out else None,
            "outdoor_temperature": t.outdoor_temp,
            "heat_up_rate": t.heat_up_rate,
            "curve_gain": round(p.gain, 3),
            "curve_offset": round(p.offset, 2),
            "low_load_raise": p.low_load_raise,
            "low_load_threshold": p.low_load_threshold,
        }

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self.thermostat.async_set_hvac_mode(FROM_HA[hvac_mode])

    async def async_turn_on(self) -> None:
        t = self.thermostat
        await t.async_set_hvac_mode(HVAC_AUTO if t.auto_available else HVAC_HEAT)

    async def async_turn_off(self) -> None:
        await self.thermostat.async_set_hvac_mode(HVAC_OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self.thermostat.async_set_target(temp)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self.thermostat.async_set_preset(None if preset_mode == PRESET_NONE else preset_mode)
