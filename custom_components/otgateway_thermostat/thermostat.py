"""Runtime object tying Home Assistant, the planner, the controller and the gateway."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    ATTR_TEMPERATURE,
    EVENT_HOMEASSISTANT_STOP,
    STATE_HOME,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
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
    CONTROL_INTERVAL_S,
    DEFAULTS,
    DOMAIN,
    EMITTER_EXPONENT,
    EMITTER_UNDERFLOOR,
    FALLBACK_MIN_FLOW,
    OUTDOOR_SENSOR_STALE_S,
    PERSON_STALE_S,
    ROOM_SENSOR_STALE_S,
    STORE_SAVE_INTERVAL_S,
    STORE_VERSION,
)
from .controller import (
    ControlInput,
    ControllerConfig,
    ControlMode,
    ControlOutput,
    HeatingController,
    LearnedParams,
    curve_flow,
)
from .hub import OTGatewayHub
from .planner import (
    CoolingModel,
    CoolingTracker,
    Decision,
    HeatUpModel,
    Override,
    PersonTracker,
    PlannerConfig,
    PresenceSnapshot,
    ScheduleState,
    TargetReason,
    WarmUpTracker,
    haversine_km,
    override_until,
    presence_snapshot,
    resolve,
)

_LOGGER = logging.getLogger(__name__)

HVAC_OFF = "off"
HVAC_HEAT = "heat"
HVAC_AUTO = "auto"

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
        outdoor_attenuation_min=360.0 if underfloor else 180.0,
        max_boost=float(entry_value(entry, CONF_MAX_BOOST)),
        design_outdoor_temp=float(entry_value(entry, CONF_DESIGN_OUTDOOR)),
        design_flow_temp=float(entry_value(entry, CONF_DESIGN_FLOW)),
        emitter_exponent=EMITTER_EXPONENT.get(emitter, 1.3),
        min_flow_temp=float(entry_value(entry, CONF_MIN_FLOW) or FALLBACK_MIN_FLOW),
        max_flow_temp=float(entry_value(entry, CONF_MAX_FLOW)),
        kp=float(entry_value(entry, CONF_KP)),
        integral_time_min=float(entry_value(entry, CONF_TI)),
        low_load_enabled=bool(entry_value(entry, CONF_LOW_LOAD)),
        cycle_period_min=float(entry_value(entry, CONF_CYCLE_PERIOD)),
        min_on_time_min=float(entry_value(entry, CONF_MIN_ON)),
        min_off_time_min=float(entry_value(entry, CONF_MIN_OFF)),
        learning_enabled=bool(entry_value(entry, CONF_LEARNING)),
    )


def build_planner_config(entry: ConfigEntry) -> PlannerConfig:
    def f(key: str) -> float:
        return float(entry_value(entry, key))

    def b(key: str) -> bool:
        return bool(entry_value(entry, key))

    return PlannerConfig(
        schedule_enabled=b(CONF_SCHEDULE_ENABLED) and bool(entry_value(entry, CONF_SCHEDULE_ENTITY)),
        comfort_temp=f(CONF_PRESET_COMFORT),
        eco_temp=f(CONF_PRESET_ECO),
        preheat_enabled=b(CONF_PREHEAT_ENABLED),
        preheat_max_lead_min=f(CONF_PREHEAT_MAX_LEAD),
        preheat_margin_min=f(CONF_PREHEAT_MARGIN),
        default_heat_rate=f(CONF_DEFAULT_HEAT_RATE),
        override_until_next_event=b(CONF_OVERRIDE_UNTIL_EVENT),
        override_hours=f(CONF_OVERRIDE_HOURS),
        presence_enabled=b(CONF_PRESENCE_ENABLED) and bool(entry_value(entry, CONF_PERSONS)),
        presence_in_heat_mode=b(CONF_PRESENCE_IN_HEAT),
        away_temp=f(CONF_PRESET_AWAY),
        away_delay_min=f(CONF_AWAY_DELAY),
        arrival_enabled=b(CONF_ARRIVAL_ENABLED),
        arrival_max_distance_km=f(CONF_ARRIVAL_MAX_KM),
        arrival_min_speed_kmh=f(CONF_ARRIVAL_MIN_SPEED),
        arrival_margin_min=f(CONF_ARRIVAL_MARGIN),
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
        self.plan_cfg = build_planner_config(entry)
        self.schedule_entity: Optional[str] = (
            entry_value(entry, CONF_SCHEDULE_ENTITY) if self.plan_cfg.schedule_enabled else None
        )
        self.person_entities: list[str] = (
            list(entry_value(entry, CONF_PERSONS) or []) if self.plan_cfg.presence_enabled else []
        )
        self.controller = HeatingController(self.cfg)
        self.hub = OTGatewayHub(hass, entry.data[CONF_PREFIX], entry_value(entry, CONF_MODULATION_SENSOR))
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")

        # user intent (restored by the climate entity)
        self.hvac_mode: str = HVAC_AUTO if self.auto_available else HVAC_HEAT
        self.manual_target: float = 20.0
        self.override: Optional[Override] = None
        self.preset: Optional[str] = None

        # planner state
        self.heat_model = HeatUpModel()
        self._warm_up = WarmUpTracker()
        # free cooling: the floor keeps heating the house for hours after the burner stops
        underfloor = entry_value(entry, CONF_EMITTER) == EMITTER_UNDERFLOOR
        self.cooling_model = CoolingModel()
        self._cooling = CoolingTracker(settle_s=(4 if underfloor else 1) * 3600.0)
        self._persons: dict[str, PersonTracker] = {e: PersonTracker() for e in self.person_entities}
        self._empty_since: Optional[datetime] = None
        # "house empty since" from before a restart, used once presence is known again
        self._restored_empty_since: Optional[datetime] = None
        self.presence: PresenceSnapshot = PresenceSnapshot(anyone_home=None)
        self.decision: Optional[Decision] = None

        # measurements / outputs
        self.room_temp: Optional[float] = None
        self._room_seen: Optional[datetime] = None  # when the room sensor last gave a reading
        self.outdoor_temp: Optional[float] = None
        self.output: Optional[ControlOutput] = None
        self.started = False

        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._last_save = time.monotonic()
        self._saved: Optional[dict[str, Any]] = None
        self._flame_starts: deque[float] = deque()
        self._last_flame: Optional[bool] = None
        # hot water seen in any gateway state since the last control step: a
        # draw shorter than the step interval (washing hands) would otherwise
        # be missed, and the burner pausing after it taken for low-load cycling
        self._dhw_since_step = False
        self._last_step = 0.0
        self._took_control = False
        self._boiler_min_seen: Optional[float] = None
        self._lock = asyncio.Lock()

    # ----------------------------------------------------------- properties
    @property
    def auto_available(self) -> bool:
        return self.plan_cfg.schedule_enabled or self.plan_cfg.presence_enabled

    @property
    def target(self) -> Optional[float]:
        """Effective room target (what the controller is chasing)."""
        if self.decision is not None:
            return self.decision.target
        return self.manual_target if self.hvac_mode != HVAC_OFF else None

    @property
    def display_target(self) -> float:
        target = self.target
        return target if target is not None else self.manual_target

    # ------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        stored = await self._store.async_load()
        if stored:
            if isinstance(stored.get("params"), dict):
                try:
                    self.controller.params = LearnedParams(**stored["params"])
                    self.controller.params.clamp()
                except TypeError:
                    _LOGGER.warning("Ignoring stored parameters with an unknown format")
                else:
                    # stores from 0.5.x have no threshold (classic low load) and a
                    # floor raise of up to 20 °C: clamp it to the current limit
                    p = self.controller.params
                    p.low_load_raise = min(p.low_load_raise, self.cfg.low_load_max_raise)
                    p.low_load_threshold = min(p.low_load_threshold, self.cfg.low_load_max_threshold)
                    p.low_load_run_overshoot = min(p.low_load_run_overshoot, self.cfg.low_load_max_run_overshoot)
            integral = stored.get("integral")
            if isinstance(integral, (int, float)):
                limit = self.cfg.integral_limit
                self.controller.state.integral = max(-limit, min(limit, float(integral)))
            self.heat_model = HeatUpModel.from_dict(stored.get("heat_up"))
            self.cooling_model = CoolingModel.from_dict(stored.get("cooling"))
            if isinstance(stored.get("boiler_min_flow"), (int, float)):
                self._boiler_min_seen = float(stored["boiler_min_flow"])
            if isinstance(stored.get("empty_since"), str) and self._persons:
                empty_since = dt_util.parse_datetime(stored["empty_since"])
                if empty_since is not None and empty_since.tzinfo is not None:
                    self._restored_empty_since = min(empty_since, dt_util.utcnow())
            self._saved = self._snapshot()

        await self.hub.async_start()
        self._unsubs.append(self.hub.add_listener(self._on_hub))
        watched = [self.indoor_entity]
        if self.outdoor_entity:
            watched.append(self.outdoor_entity)
        if self.schedule_entity:
            watched.append(self.schedule_entity)
        watched.extend(self.person_entities)
        self._unsubs.append(async_track_state_change_event(self.hass, watched, self._on_entity_change))
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_interval, timedelta(seconds=CONTROL_INTERVAL_S))
        )
        self._unsubs.append(self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop))
        self._read_sensors()
        self._read_presence()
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

        Without Home Assistant nobody switches the low-load cycles, schedule
        or presence, so the gateway is left with heating enabled on the
        plain curve value for the current room target.
        """
        if not self.hub.has_data or self.hvac_mode == HVAC_OFF:
            return
        target = self.target if self.target is not None else self.manual_target
        outdoor = self.outdoor_temp if self.outdoor_temp is not None else self.controller.state.last_outdoor
        if outdoor is None:
            outdoor = self.cfg.design_outdoor_temp + 10
        value = curve_flow(target, outdoor, self.controller.params, self.cfg.emitter_exponent)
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
        if stale_after_s is not None and _age_s(state) > stale_after_s:
            return None
        value = state.attributes.get(ATTR_TEMPERATURE) if entity_id.startswith("weather.") else state.state
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @callback
    def _read_sensors(self) -> None:
        room = self._state_float(self.hass, self.indoor_entity, ROOM_SENSOR_STALE_S)
        if room is not None:
            self.room_temp = room
            state = self.hass.states.get(self.indoor_entity)
            self._room_seen = getattr(state, "last_reported", None) or state.last_updated
        elif (
            self._room_seen is None
            or (dt_util.utcnow() - self._room_seen).total_seconds() > ROOM_SENSOR_STALE_S
        ):
            self.room_temp = None
        # else: a wireless sensor that drops to "unavailable" for a few minutes
        # keeps its last reading until it is as old as a silent sensor may be.
        # Without this, each drop ran the controller on the curve alone, which
        # lit the burner with the room well above an eco target.
        # None when unavailable or silent: the controller keeps the curve on the
        # last known value but stops learning (state no_outdoor)
        self.outdoor_temp = self._state_float(self.hass, self.outdoor_entity, OUTDOOR_SENSOR_STALE_S)

    def _schedule_state(self) -> ScheduleState:
        if not self.schedule_entity:
            return ScheduleState(on=None)
        state = self.hass.states.get(self.schedule_entity)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return ScheduleState(on=None)
        next_event = state.attributes.get("next_event")
        if isinstance(next_event, str):
            next_event = dt_util.parse_datetime(next_event)
        if isinstance(next_event, datetime) and next_event.tzinfo is None:
            next_event = dt_util.as_utc(next_event)
        return ScheduleState(
            on=state.state == STATE_ON, next_event=next_event if isinstance(next_event, datetime) else None
        )

    def _home_coordinates(self) -> tuple[float, float]:
        zone = self.hass.states.get("zone.home")
        if zone is not None and ATTR_LATITUDE in zone.attributes:
            return float(zone.attributes[ATTR_LATITUDE]), float(zone.attributes[ATTR_LONGITUDE])
        return self.hass.config.latitude, self.hass.config.longitude

    @callback
    def _read_presence(self) -> None:
        if not self._persons:
            self.presence = PresenceSnapshot(anyone_home=None)
            return
        now = time.monotonic()
        home_lat_lon = self._home_coordinates()
        for entity_id, tracker in self._persons.items():
            state = self.hass.states.get(entity_id)
            home: Optional[bool]
            distance: Optional[float] = None
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) or _age_s(state) > 7 * 86400:
                home = None
            else:
                home = state.state == STATE_HOME
                lat, lon = state.attributes.get(ATTR_LATITUDE), state.attributes.get(ATTR_LONGITUDE)
                # any state other than "home" (not_home or another zone) means away
                if not home and lat is not None and lon is not None and _age_s(state) <= PERSON_STALE_S:
                    try:
                        distance = haversine_km(float(lat), float(lon), *home_lat_lon)
                    except (TypeError, ValueError):
                        distance = None
            tracker.update(now, home, distance)

        states = [t.home for t in self._persons.values()]
        anyone = True if any(states) else (False if states and all(s is False for s in states) else None)
        if anyone is False:
            if self._empty_since is None:
                # still empty after a restart or reload: keep counting from when it emptied
                self._empty_since = self._restored_empty_since or dt_util.utcnow()
        else:
            self._empty_since = None
        if anyone is not None:
            self._restored_empty_since = None
        self.presence = presence_snapshot(self._persons, self._empty_since, self.plan_cfg)

    @callback
    def _on_entity_change(self, _event: Event) -> None:
        self._read_sensors()
        self._read_presence()
        if time.monotonic() - self._last_step >= 10:
            self.hass.async_create_task(self.async_step())

    @callback
    def _on_hub(self, what: str) -> None:
        if what == "state":
            flame = self.hub.flame
            now = time.monotonic()
            if self.hub.dhw_active:
                self._dhw_since_step = True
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
        self._read_presence()
        await self.async_step()

    # -------------------------------------------------------------- commands
    async def async_set_hvac_mode(self, mode: str) -> None:
        if mode == HVAC_AUTO and not self.auto_available:
            mode = HVAC_HEAT
        self.hvac_mode = mode
        self.override = None
        await self.async_step()

    async def async_set_target(self, target: float) -> None:
        target = round(float(target), 1)
        self.preset = None
        self._apply_manual(target)
        await self.async_step()

    def _apply_manual(self, target: float) -> None:
        """Heat mode, or auto without schedule: new manual target. Auto with schedule: override."""
        if self.hvac_mode == HVAC_AUTO and self.plan_cfg.schedule_enabled:
            now = dt_util.utcnow()
            self.override = Override(target, override_until(now, self._schedule_state(), self.plan_cfg), now)
        else:
            self.override = None
            self.manual_target = target

    async def async_set_preset(self, preset: Optional[str]) -> None:
        if preset and preset in PRESET_KEYS:
            self.preset = preset
            self._apply_manual(float(entry_value(self.entry, PRESET_KEYS[preset])))
        else:
            self.preset = None
            if self.hvac_mode == HVAC_AUTO:
                self.override = None  # back to the schedule
        await self.async_step()

    async def async_reset_learning(self, curve: bool = True, heat_up: bool = True, boiler: bool = False) -> None:
        if curve:
            self.controller.reset_learning()
        if boiler:
            self.controller.reset_boiler_adaptation()
        if heat_up:
            self.heat_model = HeatUpModel()
            self.cooling_model = CoolingModel()
        await self._async_save(force=True)
        await self.async_step()

    # ------------------------------------------------------- learning report
    def learning_report(self) -> dict[str, Any]:
        """Everything about what has been learned, for sensors and the options page."""
        p = self.controller.params
        state = self.controller.state.learning
        rates = self.heat_model.rates
        return {
            "state": state.value,
            "confidence": self.controller.confidence(),
            "learned_hours": round(p.learned_seconds / 3600.0, 1),
            "outdoor_min": p.outdoor_min,
            "outdoor_max": p.outdoor_max,
            "last_learned": (
                dt_util.utc_from_timestamp(p.last_learned).isoformat() if p.last_learned else None
            ),
            "curve_gain": round(p.gain, 3),
            "curve_offset": round(p.offset, 2),
            "integral": round(self.controller.state.integral, 2),
            "curve_at_20": self.controller.curve_points(),
            "low_load_raise": p.low_load_raise,
            "low_load_threshold": p.low_load_threshold,
            "low_load_run_overshoot": p.low_load_run_overshoot,
            "heat_up_rate_below_5": None if rates[0] is None else round(rates[0], 2),
            "heat_up_rate_5_12": None if rates[1] is None else round(rates[1], 2),
            "heat_up_rate_above_12": None if rates[2] is None else round(rates[2], 2),
            "heat_up_gap_exponent": round(self.heat_model.exponent, 2),
            "heat_up_episodes": self.heat_model.episodes,
            "heat_up_rejected": self.heat_model.rejected,
        }

    async def async_remove_data(self) -> None:
        """Delete the learned data (integration removed)."""
        await self._store.async_remove()

    # ------------------------------------------------------------------ loop
    def _flow_limits(self) -> tuple[float, float]:
        """Flow limits. Never below the boiler minimum, even before the boiler reports it.

        Right after a gateway reboot the boiler minimum (ID 49) can read 0 for a
        while: the last known value (persisted) or 40 °C is used instead of the
        much lower gateway setting.
        """
        low = self.cfg.min_flow_temp
        if self.auto_min_flow:
            boiler_min = self.hub.boiler_min_flow
            if boiler_min:
                self._boiler_min_seen = boiler_min
            else:
                boiler_min = self._boiler_min_seen or FALLBACK_MIN_FLOW
            low = max(boiler_min, self.hub.settings_min_flow or 0.0)
        else:
            # the option replaces the boiler minimum (ID 49), but the gateway
            # still clamps every command to its own minimum: plan with that floor
            low = max(low, self.hub.settings_min_flow or 0.0)
        high = self.cfg.max_flow_temp
        for value in (self.hub.boiler_max_flow, self.hub.settings_max_flow):
            if value and value > low:
                high = min(high, value)
        return low, high

    async def async_step(self) -> None:
        async with self._lock:
            await self._async_step()

    def _plan(self) -> Decision:
        now = dt_util.utcnow()
        if self.override is not None and self.override.until is not None and now >= self.override.until:
            self.override = None
            self.preset = None
        return resolve(
            now=now,
            hvac=self.hvac_mode,
            manual_target=self.manual_target,
            override=self.override,
            schedule=self._schedule_state(),
            presence=self.presence,
            room=self.room_temp,
            outdoor=self.outdoor_temp,
            model=self.heat_model,
            cfg=self.plan_cfg,
            preheat_latch=self.decision.preheat_until if self.decision else None,
        )

    async def _async_step(self) -> None:
        self._last_step = time.monotonic()
        self._read_sensors()
        self.decision = self._plan()
        if not self.hub.has_data:
            self._notify()
            return
        if not self._took_control:
            self._took_control = True
            if self.hub.regulators_enabled:
                _LOGGER.info("Disabling OTGateway equitherm/PID: this integration now drives the flow setpoint")
                await self.hub.async_take_control()

        low, high = self._flow_limits()
        target = self.decision.target
        now_mono = time.monotonic()
        dhw_active = self.hub.dhw_active or self._dhw_since_step
        self._dhw_since_step = False
        self.output = self.controller.step(
            ControlInput(
                now=now_mono,
                enabled=target is not None,
                target=target if target is not None else self.manual_target,
                room_temp=self.room_temp,
                outdoor_temp=self.outdoor_temp,
                flow_temp=self.hub.flow_temp,
                dhw_active=dhw_active,
                flame=self.hub.flame,
                min_flow_temp=low,
                max_flow_temp=high,
                fault=self.hub.fault,
            )
        )
        # heat demand, not the burner command: a low-load off phase does not end a warm-up
        episode = self._warm_up.update(
            now_mono, self.room_temp, target, self.outdoor_temp, self.output.heat_demand
        )
        if episode is not None:
            rate, outdoor = episode
            accepted = self.heat_model.record(rate, outdoor, self._warm_up.last_gap, self._warm_up.last_hours)
            _LOGGER.debug(
                "Heat-up episode: %.2f °C/h at %s °C outdoor (%s)", rate, outdoor, "used" if accepted else "outlier"
            )
        # free cooling: heat reaches the rooms while heating is enabled (the pump
        # runs) or the burner is on outside hot water
        heating = self.output.heating_enabled or bool(self.hub.flame and not self.hub.dhw_active)
        cooled = self._cooling.update(now_mono, self.room_temp, self.outdoor_temp, heating, self._daylight())
        if cooled is not None:
            k, outdoor, details = cooled
            accepted = self.cooling_model.record(k, outdoor)
            k_used = min(max(k, CoolingModel.RATE_MIN), CoolingModel.RATE_MAX)
            self.cooling_model.last = {
                **details,
                "time_constant": round(1.0 / k_used, 1),
                "outdoor": round(outdoor, 1),
                "used": accepted,
                "at": dt_util.utcnow().isoformat(),
            }
            _LOGGER.debug("Cooling episode: %s (%s)", details, "used" if accepted else "outlier")
        await self.hub.async_apply(self.output.heating_enabled, self.output.flow_setpoint)
        await self._async_save()
        self._notify()

    def _daylight(self) -> Optional[bool]:
        """Sun above the horizon (sun.sun), None when unknown."""
        sun = self.hass.states.get("sun.sun")
        if sun is None or sun.state not in ("above_horizon", "below_horizon"):
            return None
        return sun.state == "above_horizon"

    def _snapshot(self) -> dict[str, Any]:
        empty_since = self._empty_since or self._restored_empty_since
        return {
            "params": asdict(self.controller.params),
            "integral": round(self.controller.state.integral, 1),
            "heat_up": self.heat_model.as_dict(),
            "cooling": self.cooling_model.as_dict(),
            "boiler_min_flow": self._boiler_min_seen,
            "empty_since": empty_since.isoformat() if empty_since else None,
        }

    async def async_flush(self) -> None:
        """Write the learned data now (before a backup)."""
        await self._async_save(force=True)

    async def _async_save(self, force: bool = False) -> None:
        data = self._snapshot()
        if data == self._saved:
            return
        if not force and time.monotonic() - self._last_save < STORE_SAVE_INTERVAL_S:
            return
        self._last_save = time.monotonic()
        self._saved = data
        await self._store.async_save(data)

    # --------------------------------------------------------------- outputs
    @property
    def mode(self) -> Optional[ControlMode]:
        return self.output.mode if self.output else None

    @property
    def reason(self) -> Optional[TargetReason]:
        return self.decision.reason if self.decision else None

    @property
    def heat_up_rate(self) -> float:
        return round(self.heat_model.rate(self.outdoor_temp, self.plan_cfg.default_heat_rate), 2)

    @property
    def house_time_constant(self) -> Optional[float]:
        tau = self.cooling_model.time_constant(self.outdoor_temp)
        return None if tau is None else round(tau, 1)

    def cooling_report(self) -> dict[str, Any]:
        """What the free-cooling model has learned, for the sensor."""
        m = self.cooling_model
        rate = (
            m.cooling_rate(self.room_temp, self.outdoor_temp)
            if self.room_temp is not None and self.outdoor_temp is not None
            else None
        )

        def tau(k: Optional[float]) -> Optional[float]:
            return None if k is None else round(1.0 / k, 1)

        return {
            "cooling_rate_now": None if rate is None else round(rate, 2),
            "time_constant_below_5": tau(m.rates[0]),
            "time_constant_5_12": tau(m.rates[1]),
            "time_constant_above_12": tau(m.rates[2]),
            "episodes": m.episodes,
            "rejected": m.rejected,
            "last_episode": m.last,
        }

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
            "planner_config": asdict(self.plan_cfg),
            "params": asdict(self.controller.params),
            "heat_up_model": self.heat_model.as_dict(),
            "cooling_model": self.cooling_model.as_dict(),
            "controller_state": {
                k: v for k, v in asdict(self.controller.state).items() if not isinstance(v, deque)
            },
            "output": asdict(self.output) if self.output else None,
            "decision": asdict(self.decision) if self.decision else None,
            "presence": asdict(self.presence),
            "hvac_mode": self.hvac_mode,
            "manual_target": self.manual_target,
            "override": asdict(self.override) if self.override else None,
            "room_temp": self.room_temp,
            "outdoor_temp": self.outdoor_temp,
            "flow_limits": self._flow_limits(),
            "gateway_state": self.hub.state,
            "gateway_settings": self.hub.settings,
            "gateway_sensors": self.hub.sensors,
            "gateway_online": self.hub.online,
        }


def _age_s(state: State) -> float:
    seen = getattr(state, "last_reported", None) or state.last_updated
    return (dt_util.utcnow() - seen).total_seconds()
