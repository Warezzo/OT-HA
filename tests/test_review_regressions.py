"""Regression tests from the second code review.

1. A warm-up with low-load cycling stays one heat-up episode.
2. The boiler minimum (ID 49) is used even when it is below the 40 °C fallback.
3. A lost or silent outdoor sensor stops the curve learning.
4. Weather transients: when learning pauses and when it resumes.
"""

from __future__ import annotations

import json
from datetime import timedelta

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_mqtt_message

from custom_components.otgateway_thermostat.const import OUTDOOR_SENSOR_STALE_S
from custom_components.otgateway_thermostat.controller import (
    ControlInput,
    ControllerConfig,
    ControlMode,
    ControlOutput,
    HeatingController,
    LearningState,
)
from custom_components.otgateway_thermostat.planner import WarmUpTracker

from .test_integration import PREFIX, STATE, _setup


# ----------------------------------------------------------- 1. warm-up episodes
def test_low_load_off_phase_is_still_heat_demand():
    for mode in (ControlMode.LOW_LOAD_ON, ControlMode.LOW_LOAD_OFF, ControlMode.MODULATING, ControlMode.WARM_UP):
        assert ControlOutput(heating_enabled=False, flow_setpoint=40, mode=mode).heat_demand
    for mode in (ControlMode.OFF, ControlMode.SATISFIED):
        assert not ControlOutput(heating_enabled=False, flow_setpoint=40, mode=mode).heat_demand


def test_warm_up_with_low_load_cycles_is_one_episode():
    """18 -> 21 °C with 12 min on / 10 min off: one episode, measured from 18 °C."""
    tracker = WarmUpTracker()
    t, room, episodes = 0.0, 18.0, []
    while room < 21.0 and t < 12 * 3600:
        burner_on = (t % (22 * 60)) < 12 * 60
        mode = ControlMode.LOW_LOAD_ON if burner_on else ControlMode.LOW_LOAD_OFF
        out = ControlOutput(heating_enabled=burner_on, flow_setpoint=40, mode=mode)
        if (ep := tracker.update(t, room, 21.0, 5.0, out.heat_demand)) is not None:
            episodes.append(ep)
        room += (1.5 if burner_on else -0.2) * 30 / 3600
        t += 30
    assert len(episodes) == 1
    rate, outdoor = episodes[0]
    # (20.8 - 18) °C over the whole time, off phases included
    assert 0.5 < rate < 0.9
    assert outdoor == 5.0


def test_warm_up_ends_when_demand_ends():
    tracker = WarmUpTracker()
    assert tracker.update(0, 18.0, 21.0, 5.0, True) is None
    assert tracker.start_time is not None
    assert tracker.update(600, 18.5, 21.0, 5.0, False) is None  # heating switched off
    assert tracker.start_time is None


# ----------------------------------------------------------- 2. boiler minimum
def test_boiler_minimum_below_the_fallback_is_used():
    ctrl = HeatingController(ControllerConfig(min_flow_temp=40.0, max_flow_temp=70.0))
    out = ctrl.step(ControlInput(now=0, enabled=True, target=20.0, room_temp=20.0, outdoor_temp=12.0,
                                 min_flow_temp=30.0, max_flow_temp=70.0))
    assert out.floor_flow == 30.0


def test_configured_minimum_used_without_boiler_value():
    ctrl = HeatingController(ControllerConfig(min_flow_temp=40.0, max_flow_temp=70.0))
    out = ctrl.step(ControlInput(now=0, enabled=True, target=20.0, room_temp=20.0, outdoor_temp=12.0))
    assert out.floor_flow == 40.0


async def test_boiler_id49_below_40_reaches_the_controller(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock)
    data = json.loads(json.dumps(STATE))
    data["slave"]["heating"]["minTemp"] = 30
    async_fire_mqtt_message(hass, f"{PREFIX}/state", json.dumps(data))
    await hass.async_block_till_done()
    t = entry.runtime_data
    await t.async_step()
    assert t.output.floor_flow == 30.0


# ----------------------------------------------------------- 3. outdoor sensor
async def test_unavailable_outdoor_stops_learning(hass: HomeAssistant, mqtt_mock) -> None:
    entry = await _setup(hass, mqtt_mock, outdoor="8")
    t = entry.runtime_data
    await t.async_step()
    assert t.outdoor_temp == 8.0
    hass.states.async_set("sensor.outdoor", "unavailable")
    await hass.async_block_till_done()
    await t.async_step()
    assert t.outdoor_temp is None
    assert t.controller.state.learning == LearningState.NO_OUTDOOR
    # the curve keeps the last known value meanwhile
    assert t.controller.state.last_outdoor == 8.0


async def test_silent_outdoor_sensor_is_ignored(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    entry = await _setup(hass, mqtt_mock, outdoor="8")
    t = entry.runtime_data
    hass.states.async_set("sensor.room", "19.5", {"unit_of_measurement": "°C"})
    await t.async_step()
    freezer.tick(timedelta(seconds=OUTDOOR_SENSOR_STALE_S - 60))
    hass.states.async_set("sensor.room", "19.6", {"unit_of_measurement": "°C"}, force_update=True)
    await t.async_step()
    assert t.outdoor_temp == 8.0
    freezer.tick(timedelta(seconds=120))
    hass.states.async_set("sensor.room", "19.5", {"unit_of_measurement": "°C"}, force_update=True)
    await t.async_step()
    assert t.outdoor_temp is None
    assert t.controller.state.learning == LearningState.NO_OUTDOOR


# ----------------------------------------------------------- 4. weather transients
def _stable_run(outdoor_at, hours: float):
    """Room held at target; returns (learning state per step, step seconds)."""
    ctrl = HeatingController(ControllerConfig(learning_after_target_change_min=0))
    states, t = [], 0.0
    while t <= hours * 3600:
        ctrl.step(ControlInput(now=t, enabled=True, target=20.0, room_temp=20.0, outdoor_temp=outdoor_at(t / 3600),
                               min_flow_temp=30.0, max_flow_temp=70.0))
        states.append(ctrl.state.learning)
        t += 30
    return states


def _hours_in(states, state) -> float:
    return sum(1 for s in states if s == state) * 30 / 3600


def _first(states, state, after_h: float = 0.0):
    start = int(after_h * 120)
    for i, s in enumerate(states[start:], start):
        if s == state:
            return i / 120
    return None


def test_sudden_8c_drop_pauses_learning_about_three_hours():
    """Attenuation 3 h: |8 · e^(-t/3h)| > 3 °C for 3 · ln(8/3) ≈ 2.9 h, then 1 h to settle."""
    states = _stable_run(lambda h: 8.0 if h < 2 else 0.0, hours=10)
    assert _first(states, LearningState.LEARNING) is not None  # learning before the change
    paused = _hours_in(states, LearningState.OUTDOOR_CHANGING)
    assert 2.7 < paused < 3.1
    resumed = _first(states, LearningState.LEARNING, after_h=2.0)
    assert resumed is not None and 5.6 < resumed < 6.2


def test_gradual_5c_change_over_6h_does_not_pause_learning():
    """0.83 °C/h lags the 3 h attenuation by at most 2.5 °C: below the 3 °C limit."""
    states = _stable_run(lambda h: 10.0 - 5.0 * min(max(h - 2, 0) / 6, 1), hours=10)
    assert _hours_in(states, LearningState.OUTDOOR_CHANGING) == 0
    assert _hours_in(states, LearningState.LEARNING) > 8


def test_fast_5c_change_over_2h_pauses_briefly():
    """2.5 °C/h for 2 h lags by up to 3.6 °C: a short pause around the end of the ramp."""
    states = _stable_run(lambda h: 10.0 - 5.0 * min(max(h - 2, 0) / 2, 1), hours=10)
    paused = _hours_in(states, LearningState.OUTDOOR_CHANGING)
    assert 0 < paused < 2
