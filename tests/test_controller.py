"""Unit tests of the pure control logic."""

from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "otg_controller", ROOT / "custom_components" / "otgateway_thermostat" / "controller.py"
)
c = importlib.util.module_from_spec(_spec)
sys.modules["otg_controller"] = c
_spec.loader.exec_module(c)  # type: ignore[union-attr]


def make(**kw) -> c.HeatingController:
    return c.HeatingController(c.ControllerConfig(**kw))


def inp(now, room=20.0, outdoor=10.0, target=20.0, **kw):
    return c.ControlInput(now=now, enabled=kw.pop("enabled", True), target=target,
                          room_temp=room, outdoor_temp=outdoor, min_flow_temp=kw.pop("min_flow", 40.0),
                          max_flow_temp=kw.pop("max_flow", 70.0), **kw)


def test_initial_gain_passes_design_point():
    cfg = c.ControllerConfig(design_outdoor_temp=0, design_flow_temp=55)
    params = c.LearnedParams(gain=c.initial_gain(cfg))
    assert c.curve_flow(20, 0, params, cfg.emitter_exponent) == pytest.approx(55)


def test_duty_law():
    assert c.low_load_duty(40, 20, 40, 1.3) == pytest.approx(1.0)
    assert c.low_load_duty(20, 20, 40, 1.3) == 0.0
    assert c.low_load_duty(30, 20, 40, 1.3) == pytest.approx(0.5**1.3)


def test_off_mode():
    ctrl = make()
    out = ctrl.step(inp(0, enabled=False))
    assert not out.heating_enabled
    assert out.mode == c.ControlMode.OFF


def test_cold_weather_modulates_above_min():
    ctrl = make()
    out = ctrl.step(inp(0, room=20.0, outdoor=0.0))
    assert out.mode == c.ControlMode.MODULATING
    assert out.heating_enabled
    assert 50 <= out.flow_setpoint <= 60
    assert float(out.flow_setpoint).is_integer()


def test_mild_weather_goes_low_load_with_min_times():
    ctrl = make(min_on_time_min=12, min_off_time_min=10)
    t = 0.0
    states = []
    setpoints = set()
    for _ in range(int(4 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=15.0))
        states.append((t, out.heating_enabled, out.mode))
        setpoints.add(out.flow_setpoint)
        t += 30
    assert all(m in (c.ControlMode.LOW_LOAD_ON, c.ControlMode.LOW_LOAD_OFF) for _, _, m in states[2:])
    # measure on/off run lengths
    runs, last, start = [], states[0][1], 0.0
    for ts, on, _ in states[1:]:
        if on != last:
            runs.append((last, ts - start))
            last, start = on, ts
    assert runs, "expected cycling"
    for on, length in runs[1:]:
        if on:
            assert length >= 12 * 60 - 1
        else:
            assert length >= 10 * 60 - 1
    assert setpoints == {40.0}  # low load always runs at the boiler minimum


def test_overshoot_blocks_heating():
    ctrl = make(min_on_time_min=0, min_off_time_min=0)
    ctrl.step(inp(0, room=20.0, outdoor=0.0))
    out = ctrl.step(inp(30, room=20.5, outdoor=0.0))
    assert not out.heating_enabled
    assert out.mode == c.ControlMode.SATISFIED
    out = ctrl.step(inp(60, room=20.2, outdoor=0.0))
    assert not out.heating_enabled  # still above resume threshold
    out = ctrl.step(inp(90, room=20.05, outdoor=0.0))
    assert out.heating_enabled


def test_learning_keeps_output_continuous():
    ctrl = make(learning_settle_min=0, learning_after_target_change_min=0)
    ctrl.state.integral = 5.0
    t = 0.0
    out_prev = None
    for _ in range(200):
        out = ctrl.step(inp(t, room=20.0, outdoor=5.0))
        if out_prev is not None:
            assert abs(out.requested_flow - out_prev.requested_flow) < 0.2
        out_prev = out
        t += 30
    assert ctrl.state.integral < 5.0
    assert ctrl.params.learned_seconds > 0


def test_setpoint_rate_limited():
    ctrl = make(setpoint_min_interval_s=60, setpoint_fast_delta=100, low_load_enabled=False)
    first = ctrl.step(inp(0, room=20.0, outdoor=0.0)).flow_setpoint
    second = ctrl.step(inp(10, room=19.0, outdoor=0.0)).flow_setpoint
    assert second == first
    third = ctrl.step(inp(70, room=19.0, outdoor=0.0)).flow_setpoint
    assert third > first


def test_floor_raises_when_boiler_cycles_by_itself():
    ctrl = make(min_on_time_min=1, min_off_time_min=1, cycle_period_min=10)
    t = 0.0
    flame = True
    for _i in range(int(3 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=15.0, flame=flame))
        # boiler stops by itself after 4 minutes of every on phase
        if out.heating_enabled:
            on_for = t - ctrl.state.heating_changed_at
            flame = on_for < 240
        else:
            flame = False
        t += 30
    assert ctrl.params.low_load_raise >= 1.0
    # the raised floor is what the on phases now ask for
    assert ctrl.state.sent_setpoint == 40.0 + ctrl.params.low_load_raise


def test_floor_stays_when_boiler_holds_the_flame():
    """Same cycles, but the burner stays lit for the whole on phase: nothing to learn."""
    ctrl = make(min_on_time_min=1, min_off_time_min=1, cycle_period_min=10)
    t = 0.0
    flame = False
    on_steps = 0
    for _ in range(int(3 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=15.0, flame=flame))
        flame = out.heating_enabled
        on_steps += out.heating_enabled
        t += 30
    assert on_steps > 0
    assert ctrl.params.low_load_raise == 0.0


def test_no_room_sensor_uses_curve():
    ctrl = make()
    out = ctrl.step(c.ControlInput(now=0, enabled=True, target=20, room_temp=None, outdoor_temp=0,
                                   min_flow_temp=40, max_flow_temp=70))
    assert out.mode == c.ControlMode.NO_SENSOR
    assert out.heating_enabled
    assert out.flow_setpoint == pytest.approx(55, abs=1)


def test_large_setpoint_change_is_immediate():
    ctrl = make(setpoint_min_interval_s=600, low_load_enabled=False)
    first = ctrl.step(inp(0, room=20.0, outdoor=0.0)).flow_setpoint
    second = ctrl.step(inp(10, room=18.5, target=20.0, outdoor=0.0)).flow_setpoint
    assert second >= first + 3


def test_trend_reduces_flow_when_room_climbs():
    """Same room temperature, rising fast vs flat: rising must ask less flow."""
    flat = make(low_load_enabled=False)
    rising = make(low_load_enabled=False)
    t = 0.0
    for i in range(60):  # 30 minutes
        flat_out = flat.step(inp(t, room=19.0, outdoor=5.0))
        rising_out = rising.step(inp(t, room=18.0 + i / 60.0, outdoor=5.0))  # +2 °C/h
        t += 30
    assert rising_out.room_trend == pytest.approx(2.0, abs=0.2)
    assert rising_out.requested_flow < flat_out.requested_flow - 2


def test_predictive_block_before_overshoot():
    ctrl = make(min_on_time_min=0, min_off_time_min=0, low_load_enabled=False)
    t = 0.0
    out = None
    for i in range(80):  # room climbing 1.5 °C/h through the target
        room = 19.6 + i * 1.5 / 120.0
        out = ctrl.step(inp(t, room=round(room, 2), outdoor=5.0))
        if not out.heating_enabled and room >= 20.0:
            break
        t += 30
    assert out is not None and not out.heating_enabled
    assert room < 20.4  # stopped before the actual overshoot threshold


def test_integral_frozen_far_from_target():
    ctrl = make()
    t = 0.0
    for _ in range(120):
        ctrl.step(inp(t, room=17.0, outdoor=5.0))
        t += 30
    assert ctrl.state.integral == 0.0


def test_low_load_phase_starts_when_boiler_switches():
    """An on phase must last its planned length after the delayed switch-on."""
    ctrl = make(min_on_time_min=12, min_off_time_min=10, cycle_period_min=45)
    t = 0.0
    switches = []
    last = None
    for _ in range(int(6 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=14.0))
        if out.heating_enabled != last:
            switches.append((t, out.heating_enabled))
            last = out.heating_enabled
        t += 30
    on_lengths = [b[0] - a[0] for a, b in zip(switches, switches[1:], strict=False) if a[1]]
    assert on_lengths and min(on_lengths) >= 12 * 60 - 1


def test_learning_state_and_confidence():
    ctrl = make(learning_settle_min=10, learning_after_target_change_min=0)
    t = 0.0
    out = ctrl.step(inp(t, room=18.0, outdoor=5.0))
    t += 30
    ctrl.step(inp(t, room=18.0, outdoor=5.0))
    assert ctrl.state.learning == c.LearningState.ROOM_NOT_STABLE
    assert ctrl.confidence() == 0
    for _ in range(int(4 * 3600 / 30)):
        t += 30
        out = ctrl.step(inp(t, room=20.0, outdoor=5.0 + t / 3600 * 0.8))  # slow weather change
    assert out is not None
    assert ctrl.state.learning == c.LearningState.LEARNING
    assert ctrl.params.learned_seconds > 2 * 3600
    assert ctrl.params.outdoor_max - ctrl.params.outdoor_min > 1.5
    assert 10 < ctrl.confidence() < 100


def test_learning_disabled_state():
    ctrl = make(learning_enabled=False)
    ctrl.step(inp(0, room=20.0, outdoor=5.0))
    ctrl.step(inp(30, room=20.0, outdoor=5.0))
    assert ctrl.state.learning == c.LearningState.DISABLED


def test_reset_keeps_boiler_floor():
    ctrl = make()
    ctrl.params.gain, ctrl.params.low_load_raise = 7.0, 3.0
    ctrl.reset_learning()
    assert ctrl.params.gain == pytest.approx(c.initial_gain(ctrl.cfg))
    assert ctrl.params.low_load_raise == 3.0


def test_no_boost_when_at_target_but_cooling():
    """Room at target with a falling trend (door opened): no warm-up boost, only P reacts."""
    ctrl = make(low_load_enabled=False)
    t = 0.0
    out = None
    for i in range(60):  # 30 min falling 1.6 °C/h, ending at target
        room = 20.8 - i * 0.8 / 60
        out = ctrl.step(inp(t, room=round(room, 2), outdoor=8.0))
        t += 30
    assert out.room_predicted < 19.8  # predicted well below target
    assert out.boost == 0.0
    assert out.requested_flow - out.curve_flow < 6  # only the proportional term


def test_boost_still_works_after_setback():
    ctrl = make(low_load_enabled=False)
    out = ctrl.step(inp(0, room=17.0, outdoor=8.0, target=20.0))
    assert out.boost == pytest.approx(ctrl.cfg.max_boost)


def _fast_warm_up(ctrl, outdoor=0.0, rate=3.0, start=18.0, until=19.6, **kw):
    """Air rising fast towards 20 °C (hot radiators, cold walls): the predicted gap closes early."""
    t, outs, room = 0.0, [], start
    while room < until:
        outs.append(ctrl.step(inp(t, room=round(room, 2), outdoor=outdoor, min_flow=30, **kw)))
        t += 30
        room += rate * 30 / 3600
    return outs, t


def test_boost_falls_gradually_after_a_fast_warm_up():
    """The ramp collapses as soon as the forecast says "arriving": the applied boost must not."""
    ctrl = make(low_load_enabled=False, learning_enabled=False)
    outs, _ = _fast_warm_up(ctrl)
    cfg = ctrl.cfg
    assert outs[0].boost == pytest.approx(cfg.max_boost)
    step = cfg.max_boost * 30 / (cfg.warm_up_release_horizons * cfg.prediction_horizon_min * 60)
    for a, b in zip(outs, outs[1:], strict=False):
        assert b.boost >= a.boost - step - 1e-9
    last = outs[-1]
    assert last.room_predicted >= 20.0  # the stateless ramp would be 0 here
    assert last.boost > cfg.max_boost * 0.75
    assert last.requested_flow > last.curve_flow + 10


def test_held_boost_is_released_at_target():
    ctrl = make(low_load_enabled=False, learning_enabled=False)
    _, t = _fast_warm_up(ctrl)
    out = ctrl.step(inp(t, room=20.0, outdoor=0.0, min_flow=30))
    assert out.boost == 0.0


def test_held_boost_is_capped_in_mild_weather():
    """At 15 °C outside the walls need little extra: the tail is capped by the share of the design load."""
    ctrl = make(low_load_enabled=False, learning_enabled=False)  # design 20 °C room / 0 °C outdoor
    outs, _ = _fast_warm_up(ctrl, outdoor=15.0)
    assert outs[0].boost == pytest.approx(ctrl.cfg.max_boost)
    assert outs[-1].boost <= ctrl.cfg.max_boost * (20.0 - 15.0) / 20.0 + 1e-9


def test_boost_is_not_held_on_a_burner_limited_boiler():
    """Any flow above the threshold makes such a boiler cycle by itself: the stateless ramp applies."""
    ctrl = make(learning_enabled=False)
    ctrl.params.low_load_threshold = 15.0
    outs, _ = _fast_warm_up(ctrl)
    assert outs[0].boost == pytest.approx(ctrl.cfg.max_boost)
    assert outs[-1].boost == 0.0


def test_held_boost_is_forgotten_when_heating_is_switched_off():
    ctrl = make(low_load_enabled=False, learning_enabled=False)
    _, t = _fast_warm_up(ctrl)
    assert ctrl.state.boost > 0
    ctrl.step(inp(t, room=19.6, outdoor=0.0, enabled=False))
    assert ctrl.state.boost == 0.0


# ---- properties from the external review (0.5.0)

def test_flow_can_go_below_curve_when_room_above_target():
    """Room above target and still rising (not yet blocked): flow must drop below the curve."""
    ctrl = make(low_load_enabled=False)
    t = 0.0
    out = None
    for i in range(60):
        out = ctrl.step(inp(t, room=round(20.0 + i * 0.3 / 60, 2), outdoor=0.0, min_flow=30))
        t += 30
    assert out.p_term < 0 and out.boost == 0
    assert out.requested_flow < out.curve_flow - 1


def test_no_integral_windup_at_floor_without_low_load():
    """Low-load off: output stuck at the floor, room above target -> integral must not wind down."""
    ctrl = make(low_load_enabled=False, learning_enabled=False)
    t = 0.0
    for _ in range(600):
        ctrl.step(inp(t, room=20.3, outdoor=15.0, min_flow=40))
        t += 30
    assert ctrl.state.integral > -0.5


def test_learning_paused_while_outdoor_changes_fast():
    ctrl = make(learning_settle_min=0, learning_after_target_change_min=0)
    t = 0.0
    ctrl.step(inp(t, room=20.0, outdoor=10.0))
    for _ in range(120):
        t += 30
        ctrl.step(inp(t, room=20.0, outdoor=2.0))  # sudden 8 °C drop
    assert ctrl.state.learning == c.LearningState.OUTDOOR_CHANGING


def test_effective_outdoor_attenuation_optional():
    ctrl = make(low_load_enabled=False, outdoor_mix=0.5)
    first = ctrl.step(inp(0, room=20.0, outdoor=10.0)).curve_flow
    out = ctrl.step(inp(30, room=20.0, outdoor=0.0))  # step change
    mid = c.curve_flow(20.0, 5.0, ctrl.params, ctrl.cfg.emitter_exponent)
    assert first < out.curve_flow == pytest.approx(mid, abs=0.3)


def test_low_load_to_modulation_is_continuous():
    """At the boundary requested == floor the duty is 1: same heat as modulating at the floor."""
    assert c.low_load_duty(40.0, 20.0, 40.0, 1.3) == pytest.approx(1.0)
    assert c.low_load_duty(39.0, 20.0, 40.0, 1.3) == pytest.approx((19 / 20) ** 1.3)


def _run_to_low_load_on(ctrl, t):
    out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))
    while out.mode != c.ControlMode.LOW_LOAD_ON:
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))
    return out, t


def test_hot_water_does_not_raise_the_floor():
    """After hot water the burner waits for the primary to cool: not cycling."""
    ctrl = make()
    out, t = _run_to_low_load_on(ctrl, 0.0)
    for _ in range(6):  # burner running in the on phase
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True))
    for _ in range(10):  # 5 minutes of hot water
        t += 30
        ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True, dhw_active=True))
    for _ in range(6):  # burner off while the primary circuit cools
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))
    while out.mode == c.ControlMode.LOW_LOAD_ON:
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True))
    assert ctrl.params.low_load_raise == 0.0



# ---- branches found uncovered by the test-environment audit


def test_zero_duty_never_fires_and_rechecks_every_5_minutes():
    """Outdoor at the target temperature: the curve asks for room temperature, so no heat at all."""
    ctrl = make()
    t = 0.0
    for _ in range(int(2 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=20.0))
        assert not out.heating_enabled
        t += 30
    assert out.mode == c.ControlMode.LOW_LOAD_OFF
    assert out.duty == 0.0
    assert 0 < out.phase_remaining_s <= 5 * 60


def test_nearly_full_duty_runs_whole_periods():
    ctrl = make(cycle_period_min=45)
    ctrl.state.phase_on = False
    ctrl._next_phase(0.99, now=0.0)
    assert ctrl.state.phase_on
    assert ctrl.state.phase_planned == 45 * 60
    ctrl._next_phase(0.99, now=45 * 60)
    assert ctrl.state.phase_on  # no off phase in between


def _modulate_with_stops(ctrl, stops, flow_at_stop=None, every_s=900.0, room=20.0, **kw):
    """Modulating near the floor; the burner stops by itself ``stops`` times, ``every_s`` apart."""
    t = 0.0
    out = ctrl.step(inp(t, room=room, outdoor=6.0, flame=True, flow_temp=45.0, **kw))
    for _ in range(stops):
        for _ in range(int(every_s / 30) - 2):
            t += 30
            burning = out.flow_setpoint if flow_at_stop is None else flow_at_stop
            out = ctrl.step(inp(t, room=room, outdoor=6.0, flame=True, flow_temp=burning, **kw))
        flow = out.flow_setpoint + 4 if flow_at_stop is None else flow_at_stop
        for _ in range(2):
            t += 30
            out = ctrl.step(inp(t, room=room, outdoor=6.0, flame=False, flow_temp=flow, **kw))
    return out, t


def test_boiler_cycling_while_modulating_raises_the_threshold():
    """Three hot stops in an hour while modulating: minimum power above the load, low load from now on."""
    ctrl = make(min_flow_temp=40.0, learning_enabled=False)
    out, _ = _modulate_with_stops(ctrl, 3, min_flow=40)
    assert ctrl.params.low_load_threshold >= out.requested_flow - 40.0
    assert ctrl.params.low_load_raise == 0.0  # the classic floor is a different thing
    assert out.mode in (c.ControlMode.LOW_LOAD_ON, c.ControlMode.LOW_LOAD_OFF)


def test_two_stops_in_an_hour_are_tolerated():
    ctrl = make(learning_enabled=False)
    _modulate_with_stops(ctrl, 2, min_flow=40)
    assert ctrl.params.low_load_threshold == 0.0


@pytest.mark.parametrize(
    "kw",
    [
        {"flow_at_stop": 30.0},  # never reached the setpoint: lockout or flame failure, not cycling
        {"fault": True},
    ],
    ids=["cold-stop", "fault"],
)
def test_stops_that_are_not_cycling_do_not_raise_the_threshold(kw):
    ctrl = make(learning_enabled=False)
    _modulate_with_stops(ctrl, 4, min_flow=40, **kw)
    assert ctrl.params.low_load_threshold == 0.0


def test_stops_during_a_warm_up_do_not_raise_the_threshold():
    ctrl = make(learning_enabled=False)
    out, _ = _modulate_with_stops(ctrl, 4, min_flow=40, room=19.0)
    assert out.boost > 0
    assert ctrl.params.low_load_threshold == 0.0


def test_no_outdoor_sensor_uses_mild_default_and_does_not_learn():
    ctrl = make(learning_settle_min=0, learning_after_target_change_min=0)
    out = None
    for i in range(10):
        out = ctrl.step(inp(i * 30.0, room=20.0, outdoor=None))
    expected = c.curve_flow(20.0, ctrl.cfg.design_outdoor_temp + 10.0, ctrl.params, 1.3)
    assert out.curve_flow == pytest.approx(expected)
    assert ctrl.state.learning == c.LearningState.NO_OUTDOOR
    assert ctrl.params.learned_seconds == 0


def test_long_wait_after_hot_water_is_not_cycling():
    """Near the floor the burner can wait well over 10 minutes after hot water before relighting."""
    ctrl = make()
    out, t = _run_to_low_load_on(ctrl, 0.0)
    planned_end = t + out.phase_remaining_s
    for _ in range(4):  # burner running in the on phase
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True))
    for _ in range(6):  # hot water
        t += 30
        ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True, dhw_active=True))
    while out.mode == c.ControlMode.LOW_LOAD_ON:  # burner never relights in this on phase
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))
    assert t >= planned_end  # the on phase ran to its end: no stop was seen
    assert not ctrl.state.burn_cycle


def test_real_cycle_after_hot_water_is_still_seen():
    """After hot water the burner relights for heating and then stops by itself: that is cycling."""
    ctrl = make(cycle_period_min=90, min_on_time_min=45)
    out, t = _run_to_low_load_on(ctrl, 0.0)
    for _ in range(6):  # hot water at the start of the on phase
        t += 30
        ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True, dhw_active=True))
    for _ in range(25):  # primary cools: flame off for 12.5 minutes
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))
    for _ in range(4):  # relit for heating
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True))
    assert out.mode == c.ControlMode.LOW_LOAD_ON
    t += 30
    out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))  # then stops by itself
    assert not out.heating_enabled  # that run was the on phase
    assert ctrl.state.burn_cycle


def test_hot_water_does_not_eat_the_low_load_on_phase():
    """A combi heats the tap during a draw: the on phase waits instead of running out."""
    ctrl = make()
    out, t = _run_to_low_load_on(ctrl, 0.0)
    planned_end = t + out.phase_remaining_s
    for _ in range(16):  # 8 minutes of hot water at the start of the on phase
        t += 30
        ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True, dhw_active=True))
    while out.mode == c.ControlMode.LOW_LOAD_ON:
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True))
    assert t >= planned_end + 8 * 60  # the house still gets the whole planned on phase


def test_burner_run_after_hot_water_does_not_count_the_draw():
    """The off phase after a run that stopped by itself follows the heating run, not run + draw."""

    def off_phase(draw_steps):
        ctrl = make(cycle_period_min=90, min_on_time_min=45)
        t = 0.0
        out = ctrl.step(inp(t, room=19.9, outdoor=15.0, flame=False))
        while out.mode != c.ControlMode.LOW_LOAD_ON:
            t += 30
            out = ctrl.step(inp(t, room=19.9, outdoor=15.0, flame=False))
        for _ in range(draw_steps):
            t += 30
            ctrl.step(inp(t, room=19.9, outdoor=15.0, flame=True, dhw_active=True))
        for _ in range(25):  # the burner waits for the primary circuit to cool
            t += 30
            ctrl.step(inp(t, room=19.9, outdoor=15.0, flame=False))
        for _ in range(10):  # relit for heating
            t += 30
            ctrl.step(inp(t, room=19.9, outdoor=15.0, flame=True))
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=15.0, flame=False))  # stops by itself
        assert not out.heating_enabled
        return out.phase_remaining_s

    # duty about 0.5 here: counting the 10-minute draw would add about 10 minutes of pause
    assert off_phase(20) == pytest.approx(off_phase(1), abs=60)


@pytest.mark.parametrize("duty", [0.15, 0.3, 0.5, 0.7, 0.8, 0.85, 0.9, 0.95])
def test_phase_times_deliver_the_requested_duty(duty):
    """Minimum on/off times stretch the other phase: the average stays the requested duty."""
    ctrl = make(cycle_period_min=45, min_on_time_min=12, min_off_time_min=10, max_off_time_min=90)
    times = ctrl._phase_times(duty)
    if times is None:  # nearly continuous
        assert duty >= 0.9
        return
    on, off = times
    assert on >= 12 * 60 - 1e-6 and 10 * 60 - 1e-6 <= off <= 90 * 60 + 1e-6
    assert on / (on + off) == pytest.approx(duty, abs=0.01)


def test_entering_low_load_while_burning_keeps_the_on_phase():
    """Heating just switched on, then the request drops just below the floor: no immediate off phase."""
    ctrl = make(min_on_time_min=12, min_off_time_min=10, cycle_period_min=45)
    t = 0.0
    out = ctrl.step(inp(t, room=19.0, outdoor=5.0))  # cold room: modulating, heating on
    assert out.heating_enabled
    switched_on = ctrl.state.heating_changed_at
    t += 60
    out = ctrl.step(inp(t, room=20.0, outdoor=12.5))  # request now just below the floor
    assert out.mode == c.ControlMode.LOW_LOAD_ON
    assert out.phase_remaining_s == pytest.approx(switched_on + ctrl.state.phase_planned - t)
    assert ctrl.state.phase_planned >= 12 * 60


# ---- burner-limited low load (minimum power above the load)


def _burner_limited(**kw):
    ctrl = make(learning_enabled=False, min_on_time_min=12, min_off_time_min=10, max_off_time_min=90, **kw)
    ctrl.params.low_load_threshold = 15.0  # boiler seen cycling by itself up to 55 °C
    return ctrl


def _one_run(ctrl, t, room=19.9, **kw):
    """Step until heating is on, burn for 4 minutes, then the burner stops by itself."""
    out = ctrl.step(inp(t, room=room, outdoor=8.0, flame=False, **kw))
    while not out.heating_enabled:
        t += 30
        out = ctrl.step(inp(t, room=room, outdoor=8.0, flame=False, **kw))
    for _ in range(8):
        t += 30
        out = ctrl.step(inp(t, room=room, outdoor=8.0, flame=True, flow_temp=out.flow_setpoint, **kw))
    t += 30
    out = ctrl.step(inp(t, room=room, outdoor=8.0, flame=False, flow_temp=out.flow_setpoint + 4, **kw))
    return out, t


def test_burner_limited_run_goes_above_the_request():
    ctrl = _burner_limited()
    ctrl.params.low_load_run_overshoot = 6.0
    out = ctrl.step(inp(0.0, room=19.9, outdoor=8.0, flame=False))
    assert out.mode == c.ControlMode.LOW_LOAD_ON
    assert out.requested_flow < out.threshold_flow == 55.0
    assert out.flow_setpoint == round(out.requested_flow + ctrl.cfg.low_load_hysteresis + 6.0)


def test_burner_limited_next_run_waits_for_the_room():
    """After a run the water keeps heating: no new run while the room is above target, whatever the duty."""
    ctrl = _burner_limited()
    out, t = _one_run(ctrl, 0.0)
    assert not out.heating_enabled  # the run was the on phase
    stop = t
    while t < stop + 60 * 60:
        t += 30
        out = ctrl.step(inp(t, room=20.1, outdoor=8.0, flame=False))
        assert not out.heating_enabled
    t += 30
    out = ctrl.step(inp(t, room=19.8, outdoor=8.0, flame=False))  # now the room asks
    assert out.heating_enabled


def test_burner_limited_respects_the_minimum_off_time():
    ctrl = _burner_limited()
    out, t = _one_run(ctrl, 0.0)
    stop = t
    while t < stop + 9 * 60:
        t += 30
        out = ctrl.step(inp(t, room=19.5, outdoor=8.0, flame=False))
        assert not out.heating_enabled
    while t < stop + 11 * 60:
        t += 30
        out = ctrl.step(inp(t, room=19.5, outdoor=8.0, flame=False))
    assert out.heating_enabled


def test_burner_limited_no_run_during_hot_water():
    ctrl = _burner_limited()
    out, t = _one_run(ctrl, 0.0)
    stop = t
    while t < stop + 30 * 60:
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=8.0, flame=True, dhw_active=True))
        assert not out.heating_enabled


def test_burner_limited_runs_after_max_off_even_if_the_sensor_is_silent():
    """A slow or coarse sensor may keep showing target: start anyway after max_off_time."""
    ctrl = _burner_limited()
    out, t = _one_run(ctrl, 0.0, room=20.0)
    stop = t
    while not out.heating_enabled:
        t += 30
        out = ctrl.step(inp(t, room=20.0, outdoor=8.0, flame=False))
        assert t <= stop + 91 * 60
    assert t >= stop + 90 * 60


def test_overshoot_block_keeps_low_load_and_counts_the_room_peak():
    ctrl = _burner_limited()
    out, t = _one_run(ctrl, 0.0)
    for _ in range(20):
        t += 30
        ctrl.step(inp(t, room=20.6, outdoor=8.0, flame=False))
    assert ctrl.state.blocked and ctrl.state.low_load
    assert ctrl.state.cycle_peak == 20.6


def _adapt(ctrl, cycle_min, peak, n=3):
    for _ in range(n):
        ctrl._adapt_cycles(cycle_min * 60, peak)


def test_short_cycles_raise_the_run_overshoot_in_proportion():
    ctrl = _burner_limited()
    _adapt(ctrl, 20, 0.1)  # starts every 20 minutes, room peak small
    first = ctrl.params.low_load_run_overshoot
    assert first >= 1.0
    _adapt(ctrl, 20, 0.1)
    assert ctrl.params.low_load_run_overshoot > first
    assert ctrl.params.low_load_raise == 0.0


def test_room_peak_lowers_the_run_overshoot():
    ctrl = _burner_limited()
    ctrl.params.low_load_run_overshoot = 12.0
    _adapt(ctrl, 20, 0.6)  # short cycles, but each run warms the room too much
    assert ctrl.params.low_load_run_overshoot < 12.0


def test_run_overshoot_is_capped():
    ctrl = _burner_limited()
    for _ in range(20):
        _adapt(ctrl, 10, 0.0)
    assert ctrl.params.low_load_run_overshoot == ctrl.cfg.low_load_max_run_overshoot


def test_classic_floor_moves_by_one_degree():
    ctrl = make()
    _adapt(ctrl, 20, 0.1)
    assert ctrl.params.low_load_raise == 1.0
    _adapt(ctrl, 20, 0.6)
    assert ctrl.params.low_load_raise == 0.0
    assert ctrl.params.low_load_run_overshoot == 0.0


def test_cycles_of_the_other_mode_are_not_mixed():
    ctrl = make()
    _adapt(ctrl, 20, 0.1, n=2)
    ctrl.params.low_load_threshold = 10.0
    _adapt(ctrl, 20, 0.1, n=1)  # third cycle, but the first in burner-limited mode
    assert ctrl.params.low_load_raise == 0.0 and ctrl.params.low_load_run_overshoot == 0.0


def test_classic_self_stop_ends_the_on_phase():
    """The boiler stops by itself at the floor: keeping heating on would only restart it after anti-cycling."""
    ctrl = make(cycle_period_min=45, min_on_time_min=12)
    out, t = _run_to_low_load_on(ctrl, 0.0)
    for _ in range(8):
        t += 30
        out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=True))
    t += 30
    out = ctrl.step(inp(t, room=19.9, outdoor=12.0, flame=False))
    assert not out.heating_enabled
    assert out.mode == c.ControlMode.LOW_LOAD_OFF
    assert out.phase_remaining_s >= ctrl.cfg.min_off_time_min * 60 - 1


def test_short_flame_is_not_a_clean_phase():
    """A phase ended right after entry (flame seen 1 minute) must not count towards lowering."""
    ctrl = make()
    ctrl.params.low_load_raise = 3.0
    ctrl.state.clean_phases = ctrl.cfg.low_load_clean_phases_to_lower - 1
    ctrl.state.phase_flame_seen = True
    ctrl.state.phase_flame_s = 60.0
    ctrl._finish_on_phase()
    assert ctrl.params.low_load_raise == 3.0
    ctrl.state.phase_flame_s = 6 * 60.0
    ctrl._finish_on_phase()
    assert ctrl.params.low_load_raise == 2.0


def test_clean_phases_lower_the_threshold_first():
    ctrl = _burner_limited()
    ctrl.params.low_load_raise = 3.0
    ctrl.state.clean_phases = ctrl.cfg.low_load_clean_phases_to_lower - 1
    ctrl.state.phase_flame_s = 6 * 60.0
    ctrl._finish_on_phase()
    assert ctrl.params.low_load_threshold == 14.0 and ctrl.params.low_load_raise == 3.0


def test_threshold_lowered_after_hours_of_quiet_modulation():
    ctrl = make(learning_enabled=False, low_load_threshold_lower_h=1.0)
    ctrl.params.low_load_threshold = 2.0
    t = 0.0
    for _ in range(int(1.1 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=8.0, flame=True, flow_temp=44.0))
        t += 30
    assert out.mode in (c.ControlMode.MODULATING, c.ControlMode.WARM_UP)
    assert ctrl.params.low_load_threshold == 1.0


def test_reset_learning_keeps_the_boiler_properties():
    ctrl = make()
    ctrl.params.low_load_raise, ctrl.params.low_load_threshold, ctrl.params.low_load_run_overshoot = 2.0, 9.0, 5.0
    ctrl.params.gain = 9.0
    ctrl.reset_learning()
    p = ctrl.params
    assert (p.low_load_raise, p.low_load_threshold, p.low_load_run_overshoot) == (2.0, 9.0, 5.0)
    assert p.gain == c.initial_gain(ctrl.cfg)


def test_burner_limited_max_off_waits_while_the_room_is_warm():
    """Sun holds the room above target: no run just because max_off has passed."""
    ctrl = _burner_limited()
    out, t = _one_run(ctrl, 0.0, room=20.0)
    stop = t
    while t < stop + 120 * 60:
        t += 30
        out = ctrl.step(inp(t, room=20.2, outdoor=8.0, flame=False))
        assert not out.heating_enabled


# ------------------------------------------------------------- averaged learning
def _cycling_room(ctrl, hours, t=0.0, mean=20.05, amp=0.25, outdoor=0.0, drift=0.0, period_s=2400, **kw):
    """Room going up and down around ``mean``: never stable for the step-by-step gate."""
    out = None
    start = t
    for _ in range(int(hours * 3600 / 30)):
        tri = 4 * abs((t % period_s) / period_s - 0.5) - 1
        room = mean + amp * tri + drift * (t - start) / 3600
        out = ctrl.step(inp(t, room=round(room, 2), outdoor=outdoor, **kw))
        t += 30
    return out, t


def _curve(ctrl, outdoor=0.0):
    return c.curve_flow(20.0, outdoor, ctrl.params, ctrl.cfg.emitter_exponent)


def test_averaged_learning_moves_the_integral_into_the_curve():
    ctrl = make(learning_after_target_change_min=0, low_load_enabled=False)
    ctrl.state.integral = -6.0
    before = _curve(ctrl)
    _, t = _cycling_room(ctrl, 1.9)
    assert ctrl.params.learned_seconds == 0  # never stable step by step
    _, t = _cycling_room(ctrl, 0.2, t)
    assert ctrl.params.learned_seconds == pytest.approx(7200, abs=60)
    moved = before - _curve(ctrl)
    assert 1.5 < moved < 4.0
    # the output stays continuous: what left the integral went into the curve
    assert ctrl.state.integral == pytest.approx(-6.0 + moved, abs=0.5)
    assert ctrl.state.learning == c.LearningState.LEARNING_WINDOW
    _cycling_room(ctrl, 2.0, t, mean=19.6, amp=0.15)  # next window rejected
    assert ctrl.state.learning == c.LearningState.ROOM_NOT_STABLE


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"mean": 19.6, "amp": 0.15}, "mean error above 0.3"),
        ({"mean": 19.9, "drift": 0.2}, "room drifting 0.4 °C in 2 h"),
        ({"outdoor": 16.0, "low_load": True}, "mostly low load"),
        ({"burner_limited": True}, "burner-limited"),
        ({"after_change": True}, "within 4 h of a target change"),
    ],
)
def test_averaged_learning_gates(kw, reason):
    kw = dict(kw)
    ctrl = make(
        learning_after_target_change_min=240 if kw.pop("after_change", False) else 0,
        low_load_enabled=kw.pop("low_load", False) or kw.get("burner_limited", False),
    )
    if kw.pop("burner_limited", False):
        ctrl.params.low_load_threshold = 3.0
    ctrl.state.integral = -6.0
    _cycling_room(ctrl, 3.9, **kw)
    assert ctrl.params.learned_seconds == 0, reason


def test_averaged_learning_pauses_during_hot_water():
    ctrl = make(learning_after_target_change_min=0, low_load_enabled=False)
    ctrl.state.integral = -6.0
    _, t = _cycling_room(ctrl, 1.0)
    _, t = _cycling_room(ctrl, 0.5, t, dhw_active=True)
    _, t = _cycling_room(ctrl, 0.9, t)
    assert ctrl.params.learned_seconds == 0
    _, t = _cycling_room(ctrl, 0.2, t)
    assert ctrl.params.learned_seconds > 0  # the hour before hot water still counts


def test_averaged_learning_does_not_count_twice_what_the_stable_path_learned():
    """One stable hour, then one cycling hour: the window adds only the hour not learned yet."""
    ctrl = make(learning_after_target_change_min=0, learning_settle_min=0, low_load_enabled=False)
    ctrl.state.integral = -6.0
    t = 0.0
    for _ in range(int(3600 / 30)):
        ctrl.step(inp(t, room=20.0, outdoor=0.0))
        t += 30
    assert ctrl.state.learning == c.LearningState.LEARNING
    stable = ctrl.params.learned_seconds
    assert stable > 3000
    _, t = _cycling_room(ctrl, 1.1, t, mean=20.0, amp=0.2)
    assert ctrl.params.learned_seconds > stable + 3000  # the window learned its cycling hour
    assert ctrl.params.learned_seconds <= t


# ------------------------------------------------------------- boiler adaptation
def test_target_change_drops_the_open_cycle():
    ctrl = make()
    ctrl.step(inp(0.0, outdoor=0.0))
    st = ctrl.state
    st.cycles.extend([(1200.0, 0.1), (1500.0, 0.2)])
    st.cycle_started_at, st.cycle_peak, st.burn_cycle = 0.0, 20.3, True
    ctrl.step(inp(30.0, outdoor=0.0, target=20.5))
    assert st.cycles == [] and st.cycle_started_at is None and st.cycle_peak is None and not st.burn_cycle


def test_reset_boiler_adaptation_keeps_the_curve():
    ctrl = make()
    p = ctrl.params
    p.low_load_raise, p.low_load_threshold, p.low_load_run_overshoot, p.gain = 2.0, 9.0, 5.0, 3.3
    ctrl.state.cycles.append((600.0, 0.1))
    ctrl.state.modulating_stops.append(0.0)
    ctrl.reset_boiler_adaptation()
    assert (p.low_load_raise, p.low_load_threshold, p.low_load_run_overshoot, p.gain) == (0.0, 0.0, 0.0, 3.3)
    assert not ctrl.state.cycles and not ctrl.state.modulating_stops


# ---- 0.7.1: learning in low-load cycles (mild climate)

def test_low_load_window_teaches_cycle_correction_not_curve():
    """A stable low-load window moves its mean integral into the cycle correction, output continuous."""
    ctrl = make(learning_after_target_change_min=0, learning_settle_min=0)
    gain, offset = ctrl.params.gain, ctrl.params.offset
    st = ctrl.state
    st.low_load = True
    st.heating_on = True
    st.integral = 6.0
    before = ctrl.params.low_load_bias + st.integral
    ctrl._learn_low_load(6.0, 3600.0)
    assert ctrl.params.low_load_bias > 0
    assert ctrl.params.low_load_bias + st.integral == pytest.approx(before)
    assert (ctrl.params.gain, ctrl.params.offset) == (gain, offset)
    assert ctrl.params.low_load_learned_seconds == 3600.0


def test_mild_climate_low_load_learns_and_frees_the_integral():
    """Room held at target by low-load cycles for hours: the correction learns, the integral leaves its limit."""
    ctrl = make(learning_after_target_change_min=0, learning_settle_min=0, learning_window_min=60)
    ctrl.state.integral = 4.0
    t = 0.0
    gain, offset = ctrl.params.gain, ctrl.params.offset
    for _ in range(int(10 * 3600 / 30)):
        ctrl.step(inp(t, room=20.0, outdoor=16.0, flame=None))
        t += 30
    assert ctrl.state.low_load
    assert ctrl.params.low_load_learned_seconds > 3600
    assert abs(ctrl.state.integral) < 2.0
    assert ctrl.params.low_load_bias > 2.0
    assert (ctrl.params.gain, ctrl.params.offset) == (gain, offset)  # the curve is not bent by low load
    assert ctrl.learning_shares()  # time per learning state is tracked


def test_low_load_bias_is_applied_to_the_duty():
    ctrl = make()
    t = 0.0
    for _ in range(3):
        out = ctrl.step(inp(t, room=20.0, outdoor=14.0))
        t += 30
    base = out.duty
    ctrl.params.low_load_bias = 3.0
    out = ctrl.step(inp(t, room=20.0, outdoor=14.0))
    assert out.duty > base


def test_learning_shares_decay_and_sum():
    ctrl = make()
    t = 0.0
    for _ in range(200):
        ctrl.step(inp(t, room=18.0, outdoor=5.0))
        t += 30
    shares = ctrl.learning_shares()
    assert 95 <= sum(shares.values()) <= 105
    assert next(iter(shares)) in {s.value for s in c.LearningState}


# ---- 0.7.2: a positive cycle correction follows the boiler into modulation

def _with_bias(bias: float, **cfg):
    ctrl = make(min_flow_temp=41.0, max_flow_temp=50.0, design_flow_temp=55.0, design_outdoor_temp=-2.0, **cfg)
    ctrl.params.low_load_bias = bias
    return ctrl


def _hold(ctrl, outdoor: float, hours: float, t: float, target: float = 21.0):
    out = None
    for _ in range(int(hours * 120)):
        out = ctrl.step(inp(t, room=target, outdoor=outdoor, target=target))
        t += 30
    return out, t


def test_colder_day_keeps_the_learned_correction():
    """What the cycles have learned is asked for as flow when the boiler modulates (0.7.1 stayed at 41 °C)."""
    ctrl = _with_bias(9.0, learning_enabled=False)
    out, t = _hold(ctrl, outdoor=18.0, hours=1, t=0.0)
    assert ctrl.state.low_load
    assert ctrl.state.bias_in_integral == 0.0
    out, t = _hold(ctrl, outdoor=8.0, hours=1, t=t)
    assert not ctrl.state.low_load
    assert out.flow_setpoint == 50.0
    assert ctrl.state.bias_in_integral == 9.0


def test_correction_moves_without_a_step_and_comes_back():
    ctrl = _with_bias(6.0, learning_enabled=False)
    t, previous, regimes = 0.0, None, set()
    for i in range(1200):
        outdoor = 18.0 - 10.0 * (1 - abs(1 - i / 600))  # 18 -> 8 -> 18
        out = ctrl.step(inp(t, room=21.0, outdoor=outdoor, target=21.0))
        st = ctrl.state
        demand = out.requested_flow + (ctrl.params.low_load_bias if st.low_load else 0.0)
        if previous is not None:
            assert abs(demand - previous) < 0.3
        previous = demand
        regimes.add(st.low_load)
        assert st.bias_in_integral == (0.0 if st.low_load else 6.0)
        t += 30
    assert regimes == {True, False}
    assert ctrl.state.low_load
    assert ctrl.state.integral == pytest.approx(0.0, abs=0.01)


def test_curve_learns_the_correction_while_modulating():
    ctrl = _with_bias(6.0, learning_after_target_change_min=0, learning_settle_min=0)
    gain = ctrl.params.gain
    _hold(ctrl, outdoor=6.0, hours=8, t=0.0)
    assert ctrl.params.gain > gain
    assert ctrl.state.integral < 3.0


def test_negative_correction_stays_in_the_duty():
    ctrl = _with_bias(-6.0, learning_enabled=False)
    _hold(ctrl, outdoor=4.0, hours=1, t=0.0)
    assert not ctrl.state.low_load
    assert ctrl.state.bias_in_integral == 0.0
    assert ctrl.state.integral == pytest.approx(0.0, abs=0.01)


def test_off_and_reset_forget_where_the_correction_was():
    ctrl = _with_bias(6.0, learning_enabled=False)
    _, t = _hold(ctrl, outdoor=6.0, hours=1, t=0.0)
    assert ctrl.state.bias_in_integral == 6.0
    ctrl.step(inp(t, room=21.0, outdoor=6.0, target=21.0, enabled=False))
    assert (ctrl.state.integral, ctrl.state.bias_in_integral, ctrl.params.low_load_bias) == (0.0, 0.0, 6.0)
    _hold(ctrl, outdoor=6.0, hours=1, t=t + 30)
    assert ctrl.state.bias_in_integral == 6.0
    ctrl.reset_learning()
    assert (ctrl.state.integral, ctrl.state.bias_in_integral, ctrl.params.low_load_bias) == (0.0, 0.0, 0.0)


def test_curve_only_uses_the_positive_correction():
    """Without the room sensor the flow keeps what the cycles had learned."""
    with_bias, without = _with_bias(6.0), _with_bias(0.0)
    a = with_bias.step(inp(0.0, room=None, outdoor=8.0, target=21.0))
    b = without.step(inp(0.0, room=None, outdoor=8.0, target=21.0))
    assert a.requested_flow == pytest.approx(b.requested_flow + 6.0)
