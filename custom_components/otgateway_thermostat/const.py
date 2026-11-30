"""Constants for OTGateway Smart Thermostat."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "otgateway_thermostat"
PLATFORMS: Final = ["climate", "sensor", "button"]

# config entry data
CONF_PREFIX: Final = "prefix"
CONF_INDOOR_SENSOR: Final = "indoor_sensor"
CONF_OUTDOOR_SENSOR: Final = "outdoor_sensor"
CONF_EMITTER: Final = "emitter"
CONF_DESIGN_OUTDOOR: Final = "design_outdoor_temp"
CONF_DESIGN_FLOW: Final = "design_flow_temp"

EMITTER_RADIATORS: Final = "radiators"
EMITTER_UNDERFLOOR: Final = "underfloor"
EMITTER_EXPONENT: Final = {EMITTER_RADIATORS: 1.3, EMITTER_UNDERFLOOR: 1.1}

# options
CONF_MODULATION_SENSOR: Final = "modulation_sensor"
CONF_MIN_FLOW: Final = "min_flow_temp"
CONF_MAX_FLOW: Final = "max_flow_temp"
CONF_BOILER_MIN_KW: Final = "boiler_min_kw"
CONF_BOILER_MAX_KW: Final = "boiler_max_kw"
CONF_LOW_LOAD: Final = "low_load_enabled"
CONF_CYCLE_PERIOD: Final = "cycle_period_min"
CONF_MIN_ON: Final = "min_on_time_min"
CONF_MIN_OFF: Final = "min_off_time_min"
CONF_LEARNING: Final = "learning_enabled"
CONF_KP: Final = "kp"
CONF_TI: Final = "integral_time_min"
CONF_MAX_BOOST: Final = "max_boost"
CONF_HORIZON: Final = "prediction_horizon_min"
CONF_PRESET_COMFORT: Final = "preset_comfort"
CONF_PRESET_ECO: Final = "preset_eco"
CONF_PRESET_SLEEP: Final = "preset_sleep"
CONF_PRESET_AWAY: Final = "preset_away"

DEFAULTS: Final = {
    CONF_EMITTER: EMITTER_RADIATORS,
    CONF_DESIGN_OUTDOOR: 0.0,
    CONF_DESIGN_FLOW: 55.0,
    CONF_MODULATION_SENSOR: "modulation_level",
    CONF_MIN_FLOW: 0.0,  # 0 = read from the boiler / gateway
    CONF_MAX_FLOW: 65.0,
    CONF_BOILER_MIN_KW: 2.5,
    CONF_BOILER_MAX_KW: 20.0,
    CONF_LOW_LOAD: True,
    CONF_CYCLE_PERIOD: 45.0,
    CONF_MIN_ON: 12.0,
    CONF_MIN_OFF: 10.0,
    CONF_LEARNING: True,
    CONF_KP: 4.0,
    CONF_TI: 120.0,
    CONF_MAX_BOOST: 20.0,
    CONF_HORIZON: 0.0,  # 0 = automatic (30 min radiators, 90 min underfloor)
    CONF_PRESET_COMFORT: 21.0,
    CONF_PRESET_ECO: 19.0,
    CONF_PRESET_SLEEP: 18.0,
    CONF_PRESET_AWAY: 16.0,
}

CONTROL_INTERVAL_S: Final = 30
STORE_VERSION: Final = 1
STORE_SAVE_INTERVAL_S: Final = 600
ROOM_SENSOR_STALE_S: Final = 3 * 3600
FEEDBACK_RESEND_S: Final = 120
SIGNAL_UPDATE: Final = f"{DOMAIN}_update_{{}}"
