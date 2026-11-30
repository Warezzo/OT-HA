"""Runtime object tying Home Assistant, the controller and the gateway together."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from datetime import timedelta
from typing import Any, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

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
    CONTROL_INTERVAL_S,
    DEFAULTS,
    DOMAIN,
    EMITTER_EXPONENT,
    EMITTER_UNDERFLOOR,
    ROOM_SENSOR_STALE_S,
    STORE_SAVE_INTERVAL_S,
    STORE_VERSION,
)
from .controller import (
    ControlInput,
    ControlMode,
    ControlOutput,
    ControllerConfig,
    HeatingController,
    LearnedParams,
    curve_flow,
)
from .hub import OTGatewayHub

_LOGGER = logging.getLogger(__name__)

PRESET_KEYS = {
    "comfort": CONF_PRESET_COMFORT,
    "eco": CONF_PRESET_ECO,
    "sleep": CONF_PRESET_SLEEP,
    "away": CONF_PRESET_AWAY,
}


def entry_value(entry: ConfigEntry, key: str) -> Any:
    """Option first, then data, then default."""
    if key in entry.options:
        return entry.options[key]
    if key in entry.data:
        return entry.data[key]
    return DEFAULTS.get(key)


def build_config(entry: ConfigEntry) -> ControllerConfig:
    emitter = entry_value(entry, CONF_EMITTER)
    underfloor = emitter == EMITTER_UNDERFLOOR
    horizon = float(entry_value(entry, CONF_HORIZON) or (90.0 if underfloor else 30.0))
    return ControllerConfig(
        prediction_horizon_min=horizon,
        trend_window_min=60.0 if underfloor else 30.0,
        max_boost=float(entry_value(entry, CONF_MAX_BOOST)),
        design_outdoor_temp=float(entry_value(entry, CONF_DESIGN_OUTDOOR)),
        design_flow_temp=float(entry_value(entry, CONF_DESIGN_FLOW)),
        emitter_exponent=EMITTER_EXPONENT.get(emitter, 1.3),
        min_flow_temp=float(entry_value(entry, CONF_MIN_FLOW) or 25.0),
        max_flow_temp=float(entry_value(entry, CONF_MAX_FLOW)),
        kp=float(entry_value(entry, CONF_KP)),
        integral_time_min=float(entry_value(entry, CONF_TI)),
        low_load_enabled=bool(entry_value(entry, CONF_LOW_LOAD)),
        cycle_period_min=float(entry_value(entry, CONF_CYCLE_PERIOD)),
        min_on_time_min=float(entry_value(entry, CONF_MIN_ON)),
        min_off_time_min=float(entry_value(entry, CONF_MIN_OFF)),
        learning_enabled=bool(entry_value(entry, CONF_LEARNING)),
    )


class SmartThermostat:
    """One instance per config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.indoor_entity: str = entry.data[CONF_INDOOR_SENSOR]
        self.outdoor_entity: Optional[str] = entry_value(entry, CONF_OUTDOOR_SENSOR) or None
        self.auto_min_flow = not entry_value(entry, CONF_MIN_FLOW)
        self.cfg = build_config(entry)
        self.controller = HeatingController(self.cfg)
        self.hub = OTGatewayHub(hass, entry.data[CONF_PREFIX], entry_value(entry, CONF_MODULATION_SENSOR))
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")

        self.hvac_on: bool = True
        self.target: float = 20.0
        self.preset: Optional[str] = None
        self.room_temp: Optional[float] = None
        self.outdoor_temp: Optional[float] = None
        self.output: Optional[ControlOutput] = None
        self.started = False

        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._last_save = time.monotonic()
        self._saved_params: Optional[dict[str, Any]] = None
        self._flame_starts: deque[float] = deque()
        self._last_flame: Optional[bool] = None
        self._last_step = 0.0
        self._took_control = False
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        stored = await self._store.async_load()
        if stored and isinstance(stored.get("params"), dict):
            try:
                self.controller.params = LearnedParams(**stored["params"])
                self.controller.params.clamp()
            except TypeError:
                _LOGGER.warning("Ignoring stored parameters with an unknown format")
            integral = stored.get("integral")
            if isinstance(integral, (int, float)):
                limit = self.cfg.integral_limit
                self.controller.state.integral = max(-limit, min(limit, float(integral)))
            self._saved_params = self._snapshot()

        await self.hub.async_start()
        self._unsubs.append(self.hub.add_listener(self._on_hub))
        entities = [self.indoor_entity] + ([self.outdoor_entity] if self.outdoor_entity else [])
        self._unsubs.append(async_track_state_change_event(self.hass, entities, self._on_sensor_change))
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_interval, timedelta(seconds=CONTROL_INTERVAL_S))
        )
        self._unsubs.append(self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop))
        self._read_sensors()
        self.started = True

    async def async_stop(self, fallback: bool = True) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if fallback:
            await self._async_fallback()
        self.hub.async_stop()
        await self._async_save(force=True)

    async def _on_ha_stop(self, _event: Event) -> None:
        await self._async_fallback()
        await self._async_save(force=True)

    async def _async_fallback(self) -> None:
        """Leave the boiler in a safe, self-sufficient state when we stop.

        Without Home Assistant nobody switches the low-load cycles, so the
        gateway is left with heating enabled on the plain curve value.
        """
        if not self.hub.has_data or not self.hvac_on:
            return
        outdoor = self.outdoor_temp if self.outdoor_temp is not None else self.cfg.design_outdoor_temp + 10
        value = curve_flow(self.target, outdoor, self.controller.params, self.cfg.emitter_exponent)
        low, high = self._flow_limits()
        try:
            await self.hub.async_publish_settings(
                {"heating": {"enabled": True, "target": float(round(self.hub.clamp_target(min(max(value, low), high))))}}
            )
        except Exception:  # noqa: BLE001 - best effort while stopping
            _LOGGER.debug("Fallback command not sent", exc_info=True)

    # -------------------------------------------------------------- listeners
    @callback
    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    # ---------------------------------------------------------------- inputs
    @staticmethod
    def _state_float(
        hass: HomeAssistant, entity_id: Optional[str], stale_after_s: Optional[float] = None
    ) -> Optional[float]:
        if not entity_id:
            return None
        state = hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        if stale_after_s is not None:
            seen = getattr(state, "last_reported", None) or state.last_updated
            if (dt_util.utcnow() - seen).total_seconds() > stale_after_s:
                return None
        if entity_id.startswith("weather."):
            value = state.attributes.get(ATTR_TEMPERATURE)
        else:
            value = state.state
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @callback
    def _read_sensors(self) -> None:
        self.room_temp = self._state_float(self.hass, self.indoor_entity, ROOM_SENSOR_STALE_S)
        outdoor = self._state_float(self.hass, self.outdoor_entity)
        if outdoor is not None:
            self.outdoor_temp = outdoor

    @callback
    def _on_sensor_change(self, _event: Event) -> None:
        self._read_sensors()
        if time.monotonic() - self._last_step >= 10:
            self.hass.async_create_task(self.async_step())

    @callback
    def _on_hub(self, what: str) -> None:
        if what == "state":
            flame = self.hub.flame
            now = time.monotonic()
            if flame and self._last_flame is False and not self.hub.dhw_active:
                self._flame_starts.append(now)
            self._last_flame = flame
            while self._flame_starts and now - self._flame_starts[0] > 3600:
                self._flame_starts.popleft()
        if what == "status" and self.hub.online:
            self._took_control = False
            self.hass.async_create_task(self.async_step())
        self._notify()

    async def _on_interval(self, _now: Any) -> None:
        await self.async_step()

    # -------------------------------------------------------------- commands
    async def async_set_hvac(self, on: bool) -> None:
        self.hvac_on = on
        await self.async_step()

    async def async_set_target(self, target: float) -> None:
        self.target = round(float(target), 1)
        self.preset = None
        await self.async_step()

    async def async_set_preset(self, preset: Optional[str]) -> None:
        if preset and preset in PRESET_KEYS:
            self.target = float(entry_value(self.entry, PRESET_KEYS[preset]))
            self.preset = preset
        else:
            self.preset = None
        await self.async_step()

    async def async_reset_learning(self) -> None:
        self.controller.reset_learning()
        await self._async_save(force=True)
        await self.async_step()

    # ------------------------------------------------------------------ loop
    def _flow_limits(self) -> tuple[float, float]:
        low = self.cfg.min_flow_temp
        if self.auto_min_flow:
            candidates = [v for v in (self.hub.boiler_min_flow, self.hub.settings_min_flow) if v]
            if candidates:
                low = max(candidates)
        high = self.cfg.max_flow_temp
        for value in (self.hub.boiler_max_flow, self.hub.settings_max_flow):
            if value and value > low:
                high = min(high, value)
        return low, high

    async def async_step(self) -> None:
        async with self._lock:
            await self._async_step()

    async def _async_step(self) -> None:
        self._last_step = time.monotonic()
        self._read_sensors()
        if not self.hub.has_data:
            self._notify()
            return
        if not self._took_control:
            self._took_control = True
            if self.hub.regulators_enabled:
                _LOGGER.info("Disabling OTGateway equitherm/PID: this integration now drives the flow setpoint")
                await self.hub.async_take_control()

        low, high = self._flow_limits()
        auto_min = low if self.auto_min_flow else None
        self.output = self.controller.step(
            ControlInput(
                now=time.monotonic(),
                enabled=self.hvac_on,
                target=self.target,
                room_temp=self.room_temp,
                outdoor_temp=self.outdoor_temp,
                flow_temp=self.hub.flow_temp,
                dhw_active=self.hub.dhw_active,
                flame=self.hub.flame,
                min_flow_temp=auto_min,
                max_flow_temp=high,
            )
        )
        await self.hub.async_apply(self.output.heating_enabled, self.output.flow_setpoint)
        await self._async_save()
        self._notify()

    def _snapshot(self) -> dict[str, Any]:
        return {
            "params": asdict(self.controller.params),
            "integral": round(self.controller.state.integral, 1),
        }

    async def _async_save(self, force: bool = False) -> None:
        data = self._snapshot()
        if data == self._saved_params:
            return
        if not force and time.monotonic() - self._last_save < STORE_SAVE_INTERVAL_S:
            return
        self._last_save = time.monotonic()
        self._saved_params = data
        await self._store.async_save(data)

    # --------------------------------------------------------------- outputs
    @property
    def mode(self) -> Optional[ControlMode]:
        return self.output.mode if self.output else None

    @property
    def starts_last_hour(self) -> int:
        now = time.monotonic()
        return sum(1 for t in self._flame_starts if now - t <= 3600)

    @property
    def power_kw(self) -> Optional[float]:
        if self.hub.flame is None:
            return None
        if not self.hub.flame:
            return 0.0
        p_min = self.hub.boiler_power_min or float(entry_value(self.entry, CONF_BOILER_MIN_KW))
        p_max = self.hub.boiler_power_max or float(entry_value(self.entry, CONF_BOILER_MAX_KW))
        mod = self.hub.modulation
        if mod is None:
            return None
        return round(p_min + (p_max - p_min) * min(max(mod, 0.0), 100.0) / 100.0, 2)

    @property
    def delta_t(self) -> Optional[float]:
        if self.hub.flow_temp is None or self.hub.return_temp is None:
            return None
        return round(self.hub.flow_temp - self.hub.return_temp, 1)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "config": asdict(self.cfg),
            "params": asdict(self.controller.params),
            "controller_state": asdict(self.controller.state),
            "output": asdict(self.output) if self.output else None,
            "hvac_on": self.hvac_on,
            "target": self.target,
            "room_temp": self.room_temp,
            "outdoor_temp": self.outdoor_temp,
            "flow_limits": self._flow_limits(),
            "gateway_state": self.hub.state,
            "gateway_settings": self.hub.settings,
            "gateway_sensors": self.hub.sensors,
            "gateway_online": self.hub.online,
        }
