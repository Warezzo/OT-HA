"""Constants for OTGateway Smart Thermostat."""

from __future__ import annotations

from typing import Any, Final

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

# schedule / optimum start
CONF_SCHEDULE_ENABLED: Final = "schedule_enabled"
CONF_SCHEDULE_ENTITY: Final = "schedule_entity"
CONF_OVERRIDE_UNTIL_EVENT: Final = "override_until_next_event"
CONF_OVERRIDE_HOURS: Final = "override_hours"
CONF_PREHEAT_ENABLED: Final = "preheat_enabled"
CONF_PREHEAT_MAX_LEAD: Final = "preheat_max_lead_min"
CONF_PREHEAT_MARGIN: Final = "preheat_margin_min"
CONF_DEFAULT_HEAT_RATE: Final = "default_heat_rate"

# presence / arrival
CONF_PRESENCE_ENABLED: Final = "presence_enabled"
CONF_PERSONS: Final = "persons"
CONF_AWAY_DELAY: Final = "away_delay_min"
CONF_PRESENCE_IN_HEAT: Final = "presence_in_heat_mode"
CONF_ARRIVAL_ENABLED: Final = "arrival_enabled"
CONF_ARRIVAL_MAX_KM: Final = "arrival_max_distance_km"
CONF_ARRIVAL_MIN_SPEED: Final = "arrival_min_speed_kmh"
CONF_ARRIVAL_MARGIN: Final = "arrival_margin_min"

OPTIONAL_ENTITY_KEYS: Final = (CONF_SCHEDULE_ENTITY, CONF_PERSONS)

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
    CONF_SCHEDULE_ENABLED: False,
    CONF_OVERRIDE_UNTIL_EVENT: True,
    CONF_OVERRIDE_HOURS: 4.0,
    CONF_PREHEAT_ENABLED: False,
    CONF_PREHEAT_MAX_LEAD: 180.0,
    CONF_PREHEAT_MARGIN: 10.0,
    CONF_DEFAULT_HEAT_RATE: 1.0,
    CONF_PRESENCE_ENABLED: False,
    CONF_AWAY_DELAY: 15.0,
    CONF_PRESENCE_IN_HEAT: False,
    CONF_ARRIVAL_ENABLED: False,
    CONF_ARRIVAL_MAX_KM: 30.0,
    CONF_ARRIVAL_MIN_SPEED: 10.0,
    CONF_ARRIVAL_MARGIN: 10.0,
}

# underfloor works with much cooler water than radiators
DEFAULTS_UNDERFLOOR: Final = {
    CONF_DESIGN_FLOW: 35.0,
    CONF_MAX_FLOW: 45.0,
    CONF_MAX_BOOST: 5.0,
}


def default_value(key: str, emitter: str | None) -> Any:
    """Default of an option for this kind of emitter."""
    if emitter == EMITTER_UNDERFLOOR and key in DEFAULTS_UNDERFLOOR:
        return DEFAULTS_UNDERFLOOR[key]
    return DEFAULTS.get(key)


CONTROL_INTERVAL_S: Final = 30
# after a start or reload: wait this long for the room sensor and the schedule
# before controlling without them; a schedule that disappears later is
# remembered for the same time
INPUT_WAIT_S: Final = 300
# control steps failed in a row before the boiler is left on the plain curve
MAX_STEP_FAILURES: Final = 3
STORE_VERSION: Final = 1
PERSON_STALE_S: Final = 3600
STORE_SAVE_INTERVAL_S: Final = 600
# a room sensor silent for longer is ignored (most battery sensors report at least hourly)
ROOM_SENSOR_STALE_S: Final = 90 * 60
# an outdoor source silent for longer is ignored: no learning on a frozen value
OUTDOOR_SENSOR_STALE_S: Final = 3 * 3600
# minimum flow used until the boiler reports its own (OpenTherm ID 49)
FALLBACK_MIN_FLOW: Final = 40.0
FEEDBACK_RESEND_S: Final = 120
# default name of the room sensor of the gateway, as it appears in its MQTT topics
GATEWAY_INDOOR_SENSOR: Final = "indoor_temp"
# it reads 0 °C for this long: nobody feeds it (the OTGateway automation runs every 30 s,
# the frost protection of the gateway waits 10 minutes)
GATEWAY_INDOOR_ZERO_S: Final = 120
# it has not moved for this long: a forgotten number, not a live sensor
GATEWAY_INDOOR_FROZEN_S: Final = 24 * 3600
# frost limit of the gateway (its default) when it does not report one
FALLBACK_FROST_LIMIT: Final = 5.0
# heating switched on by the gateway itself, against our command: warn after this many in an hour
GATEWAY_STARTS_WARN: Final = 3
