"""Config and options flow."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import voluptuous as vol
from homeassistant.components import mqtt
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ARRIVAL_ENABLED,
    CONF_ARRIVAL_MARGIN,
    CONF_ARRIVAL_MAX_KM,
    CONF_ARRIVAL_MIN_SPEED,
    CONF_AWAY_DELAY,
    CONF_BOILER_MAX_KW,
    CONF_BOILER_MIN_KW,
    CONF_CYCLE_PERIOD,
    CONF_DEFAULT_HEAT_RATE,
    CONF_DESIGN_FLOW,
    CONF_DESIGN_OUTDOOR,
    CONF_EMITTER,
    CONF_HORIZON,
    CONF_INDOOR_SENSOR,
    CONF_KP,
    CONF_LEARNING,
    CONF_LOW_LOAD,
    CONF_MAX_BOOST,
    CONF_MAX_FLOW,
    CONF_MIN_FLOW,
    CONF_MIN_OFF,
    CONF_MIN_ON,
    CONF_MODULATION_SENSOR,
    CONF_OUTDOOR_SENSOR,
    CONF_OVERRIDE_HOURS,
    CONF_OVERRIDE_UNTIL_EVENT,
    CONF_PERSONS,
    CONF_PREFIX,
    CONF_PREHEAT_ENABLED,
    CONF_PREHEAT_MARGIN,
    CONF_PREHEAT_MAX_LEAD,
    CONF_PRESENCE_ENABLED,
    CONF_PRESENCE_IN_HEAT,
    CONF_PRESET_AWAY,
    CONF_PRESET_COMFORT,
    CONF_PRESET_ECO,
    CONF_PRESET_SLEEP,
    CONF_SCHEDULE_ENABLED,
    CONF_SCHEDULE_ENTITY,
    CONF_TI,
    DEFAULTS,
    DEFAULTS_UNDERFLOOR,
    DOMAIN,
    EMITTER_RADIATORS,
    EMITTER_UNDERFLOOR,
    OPTIONAL_ENTITY_KEYS,
    default_value,
)

PROBE_TIMEOUT_S = 8

# Home Assistant has no help icon next to a form field, but it shows the field descriptions
# as Markdown, where <details> is allowed: a "❓" line that opens a longer explanation.
# Translations cannot contain HTML (hassfest), so they hold only the texts, as
# "short description{help}question{answer}explanation{end}", and the tags come from here.
HELP_PLACEHOLDERS = {
    "help": "<details><summary>❓ ",
    "answer": "</summary>",
    "end": "</details>",
}


def _num(min_v: float, max_v: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(min=min_v, max=max_v, step=step, mode=selector.NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


TEMP_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
)
OUTDOOR_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain=["sensor", "weather"]))
SCHEDULE_ENTITY = selector.EntitySelector(
    selector.EntitySelectorConfig(domain=["schedule", "input_boolean", "binary_sensor", "switch"])
)
PERSONS = selector.EntitySelector(selector.EntitySelectorConfig(domain="person", multiple=True))
EMITTER = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=[EMITTER_RADIATORS, EMITTER_UNDERFLOOR],
        translation_key="emitter",
        mode=selector.SelectSelectorMode.DROPDOWN,
    )
)


async def _probe_gateway(hass, prefix: str) -> bool:
    """Wait for the retained state/settings message of the gateway."""
    if not await mqtt.async_wait_for_mqtt_client(hass):
        return False
    found = asyncio.Event()

    @callback
    def _received(msg) -> None:
        try:
            data = json.loads(msg.payload)
        except (TypeError, ValueError):
            return
        if isinstance(data, dict):
            found.set()

    unsub_state = await mqtt.async_subscribe(hass, f"{prefix}/state", _received)
    unsub_settings = await mqtt.async_subscribe(hass, f"{prefix}/settings", _received)
    try:
        await asyncio.wait_for(found.wait(), PROBE_TIMEOUT_S)
        return True
    except TimeoutError:
        return False
    finally:
        unsub_state()
        unsub_settings()


class OTGThermostatConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up an OTGateway Smart Thermostat."""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if "mqtt" not in self.hass.config.components:
            return self.async_abort(reason="mqtt_required")

        if user_input is not None:
            prefix = user_input[CONF_PREFIX].strip().strip("/")
            if not prefix or any(c in prefix for c in "+#\0"):
                # MQTT wildcards: every topic would match, and no command could be sent
                errors[CONF_PREFIX] = "invalid_prefix"
            else:
                await self.async_set_unique_id(prefix)
                self._abort_if_unique_id_configured()
                if await _probe_gateway(self.hass, prefix):
                    self._data = {**user_input, CONF_PREFIX: prefix}
                    return await self.async_step_curve()
                errors[CONF_PREFIX] = "no_gateway"

        schema = vol.Schema(
            {
                vol.Required(CONF_PREFIX, default="otgateway"): selector.TextSelector(),
                vol.Required(CONF_INDOOR_SENSOR): TEMP_SENSOR,
                vol.Required(CONF_OUTDOOR_SENSOR): OUTDOOR_SENSOR,
                vol.Required(CONF_EMITTER, default=DEFAULTS[CONF_EMITTER]): EMITTER,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders=HELP_PLACEHOLDERS,
        )

    async def async_step_curve(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Starting curve and maximum flow, with defaults that fit the emitters."""
        if user_input is not None:
            data = {**self._data, **user_input}
            return self.async_create_entry(title=f"OTGateway {data[CONF_PREFIX]}", data=data)
        emitter = self._data[CONF_EMITTER]
        schema = vol.Schema(
            {
                vol.Required(key, default=default_value(key, emitter)): number
                for key, number in (
                    (CONF_DESIGN_OUTDOOR, _num(-30, 15, 0.5, "°C")),
                    (CONF_DESIGN_FLOW, _num(25, 80, 1, "°C")),
                    (CONF_MAX_FLOW, _num(30, 85, 1, "°C")),
                )
            }
        )
        return self.async_show_form(
            step_id="curve", data_schema=schema, description_placeholders=HELP_PLACEHOLDERS
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return OTGThermostatOptionsFlow()


class OTGThermostatOptionsFlow(OptionsFlow):
    """Options in sections: every feature has its own on/off flag and values."""

    _emitter_shown: str | None = None  # new emitter whose defaults the form has already proposed

    def _current(self, key: str) -> Any:
        entry = self.config_entry
        emitter = entry.options.get(CONF_EMITTER, entry.data.get(CONF_EMITTER))
        return entry.options.get(key, entry.data.get(key, default_value(key, emitter)))

    def _form(self, step_id: str, schema: vol.Schema, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        suggested = {k.schema: self._current(k.schema) for k in schema.schema}
        suggested = {k: v for k, v in suggested.items() if v is not None}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors or {},
            description_placeholders=HELP_PLACEHOLDERS,
        )

    def _save(self, user_input: dict[str, Any], schema: vol.Schema) -> ConfigFlowResult:
        options = {**self.config_entry.options, **user_input}
        for key in schema.schema:
            name = key.schema
            if name in OPTIONAL_ENTITY_KEYS and name not in user_input:
                options.pop(name, None)  # field cleared by the user
        return self.async_create_entry(data=options)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["learning", "control", "temperatures", "schedule", "presence"]
        )

    async def _learning_placeholders(self) -> dict[str, str]:
        entry = self.config_entry
        thermostat = getattr(entry, "runtime_data", None)
        na = "—"
        if thermostat is None or not hasattr(thermostat, "learning_report"):
            return dict.fromkeys(
                ("state", "confidence", "hours", "outdoor", "gain", "offset", "integral", "curve", "rates",
                 "episodes", "last", "cooling", "cooling_episodes", "low_load", "low_load_hours", "why",
                 "integral_warning"),
                na,
            )
        rep = thermostat.learning_report()
        language = self.hass.config.language
        translations = await async_get_translations(self.hass, language, "entity", {DOMAIN})
        state = translations.get(
            f"component.{DOMAIN}.entity.sensor.learning_state.state.{rep['state']}", rep["state"]
        )

        def num(value: Any, unit: str = "", digits: int = 1) -> str:
            return na if value is None else f"{value:.{digits}f}{unit}"

        outdoor = (
            f"{rep['outdoor_min']:.1f} … {rep['outdoor_max']:.1f} °C"
            if rep["outdoor_min"] is not None and rep["outdoor_max"] is not None
            else na
        )
        curve = " · ".join(f"{o} °C → {v:.0f} °C" for o, v in rep["curve_at_20"].items())
        rates = " · ".join(
            f"{label}: {num(rep[key], ' °C/h', 2)}"
            for label, key in (
                ("< 5 °C", "heat_up_rate_below_5"),
                ("5–12 °C", "heat_up_rate_5_12"),
                ("> 12 °C", "heat_up_rate_above_12"),
            )
        )
        cool = thermostat.cooling_report()
        cooling = " · ".join(
            f"{label}: {num(cool[key], ' h', 0)}"
            for label, key in (
                ("< 5 °C", "time_constant_below_5"),
                ("5–12 °C", "time_constant_5_12"),
                ("> 12 °C", "time_constant_above_12"),
            )
        )
        last = na
        if rep["last_learned"]:
            last_dt = dt_util.parse_datetime(rep["last_learned"])
            if last_dt:
                last = dt_util.as_local(last_dt).strftime("%Y-%m-%d %H:%M")
        def state_name(key: str) -> str:
            return translations.get(f"component.{DOMAIN}.entity.sensor.learning_state.state.{key}", key)

        why = " · ".join(f"{state_name(k)} {v} %" for k, v in list(rep["learning_shares"].items())[:4]) or na
        integral_warning = ""
        if rep["integral_near_limit"]:
            warnings = await async_get_translations(self.hass, language, "options", {DOMAIN})
            key = "integral_warning_low" if rep["integral"] > 0 else "integral_warning_high"
            text = warnings.get(f"component.{DOMAIN}.options.abort.{key}", "")
            integral_warning = f"\n\n{text}" if text else ""
        return {
            "low_load": num(rep["low_load_bias"], " °C", 1),
            "low_load_hours": num(rep["low_load_learned_hours"], " h"),
            "why": why,
            "integral_warning": integral_warning,
            "state": state,
            "confidence": f"{rep['confidence']} %",
            "hours": num(rep["learned_hours"], " h"),
            "outdoor": outdoor,
            "gain": num(rep["curve_gain"], "", 2),
            "offset": num(rep["curve_offset"], " °C", 1),
            "integral": num(rep["integral"], " °C", 1),
            "curve": curve,
            "rates": rates,
            "episodes": str(rep["heat_up_episodes"]),
            "cooling": cooling,
            "cooling_episodes": str(cool["episodes"]),
            "last": last,
        }

    async def async_step_learning(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_LEARNING): selector.BooleanSelector(),
                vol.Optional("reset_curve", default=False): selector.BooleanSelector(),
                vol.Optional("reset_heat_up", default=False): selector.BooleanSelector(),
                vol.Optional("reset_boiler", default=False): selector.BooleanSelector(),
            }
        )
        if user_input is not None:
            reset_curve = user_input.pop("reset_curve", False)
            reset_heat_up = user_input.pop("reset_heat_up", False)
            reset_boiler = user_input.pop("reset_boiler", False)
            thermostat = getattr(self.config_entry, "runtime_data", None)
            if (reset_curve or reset_heat_up or reset_boiler) and thermostat is not None:
                await thermostat.async_reset_learning(curve=reset_curve, heat_up=reset_heat_up, boiler=reset_boiler)
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        suggested = {CONF_LEARNING: self._current(CONF_LEARNING)}
        return self.async_show_form(
            step_id="learning",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            description_placeholders=await self._learning_placeholders(),
        )

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_OUTDOOR_SENSOR): OUTDOOR_SENSOR,
                vol.Required(CONF_EMITTER): EMITTER,
                vol.Required(CONF_DESIGN_OUTDOOR): _num(-30, 15, 0.5, "°C"),
                vol.Required(CONF_DESIGN_FLOW): _num(25, 80, 1, "°C"),
                vol.Required(CONF_MIN_FLOW): _num(0, 60, 1, "°C"),
                vol.Required(CONF_MAX_FLOW): _num(30, 85, 1, "°C"),
                vol.Required(CONF_LOW_LOAD): selector.BooleanSelector(),
                vol.Required(CONF_CYCLE_PERIOD): _num(15, 120, 1, "min"),
                vol.Required(CONF_MIN_ON): _num(3, 60, 1, "min"),
                vol.Required(CONF_MIN_OFF): _num(3, 60, 1, "min"),
                vol.Required(CONF_KP): _num(0.5, 15, 0.1),
                vol.Required(CONF_TI): _num(20, 600, 5, "min"),
                vol.Required(CONF_MAX_BOOST): _num(0, 30, 1, "°C"),
                vol.Required(CONF_HORIZON): _num(0, 240, 5, "min"),
                vol.Required(CONF_MODULATION_SENSOR): selector.TextSelector(),
                vol.Required(CONF_BOILER_MIN_KW): _num(0.5, 30, 0.1, "kW"),
                vol.Required(CONF_BOILER_MAX_KW): _num(1, 100, 0.5, "kW"),
            }
        )
        if user_input is not None:
            emitter = user_input[CONF_EMITTER]
            if emitter not in (self._current(CONF_EMITTER), self._emitter_shown):
                # other emitters need other flow temperatures: propose them before saving
                self._emitter_shown = emitter
                proposed = {**user_input, **{key: default_value(key, emitter) for key in DEFAULTS_UNDERFLOOR}}
                return self.async_show_form(
                    step_id="control",
                    data_schema=self.add_suggested_values_to_schema(schema, proposed),
                    errors={"base": "emitter_changed"},
                    description_placeholders=HELP_PLACEHOLDERS,
                )
            return self._save(user_input, schema)
        return self._form("control", schema)

    async def async_step_temperatures(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_PRESET_COMFORT): _num(10, 28, 0.5, "°C"),
                vol.Required(CONF_PRESET_ECO): _num(10, 28, 0.5, "°C"),
                vol.Required(CONF_PRESET_SLEEP): _num(10, 28, 0.5, "°C"),
                vol.Required(CONF_PRESET_AWAY): _num(5, 25, 0.5, "°C"),
            }
        )
        if user_input is not None:
            return self._save(user_input, schema)
        return self._form("temperatures", schema)

    async def async_step_schedule(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_SCHEDULE_ENABLED): selector.BooleanSelector(),
                vol.Optional(CONF_SCHEDULE_ENTITY): SCHEDULE_ENTITY,
                vol.Required(CONF_OVERRIDE_UNTIL_EVENT): selector.BooleanSelector(),
                vol.Required(CONF_OVERRIDE_HOURS): _num(0, 48, 0.5, "h"),
                vol.Required(CONF_PREHEAT_ENABLED): selector.BooleanSelector(),
                vol.Required(CONF_PREHEAT_MAX_LEAD): _num(15, 480, 5, "min"),
                vol.Required(CONF_PREHEAT_MARGIN): _num(0, 120, 5, "min"),
                vol.Required(CONF_DEFAULT_HEAT_RATE): _num(0.1, 5, 0.1, "°C/h"),
            }
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_SCHEDULE_ENABLED) and not user_input.get(CONF_SCHEDULE_ENTITY):
                errors[CONF_SCHEDULE_ENTITY] = "schedule_entity_required"
            else:
                return self._save(user_input, schema)
        return self._form("schedule", schema, errors)

    async def async_step_presence(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = vol.Schema(
            {
                vol.Required(CONF_PRESENCE_ENABLED): selector.BooleanSelector(),
                vol.Optional(CONF_PERSONS): PERSONS,
                vol.Required(CONF_AWAY_DELAY): _num(0, 240, 1, "min"),
                vol.Required(CONF_PRESENCE_IN_HEAT): selector.BooleanSelector(),
                vol.Required(CONF_ARRIVAL_ENABLED): selector.BooleanSelector(),
                vol.Required(CONF_ARRIVAL_MAX_KM): _num(1, 300, 1, "km"),
                vol.Required(CONF_ARRIVAL_MIN_SPEED): _num(2, 100, 1, "km/h"),
                vol.Required(CONF_ARRIVAL_MARGIN): _num(0, 120, 5, "min"),
            }
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_PRESENCE_ENABLED) and not user_input.get(CONF_PERSONS):
                errors[CONF_PERSONS] = "persons_required"
            else:
                return self._save(user_input, schema)
        return self._form("presence", schema, errors)
