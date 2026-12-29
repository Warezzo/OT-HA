"""Diagnostic sensors of the controller."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import OTGThermostatConfigEntry
from .controller import ControlMode, LearningState
from .entity import OTGThermostatEntity
from .planner import TargetReason
from .thermostat import SmartThermostat


@dataclass(frozen=True, kw_only=True)
class OTGSensorDescription(SensorEntityDescription):
    value_fn: Callable[[SmartThermostat], Any]
    exists_fn: Callable[[SmartThermostat], bool] = lambda _t: True
    attrs_fn: Callable[[SmartThermostat], dict[str, Any]] | None = None
    live: bool = False  # follows every gateway state, not only the control steps


def _out(attr: str, digits: int = 1) -> Callable[[SmartThermostat], Any]:
    def fn(t: SmartThermostat) -> Any:
        if t.output is None:
            return None
        value = getattr(t.output, attr)
        return None if value is None else round(value, digits)

    return fn


SENSORS: tuple[OTGSensorDescription, ...] = (
    OTGSensorDescription(
        key="target_reason",
        translation_key="target_reason",
        device_class=SensorDeviceClass.ENUM,
        options=[r.value for r in TargetReason],
        value_fn=lambda t: t.reason.value if t.reason else None,
    ),
    OTGSensorDescription(
        key="effective_target",
        translation_key="effective_target",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda t: t.target,
    ),
    OTGSensorDescription(
        key="preheat_start",
        translation_key="preheat_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda t: t.decision.preheat_start if t.decision else None,
        exists_fn=lambda t: t.plan_cfg.schedule_enabled and t.plan_cfg.preheat_enabled,
    ),
    OTGSensorDescription(
        key="learning_state",
        translation_key="learning_state",
        device_class=SensorDeviceClass.ENUM,
        options=[s.value for s in LearningState],
        value_fn=lambda t: t.controller.state.learning.value,
        attrs_fn=lambda t: t.learning_report(),
    ),
    OTGSensorDescription(
        key="learning_confidence",
        translation_key="learning_confidence",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda t: t.controller.confidence(),
    ),
    OTGSensorDescription(
        key="heat_up_rate",
        translation_key="heat_up_rate",
        native_unit_of_measurement="°C/h",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: t.heat_up_rate,
    ),
    OTGSensorDescription(
        key="house_time_constant",
        translation_key="house_time_constant",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: t.house_time_constant,
        attrs_fn=lambda t: t.cooling_report(),
    ),
    OTGSensorDescription(
        key="arrival_eta",
        translation_key="arrival_eta",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=lambda t: None if t.presence.eta_min is None else round(t.presence.eta_min),
        exists_fn=lambda t: t.plan_cfg.presence_enabled and t.plan_cfg.arrival_enabled,
    ),
    OTGSensorDescription(
        key="control_mode",
        translation_key="control_mode",
        device_class=SensorDeviceClass.ENUM,
        options=[m.value for m in ControlMode],
        value_fn=lambda t: t.mode.value if t.mode else None,
    ),
    OTGSensorDescription(
        key="flow_setpoint",
        translation_key="flow_setpoint",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_out("flow_setpoint", 0),
    ),
    OTGSensorDescription(
        key="requested_flow",
        translation_key="requested_flow",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_out("requested_flow"),
    ),
    OTGSensorDescription(
        key="curve_flow",
        translation_key="curve_flow",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_out("curve_flow"),
    ),
    OTGSensorDescription(
        key="duty",
        translation_key="duty",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda t: None if t.output is None or t.output.duty is None else round(t.output.duty * 100),
    ),
    OTGSensorDescription(
        key="integral",
        translation_key="integral",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_out("i_term", 2),
    ),
    OTGSensorDescription(
        key="room_trend",
        translation_key="room_trend",
        native_unit_of_measurement="°C/h",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_out("room_trend", 2),
    ),
    OTGSensorDescription(
        key="room_predicted",
        translation_key="room_predicted",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_out("room_predicted", 2),
    ),
    OTGSensorDescription(
        key="floor_flow",
        translation_key="floor_flow",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_out("floor_flow", 0),
    ),
    OTGSensorDescription(
        key="curve_gain",
        translation_key="curve_gain",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: round(t.controller.params.gain, 3),
    ),
    OTGSensorDescription(
        key="curve_offset",
        translation_key="curve_offset",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: round(t.controller.params.offset, 2),
    ),
    OTGSensorDescription(
        key="low_load_raise",
        translation_key="low_load_raise",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda t: t.controller.params.low_load_raise,
    ),
    OTGSensorDescription(
        key="boiler_power",
        translation_key="boiler_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda t: t.power_kw,
        live=True,
    ),
    OTGSensorDescription(
        key="starts_last_hour",
        translation_key="starts_last_hour",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda t: t.starts_last_hour,
        live=True,
    ),
    OTGSensorDescription(
        key="delta_t",
        translation_key="delta_t",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda t: t.delta_t,
        live=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OTGThermostatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    thermostat = entry.runtime_data
    async_add_entities(OTGSensor(thermostat, desc) for desc in SENSORS if desc.exists_fn(thermostat))


class OTGSensor(OTGThermostatEntity, SensorEntity):
    entity_description: OTGSensorDescription
    # the learning report changes every step: keep it out of the recorder
    _unrecorded_attributes = frozenset(
        {
            "state", "confidence", "learned_hours", "outdoor_min", "outdoor_max", "last_learned",
            "curve_gain", "curve_offset", "integral", "curve_at_20", "low_load_raise",
            "low_load_bias", "low_load_learned_hours", "learning_shares", "integral_near_limit", "low_load_threshold",
            "low_load_run_overshoot",
            "heat_up_rate_below_5", "heat_up_rate_5_12", "heat_up_rate_above_12", "heat_up_episodes", "heat_up_gap_exponent",
            "heat_up_rejected", "cooling_rate_now",
        }
    )

    def __init__(self, thermostat: SmartThermostat, description: OTGSensorDescription) -> None:
        super().__init__(thermostat, description.key)
        self.entity_description = description
        self._live = description.live

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.thermostat)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.thermostat) if fn else None
