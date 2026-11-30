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


def make(**kw) -> "c.HeatingController":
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
    for _ in range(int(4 * 3600 / 30)):
        out = ctrl.step(inp(t, room=20.0, outdoor=15.0))
        states.append((t, out.heating_enabled, out.mode))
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
    assert all(out_sp == 40 for out_sp in [ctrl.state.sent_setpoint])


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
    ctrl = make(learning_settle_min=0)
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
    assert ctrl.params.samples > 0


def test_setpoint_rate_limited():
    ctrl = make(setpoint_min_interval_s=60, low_load_enabled=False)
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


def test_no_room_sensor_uses_curve():
    ctrl = make()
    out = ctrl.step(c.ControlInput(now=0, enabled=True, target=20, room_temp=None, outdoor_temp=0,
                                   min_flow_temp=40, max_flow_temp=70))
    assert out.mode == c.ControlMode.NO_SENSOR
    assert out.heating_enabled
    assert out.flow_setpoint == pytest.approx(55, abs=1)
