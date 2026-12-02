"""Closed-loop regression tests: controller + simulated house and boiler.

The scenarios run on every profile of ``tests/simulation.py`` (light and heavy
houses, radiators with and without thermostatic valves, underfloor heating,
boilers with a small or large minimum power, combi boilers with hot water
draws), so a change that only works for one kind of installation fails here.

Limits are what a user would notice: the room below target, overshoot,
burner starts, slow recovery after a night set-back, a heating curve that does
not converge.  They leave some margin over the current results.  Comfort
limits that the controller cannot influence (sun warming the house in mild
weather) are checked on a variant of the profile without sun and evening
gains, where every degree above target comes from the heating.

Some scenarios document known limits of the current controller with
``xfail(strict=True)``: they must keep failing until the controller is
improved, and then the marker must be removed.
"""

from __future__ import annotations

import pathlib
import sys
from dataclasses import replace

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import simulation as sim  # noqa: E402

TARGET = sim.TARGET
PROFILES = list(sim.PROFILES)
RADIATOR_PROFILES = [n for n, p in sim.PROFILES.items() if p.house.emitter == "radiators"]


_BURNER_LIMITED = (
    "7 kW minimum with ~30 l of water: one burner run stores ~0.6 kWh, so at -2 °C fewer than ~1.7 starts "
    "per hour need runs hot enough to warm the room more than the 0.3 °C peak the controller allows"
)

# (test, profile, outdoor) -> known controller limit, kept as strict xfail
KNOWN_LIMITS: dict[tuple[str, str, float], str] = {
    ("steady", "flat_high_min_power", -2.0): _BURNER_LIMITED,
}


def cases(test: str, outdoors: list[float]):
    for name in PROFILES:
        for outdoor in outdoors:
            reason = KNOWN_LIMITS.get((test, name, outdoor))
            marks = [pytest.mark.xfail(strict=True, reason=reason)] if reason else []
            yield pytest.param(name, outdoor, marks=marks, id=f"{name}-{outdoor:g}")


def no_sun(name: str) -> sim.Profile:
    p = sim.PROFILES[name]
    return replace(p, house=replace(p.house, solar_peak=0.0, evening_gain=0.0))


# ----------------------------------------------------------------- the profiles themselves
@pytest.mark.parametrize("name", PROFILES)
def test_profiles_are_plausible(name):
    """Guards the scenarios: every profile is a system a heating engineer would accept."""
    p = sim.PROFILES[name]
    design = sim.design_flow(p)
    if p.house.emitter == "underfloor":
        assert 28 <= design <= 45
    else:
        assert 40 <= design <= 75
    design_load = p.house.ua * (TARGET - p.design_outdoor)
    assert design_load < p.boiler.p_max  # the boiler can heat the house
    assert sim.needed_flow(p, 12.0) < sim.needed_flow(p, 0.0) < design + 1


def test_profiles_cover_the_hard_cases():
    profiles = list(sim.PROFILES.values())
    assert any(p.house.ua * (TARGET - 12.0) < p.boiler.p_min for p in profiles)  # min power above the load
    assert any(p.house.emitter == "underfloor" for p in profiles)
    assert any(p.house.trv for p in profiles)
    assert any(p.boiler.combi for p in profiles)
    assert any(p.boiler.p_min > 4 * p.house.ua * (TARGET - 5.0) for p in profiles)  # boiler far too big
    taus = [p.house.c_mass / p.house.ua for p in profiles]
    assert min(taus) < 30 and max(taus) > 80  # light and heavy buildings


# ------------------------------------------------------------------------- comfort
@pytest.mark.parametrize(("name", "outdoor"), list(cases("steady", [12.0, 5.0, -2.0])))
def test_steady_weather_keeps_the_room_warm(name, outdoor):
    """Correct design point, real gains: never noticeably cold, no short cycling."""
    res = sim.run("controller", outdoor, days=4, profile=name)
    assert res["room_min"] >= TARGET - 0.5
    assert res["ch_starts_per_hour"] <= 1.5


@pytest.mark.parametrize(("name", "outdoor"), list(cases("overshoot", [12.0, 5.0])))
def test_heating_does_not_overshoot(name, outdoor):
    """Without sun and evening gains every degree above target comes from the heating."""
    res = sim.run("controller", outdoor, days=4, profile=no_sun(name))
    assert res["room_rms"] <= 0.35
    assert res["room_min"] >= TARGET - 0.5 and res["room_max"] <= TARGET + 0.7


@pytest.mark.parametrize(("name", "outdoor"), list(cases("setback", [12.0, 5.0])))
def test_night_setback_recovers_without_overshoot(name, outdoor):
    res = sim.run("controller", outdoor, days=5, profile=no_sun(name), setback=True)
    assert len(res["recovery_min"]) == 4, "every morning must get back to target"
    limit = 300 if sim.PROFILES[name].house.emitter == "underfloor" else 150
    assert max(res["recovery_min"]) <= limit
    assert max(res["morning_overshoot"]) <= 0.7
    assert res["ch_starts_per_hour"] <= 1.5


@pytest.mark.parametrize("name", ["radiators", "combi_hot_water"])
def test_warm_up_lands_without_relapsing(name):
    """A fast warm-up must not collapse the boost before the room arrives.

    The boost used to follow the predicted gap, which closes long before the
    air reaches target while the walls are still cold: the setpoint fell below
    the water temperature, the boiler stopped, the air fell back and the boost
    restarted at full - 4-6 burner starts per warm-up and the target reached
    after 77-89 min instead of ~45.
    """
    res = sim.run("controller", 5.0, days=5, profile=no_sun(name), setback=True)
    assert max(res["recovery_min"]) <= 60
    assert max(res["morning_overshoot"]) <= 0.3
    assert sum(res["warmup_starts"]) / len(res["warmup_starts"]) <= 4.0


@pytest.mark.parametrize("name", PROFILES)
def test_controller_beats_fixed_flow(name):
    """Reference: fixed flow (design - 10 °C) with an on/off room thermostat, night set-back."""
    fixed = sim.run("fixed", 5.0, days=4, profile=name, setback=True)
    ctrl = sim.run("controller", 5.0, days=4, profile=name, setback=True)
    assert ctrl["room_rms"] < fixed["room_rms"]
    assert max(ctrl["recovery_min"]) < max(fixed["recovery_min"] or [1e9])


# ------------------------------------------------------------------------ learning
_LEARNING_LIMITS = {
    ("renovated_trv", -10): "thermostatic valves and low-load duty hide the curve error: the offset is learned "
                            "but the slope stays flat (-4 K at 3 °C)",
    ("flat_high_min_power", -10): "burner-limited low load: runs start when the room asks, so the room is never "
                                  "stable and the curve error cannot be seen from it",
    ("flat_high_min_power", +10): "burner-limited low load: runs start when the room asks, so the room is never "
                                  "stable and the curve error cannot be seen from it",
}


def _learning_cases():
    for name in PROFILES:
        for error in (-10, +10):
            reason = _LEARNING_LIMITS.get((name, error))
            marks = [pytest.mark.xfail(strict=True, reason=reason)] if reason else []
            yield pytest.param(name, error, marks=marks, id=f"{name}{error:+d}")


@pytest.mark.parametrize(("name", "error"), list(_learning_cases()))
def test_curve_learns_from_a_wrong_design_point(name, error):
    """Design point 10 K off: after 12 days the curve is within 3 K over the outdoor range it has seen."""
    p = sim.PROFILES[name]
    res = sim.run("controller", 6.0, days=12, profile=p, design_error=error)
    for outdoor in (3.0, 6.0, 9.0):
        assert sim.learned_curve(res, outdoor) == pytest.approx(sim.needed_flow(p, outdoor), abs=3.0)


# ---------------------------------------------------------------------- boiler side
@pytest.mark.parametrize("outdoor", [6.0, 13.0])
def test_hot_water_does_not_raise_the_floor(outdoor):
    """Same house and boiler, with and without hot water draws: low load learns the same thing."""
    plain = sim.run("controller", outdoor, days=6, profile=no_sun("radiators"))
    combi = sim.run("controller", outdoor, days=6, profile=no_sun("combi_hot_water"))
    # the classic floor dithers by one adaptation step around its equilibrium
    # (cycles push it up, clean phases down); the bug was 0 against 5-6
    assert combi["low_load_raise"] <= plain["low_load_raise"] + 1.0
    assert combi["low_load_threshold"] <= plain["low_load_threshold"]


def test_adaptive_floor_does_not_add_cycling_with_valves():
    """Minimum power above the load and thermostatic valves: the learned floor must not make cycling worse."""
    adaptive = sim.run("controller", 8.0, days=6, profile="renovated_trv")
    fixed_floor = sim.run("controller", 8.0, days=6, profile="renovated_trv", low_load_adaptive=False)
    assert adaptive["ch_starts_per_hour"] <= fixed_floor["ch_starts_per_hour"] + 0.1


@pytest.mark.parametrize("name", [n for n in RADIATOR_PROFILES if not sim.PROFILES[n].boiler.combi])
def test_low_load_cycling_limits_burner_starts(name):
    """Mild weather, load below the minimum power: no more starts than letting the boiler cycle by itself."""
    with_low_load = sim.run("controller", 13.0, days=4, profile=no_sun(name))
    without = sim.run("controller", 13.0, days=4, profile=no_sun(name), low_load_enabled=False)
    assert with_low_load["ch_starts_per_hour"] <= 1.5
    assert with_low_load["ch_starts_per_hour"] <= without["ch_starts_per_hour"] + 0.25


# --------------------------------------------------------------- burner-limited boiler
def test_burner_limited_boiler_is_detected_only_where_it_cycles():
    """The threshold rises on the boiler that cycles by itself while modulating, and only there."""
    for name in PROFILES:
        res = sim.run("controller", 5.0, days=4, profile=name)
        if name == "flat_high_min_power":
            assert res["low_load_threshold"] > 0
        else:
            assert res["low_load_threshold"] == 0, name


@pytest.mark.parametrize(("delta", "max_s"), [(0.3, 1800), (0.5, 3600)], ids=["coarse", "slow"])
def test_burner_limited_with_a_coarse_or_slow_room_sensor(delta, max_s):
    """Runs start when the room asks: a sensor that reports late must not leave the room cold."""
    res = sim.run("controller", 5.0, days=4, profile="flat_high_min_power",
                  sensor=sim.RoomSensor(report_delta=delta, report_max_s=max_s))
    assert res["room_min"] >= TARGET - 0.5 and res["room_max"] <= TARGET + 1.0
    assert res["ch_starts_per_hour"] <= 2.5  # 3.5 with the controller before burner-limited low load


def test_burner_limited_with_a_low_boiler_minimum():
    """Boiler minimum (ID 49) at 20 °C: the threshold climbs further, the behaviour is the same."""
    p = sim.PROFILES["flat_high_min_power"]
    res = sim.run("controller", 5.0, days=4, profile=replace(p, boiler=replace(p.boiler, min_flow=20.0)))
    assert res["room_min"] >= TARGET - 0.5
    assert res["ch_starts_per_hour"] <= 1.5


# ------------------------------------------------------------ free cooling
@pytest.mark.parametrize("name", PROFILES)
def test_house_time_constant_is_learned_from_night_setbacks(name):
    """Observation only: the nights in eco teach how fast the house cools with the heating off.

    The sensor (0.1 °C steps, late reports) must give the same time constant as
    the true air temperature, and the model learned on earlier nights must
    predict the next night's cooling rate.  The first two nights are skipped:
    the simulated walls start at the room temperature and settle over a day or two.
    """
    res = sim.run("controller", 8.0, days=8, profile=name, setback=True, cooling=True)
    episodes = res["cooling_episodes"]
    assert len(episodes) >= 2
    k, k_true = res["cooling_k"], res["cooling_k_true_air"]
    assert 1 / k == pytest.approx(1 / k_true, rel=0.1)
    assert 3.0 < 1 / k < 300.0
    for ep in episodes[2:]:
        assert ep["used"]
        assert ep["predicted_rate"] == pytest.approx(ep["rate"], rel=0.25)


# ---------------------------------------------------------------- optimum start
@pytest.mark.parametrize("name", ["radiators", "combi_hot_water", "light_house", "old_house_big_boiler"])
def test_optimum_start_after_deep_and_shallow_setbacks(name):
    """Comfort at 06:30 after a night at 17 °C and at 17:00 after a day at 19 °C, 0 °C outdoor.

    The plain gap / rate model learns one rate from both warm-ups, so it starts
    the deep morning warm-up too late (radiators: 3 of 8 mornings missed,
    combi: every morning) and the shallow evening one too early.  The heat-up
    time grows faster than the gap; the learned exponent fixes both, with the
    same gas.
    """
    res = sim.run_optimum_start(name, 0.0)
    assert res["reached"] == res["periods"]
    assert res["early_min"] <= 15.0  # the 10-minute margin plus a little
