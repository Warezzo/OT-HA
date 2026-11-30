"""Closed-loop regression tests: controller + simulated house and boiler.

``tests/simulation.py`` is the tool used to compare controller changes; these
tests run a few short scenarios with it and fail when the closed-loop
behaviour gets worse.  The limits are about what a user would notice (room
error, overshoot, burner starts, a curve that does not converge), with some
margin over the current results so that model noise does not fail them.

The limits hold for the house and boiler model in ``simulation.py``: when the
model changes, re-check them against the old and the new results.

Known blind spots of the current model (one thermal node for air and walls,
no hot water, slow boiler self-cycling): a larger warm-up boost, a higher
overshoot threshold or low-load cycling turned off do not fail these tests.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import simulation as sim  # noqa: E402

TARGET = 20.0


def needed_flow(outdoor: float, room: float = TARGET) -> float:
    """Flow temperature that holds ``room`` at ``outdoor`` in the simulated house (steady state)."""
    house = sim.House()
    load = house.ua * (room - outdoor)
    mean_water = room + 50.0 * (load / house.rad_qn) ** (1 / 1.3)
    return mean_water + load / (2 * sim.MCP)


def learned_curve(res: dict, outdoor: float) -> float:
    params = sim.controller.LearnedParams(gain=res["learned_gain"], offset=res["learned_offset"])
    return sim.controller.curve_flow(TARGET, outdoor, params, 1.3)


# the simulated house needs this flow at the design point (0 °C outdoor)
DESIGN_FLOW = round(needed_flow(0.0))


def test_model_design_point():
    """Guards the scenarios below: they assume this house needs ~62 °C at 0 °C."""
    assert DESIGN_FLOW == 62


@pytest.mark.parametrize("outdoor", [16.0, 8.0, 0.0])
def test_steady_weather_holds_target(outdoor):
    """Correct curve, no set-back: the room stays at target without cycling."""
    res = sim.run("controller", outdoor, days=3, design_flow=DESIGN_FLOW)
    assert res["room_rms"] <= 0.3
    assert res["room_min"] >= TARGET - 0.4 and res["room_max"] <= TARGET + 0.4
    # long low-load cycles in mild weather, (almost) continuous modulation in cold weather
    assert res["starts_per_hour"] <= (1.5 if outdoor > 10 else 0.5)


@pytest.mark.parametrize("design_flow", [DESIGN_FLOW - 10, DESIGN_FLOW + 10])
def test_curve_learns_from_a_wrong_design_point(design_flow):
    """Design point 10 K too low or too high: the curve converges and the room stays at target."""
    res = sim.run("controller", 8.0, days=12, design_flow=design_flow)
    for outdoor in (2.0, 8.0, 14.0):
        assert learned_curve(res, outdoor) == pytest.approx(needed_flow(outdoor), abs=2.0)
    assert res["room_rms"] <= 0.3


@pytest.mark.parametrize("outdoor", [14.0, 8.0])
def test_night_setback_recovers_without_overshoot(outdoor):
    res = sim.run("controller", outdoor, days=5, design_flow=DESIGN_FLOW, setback=True)
    assert len(res["recovery_min"]) == 4, "every morning must get back to target"
    assert max(res["morning_overshoot"]) <= 0.3
    assert res["room_max"] <= TARGET + 0.4
    assert res["starts_per_hour"] <= 1.5


def test_controller_beats_fixed_flow():
    """Reference point: fixed 43 °C flow with an on/off room thermostat (±0.3 °C), mild weather."""
    fixed = sim.run("fixed43", 13.0, days=3)
    ctrl = sim.run("controller", 13.0, days=3, design_flow=DESIGN_FLOW)
    assert ctrl["room_rms"] < fixed["room_rms"]
    assert ctrl["gas_kwh_per_day"] <= fixed["gas_kwh_per_day"]
    assert ctrl["avg_return_when_firing"] < fixed["avg_return_when_firing"]  # more condensing
