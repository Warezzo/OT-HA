"""Heating control logic for OTGateway Smart Thermostat.

This module has no Home Assistant dependency so it can be unit tested and
simulated on its own.

Control chain
-------------
1. **Heating curve.** A physical radiator curve gives the flow temperature
   needed to hold the room at target for the current outdoor temperature::

       flow = target + offset + gain * (target - outdoor) ** (1 / n)

   (n = 1.3 for radiators, 1.1 for underfloor heating).
2. **Room trend and prediction.** The room temperature slope (°C/h) is
   estimated by least squares over the last 30 minutes and the room
   temperature is projected ``prediction_horizon`` minutes ahead.
3. **Dynamic flow.** A proportional term acts on the *predicted* error, so
   the flow rises while the room falls behind and is reduced early while the
   room is already climbing towards the target (no overshoot after a
   set-back).  A warm-up boost lifts the flow while the room is far below
   target; it rises at once and, below target, falls at a bounded rate so
   the boiler does not stop and restart while the walls are still cold.  An integral term, active only near the target and only when
   the trend is not already closing the gap, removes the residual error.
   The result is the "requested flow temperature", a continuous value that
   may be lower than what the boiler can deliver.
4. **Self-tuning.** While the room is stable the integral is slowly moved
   into the curve parameters (normalised LMS), so over the season the curve
   learns the house and the integral stays close to zero.  A room that
   cycles around the target (overshoot blocks, fast air) is never stable for
   an hour: there the mean integral of 2-hour windows is used, when the
   window's mean error and net change are small and low load is rare.
5. **Cycles.** Above the low-load threshold the boiler modulates on the
   requested flow.  Below it the controller runs long time-proportional
   on/off cycles at the floor; the duty cycle comes from the radiator
   heat-emission law.  Minimum on/off times are always respected and phase
   timers start only when the boiler has actually switched.  A boiler seen
   cycling by itself while modulating (minimum power above the load) is
   *burner-limited*: the threshold rises above the request, and each on
   phase is one burner run hotter than the request, started when the room
   asks for it.
6. **Overshoot protection.** Heating stops when the room is above target by
   ``overshoot_off`` or is predicted to get there, and resumes when it is
   back close to target.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field, fields, replace
from enum import StrEnum
from typing import Any, Optional


class ControlMode(StrEnum):
    """What the controller is doing."""

    OFF = "off"
    WARM_UP = "warm_up"
    MODULATING = "modulating"
    LOW_LOAD_ON = "low_load_on"
    LOW_LOAD_OFF = "low_load_off"
    SATISFIED = "satisfied"
    NO_SENSOR = "no_sensor"


class LearningState(StrEnum):
    """Why the curve is (or is not) learning right now."""

    LEARNING = "learning"
    LEARNING_WINDOW = "learning_window"  # the last 2-hour window was learned, the next is collecting
    DISABLED = "disabled"
    HEATING_OFF = "heating_off"
    NO_ROOM_SENSOR = "no_room_sensor"
    NO_OUTDOOR = "no_outdoor"
    HOT_WATER = "hot_water"
    BOILER_UNAVAILABLE = "boiler_unavailable"  # fault, or gateway/boiler not connected
    ROOM_NOT_STABLE = "room_not_stable"
    SETTLING = "settling"
    AFTER_TARGET_CHANGE = "after_target_change"
    OUTDOOR_CHANGING = "outdoor_changing"
    LEARNING_LOW_LOAD = "learning_low_load"  # the last window, in low-load cycling, taught the cycle correction


LOW_LOAD_BIAS_MAX = 15.0  # °C

# thresholds used to summarise how much the curve has learned
CONFIDENCE_HOURS = 24.0  # learned hours for full weight
CONFIDENCE_OUTDOOR_SPAN = 8.0  # °C of outdoor range for full weight


@dataclass
class ControllerConfig:
    """Static configuration of the controller."""

    # Heating curve (initial values, then learned)
    design_outdoor_temp: float = 0.0
    design_flow_temp: float = 55.0
    design_room_temp: float = 20.0
    emitter_exponent: float = 1.3

    # Flow temperature limits
    min_flow_temp: float = 40.0  # used until the boiler reports its own minimum
    max_flow_temp: float = 70.0

    # Room correction
    kp: float = 4.0  # °C of flow per °C of (predicted) room error
    integral_time_min: float = 120.0
    integral_limit: float = 12.0
    integral_band: float = 1.0  # integrate only when |error| is below this
    warm_up_start: float = 0.1  # predicted error where the warm-up boost starts
    warm_up_full: float = 0.6  # predicted error where the boost is complete
    max_boost: float = 20.0  # max °C added on top of the curve by the warm-up boost
    max_correction: float = 20.0  # max °C the room correction (P + I) moves the flow from the curve
    # the boost rises at once but falls by at most max_boost over this many
    # prediction horizons while the room is below target (no relapse after landing)
    warm_up_release_horizons: float = 4.0
    filter_time_s: float = 300.0  # smoothing of the requested flow (sensor noise)

    # Outdoor temperature seen by the curve: mix of actual and attenuated
    # (the building reacts slowly to outdoor changes)
    outdoor_attenuation_min: float = 180.0  # ~3 h radiators, ~6 h underfloor
    outdoor_mix: float = 1.0  # share of the actual value in the effective outdoor (1 = no attenuation)
    learning_max_outdoor_swing: float = 3.0  # no learning while actual and attenuated differ more

    # Room trend / prediction
    prediction_horizon_min: float = 30.0  # 30 radiators, ~90 underfloor
    trend_window_min: float = 30.0
    max_prediction: float = 1.0  # cap of the predicted change, °C

    # Room overshoot protection
    overshoot_off: float = 0.4  # stop heating at target + this
    overshoot_on: float = 0.1  # resume at target + this

    # Low-load cycling
    low_load_enabled: bool = True
    low_load_hysteresis: float = 2.0  # leave low load when requested >= floor + this
    cycle_period_min: float = 45.0
    min_on_time_min: float = 12.0
    min_off_time_min: float = 10.0
    max_off_time_min: float = 90.0
    min_duty: float = 0.05
    # Adaptive low load, learned from the flame (the boiler stopping by itself
    # while heating is requested):
    # - the floor (on-phase flow of classic low load) and, on a burner-limited
    #   boiler, the run overshoot follow the cycle length and the room peak;
    # - the threshold below which low load is used rises when the boiler
    #   cycles by itself while modulating (minimum power above the load).
    low_load_adaptive: bool = True
    low_load_max_raise: float = 15.0  # floor, °C above the boiler minimum
    low_load_max_run_overshoot: float = 20.0  # burner-limited runs, °C above the request
    low_load_max_threshold: float = 30.0  # low-load threshold, °C above the boiler minimum
    low_load_cycling_stops: int = 3  # stops while modulating ...
    low_load_cycling_window_min: float = 60.0  # ... within this time raise the threshold
    low_load_hot_stop_margin: float = 1.0  # a stop counts only with the flow this close to the setpoint
    low_load_threshold_lower_h: float = 6.0  # modulating near the threshold without stops: lower it
    low_load_clean_phases_to_lower: int = 6
    low_load_clean_flame_min: float = 5.0  # an on phase is clean after this much flame without a stop
    low_load_adapt_cycles: int = 3  # cycles judged together
    low_load_max_peak: float = 0.3  # a run must not warm the room more than this above target
    # after hot water the primary circuit is hot and the burner waits: not cycling
    dhw_flame_ignore_min: float = 10.0

    # Self-tuning
    learning_enabled: bool = True
    learning_rate: float = 0.002
    learning_max_error: float = 0.3  # room error band considered stable
    learning_max_trend: float = 0.15  # °C/h, room considered stable below this
    learning_settle_min: float = 60.0  # stable minutes before learning
    learning_after_target_change_min: float = 240.0  # walls are still charging/discharging
    # averaged learning: a room that cycles around the target (overshoot blocks,
    # fast air) is never stable for an hour, but over a window its mean error and
    # net change are small and the integral holds the curve error
    learning_window_min: float = 120.0
    # windows with more low-load time than this teach the cycle correction
    # (low_load_bias) instead of the curve: in low load the integral measures
    # how far the duty of the cycles is from the heat the room needs
    learning_max_low_load_share: float = 0.25
    learning_low_load_weight: float = 0.5  # how fast the correction follows (vs the curve)
    learning_stats_half_life_h: float = 72.0

    # Writes towards the gateway (each accepted change is a flash write)
    setpoint_min_interval_s: float = 300.0
    setpoint_fast_delta: float = 3.0  # bigger changes sent at once after a target change
    setpoint_fast_window_s: float = 180.0


@dataclass
class LearnedParams:
    """Parameters learned by the self-tuning, persisted between restarts."""

    gain: float
    offset: float = 0.0
    # extra °C above the minimum flow used during low-load on phases
    low_load_raise: float = 0.0
    # extra °C above the minimum flow below which low load is used; above 0 the
    # boiler has been seen cycling by itself while modulating (burner-limited)
    low_load_threshold: float = 0.0
    # burner-limited low load: °C above the request of each run
    low_load_run_overshoot: float = 0.0
    # °C added to the request when it is turned into low-load cycles: learned
    # from the integral over low-load windows, so the cycles deliver what the
    # room needs without bending the curve (which stays the one for continuous
    # modulation).  When it is positive the house needs more than the curve
    # gives, so outside low load it is carried by the integral (_place_bias)
    low_load_bias: float = 0.0
    low_load_learned_seconds: float = 0.0
    # learning statistics
    learned_seconds: float = 0.0
    outdoor_min: Optional[float] = None
    outdoor_max: Optional[float] = None
    last_learned: Optional[float] = None  # unix time of the last learning step

    GAIN_MIN = 0.5
    GAIN_MAX = 10.0
    OFFSET_MIN = -12.0
    OFFSET_MAX = 12.0

    @classmethod
    def from_stored(cls, data: dict[str, Any]) -> LearnedParams:
        """Parameters read from disk; raises TypeError or ValueError if they cannot be used."""
        # "samples" was a counter nobody read (up to 0.6)
        params = cls(**{k: v for k, v in data.items() if k != "samples"})
        optional = ("outdoor_min", "outdoor_max", "last_learned")
        for f in fields(cls):
            value = getattr(params, f.name)
            if value is None and f.name in optional:
                continue
            # a NaN is written to disk as null: used as it is, it would break every control step
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{f.name} is not a number: {value!r}")
        params.clamp()
        return params

    def clamp(self) -> None:
        self.gain = min(max(self.gain, self.GAIN_MIN), self.GAIN_MAX)
        self.offset = min(max(self.offset, self.OFFSET_MIN), self.OFFSET_MAX)
        self.low_load_raise = max(self.low_load_raise, 0.0)
        self.low_load_threshold = max(self.low_load_threshold, 0.0)
        self.low_load_run_overshoot = max(self.low_load_run_overshoot, 0.0)


@dataclass
class ControlInput:
    """Measurements available at each control step."""

    now: float  # monotonic seconds
    enabled: bool  # climate entity in heat mode
    target: float
    room_temp: Optional[float]
    outdoor_temp: Optional[float]
    flow_temp: Optional[float] = None
    dhw_active: bool = False
    flame: Optional[bool] = None
    min_flow_temp: Optional[float] = None  # from the boiler (ID 49): replaces the configured value
    max_flow_temp: Optional[float] = None
    fault: bool = False  # boiler fault active
    heat_available: bool = True  # False: fault, or gateway/boiler not connected (nothing to learn from)


@dataclass
class ControlOutput:
    """What should be sent to the gateway."""

    heating_enabled: bool
    flow_setpoint: float  # integer °C, what OTGateway will use
    mode: ControlMode
    requested_flow: Optional[float] = None
    curve_flow: Optional[float] = None
    duty: Optional[float] = None
    p_term: float = 0.0
    i_term: float = 0.0
    room_trend: Optional[float] = None  # °C/h
    room_predicted: Optional[float] = None
    floor_flow: Optional[float] = None
    threshold_flow: Optional[float] = None
    boost: float = 0.0
    phase_remaining_s: Optional[float] = None

    @property
    def heat_demand(self) -> bool:
        """The room still wants heat, even while the burner is in a low-load off phase."""
        return self.mode not in (ControlMode.OFF, ControlMode.SATISFIED)


def initial_gain(cfg: ControllerConfig) -> float:
    """Curve gain that passes through the configured design point."""
    delta = max(cfg.design_room_temp - cfg.design_outdoor_temp, 1.0)
    return (cfg.design_flow_temp - cfg.design_room_temp) / (delta ** (1.0 / cfg.emitter_exponent))


def curve_x(target: float, outdoor: float, exponent: float) -> float:
    """Transformed temperature difference used by the curve."""
    return max(target - outdoor, 0.0) ** (1.0 / exponent)


def curve_flow(target: float, outdoor: float, params: LearnedParams, exponent: float) -> float:
    """Flow temperature given by the heating curve."""
    return target + params.offset + params.gain * curve_x(target, outdoor, exponent)


def low_load_duty(requested: float, room: float, on_flow: float, exponent: float) -> float:
    """Fraction of time to run at ``on_flow`` to emit the heat of ``requested``.

    Radiator output is proportional to (flow - room) ** n, so the average
    output of on/off cycles at ``on_flow`` matches a continuous ``requested``
    flow when duty = ((requested - room) / (on_flow - room)) ** n.
    """
    span = on_flow - room
    if span <= 0.5:
        return 1.0
    ratio = (requested - room) / span
    if ratio <= 0:
        return 0.0
    return min(ratio**exponent, 1.0)


class RoomTrend:
    """Least-squares slope of the room temperature over a sliding window."""

    def __init__(self, window_s: float) -> None:
        self.window_s = window_s
        self._samples: deque[tuple[float, float]] = deque()

    def reset(self) -> None:
        self._samples.clear()

    def add(self, now: float, value: float) -> None:
        if self._samples and now - self._samples[-1][0] < 1.0:
            self._samples[-1] = (now, value)
        else:
            self._samples.append((now, value))
        while self._samples and now - self._samples[0][0] > self.window_s:
            self._samples.popleft()

    def slope_per_hour(self) -> float:
        """°C/h, 0 until the window holds at least a third of its length."""
        n = len(self._samples)
        if n < 3:
            return 0.0
        t0 = self._samples[0][0]
        span = self._samples[-1][0] - t0
        if span < self.window_s / 3:
            return 0.0
        mean_t = sum(t - t0 for t, _ in self._samples) / n
        mean_v = sum(v for _, v in self._samples) / n
        num = sum((t - t0 - mean_t) * (v - mean_v) for t, v in self._samples)
        den = sum((t - t0 - mean_t) ** 2 for t, _ in self._samples)
        if den <= 0:
            return 0.0
        return max(-3.0, min(3.0, num / den * 3600.0))


@dataclass
class _State:
    integral: float = 0.0
    last_time: Optional[float] = None
    last_outdoor: Optional[float] = None
    last_target: Optional[float] = None
    target_changed_at: float = 0.0
    stable_since: Optional[float] = None
    trend: float = 0.0
    filtered: Optional[float] = None
    learning: LearningState = LearningState.HEATING_OFF
    outdoor_att: Optional[float] = None
    boost: float = 0.0  # warm-up boost applied at the last step (released at a bounded rate)

    heating_on: bool = False
    heating_changed_at: float = -1e9
    blocked: bool = False
    low_load: bool = False

    # low-load cycle
    phase_on: bool = False
    phase_end: float = 0.0
    phase_planned: float = 0.0
    phase_flame_lost: bool = False
    phase_flame_seen: bool = False
    phase_flame_s: float = 0.0  # flame seconds in the current on phase
    phase_dhw_s: float = 0.0  # hot-water seconds in the current on phase (no heat to the house)
    phase_flow: Optional[float] = None  # flow of the current/next on phase
    clean_phases: int = 0
    dhw_seen_at: float = -1e9
    flame_flow: Optional[float] = None  # flow temperature at the last step with the flame on
    # run + off cycles that ended with the burner stopping (or a block)
    cycle_started_at: Optional[float] = None
    cycle_peak: Optional[float] = None  # highest room temperature of the cycle
    burn_cycle: bool = False
    cycles: list = field(default_factory=list)  # (cycle s, room peak above target) not yet judged
    cycles_burner_limited: bool = False  # mode the cycles were collected in
    # threshold
    modulating_stops: deque = field(default_factory=deque)
    threshold_quiet_s: float = 0.0

    # averaged learning window
    win_start: Optional[float] = None
    win_s: float = 0.0
    win_room: float = 0.0  # room temperature at the start
    win_err: float = 0.0  # integrals over time of error, integral term, curve x
    win_i: float = 0.0
    win_x: float = 0.0
    win_outdoor: float = 0.0
    win_low_s: float = 0.0
    win_learned_s: float = 0.0  # seconds learned by the stable path
    win_burner_limited: bool = False
    win_learned: bool = False  # the last window was learned
    win_low_learned: bool = False  # ... and it was a low-load one
    # part of the integral that is the cycle correction, moved there while modulating
    bias_in_integral: float = 0.0
    # seconds spent in each learning state, decaying (half-life learning_stats_half_life_h)
    learning_time: dict[str, float] = field(default_factory=dict)

    # setpoint writes
    sent_setpoint: Optional[float] = None
    sent_setpoint_at: float = -1e9


@dataclass(frozen=True)
class _Request:
    """What one step asks for: the flow, how it was built and the low-load limits."""

    room: float
    predicted: float
    error: float
    error_pred: float
    curve: float
    p_term: float
    boost_ramp: float  # warm-up boost before the slow release
    boost: float
    requested: float
    floor: float
    threshold: float  # low load is used below this requested flow
    burner_limited: bool


@dataclass
class HeatingController:
    """Stateful controller, call :meth:`step` periodically (e.g. every 30 s)."""

    cfg: ControllerConfig
    params: LearnedParams = field(default=None)  # type: ignore[assignment]
    state: _State = field(default_factory=_State)

    def __post_init__(self) -> None:
        if self.params is None:
            self.params = LearnedParams(gain=initial_gain(self.cfg))
        self.params.clamp()
        self._trend = RoomTrend(self.cfg.trend_window_min * 60)

    # ------------------------------------------------------------------ helpers
    def reset_learning(self) -> None:
        # boiler properties, not house: keep them
        p = self.params
        self.params = LearnedParams(
            gain=initial_gain(self.cfg),
            low_load_raise=p.low_load_raise,
            low_load_threshold=p.low_load_threshold,
            low_load_run_overshoot=p.low_load_run_overshoot,
        )
        self.state.integral = self.state.bias_in_integral = 0.0

    def reset_boiler_adaptation(self) -> None:
        """Forget what low load learned about the boiler (e.g. after replacing it)."""
        p = self.params
        p.low_load_raise = p.low_load_threshold = p.low_load_run_overshoot = 0.0
        st = self.state
        st.modulating_stops.clear()
        st.cycles.clear()
        st.clean_phases = 0
        st.threshold_quiet_s = 0.0

    def _limits(self, inp: ControlInput) -> tuple[float, float]:
        # the boiler minimum, when known, replaces the configured one (which is
        # only a fallback until the boiler reports it): it may well be below 40 °C
        low = inp.min_flow_temp if inp.min_flow_temp is not None else self.cfg.min_flow_temp
        high = self.cfg.max_flow_temp
        if inp.max_flow_temp is not None and inp.max_flow_temp > low:
            high = min(high, inp.max_flow_temp)
        # the configured maximum is a hard limit: a higher minimum reported by
        # the boiler (or a wrong value) must not push the flow above it
        return min(low, high), high

    def _correction(self, p_term: float, integral: float, boost: float) -> float:
        """°C added to the curve.

        P + I can be negative (flow below the curve when the room is above or
        climbing towards the target).  The warm-up boost only raises it: it is a
        floor while active, never when it is zero.  P + I has its own limit, so
        a small (or no) boost does not take the room correction away.
        """
        limit = self.cfg.max_correction
        correction = max(-limit, min(limit, p_term + integral))
        return max(correction, boost) if boost > 0 else correction

    def _set_heating(self, on: bool, now: float) -> None:
        st = self.state
        if on != st.heating_on:
            st.heating_on = on
            st.heating_changed_at = now
            if on:
                # the flame seen before the pause says nothing about this run: a
                # burner slow to relight is not a burner that stopped by itself
                st.phase_flame_seen = False
                st.phase_flame_lost = False

    def _can_switch(self, on: bool, now: float) -> bool:
        """Respect minimum on/off times."""
        elapsed = now - self.state.heating_changed_at
        if on and not self.state.heating_on:
            return elapsed >= self.cfg.min_off_time_min * 60
        if not on and self.state.heating_on:
            return elapsed >= self.cfg.min_on_time_min * 60
        return True

    def _switch(self, on: bool, now: float, force: bool = False) -> None:
        if force or self._can_switch(on, now):
            self._set_heating(on, now)

    def _setpoint(self, value: float, now: float, force: bool = False) -> float:
        """Integer setpoint, rate limited unless the change is large."""
        value = float(round(value))
        st = self.state
        if st.sent_setpoint is None:
            st.sent_setpoint = value
            st.sent_setpoint_at = now
            return value
        if value == st.sent_setpoint:
            return value
        fast = (
            now - st.target_changed_at <= self.cfg.setpoint_fast_window_s
            and abs(value - st.sent_setpoint) >= self.cfg.setpoint_fast_delta
        )
        if force or fast or now - st.sent_setpoint_at >= self.cfg.setpoint_min_interval_s:
            st.sent_setpoint = value
            st.sent_setpoint_at = now
        return st.sent_setpoint

    # --------------------------------------------------------------------- step
    def step(self, inp: ControlInput) -> ControlOutput:
        """One control step: inputs, request (curve + correction), then on/off and setpoint."""
        st = self.state
        now = inp.now
        dt = 0.0 if st.last_time is None else max(0.0, min(now - st.last_time, 600.0))
        st.last_time = now
        low, high = self._limits(inp)
        self._track_target(inp.target, now)
        outdoor = self._track_outdoor(inp.outdoor_temp, dt)

        if not inp.enabled:
            return self._heating_off(low, now)
        if inp.room_temp is None:
            return self._curve_only(inp, outdoor, low, high)

        r = self._request(inp, inp.room_temp, outdoor, low, high, dt)
        # the stateless ramp: a held boost must not hide a burner cycling by itself
        self._watch_flame(inp, r.requested, low, r.threshold, r.boost_ramp, now, dt)
        if st.low_load and st.cycle_started_at is not None:
            st.cycle_peak = r.room if st.cycle_peak is None else max(st.cycle_peak, r.room)

        if st.blocked:
            return self._satisfied(inp, r)
        phase_flow = self._phase_flow(r, high)
        r = self._choose_regime(r, phase_flow, now)
        if st.low_load:
            return self._low_load(inp, r, phase_flow)
        return self._modulate(inp, r, high)

    # ---- inputs

    def _track_target(self, target: float, now: float) -> None:
        """Restart what depends on the target when it changes."""
        st = self.state
        if st.last_target is not None and abs(target - st.last_target) <= 0.01:
            return
        st.target_changed_at = now
        st.stable_since = None
        st.filtered = None
        st.last_target = target
        st.boost = 0.0
        # the room peak and length of a cycle started under another target
        # say nothing about the run flow: drop them
        st.cycle_started_at = None
        st.cycle_peak = None
        st.burn_cycle = False
        st.cycles.clear()

    def _track_outdoor(self, outdoor_temp: Optional[float], dt: float) -> float:
        """Outdoor temperature used by the curve: a mix of the actual and the attenuated one."""
        cfg = self.cfg
        st = self.state
        if outdoor_temp is not None:
            st.last_outdoor = outdoor_temp
            if st.outdoor_att is None:
                st.outdoor_att = outdoor_temp
            elif dt > 0:
                st.outdoor_att += min(1.0, dt / (cfg.outdoor_attenuation_min * 60.0)) * (outdoor_temp - st.outdoor_att)
        if st.last_outdoor is None:
            return cfg.design_outdoor_temp + 10.0  # mild default until known
        att = st.outdoor_att if st.outdoor_att is not None else st.last_outdoor
        return cfg.outdoor_mix * st.last_outdoor + (1.0 - cfg.outdoor_mix) * att

    # ---- request

    def _request(
        self, inp: ControlInput, room: float, outdoor: float, low: float, high: float, dt: float
    ) -> _Request:
        """Requested flow: curve + proportional + integral + warm-up boost, filtered.

        Also updates the overshoot block, the integral and the learned curve.
        """
        cfg = self.cfg
        st = self.state
        now = inp.now
        curve = curve_flow(inp.target, outdoor, self.params, cfg.emitter_exponent)

        # ---- trend and prediction
        self._trend.add(now, room)
        st.trend = self._trend.slope_per_hour()
        horizon_h = cfg.prediction_horizon_min / 60.0
        delta = max(-cfg.max_prediction, min(cfg.max_prediction, st.trend * horizon_h))
        predicted = room + delta

        error = inp.target - room
        error_pred = inp.target - predicted
        # proportional on the predicted error
        p_term = cfg.kp * error_pred
        # warm-up boost: ramps from 0 to max_boost as the gap grows.  It uses the
        # smaller of the actual and predicted gap, so a room that is at target
        # but momentarily cooling (door opened, sensor noise) gets no boost: only
        # the proportional term reacts to the trend.
        gap = min(error, error_pred)
        ramp = (gap - cfg.warm_up_start) / max(cfg.warm_up_full - cfg.warm_up_start, 0.1)
        boost_ramp = cfg.max_boost * min(max(ramp, 0.0), 1.0)

        self._update_block(inp.target, room, predicted)

        # on-phase flow of classic low load, and the requested flow below which low load is used
        if cfg.low_load_enabled:
            floor = min(low + self.params.low_load_raise, high)
            threshold = min(low + max(self.params.low_load_threshold, self.params.low_load_raise), high)
        else:
            floor = threshold = low
        burner_limited = cfg.low_load_enabled and self.params.low_load_threshold > 0
        boost = self._release_boost(inp, boost_ramp, error, outdoor, burner_limited, dt)

        # ---- conditional integral
        correction = self._correction(p_term, st.integral, boost)
        output = curve + correction
        # the lowest heat the output can represent: with low-load cycling the duty
        # reaches 0 when the flow falls to room temperature, otherwise the floor
        lower = room if cfg.low_load_enabled else floor
        lowest = output + self.params.low_load_bias if st.low_load and not burner_limited else output
        saturated = (
            error > 0 and (output >= high or correction >= cfg.max_correction or 0 < cfg.max_boost <= boost)
        ) or (error < 0 and (lowest <= lower or correction <= -cfg.max_correction))
        self._integrate(inp, error, delta, saturated, dt)

        # ---- self-tuning of the curve
        self._learn(inp, outdoor, error, now, dt)
        self._account_learning(dt)
        curve = curve_flow(inp.target, outdoor, self.params, cfg.emitter_exponent)
        raw = curve + self._correction(p_term, st.integral, boost)
        # first-order filter against sensor quantisation; fast right after a target change
        if st.filtered is None or now - st.target_changed_at <= cfg.setpoint_fast_window_s:
            st.filtered = raw
        elif dt > 0:
            st.filtered += min(1.0, dt / cfg.filter_time_s) * (raw - st.filtered)

        return _Request(
            room=room,
            predicted=predicted,
            error=error,
            error_pred=error_pred,
            curve=curve,
            p_term=p_term,
            boost_ramp=boost_ramp,
            boost=boost,
            requested=st.filtered,
            floor=floor,
            threshold=threshold,
            burner_limited=burner_limited,
        )

    def _update_block(self, target: float, room: float, predicted: float) -> None:
        """Overshoot protection (actual or predicted)."""
        cfg = self.cfg
        st = self.state
        off_at = target + cfg.overshoot_off
        if not st.blocked:
            st.blocked = room >= off_at or (room >= target and predicted >= off_at)
        elif room <= target + cfg.overshoot_on and predicted < off_at:
            st.blocked = False

    def _integrate(self, inp: ControlInput, error: float, delta: float, saturated: bool, dt: float) -> None:
        """Conditional integral: only near target, and not when the trend already closes the gap."""
        cfg = self.cfg
        st = self.state
        closing = abs(error) > 0.3 and ((error > 0 and delta >= error) or (error < 0 and delta <= error))
        if (
            dt > 0
            and abs(error) < cfg.integral_band
            and not closing
            and not saturated
            and not st.blocked
            and not inp.dhw_active
            and inp.heat_available
        ):
            st.integral += cfg.kp * error * dt / (cfg.integral_time_min * 60.0)
            st.integral = max(-cfg.integral_limit, min(cfg.integral_limit, st.integral))

    # ---- output

    def _output(self, r: _Request, setpoint: float, mode: ControlMode, duty: float, **kwargs: Any) -> ControlOutput:
        st = self.state
        return ControlOutput(
            heating_enabled=st.heating_on,
            flow_setpoint=setpoint,
            mode=mode,
            duty=duty,
            requested_flow=r.requested,
            curve_flow=r.curve,
            p_term=r.p_term,
            i_term=st.integral,
            room_trend=st.trend,
            room_predicted=r.predicted,
            floor_flow=r.floor,
            threshold_flow=r.threshold,
            boost=r.boost,
            **kwargs,
        )

    def _heating_off(self, low: float, now: float) -> ControlOutput:
        st = self.state
        st.learning = LearningState.HEATING_OFF
        st.integral = st.bias_in_integral = 0.0
        st.filtered = None
        st.target_changed_at = now
        st.low_load = False
        st.phase_on = False
        st.blocked = False
        st.boost = 0.0
        self._set_heating(False, now)
        return ControlOutput(
            heating_enabled=False, flow_setpoint=self._setpoint(low, now, force=True), mode=ControlMode.OFF
        )

    def _curve_only(self, inp: ControlInput, outdoor: float, low: float, high: float) -> ControlOutput:
        """No room sensor: run on the curve only."""
        st = self.state
        curve = curve_flow(inp.target, outdoor, self.params, self.cfg.emitter_exponent)
        st.learning = LearningState.NO_ROOM_SENSOR
        self._trend.reset()
        st.trend = 0.0
        st.stable_since = None
        requested = curve + st.integral + self._bias_missing()
        self._switch(requested > inp.target + 2.0, inp.now, force=True)
        return ControlOutput(
            heating_enabled=st.heating_on,
            flow_setpoint=self._setpoint(min(max(requested, low), high), inp.now),
            mode=ControlMode.NO_SENSOR,
            requested_flow=requested,
            curve_flow=curve,
            i_term=st.integral,
        )

    def _satisfied(self, inp: ControlInput, r: _Request) -> ControlOutput:
        """Overshoot block: heating off.

        Low load (if active) carries on after the block: the block is part of
        the off phase, and the cycle statistics are kept.
        """
        st = self.state
        now = inp.now
        if st.low_load and st.phase_on:
            st.burn_cycle = True
        st.phase_on = False
        st.phase_end = now
        self._switch(False, now, force=r.room >= inp.target + 1.0)
        mode = ControlMode.MODULATING if st.heating_on else ControlMode.SATISFIED
        return self._output(r, self._setpoint(r.floor, now), mode, duty=0.0)

    def _phase_flow(self, r: _Request, high: float) -> float:
        """Flow of low-load on phases.

        On a burner-limited boiler each on phase is one burner run: it goes above
        the request so that the run stores enough heat in the water.
        """
        if not r.burner_limited:
            return r.floor
        run_flow = max(r.floor, r.requested + self.cfg.low_load_hysteresis)
        return min(run_flow + self.params.low_load_run_overshoot, high)

    def _bias_missing(self) -> float:
        """Positive cycle correction not carried by the integral, °C."""
        return max(self.params.low_load_bias, 0.0) - self.state.bias_in_integral

    def _place_bias(self, r: _Request) -> _Request:
        """Keep a positive cycle correction where the current regime uses it.

        In low load it is added to the duty.  The boiler that modulates knows
        only the request: without the correction the flow would fall back to a
        curve known to be too low, and stay at the minimum on a colder day until
        the integral has grown again.  So the integral carries it there (and the
        curve can learn it).  The heat asked for does not change at the switch.
        """
        st = self.state
        in_duty = st.low_load and not r.burner_limited
        move = -st.bias_in_integral if in_duty else self._bias_missing()
        if not move:
            return r
        limit = self.cfg.integral_limit
        before = st.integral
        st.integral = max(-limit, min(limit, st.integral + move))
        st.bias_in_integral += move
        st.filtered = r.requested + st.integral - before
        return replace(r, requested=st.filtered)

    def _choose_regime(self, r: _Request, phase_flow: float, now: float) -> _Request:
        """Enter or leave low load, with a hysteresis on the requested flow."""
        cfg = self.cfg
        st = self.state
        requested = r.requested + self._bias_missing()  # as the boiler would be asked for while modulating
        if not cfg.low_load_enabled:
            st.low_load = False
            r = self._place_bias(r)
        elif st.low_load:
            st.low_load = requested < r.threshold + cfg.low_load_hysteresis
            r = self._place_bias(r)
        elif requested >= r.threshold:
            r = self._place_bias(r)
        else:
            st.low_load = True
            r = self._place_bias(r)
            st.phase_on = st.heating_on
            st.phase_end = now  # plan a phase right away
            st.cycle_started_at = None
            st.burn_cycle = False
            if st.heating_on:
                # already burning: this is the on phase, counted from when
                # heating was switched on (not an immediate off phase)
                times = self._phase_times(
                    low_load_duty(r.requested + self.params.low_load_bias, r.room, phase_flow, cfg.emitter_exponent)
                )
                on_time = cfg.cycle_period_min * 60 if times is None else times[0]
                self._start_on_phase(phase_flow, now)
                st.phase_planned = on_time
                st.phase_end = max(now, st.heating_changed_at + on_time)
        return r

    def _modulate(self, inp: ControlInput, r: _Request, high: float) -> ControlOutput:
        """The boiler can follow the request: heating on at the requested flow."""
        st = self.state
        self._switch(r.requested > inp.target + 1.0, inp.now)
        setpoint = self._setpoint(min(max(r.requested, r.floor), high), inp.now)
        if not st.heating_on:
            return self._output(r, setpoint, ControlMode.SATISFIED, duty=0.0)
        warm = r.boost > 0 and r.boost >= r.p_term + st.integral
        return self._output(r, setpoint, ControlMode.WARM_UP if warm else ControlMode.MODULATING, duty=1.0)

    def _low_load(self, inp: ControlInput, r: _Request, phase_flow: float) -> ControlOutput:
        """The request is below what the boiler can hold: on and off phases."""
        st = self.state
        now = inp.now
        duty = low_load_duty(r.requested + self.params.low_load_bias, r.room, phase_flow, self.cfg.emitter_exponent)
        if r.burner_limited:
            self._burner_limited_cycle(inp, now, phase_flow, r.error, r.error_pred)
        elif st.phase_on and st.heating_on and st.phase_flame_lost and duty < 0.98:
            # the burner stopped by itself: this run was the on phase
            self._end_burner_run(duty, now)
            self._switch(False, now, force=True)
        elif st.phase_on != st.heating_on:
            # the switch is still waiting for a minimum on/off time:
            # the planned phase starts when the boiler actually switches
            st.phase_end = now + st.phase_planned
        elif now >= st.phase_end:
            self._next_phase(duty, now, phase_flow)
        self._switch(st.phase_on, now)
        on_flow = st.phase_flow if st.phase_on and st.phase_flow is not None else phase_flow
        setpoint = self._setpoint(on_flow, now, force=True)
        mode = ControlMode.LOW_LOAD_ON if st.heating_on else ControlMode.LOW_LOAD_OFF
        return self._output(r, setpoint, mode, duty, phase_remaining_s=max(0.0, st.phase_end - now))

    def _release_boost(
        self, inp: ControlInput, ramp: float, error: float, outdoor: float, burner_limited: bool, dt: float
    ) -> float:
        """Warm-up boost actually applied: it rises at once, it falls at a bounded rate.

        The ramp follows the smaller of the actual and predicted gap, so during a
        warm-up the fast-rising air makes it collapse from full to zero in a few
        minutes with the room still below target.  The setpoint then drops far
        below the water temperature (the boiler stops) while the walls are still
        cold: the air falls back, the ramp re-arms at full and the boiler
        restarts - several starts per warm-up and hours of oscillation.

        Below target the boost therefore falls by at most ``max_boost`` over
        ``warm_up_release_horizons`` prediction horizons, never above the share
        of the design load (target - outdoor over the design difference: in mild
        weather the cold walls need little extra and a long tail overshoots).
        It is released at once when the room reaches target or heating is
        blocked, and never held on a burner-limited boiler, where any flow
        above the threshold makes the boiler cycle by itself.
        """
        cfg = self.cfg
        st = self.state
        if st.blocked:
            boost = 0.0
        elif burner_limited or ramp >= st.boost or error <= 0 or cfg.warm_up_release_horizons <= 0:
            boost = ramp
        else:
            release_s = max(cfg.warm_up_release_horizons * cfg.prediction_horizon_min * 60.0, 60.0)
            share = (inp.target - outdoor) / max(cfg.design_room_temp - cfg.design_outdoor_temp, 1.0)
            held = min(st.boost - cfg.max_boost * dt / release_s, cfg.max_boost * min(max(share, 0.0), 1.0))
            boost = max(ramp, held)
        st.boost = boost
        return boost

    def _phase_times(self, duty: float) -> Optional[tuple[float, float]]:
        """(on, off) seconds whose average is ``duty``, or None to stay on.

        Minimum on/off times stretch the other phase instead of changing the
        average: with a short off phase clamped up to the minimum, the on
        phase is lengthened in proportion (it used to stay at duty x period,
        so the delivered duty saturated around 0.8).
        """
        cfg = self.cfg
        min_on = cfg.min_on_time_min * 60
        min_off = cfg.min_off_time_min * 60
        max_off = cfg.max_off_time_min * 60
        period = cfg.cycle_period_min * 60
        if duty >= 0.98:
            return None
        if duty < cfg.min_duty:
            return 0.0, min(max_off, 5 * 60)
        on_time = max(min_on, duty * period)
        off_time = on_time * (1.0 - duty) / duty
        if off_time < min_off:
            off_time = min_off
            on_time = min_off * duty / (1.0 - duty)
            if on_time > 2 * period:
                return None  # nearly continuous: an off phase is not worth a restart
        return on_time, min(off_time, max_off)

    def _next_phase(self, duty: float, now: float, phase_flow: Optional[float] = None) -> None:
        """Plan the next on or off phase so that the average equals duty."""
        cfg = self.cfg
        st = self.state
        max_off = cfg.max_off_time_min * 60
        period = cfg.cycle_period_min * 60

        times = self._phase_times(duty)
        if duty < cfg.min_duty:
            if st.phase_on:
                self._finish_on_phase()
            st.phase_on = False
            st.phase_planned = min(max_off, 5 * 60)  # re-evaluate in 5 minutes
        elif times is None:
            if not st.phase_on:
                self._start_on_phase(phase_flow, now)
            st.phase_on = True
            st.phase_planned = period
        else:
            on_time, off_time = times
            if st.phase_on:
                self._finish_on_phase()
                st.phase_on = False
                st.phase_planned = off_time
            else:
                self._start_on_phase(phase_flow, now)
                st.phase_on = True
                st.phase_planned = on_time
        st.phase_end = now + st.phase_planned

    def _end_burner_run(self, duty: float, now: float) -> None:
        """The burner stopped by itself in a low-load on phase: that run was the on phase.

        Keeping heating enabled would only restart the burner after its
        anti-cycling time.  The off phase follows the duty, from the actual run.
        """
        cfg = self.cfg
        st = self.state
        # hot water in the on phase heated the tap, not the house
        run = max(now - st.heating_changed_at - st.phase_dhw_s, 60.0)
        self._finish_on_phase()
        st.phase_on = False
        st.burn_cycle = True
        off = run * (1.0 - duty) / max(duty, cfg.min_duty)
        st.phase_planned = min(max(off, cfg.min_off_time_min * 60), cfg.max_off_time_min * 60)
        st.phase_end = now + st.phase_planned

    def _burner_limited_cycle(
        self, inp: ControlInput, now: float, phase_flow: float, error: float, error_pred: float
    ) -> None:
        """Low load on a boiler whose minimum power is above the load.

        Each on phase is one burner run, which heats the water well above the
        request.  The water then keeps heating the house for a while, far
        longer than the duty model expects, so the next run starts when the
        room asks for it (at or below target and falling, or clearly below),
        not on a timer.  After ``max_off_time`` a run starts anyway unless the
        room is clearly above target (a slow or coarse sensor may not show the
        fall; sun may hold the room up).
        """
        cfg = self.cfg
        st = self.state
        if st.phase_on:
            if st.heating_on and (st.phase_flame_lost or now >= st.phase_end):
                self._finish_on_phase()
                st.phase_on = False
                st.burn_cycle = True
                self._switch(False, now, force=True)
        elif not st.heating_on:
            off_for = now - st.heating_changed_at
            # after max_off a run starts anyway, unless the room is clearly above target
            late = off_for >= cfg.max_off_time_min * 60 and error > -0.1
            asks = (error_pred > 0.05 and error >= 0.0) or error > 0.15 or late
            if asks and not inp.dhw_active and off_for >= cfg.min_off_time_min * 60:
                self._start_on_phase(phase_flow, now)
                st.phase_on = True
                st.phase_planned = cfg.cycle_period_min * 60
                st.phase_end = now + st.phase_planned
            else:
                st.phase_end = now + 60.0

    # ------------------------------------------------- adaptive low-load flow
    def _start_on_phase(self, phase_flow: Optional[float], now: float) -> None:
        st = self.state
        if st.burn_cycle and st.cycle_started_at is not None and st.cycle_peak is not None:
            # end of a run + off cycle
            self._adapt_cycles(now - st.cycle_started_at, st.cycle_peak - (st.last_target or 0.0))
        st.cycle_started_at = now
        st.cycle_peak = None
        st.burn_cycle = False
        st.phase_flame_seen = False
        st.phase_flame_lost = False
        st.phase_flame_s = 0.0
        st.phase_dhw_s = 0.0
        if phase_flow is not None:
            st.phase_flow = float(round(phase_flow))

    def _watch_flame(
        self, inp: ControlInput, requested: float, low: float, threshold: float, boost: float, now: float, dt: float
    ) -> None:
        """Detect the boiler stopping on its own while heating is requested."""
        st = self.state
        cfg = self.cfg
        if inp.dhw_active:
            st.dhw_seen_at = now
            # after hot water the burner relights for heating only when the flow
            # has dropped to setpoint - hysteresis, which near the floor can take
            # much longer than dhw_flame_ignore_min: a stop counts as cycling only
            # once the burner has been seen burning for heating again
            st.phase_flame_seen = False
            st.phase_flame_lost = False
            if st.low_load and st.phase_on and st.heating_on:
                # a combi heats the tap, not the house: the on phase waits, or
                # a draw would eat it and the full off phase would still follow
                st.phase_end += dt
                st.phase_dhw_s += dt
            return
        if not cfg.low_load_adaptive or inp.flame is None:
            return
        if now - st.dhw_seen_at < cfg.dhw_flame_ignore_min * 60:
            # the burner waits for the primary circuit to cool down after hot
            # water: that is not the boiler cycling at the floor
            return
        if not st.heating_on or st.blocked:
            return
        if not st.low_load:
            self._watch_threshold(requested, threshold, dt)
        if inp.flame:
            st.phase_flame_seen = True
            st.phase_flame_s += dt
            st.flame_flow = inp.flow_temp
            return
        if st.phase_flame_seen and now - st.heating_changed_at > 120 and not st.phase_flame_lost:
            st.phase_flame_lost = True
            if not st.low_load:
                self._modulating_stop(inp, requested, low, boost, now)

    def _watch_threshold(self, requested: float, threshold: float, dt: float) -> None:
        """Lower the threshold after hours of modulating close to it without stops."""
        cfg = self.cfg
        st = self.state
        if self.params.low_load_threshold <= 0:
            return
        if requested < threshold + cfg.low_load_hysteresis + 3.0:
            st.threshold_quiet_s += dt
        if st.threshold_quiet_s >= cfg.low_load_threshold_lower_h * 3600:
            self.params.low_load_threshold = max(self.params.low_load_threshold - 1.0, 0.0)
            st.threshold_quiet_s = 0.0

    def _modulating_stop(self, inp: ControlInput, requested: float, low: float, boost: float, now: float) -> None:
        """The boiler stopped by itself while modulating.

        It counts as cycling (minimum power above the load) only if it stopped
        hot, with the flow at the setpoint: a lockout or a flame failure stops
        cold.  Stops during a warm-up, right after a target change or with a
        boiler fault do not count either.
        """
        cfg = self.cfg
        st = self.state
        st.phase_flame_seen = False
        st.phase_flame_lost = False
        st.phase_flame_s = 0.0
        flows = [f for f in (st.flame_flow, inp.flow_temp) if f is not None]
        hot = bool(flows) and st.sent_setpoint is not None and max(flows) >= st.sent_setpoint - cfg.low_load_hot_stop_margin
        settled = now - st.target_changed_at > cfg.setpoint_fast_window_s and boost <= 0
        if not (hot and settled and not inp.fault):
            return
        st.threshold_quiet_s = 0.0
        stops = st.modulating_stops
        stops.append(now)
        while stops and now - stops[0] > cfg.low_load_cycling_window_min * 60:
            stops.popleft()
        if len(stops) >= cfg.low_load_cycling_stops:
            stops.clear()
            # just above the current request, so low load starts now
            needed = float(math.ceil(requested - low)) + 1.0
            self.params.low_load_threshold = min(
                max(self.params.low_load_threshold + 1.0, needed), cfg.low_load_max_threshold
            )

    def _adapt_cycles(self, cycle: float, peak: float) -> None:
        """Adapt the run flow to the cycles that ended with the burner stopping.

        A hotter run stores more heat in the water, so the next start comes
        later; it also warms the room more.  Every few cycles: a mean room
        peak above ``low_load_max_peak`` lowers the run flow, a mean cycle
        shorter than the cycle period raises it, longer than two periods
        lowers it.  On a burner-limited boiler the run overshoot (above the
        request) moves in proportion; in classic low load the floor moves by
        1 °C.
        """
        cfg = self.cfg
        st = self.state
        if not cfg.low_load_adaptive:
            return
        burner_limited = self.params.low_load_threshold > 0
        if st.cycles_burner_limited != burner_limited:
            st.cycles.clear()
            st.cycles_burner_limited = burner_limited
        st.cycles.append((cycle, peak))
        if len(st.cycles) < cfg.low_load_adapt_cycles:
            return
        mean = sum(c for c, _ in st.cycles) / len(st.cycles)
        peak = sum(pk for _, pk in st.cycles) / len(st.cycles)
        st.cycles.clear()
        period = cfg.cycle_period_min * 60
        p = self.params
        if burner_limited:
            span = p.low_load_run_overshoot + cfg.low_load_hysteresis
            if peak > cfg.low_load_max_peak:
                # the room peak grows about in proportion with how far the run goes above the request
                delta = -max(1.0, round((1.0 - cfg.low_load_max_peak / peak) * span))
            elif mean > 2 * period:
                delta = -1.0
            elif mean < period:
                delta = max(1.0, round(min(period / mean - 1.0, 0.5) * span))
            else:
                return
            p.low_load_run_overshoot = min(max(p.low_load_run_overshoot + delta, 0.0), cfg.low_load_max_run_overshoot)
        elif peak > cfg.low_load_max_peak or mean > 2 * period:
            self._raise_floor(-1.0)
        elif mean < period:
            self._raise_floor(+1.0)

    def _finish_on_phase(self) -> None:
        """A clean on phase (long enough flame, no stop) lowers the floor, or the threshold."""
        st = self.state
        cfg = self.cfg
        if not cfg.low_load_adaptive:
            return
        if st.phase_flame_lost:
            st.clean_phases = 0
        elif st.phase_flame_s >= cfg.low_load_clean_flame_min * 60:
            st.clean_phases += 1
            if st.clean_phases >= cfg.low_load_clean_phases_to_lower:
                st.clean_phases = 0
                if self.params.low_load_threshold > 0:
                    self.params.low_load_threshold = max(self.params.low_load_threshold - 1.0, 0.0)
                else:
                    self._raise_floor(-1.0)

    def _raise_floor(self, delta: float) -> None:
        self.params.low_load_raise = min(
            max(self.params.low_load_raise + delta, 0.0), self.cfg.low_load_max_raise
        )

    # ------------------------------------------------------------ self-tuning
    def _learn(self, inp: ControlInput, outdoor: float, error: float, now: float, dt: float) -> None:
        """Move the integral into the curve parameters while the room is stable.

        Two paths: step by step while the room is stable (an hour within
        ``learning_max_error`` and ``learning_max_trend``), and over a window of
        ``learning_window_min`` when the room cycles around the target but its
        mean error and net change are small.
        """
        cfg = self.cfg
        st = self.state
        if not cfg.learning_enabled:
            st.learning = LearningState.DISABLED
            st.win_start = None
            st.win_learned = False
            return
        if inp.outdoor_temp is None:
            st.learning = LearningState.NO_OUTDOOR
            st.win_start = None
            st.win_learned = False
            return
        if not inp.heat_available:
            st.learning = LearningState.BOILER_UNAVAILABLE
            st.stable_since = None
            st.win_start = None
            st.win_learned = False
            return
        if inp.dhw_active:
            # the window pauses during hot water
            st.learning = LearningState.HOT_WATER
            return
        if st.outdoor_att is not None and abs(inp.outdoor_temp - st.outdoor_att) > cfg.learning_max_outdoor_swing:
            st.stable_since = None
            st.win_start = None
            st.win_learned = False
            st.learning = LearningState.OUTDOOR_CHANGING
            return
        if dt <= 0:
            return
        x = curve_x(inp.target, outdoor, cfg.emitter_exponent)
        after_change = now - st.target_changed_at < cfg.learning_after_target_change_min * 60
        if after_change:
            st.win_start = None
            st.win_learned = False
        else:
            self._window_add(inp, x, outdoor, error, now, dt)
        if st.blocked or abs(error) > cfg.learning_max_error or abs(st.trend) > cfg.learning_max_trend:
            st.stable_since = None
            st.learning = self._window_state(LearningState.ROOM_NOT_STABLE)
            return
        if after_change:
            st.learning = LearningState.AFTER_TARGET_CHANGE
            return
        if st.stable_since is None:
            st.stable_since = now
        if now - st.stable_since < cfg.learning_settle_min * 60:
            st.learning = self._window_state(LearningState.SETTLING)
            return
        if st.low_load:
            # in low load the integral is the error of the cycles: learned per window
            st.learning = LearningState.LEARNING_LOW_LOAD if st.win_low_learned else LearningState.SETTLING
            return
        st.learning = LearningState.LEARNING
        st.win_learned_s += dt
        self._learn_step(st.integral, x, outdoor, dt)

    def _account_learning(self, dt: float) -> None:
        """Time per learning state, decaying: shows what keeps the curve from learning."""
        if dt <= 0:
            return
        times = self.state.learning_time
        decay = 0.5 ** (dt / (self.cfg.learning_stats_half_life_h * 3600.0))
        for key in list(times):
            times[key] *= decay
            if times[key] < 1.0:
                del times[key]
        key = self.state.learning.value
        times[key] = times.get(key, 0.0) + dt

    def learning_shares(self) -> dict[str, int]:
        """Share (%) of recent heating time in each learning state, largest first."""
        times = self.state.learning_time
        total = sum(times.values())
        if total <= 0:
            return {}
        shares = {k: round(100.0 * v / total) for k, v in times.items()}
        return dict(sorted(((k, v) for k, v in shares.items() if v > 0), key=lambda kv: -kv[1]))

    def _window_state(self, otherwise: LearningState) -> LearningState:
        st = self.state
        if not st.win_learned:
            return otherwise
        return LearningState.LEARNING_LOW_LOAD if st.win_low_learned else LearningState.LEARNING_WINDOW

    def _learn_step(self, integral: float, x: float, outdoor: float, seconds: float) -> None:
        """Normalised LMS on the model needed_excess = gain * x + offset."""
        st = self.state
        norm = 1.0 + x * x
        step = self.cfg.learning_rate * (seconds / 30.0)
        old_gain, old_offset = self.params.gain, self.params.offset
        self.params.gain += step * integral * x / norm
        self.params.offset += step * integral / norm
        self.params.clamp()
        moved = (self.params.gain - old_gain) * x + (self.params.offset - old_offset)
        st.integral -= moved  # keep the output continuous
        p = self.params
        p.learned_seconds += seconds
        p.outdoor_min = outdoor if p.outdoor_min is None else min(p.outdoor_min, outdoor)
        p.outdoor_max = outdoor if p.outdoor_max is None else max(p.outdoor_max, outdoor)
        p.last_learned = time.time()

    def _window_add(self, inp: ControlInput, x: float, outdoor: float, error: float, now: float, dt: float) -> None:
        """Averaged learning: collect a window, then learn from its mean integral."""
        cfg = self.cfg
        st = self.state
        if st.win_start is None:
            st.win_start = now
            st.win_s = st.win_err = st.win_i = st.win_x = st.win_outdoor = 0.0
            st.win_low_s = st.win_learned_s = 0.0
            st.win_room = inp.room_temp if inp.room_temp is not None else inp.target
            st.win_burner_limited = False
        st.win_s += dt
        st.win_err += error * dt
        # without the cycle correction, wherever it is
        st.win_i += (st.integral - st.bias_in_integral) * dt
        st.win_x += x * dt
        st.win_outdoor += outdoor * dt
        if st.low_load:
            st.win_low_s += dt
        if cfg.low_load_enabled and self.params.low_load_threshold > 0:
            st.win_burner_limited = True
        window = cfg.learning_window_min * 60
        if st.win_s < window:
            return
        n = st.win_s
        st.win_start = None
        rest = n - st.win_learned_s  # not already learned step by step
        net = (inp.target - error) - st.win_room
        low_load_window = st.win_low_s > cfg.learning_max_low_load_share * n
        st.win_learned = not (
            rest < n / 4
            or st.win_burner_limited
            or abs(st.win_err / n) > cfg.learning_max_error
            or abs(net) > cfg.learning_max_trend * n / 3600.0
        )
        st.win_low_learned = False
        if not st.win_learned:
            return
        if low_load_window:
            self._learn_low_load(st.win_i / n, rest)
        else:
            # the curve also learns the positive cycle correction: it was missing from the curve
            integral = st.win_i / n + max(self.params.low_load_bias, 0.0)
            self._learn_step(integral, st.win_x / n, st.win_outdoor / n, rest)

    def _learn_low_load(self, integral: float, seconds: float) -> None:
        """Move the mean integral of a low-load window into the cycle correction.

        The request stays continuous: what leaves the integral is added back,
        before the duty is computed, by the correction.
        """
        cfg = self.cfg
        st = self.state
        p = self.params
        k = min(1.0, cfg.learning_rate * cfg.learning_low_load_weight * seconds / 30.0)
        old = p.low_load_bias
        p.low_load_bias = max(-LOW_LOAD_BIAS_MAX, min(LOW_LOAD_BIAS_MAX, old + k * integral))
        st.integral -= p.low_load_bias - old
        if st.bias_in_integral:
            # modulating now: the integral carries the new value
            missing = self._bias_missing()
            st.integral += missing
            st.bias_in_integral += missing
        p.low_load_learned_seconds += seconds
        p.last_learned = time.time()
        st.win_low_learned = True

    # ------------------------------------------------------------ reporting
    def confidence(self) -> float:
        """0-100 % summary of how much the curve has learned.

        50 % from learned (stable) hours, 30 % from the outdoor range seen
        while learning (needed to tell slope from offset), 20 % from how
        small the residual integral correction is.
        """
        p = self.params
        hours = min(p.learned_seconds / 3600.0 / CONFIDENCE_HOURS, 1.0)
        span = 0.0
        if p.outdoor_min is not None and p.outdoor_max is not None:
            span = min((p.outdoor_max - p.outdoor_min) / CONFIDENCE_OUTDOOR_SPAN, 1.0)
        residual = 1.0 - min(abs(self.state.integral) / 2.0, 1.0) if p.learned_seconds > 0 else 0.0
        return round(100.0 * (0.5 * hours + 0.3 * span + 0.2 * residual))

    def curve_points(self, target: float = 20.0, outdoors: tuple[float, ...] = (-5, 0, 5, 10, 15)) -> dict[str, float]:
        """Flow temperature of the learned curve at a few outdoor temperatures."""
        return {
            f"{o:g}": round(curve_flow(target, o, self.params, self.cfg.emitter_exponent), 1) for o in outdoors
        }
