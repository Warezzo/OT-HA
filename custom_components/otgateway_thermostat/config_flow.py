"""Config and options flow."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import voluptuous as vol

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_BOILER_MAX_KW,
    CONF_BOILER_MIN_KW,
    CONF_CYCLE_PERIOD,
    CONF_DESIGN_FLOW,
    CONF_DESIGN_OUTDOOR,
    CONF_EMITTER,
    CONF_INDOOR_SENSOR,
    CONF_KP,
    CONF_LEARNING,
    CONF_HORIZON,
    CONF_LOW_LOAD,
    CONF_MAX_BOOST,
    CONF_MAX_FLOW,
    CONF_MIN_FLOW,
    CONF_MIN_OFF,
    CONF_MIN_ON,
    CONF_MODULATION_SENSOR,
    CONF_OUTDOOR_SENSOR,
    CONF_PREFIX,
    CONF_PRESET_AWAY,
    CONF_PRESET_COMFORT,
    CONF_PRESET_ECO,
    CONF_PRESET_SLEEP,
    CONF_TI,
    DEFAULTS,
    DOMAIN,
    EMITTER_RADIATORS,
    EMITTER_UNDERFLOOR,
)

PROBE_TIMEOUT_S = 8


def _num(min_v: float, max_v: float, step: float, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(min=min_v, max=max_v, step=step, mode=selector.NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


TEMP_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
)
OUTDOOR_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain=["sensor", "weather"]))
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

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if "mqtt" not in self.hass.config.components:
            return self.async_abort(reason="mqtt_required")

        if user_input is not None:
            prefix = user_input[CONF_PREFIX].strip().strip("/")
            await self.async_set_unique_id(prefix)
            self._abort_if_unique_id_configured()
            if not await _probe_gateway(self.hass, prefix):
                errors[CONF_PREFIX] = "no_gateway"
            else:
                data = {**user_input, CONF_PREFIX: prefix}
                return self.async_create_entry(title=f"OTGateway {prefix}", data=data)

        schema = vol.Schema(
            {
                vol.Required(CONF_PREFIX, default="otgateway"): selector.TextSelector(),
                vol.Required(CONF_INDOOR_SENSOR): TEMP_SENSOR,
                vol.Required(CONF_OUTDOOR_SENSOR): OUTDOOR_SENSOR,
                vol.Required(CONF_EMITTER, default=DEFAULTS[CONF_EMITTER]): EMITTER,
                vol.Required(CONF_DESIGN_OUTDOOR, default=DEFAULTS[CONF_DESIGN_OUTDOOR]): _num(-30, 15, 0.5, "°C"),
                vol.Required(CONF_DESIGN_FLOW, default=DEFAULTS[CONF_DESIGN_FLOW]): _num(25, 80, 1, "°C"),
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return OTGThermostatOptionsFlow()


class OTGThermostatOptionsFlow(OptionsFlow):
    """Tune the controller."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)

        entry = self.config_entry

        def current(key: str) -> Any:
            return entry.options.get(key, entry.data.get(key, DEFAULTS.get(key)))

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
                vol.Required(CONF_LEARNING): selector.BooleanSelector(),
                vol.Required(CONF_KP): _num(0.5, 15, 0.1),
                vol.Required(CONF_TI): _num(20, 600, 5, "min"),
                vol.Required(CONF_MAX_BOOST): _num(0, 30, 1, "°C"),
                vol.Required(CONF_HORIZON): _num(0, 240, 5, "min"),
                vol.Required(CONF_MODULATION_SENSOR): selector.TextSelector(),
                vol.Required(CONF_BOILER_MIN_KW): _num(0.5, 30, 0.1, "kW"),
                vol.Required(CONF_BOILER_MAX_KW): _num(1, 100, 0.5, "kW"),
                vol.Required(CONF_PRESET_COMFORT): _num(10, 28, 0.5, "°C"),
                vol.Required(CONF_PRESET_ECO): _num(10, 28, 0.5, "°C"),
                vol.Required(CONF_PRESET_SLEEP): _num(10, 28, 0.5, "°C"),
                vol.Required(CONF_PRESET_AWAY): _num(5, 25, 0.5, "°C"),
            }
        )
        suggested = {key.schema: current(key.schema) for key in schema.schema}
        suggested = {k: v for k, v in suggested.items() if v is not None}
        return self.async_show_form(step_id="init", data_schema=self.add_suggested_values_to_schema(schema, suggested))
