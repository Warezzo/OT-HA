"""Heating control logic for OTGateway Smart Thermostat.

This module has no Home Assistant dependency so it can be unit tested and
simulated on its own.

Control chain
-------------
1. A physical radiator heating curve gives the flow temperature needed to
   keep the room at target for the current outdoor temperature:

       flow = target + offset + gain * (target - outdoor) ** (1 / n)

   (n = 1.3 for radiators, 1.1 for underfloor heating).
2. A PI controller on the room error corrects that value.  The result is the
   "requested flow temperature", a continuous value that may also be lower
   than what the boiler can deliver.
3. While the room is stable, the integral part is slowly moved into the curve
   parameters (normalised LMS).  This is the self-tuning: over the season the
   curve learns the house and the integral stays close to zero.
4. If the requested flow is at or above the boiler minimum flow setpoint the
   boiler modulates on that setpoint.  Below it the controller switches to
   low-load mode: long, time-proportional on/off cycles at the minimum
   setpoint, with the duty cycle derived from the radiator heat-emission law.
   This replaces the short, frequent cycles the boiler would do by itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Optional


class ControlMode(StrEnum):
    """What the controller is doing."""

    OFF = "off"
    MODULATING = "modulating"
    LOW_LOAD_ON = "low_load_on"
    LOW_LOAD_OFF = "low_load_off"
    SATISFIED = "satisfied"
    NO_SENSOR = "no_sensor"


@dataclass
class ControllerConfig:
    """Static configuration of the controller."""

    # Heating curve (initial values, then learned)
    design_outdoor_temp: float = 0.0
    design_flow_temp: float = 55.0
    design_room_temp: float = 20.0
    emitter_exponent: float = 1.3

    # Flow temperature limits
    min_flow_temp: float = 40.0
    max_flow_temp: float = 70.0

    # PI on room temperature
    kp: float = 4.0  # °C of flow per °C of room error
    integral_time_min: float = 120.0
    integral_limit: float = 12.0

    # Room overshoot protection
    overshoot_off: float = 0.4  # stop heating at target + this
    overshoot_on: float = 0.1  # resume at target + this

    # Low-load cycling
    low_load_enabled: bool = True
    low_load_hysteresis: float = 2.0  # leave low load when requested >= min + this
    cycle_period_min: float = 45.0
    min_on_time_min: float = 12.0
    min_off_time_min: float = 10.0
    max_off_time_min: float = 90.0
    min_duty: float = 0.05
    # adaptive on-phase flow: raised when the boiler cycles by itself
    low_load_adaptive: bool = True
    low_load_max_raise: float = 20.0
    low_load_clean_phases_to_lower: int = 6

    # Self-tuning
    learning_enabled: bool = True
    learning_rate: float = 0.002
    learning_max_error: float = 0.3  # room error band considered stable
    learning_settle_min: float = 60.0  # stable minutes before learning

    # Writes towards the gateway
    setpoint_min_interval_s: float = 300.0  # every accepted change is a flash write on the gateway


@dataclass
class LearnedParams:
    """Parameters learned by the self-tuning, persisted between restarts."""

    gain: float
    offset: float = 0.0
    samples: int = 0
    # extra °C above the minimum flow used during low-load on phases
    low_load_raise: float = 0.0

    GAIN_MIN = 0.5
    GAIN_MAX = 10.0
    OFFSET_MIN = -12.0
    OFFSET_MAX = 12.0

    def clamp(self) -> None:
        self.gain = min(max(self.gain, self.GAIN_MIN), self.GAIN_MAX)
        self.offset = min(max(self.offset, self.OFFSET_MIN), self.OFFSET_MAX)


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
    min_flow_temp: Optional[float] = None  # from boiler, overrides config
    max_flow_temp: Optional[float] = None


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
    phase_remaining_s: Optional[float] = None


def initial_gain(cfg: ControllerConfig) -> float:
    """Curve gain that passes through the configured design point."""
    delta = max(cfg.design_room_temp - cfg.design_outdoor_temp, 1.0)
    return (cfg.design_flow_temp - cfg.design_room_temp) / (
        delta ** (1.0 / cfg.emitter_exponent)
    )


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


@dataclass
class _State:
    integral: float = 0.0
    last_time: Optional[float] = None
    last_room: Optional[float] = None
    last_outdoor: Optional[float] = None
    last_target: Optional[float] = None
    target_changed_at: float = 0.0
    stable_since: Optional[float] = None

    heating_on: bool = False
    heating_changed_at: float = -1e9
    blocked: bool = False
    low_load: bool = False

    # low-load cycle
    phase_on: bool = False
    phase_end: float = 0.0

    # adaptive low-load flow
    phase_started: float = 0.0
    phase_flame_lost: bool = False
    phase_flame_seen: bool = False
    clean_phases: int = 0

    # setpoint writes
    sent_setpoint: Optional[float] = None
    sent_setpoint_at: float = -1e9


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

    # ------------------------------------------------------------------ helpers
    def reset_learning(self) -> None:
        self.params = LearnedParams(gain=initial_gain(self.cfg))
        self.state.integral = 0.0

    def _limits(self, inp: ControlInput) -> tuple[float, float]:
        low = self.cfg.min_flow_temp
        high = self.cfg.max_flow_temp
        if inp.min_flow_temp is not None:
            low = max(low, inp.min_flow_temp)
        if inp.max_flow_temp is not None and inp.max_flow_temp > low:
            high = min(high, inp.max_flow_temp)
        return low, max(high, low)

    def _set_heating(self, on: bool, now: float) -> None:
        if on != self.state.heating_on:
            self.state.heating_on = on
            self.state.heating_changed_at = now

    def _can_switch(self, on: bool, now: float) -> bool:
        """Respect minimum on/off times."""
        elapsed = now - self.state.heating_changed_at
        if on and not self.state.heating_on:
            return elapsed >= self.cfg.min_off_time_min * 60
        if not on and self.state.heating_on:
            return elapsed >= self.cfg.min_on_time_min * 60
        return True

    def _rate_limited_setpoint(self, value: float, now: float, force: bool = False) -> float:
        value = float(round(value))
        st = self.state
        if (
            st.sent_setpoint is None
            or force
            or (value != st.sent_setpoint and now - st.sent_setpoint_at >= self.cfg.setpoint_min_interval_s)
        ):
            if st.sent_setpoint != value:
                st.sent_setpoint_at = now
            st.sent_setpoint = value
        return st.sent_setpoint

    # --------------------------------------------------------------------- step
    def step(self, inp: ControlInput) -> ControlOutput:
        cfg = self.cfg
        st = self.state
        now = inp.now
        dt = 0.0 if st.last_time is None else max(0.0, min(now - st.last_time, 600.0))
        st.last_time = now
        low, high = self._limits(inp)

        if st.last_target is None or abs(inp.target - st.last_target) > 0.01:
            st.target_changed_at = now
            st.stable_since = None
            st.last_target = inp.target

        if inp.room_temp is not None:
            st.last_room = inp.room_temp
        if inp.outdoor_temp is not None:
            st.last_outdoor = inp.outdoor_temp

        # ---- heating off
        if not inp.enabled:
            st.integral = 0.0
            st.low_load = False
            st.phase_on = False
            st.blocked = False
            self._set_heating(False, now)
            return ControlOutput(
                heating_enabled=False,
                flow_setpoint=self._rate_limited_setpoint(low, now),
                mode=ControlMode.OFF,
            )

        room = inp.room_temp
        outdoor = st.last_outdoor if inp.outdoor_temp is None else inp.outdoor_temp
        if outdoor is None:
            outdoor = cfg.design_outdoor_temp + 10.0  # mild default until known

        curve = curve_flow(inp.target, outdoor, self.params, cfg.emitter_exponent)

        # ---- no room sensor: run on the curve only, no cycling logic
        if room is None:
            st.stable_since = None
            requested = curve + st.integral
            if requested < low:
                self._set_heating(requested > inp.target + 2.0, now)
            else:
                self._set_heating(True, now)
            return ControlOutput(
                heating_enabled=st.heating_on,
                flow_setpoint=self._rate_limited_setpoint(min(max(requested, low), high), now),
                mode=ControlMode.NO_SENSOR,
                requested_flow=requested,
                curve_flow=curve,
                i_term=st.integral,
            )

        error = inp.target - room
        p_term = cfg.kp * error

        # ---- room overshoot protection
        if not st.blocked and room >= inp.target + cfg.overshoot_off:
            st.blocked = True
        elif st.blocked and room <= inp.target + cfg.overshoot_on:
            st.blocked = False

        requested = curve + p_term + st.integral

        # ---- integral with anti-windup
        saturated_high = requested >= high and error > 0
        saturated_low = requested <= inp.target and error < 0
        if dt > 0 and not st.blocked and not inp.dhw_active and not (saturated_high or saturated_low):
            st.integral += cfg.kp * error * dt / (cfg.integral_time_min * 60.0)
            st.integral = max(-cfg.integral_limit, min(cfg.integral_limit, st.integral))
        requested = curve + p_term + st.integral

        # ---- self-tuning of the curve
        self._learn(inp, room, outdoor, error, now, dt)
        curve = curve_flow(inp.target, outdoor, self.params, cfg.emitter_exponent)
        requested = curve + p_term + st.integral

        # ---- lowest flow the boiler holds without cycling by itself
        on_flow = min(low + self.params.low_load_raise, high)
        self._watch_flame(inp, on_flow, now)

        # ---- choose modulating vs low load
        if cfg.low_load_enabled:
            if st.low_load and requested >= on_flow + cfg.low_load_hysteresis:
                st.low_load = False
            elif not st.low_load and requested < on_flow:
                st.low_load = True
                st.phase_on = st.heating_on
                st.phase_end = now  # recompute the cycle immediately
        else:
            st.low_load = False

        if st.blocked:
            mode = ControlMode.SATISFIED
            if self._can_switch(False, now) or room >= inp.target + 1.0:
                self._set_heating(False, now)
            if st.heating_on:
                mode = ControlMode.MODULATING
            st.phase_on = False
            st.phase_end = now
            return ControlOutput(
                heating_enabled=st.heating_on,
                flow_setpoint=self._rate_limited_setpoint(low, now),
                mode=mode,
                requested_flow=requested,
                curve_flow=curve,
                p_term=p_term,
                i_term=st.integral,
            )

        if not st.low_load:
            want_on = requested > inp.target + 1.0
            if self._can_switch(want_on, now):
                self._set_heating(want_on, now)
            floor = on_flow if cfg.low_load_enabled else low
            setpoint = min(max(requested, floor), high)
            return ControlOutput(
                heating_enabled=st.heating_on,
                flow_setpoint=self._rate_limited_setpoint(setpoint, now),
                mode=ControlMode.MODULATING if st.heating_on else ControlMode.SATISFIED,
                requested_flow=requested,
                curve_flow=curve,
                duty=1.0 if st.heating_on else 0.0,
                p_term=p_term,
                i_term=st.integral,
            )

        # ---- low-load cycling
        duty = low_load_duty(requested, room, on_flow, cfg.emitter_exponent)
        if now >= st.phase_end:
            self._next_phase(duty, now)
        if self._can_switch(st.phase_on, now):
            self._set_heating(st.phase_on, now)

        return ControlOutput(
            heating_enabled=st.heating_on,
            flow_setpoint=self._rate_limited_setpoint(on_flow, now, force=True),
            mode=ControlMode.LOW_LOAD_ON if st.heating_on else ControlMode.LOW_LOAD_OFF,
            requested_flow=requested,
            curve_flow=curve,
            duty=duty,
            p_term=p_term,
            i_term=st.integral,
            phase_remaining_s=max(0.0, st.phase_end - now),
        )

    def _next_phase(self, duty: float, now: float) -> None:
        """Plan the next on or off phase so that the average equals duty."""
        cfg = self.cfg
        st = self.state
        min_on = cfg.min_on_time_min * 60
        min_off = cfg.min_off_time_min * 60
        max_off = cfg.max_off_time_min * 60
        period = cfg.cycle_period_min * 60

        if duty < cfg.min_duty:
            st.phase_on = False
            st.phase_end = now + min(max_off, 5 * 60)  # re-evaluate in 5 minutes
            return
        if duty >= 0.98:
            st.phase_on = True
            st.phase_end = now + period
            return

        on_time = max(min_on, duty * period)
        off_time = on_time * (1.0 - duty) / duty
        off_time = min(max(off_time, min_off), max_off)

        if st.phase_on:
            # an on phase just finished -> off phase
            self._finish_on_phase()
            st.phase_on = False
            st.phase_end = now + off_time
        else:
            st.phase_on = True
            st.phase_end = now + on_time
            st.phase_started = now
            st.phase_flame_seen = False
            st.phase_flame_lost = False

    # ------------------------------------------------- adaptive low-load flow
    def _watch_flame(self, inp: ControlInput, on_flow: float, now: float) -> None:
        """Detect the boiler stopping on its own while we ask for heat at the floor."""
        st = self.state
        if not self.cfg.low_load_adaptive or inp.flame is None or inp.dhw_active:
            return
        at_floor = st.sent_setpoint is not None and st.sent_setpoint <= on_flow + 0.5
        if not (st.heating_on and at_floor):
            return
        if inp.flame:
            st.phase_flame_seen = True
            return
        on_for = now - max(st.heating_changed_at, st.phase_started if st.low_load else 0.0)
        if st.phase_flame_seen and on_for > 120 and not st.phase_flame_lost:
            st.phase_flame_lost = True
            if not st.low_load:
                # modulating at the floor and the boiler still cycles: raise now
                self._raise_floor(+1.0)
                st.phase_flame_seen = False
                st.phase_flame_lost = False

    def _finish_on_phase(self) -> None:
        st = self.state
        if not self.cfg.low_load_adaptive:
            return
        if st.phase_flame_lost:
            self._raise_floor(+1.0)
            st.clean_phases = 0
        elif st.phase_flame_seen:
            st.clean_phases += 1
            if st.clean_phases >= self.cfg.low_load_clean_phases_to_lower:
                self._raise_floor(-1.0)
                st.clean_phases = 0

    def _raise_floor(self, delta: float) -> None:
        self.params.low_load_raise = min(
            max(self.params.low_load_raise + delta, 0.0), self.cfg.low_load_max_raise
        )

    def _learn(
        self,
        inp: ControlInput,
        room: float,
        outdoor: float,
        error: float,
        now: float,
        dt: float,
    ) -> None:
        """Move the integral into the curve parameters while the room is stable."""
        cfg = self.cfg
        st = self.state
        if not cfg.learning_enabled or dt <= 0 or inp.outdoor_temp is None or inp.dhw_active:
            st.stable_since = None if not cfg.learning_enabled else st.stable_since
            return
        if st.blocked or abs(error) > cfg.learning_max_error:
            st.stable_since = None
            return
        if st.stable_since is None:
            st.stable_since = now
            return
        if now - st.stable_since < cfg.learning_settle_min * 60:
            return
        if now - st.target_changed_at < cfg.learning_settle_min * 60:
            return

        x = curve_x(inp.target, outdoor, cfg.emitter_exponent)
        norm = 1.0 + x * x
        # normalised LMS on model: needed_excess = gain * x + offset
        step = cfg.learning_rate * (dt / 30.0)
        d_gain = step * st.integral * x / norm
        d_offset = step * st.integral / norm
        old_gain, old_offset = self.params.gain, self.params.offset
        self.params.gain += d_gain
        self.params.offset += d_offset
        self.params.clamp()
        moved = (self.params.gain - old_gain) * x + (self.params.offset - old_offset)
        st.integral -= moved  # keep the output continuous
        self.params.samples += 1
