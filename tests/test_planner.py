"""Scenarios of the target planner (schedule, pre-heat, presence, arrival)."""

from __future__ import annotations

import importlib.util
import math
import pathlib
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "otg_planner", ROOT / "custom_components" / "otgateway_thermostat" / "planner.py"
)
p = importlib.util.module_from_spec(_spec)
sys.modules["otg_planner"] = p
_spec.loader.exec_module(p)  # type: ignore[union-attr]

NOW = datetime(2026, 12, 1, 5, 0, tzinfo=UTC)
HOME = p.PresenceSnapshot(anyone_home=True)
UNKNOWN = p.PresenceSnapshot(anyone_home=None)


def cfg(**kw):
    base = dict(schedule_enabled=True, comfort_temp=20.0, eco_temp=17.0, away_temp=16.0)
    base.update(kw)
    return p.PlannerConfig(**base)


def resolve(c, *, hvac="auto", schedule=None, presence=HOME, room=17.0, outdoor=8.0, override=None,
            manual=20.5, model=None, now=NOW):
    return p.resolve(
        now=now, hvac=hvac, manual_target=manual, override=override,
        schedule=schedule or p.ScheduleState(on=False, next_event=NOW + timedelta(hours=2)),
        presence=presence, room=room, outdoor=outdoor, model=model or p.HeatUpModel(), cfg=c,
    )


def test_off():
    assert resolve(cfg(), hvac="off").target is None


def test_heat_mode_is_manual_and_ignores_schedule():
    d = resolve(cfg(), hvac="heat")
    assert d.target == 20.5 and d.reason == p.TargetReason.MANUAL


def test_schedule_on_off():
    assert resolve(cfg(), schedule=p.ScheduleState(on=True)).reason == p.TargetReason.SCHEDULE_COMFORT
    d = resolve(cfg(preheat_enabled=False))
    assert d.target == 17.0 and d.reason == p.TargetReason.SCHEDULE_ECO


def test_auto_without_schedule_feature_uses_manual():
    d = resolve(cfg(schedule_enabled=False))
    assert d.reason == p.TargetReason.MANUAL


def test_preheat_starts_with_learned_rate():
    model = p.HeatUpModel()
    model.record(1.0, 8.0)  # 1 °C/h -> 3 h for 17->20, capped at 180 min lead
    c = cfg(preheat_enabled=True, preheat_max_lead_min=240, preheat_margin_min=0)
    sched = p.ScheduleState(on=False, next_event=NOW + timedelta(hours=4))
    d = resolve(c, schedule=sched, model=model)
    assert d.reason == p.TargetReason.SCHEDULE_ECO
    assert d.preheat_start == NOW + timedelta(hours=1)
    d = resolve(c, schedule=sched, model=model, now=NOW + timedelta(hours=1, minutes=1))
    assert d.reason == p.TargetReason.PREHEAT and d.target == 20.0


def test_preheat_lead_is_capped():
    model = p.HeatUpModel()
    model.record(0.2, 8.0)  # very slow house: 15 h needed
    c = cfg(preheat_enabled=True, preheat_max_lead_min=120, preheat_margin_min=0)
    d = resolve(c, schedule=p.ScheduleState(on=False, next_event=NOW + timedelta(hours=3)), model=model)
    assert d.preheat_start == NOW + timedelta(hours=1)


def test_preheat_disabled_flag():
    c = cfg(preheat_enabled=False)
    d = resolve(c, schedule=p.ScheduleState(on=False, next_event=NOW + timedelta(minutes=5)))
    assert d.reason == p.TargetReason.SCHEDULE_ECO and d.preheat_start is None


def test_override_until_next_event_then_back_to_schedule():
    c = cfg()
    nxt = NOW + timedelta(hours=2)
    sched = p.ScheduleState(on=False, next_event=nxt)
    until = p.override_until(NOW, sched, c)
    assert until == nxt
    ov = p.Override(22.0, until)
    assert resolve(c, schedule=sched, override=ov).reason == p.TargetReason.OVERRIDE
    later = resolve(c, schedule=p.ScheduleState(on=True), override=ov, now=nxt + timedelta(seconds=1))
    assert later.reason == p.TargetReason.SCHEDULE_COMFORT


def test_override_hours_without_next_event():
    c = cfg(override_hours=4)
    assert p.override_until(NOW, p.ScheduleState(on=True), c) == NOW + timedelta(hours=4)
    c = cfg(override_hours=0)
    assert p.override_until(NOW, p.ScheduleState(on=True), c) is None


def test_away_after_delay_only():
    c = cfg(presence_enabled=True, away_delay_min=15)
    sched = p.ScheduleState(on=True)
    left = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(minutes=5))
    assert resolve(c, schedule=sched, presence=left).reason == p.TargetReason.SCHEDULE_COMFORT
    gone = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(minutes=20))
    d = resolve(c, schedule=sched, presence=gone)
    assert d.reason == p.TargetReason.AWAY and d.target == 16.0
    assert d.home_target == 20.0


def test_unknown_presence_is_treated_as_home():
    c = cfg(presence_enabled=True)
    d = resolve(c, schedule=p.ScheduleState(on=True), presence=UNKNOWN)
    assert d.reason == p.TargetReason.SCHEDULE_COMFORT


def test_presence_flag_off_ignores_absence():
    c = cfg(presence_enabled=False)
    gone = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(hours=3))
    assert resolve(c, schedule=p.ScheduleState(on=True), presence=gone).reason == p.TargetReason.SCHEDULE_COMFORT


def test_presence_in_heat_mode_is_optional():
    gone = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(hours=3))
    assert resolve(cfg(presence_enabled=True), hvac="heat", presence=gone).reason == p.TargetReason.MANUAL
    d = resolve(cfg(presence_enabled=True, presence_in_heat_mode=True), hvac="heat", presence=gone)
    assert d.reason == p.TargetReason.AWAY


def test_arrival_preheats_only_when_eta_within_heat_up_time():
    model = p.HeatUpModel()
    model.record(1.5, 8.0)
    c = cfg(presence_enabled=True, arrival_enabled=True, arrival_margin_min=10)
    sched = p.ScheduleState(on=True)
    # room 18.5, target 20 -> 1 h + 10 min margin
    far = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(hours=2), eta_min=120)
    assert resolve(c, schedule=sched, presence=far, room=18.5, model=model).reason == p.TargetReason.AWAY
    near = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(hours=2), eta_min=60)
    d = resolve(c, schedule=sched, presence=near, room=18.5, model=model)
    assert d.reason == p.TargetReason.ARRIVING and d.target == 20.0


def test_arrival_flag_off():
    c = cfg(presence_enabled=True, arrival_enabled=False)
    near = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(hours=2), eta_min=5)
    assert resolve(c, schedule=p.ScheduleState(on=True), presence=near).reason == p.TargetReason.AWAY


def test_person_tracker_pass_by_is_not_an_arrival():
    """Someone parked near home (e.g. visiting relatives) must not trigger heating."""
    t = p.PersonTracker()
    for i in range(15):
        t.update(i * 60.0, False, 2.0)  # stationary 2 km from home for 15 min
    assert t.eta_min(10) is None


def test_person_tracker_real_arrival():
    t = p.PersonTracker()
    for i in range(6):
        t.update(i * 60.0, False, 20.0 - i * 0.8)  # 48 km/h towards home
    assert t.approach_speed_kmh() == pytest.approx(48, rel=0.01)
    assert t.eta_min(10) == pytest.approx(16.0 / 48 * 60, rel=0.01)


def test_person_tracker_moving_away():
    t = p.PersonTracker()
    for i in range(6):
        t.update(i * 60.0, False, 5.0 + i)
    assert t.eta_min(10) is None


def test_presence_snapshot():
    c = cfg(arrival_max_distance_km=30)
    a, b = p.PersonTracker(), p.PersonTracker()
    a.update(0, True, None)
    b.update(0, False, 40.0)
    assert p.presence_snapshot({"a": a, "b": b}, None, c).anyone_home is True
    a.update(0, False, 100.0)
    snap = p.presence_snapshot({"a": a, "b": b}, NOW, c)
    assert snap.anyone_home is False and snap.nearest_km == 40.0 and snap.eta_min is None


def test_heat_up_model_learns_per_band_and_falls_back():
    m = p.HeatUpModel()
    assert m.rate(0.0, 1.0) == 1.0
    m.record(0.5, 2.0)
    assert m.rate(2.0, 1.0) == 0.5
    assert m.rate(15.0, 1.0) == 0.5  # unknown band -> mean of known
    m.record(1.5, 2.0)
    assert m.rate(2.0, 1.0) == pytest.approx(0.8)
    assert p.HeatUpModel.from_dict(m.as_dict()).rate(2.0, 1.0) == pytest.approx(0.8)


def test_warm_up_tracker_measures_episode():
    tr = p.WarmUpTracker()
    assert tr.update(0, 17.0, 20.0, 5.0, True) is None
    res = None
    for i in range(1, 400):
        room = 17.0 + i * 30 / 3600 * 1.2  # 1.2 °C/h
        res = tr.update(i * 30.0, round(room, 2), 20.0, 5.0, True)
        if res:
            break
    assert res is not None
    assert res[0] == pytest.approx(1.2, abs=0.05)


def test_heat_up_time_grows_faster_than_the_gap():
    """Deep set-backs take more than proportionally longer: the model learns the exponent from mixed gaps."""
    m = p.HeatUpModel()

    def hours(gap):  # 1 h for 2 °C, time ~ gap^1.5
        return (gap / 2.0) ** 1.5

    for gap in (1.2, 3.5, 2.0, 4.5, 1.5, 3.0, 2.5, 4.0):
        h = hours(gap)
        m.record((gap - 0.2) / h, 2.0, gap, h)
    assert m.exponent == pytest.approx(1.5, abs=0.02)
    for gap in (1.0, 2.0, 4.0, 5.0):
        assert m.hours_needed(gap, 2.0, 1.0) == pytest.approx(hours(gap), rel=0.12)
    # the plain gap / rate of earlier versions is 30 % late at 5 °C and twice too long at 1 °C
    plain = p.HeatUpModel()
    for gap in (1.2, 3.5, 2.0, 4.5, 1.5, 3.0, 2.5, 4.0):
        plain.record((gap - 0.2) / hours(gap), 2.0)
    assert plain.hours_needed(5.0, 2.0, 1.0) < 0.8 * hours(5.0)


def test_heat_up_warm_ups_of_one_size_keep_the_plain_rate():
    """Without different gaps the exponent cannot be told: same answer as gap / rate."""
    m, plain = p.HeatUpModel(), p.HeatUpModel()
    for rate in (1.0, 1.1, 0.9, 1.05, 0.95, 1.0):
        m.record(rate, 8.0, 3.0, 2.8 / rate)
        plain.record(rate, 8.0)
    assert m.exponent == 1.0
    for gap in (0.5, 2.0, 3.0, 6.0):
        assert m.hours_needed(gap, 8.0, 1.0) == pytest.approx(plain.hours_needed(gap, 8.0, 1.0))


def test_heat_up_exponent_survives_a_restart_and_old_stores_load():
    m = p.HeatUpModel()
    for gap in (1.0, 2.0, 3.0, 4.0, 1.5, 3.5):
        m.record(1.0, 2.0, gap, (gap / 2.0) ** 1.4)
    restored = p.HeatUpModel.from_dict(m.as_dict())
    assert restored.exponent == pytest.approx(m.exponent) and restored.exponent > 1.3
    assert restored.hours_needed(4.0, 2.0, 1.0) == pytest.approx(m.hours_needed(4.0, 2.0, 1.0))
    # a store from before this version has no history: plain rate
    old = p.HeatUpModel.from_dict({"rates": [1.2, None, None], "episodes": 4})
    assert old.exponent == 1.0 and old.hours_needed(2.4, 2.0, 1.0) == pytest.approx(2.0)
    # only the last episodes count
    for _ in range(30):
        m.record(1.0, 2.0, 2.0, 1.0)
    assert len(m.history) == p.HeatUpModel.HISTORY and m.exponent == 1.0


def test_heat_up_outlier_does_not_move_the_exponent():
    m = p.HeatUpModel()
    for gap in (1.0, 2.0, 3.0, 4.0, 1.5, 3.5):
        m.record(1.0, 2.0, gap, (gap / 2.0) ** 1.4)
    before, history = m.exponent, list(m.history)
    # an open window: a small gap that took forever
    assert not m.record(0.1, 2.0, 1.0, 10.0)
    assert m.exponent == before and m.history == history


def test_warm_up_tracker_reports_gap_and_length():
    tr = p.WarmUpTracker()
    tr.update(0, 17.0, 20.0, 5.0, True)
    for i in range(1, 400):
        if tr.update(i * 30.0, round(17.0 + i * 30 / 3600 * 1.2, 2), 20.0, 5.0, True):
            break
    assert tr.last_gap == pytest.approx(3.0)
    assert tr.last_hours == pytest.approx(2.8 / 1.2, abs=0.02)


def test_warm_up_tracker_interrupted_by_target_change():
    tr = p.WarmUpTracker()
    tr.update(0, 17.0, 20.0, 5.0, True)
    assert tr.update(600, 17.5, 18.0, 5.0, True) is None
    assert tr.start_time is None


def test_haversine():
    assert p.haversine_km(41.9, 12.5, 41.9, 12.5) == 0
    assert p.haversine_km(41.9028, 12.4964, 41.7350, 12.2850) == pytest.approx(25.9, abs=0.5)


def test_override_set_while_away_beats_away():
    c = cfg(presence_enabled=True)
    gone = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(hours=2))
    ov = p.Override(21.0, NOW + timedelta(hours=1), created=NOW - timedelta(minutes=5))
    d = resolve(c, schedule=p.ScheduleState(on=True), presence=gone, override=ov)
    assert d.reason == p.TargetReason.OVERRIDE and d.target == 21.0


def test_override_set_while_home_dropped_when_house_empties():
    c = cfg(presence_enabled=True, away_delay_min=15)
    ov = p.Override(22.0, NOW + timedelta(hours=3), created=NOW - timedelta(hours=1))
    left = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(minutes=30))
    d = resolve(c, schedule=p.ScheduleState(on=True), presence=left, override=ov)
    assert d.reason == p.TargetReason.AWAY
    # within the away delay the override still holds
    recent = p.PresenceSnapshot(anyone_home=False, empty_since=NOW - timedelta(minutes=5))
    assert resolve(c, schedule=p.ScheduleState(on=True), presence=recent, override=ov).reason == p.TargetReason.OVERRIDE


def test_heat_up_outliers_rejected():
    m = p.HeatUpModel()
    for _ in range(3):
        assert m.record(1.0, 8.0)
    assert not m.record(3.0, 8.0)  # sunny morning: 3x faster -> ignored
    assert not m.record(0.3, 8.0)  # window open: 3x slower -> ignored
    assert m.rate(8.0, 1.0) == pytest.approx(1.0)
    assert m.rejected == 2
    assert m.record(1.6, 8.0)  # plausible change is still learned


def test_preheat_holds_until_the_event_when_the_house_heats_faster():
    """Without the latch the start moves past now and the target flips every step."""
    c = cfg(preheat_enabled=True, preheat_max_lead_min=240, preheat_margin_min=10, comfort_temp=21.0, eco_temp=18.0)
    event = NOW + timedelta(hours=4)
    sched = p.ScheduleState(on=False, next_event=event)
    room, now, decision, flips, reasons = 18.0, NOW, None, 0, []
    while now < event:
        prev = decision
        decision = p.resolve(
            now=now, hvac="auto", manual_target=20.0, override=None, schedule=sched, presence=HOME,
            room=room, outdoor=5.0, model=p.HeatUpModel(), cfg=c,
            preheat_latch=prev.preheat_until if prev else None,
        )
        if prev is not None and decision.reason != prev.reason:
            flips += 1
        reasons.append(decision.reason)
        # the real house heats at 2 °C/h, the default model says 1 °C/h
        room += (2.0 if decision.target > room else -0.3) / 120
        now += timedelta(seconds=30)
    assert p.TargetReason.PREHEAT in reasons
    assert flips == 1  # eco -> preheat, then held


def test_preheat_latch_ignored_for_another_event():
    c = cfg(preheat_enabled=True, preheat_max_lead_min=240, preheat_margin_min=0)
    d = p.resolve(
        now=NOW, hvac="auto", manual_target=20.0, override=None,
        schedule=p.ScheduleState(on=False, next_event=NOW + timedelta(hours=4)), presence=HOME,
        room=19.5, outdoor=8.0, model=p.HeatUpModel(), cfg=c, preheat_latch=NOW - timedelta(hours=10),
    )
    assert d.reason == p.TargetReason.SCHEDULE_ECO and d.preheat_until is None


def test_preheat_holds_until_the_schedule_switches_on():
    """The event has passed but the Schedule helper has not switched yet: no eco step in between.

    A single eco step with the room already at comfort stopped the boiler (room
    >= eco + 1 °C forces the stop) and held it off for the minimum off time,
    right when the comfort period began.
    """
    c = cfg(preheat_enabled=True, preheat_max_lead_min=240, comfort_temp=21.0, eco_temp=18.0)
    event = NOW + timedelta(minutes=30)
    common = dict(hvac="auto", manual_target=20.0, override=None, presence=HOME, outdoor=5.0,
                  model=p.HeatUpModel(), cfg=c)
    running = p.resolve(now=NOW, schedule=p.ScheduleState(on=False, next_event=event), room=19.0, **common)
    assert running.reason == p.TargetReason.PREHEAT and running.preheat_until == event

    # one second after the event the helper still reports off, with the old next_event
    late = p.ScheduleState(on=False, next_event=event)
    d = p.resolve(now=event + timedelta(seconds=1), schedule=late, room=20.9,
                  preheat_latch=running.preheat_until, **common)
    assert d.reason == p.TargetReason.PREHEAT and d.target == 21.0
    # held across consecutive steps
    d = p.resolve(now=event + timedelta(seconds=31), schedule=late, room=20.9, preheat_latch=d.preheat_until, **common)
    assert d.target == 21.0

    # the helper switches on: plain comfort
    d = p.resolve(now=event + timedelta(seconds=40), schedule=p.ScheduleState(on=True, next_event=event + timedelta(hours=3)),
                  room=20.9, preheat_latch=d.preheat_until, **common)
    assert d.reason == p.TargetReason.SCHEDULE_COMFORT

    # a helper that never switches (edited schedule): back to eco after the grace
    d = p.resolve(now=event + p.PREHEAT_SWITCH_GRACE + timedelta(seconds=1), schedule=late, room=20.9,
                  preheat_latch=event, **common)
    assert d.reason == p.TargetReason.SCHEDULE_ECO
    # and never without a running pre-heat
    d = p.resolve(now=event + timedelta(seconds=1), schedule=late, room=20.9, **common)
    assert d.reason == p.TargetReason.SCHEDULE_ECO


def test_heat_up_outliers_judged_per_band():
    """Episodes in another band do not make a band with one episode judge outliers."""
    m = p.HeatUpModel()
    for _ in range(3):
        assert m.record(1.0, 8.0)
    assert m.record(0.4, 2.0)  # first cold-band episode
    assert m.record(1.2, 2.0)  # 3x the first one, but the band knows only one episode
    assert m.rate(2.0, 1.0) == pytest.approx(0.64)


def test_heat_up_odd_first_episodes_do_not_lock_the_band():
    """A band learned on a sunny week recovers once the slower rate keeps coming."""
    m = p.HeatUpModel()
    for _ in range(3):
        assert m.record(3.0, 8.0)
    assert not m.record(1.0, 8.0)
    assert not m.record(1.1, 8.0)
    assert m.record(0.9, 8.0)  # third in a row on the same side: the band restarts
    assert m.rate(8.0, 1.0) == pytest.approx(1.0)
    assert m.record(1.2, 8.0)  # and learns normally again
    assert m.rejected == 2


def test_heat_up_outliers_on_both_sides_are_not_a_streak():
    m = p.HeatUpModel()
    for _ in range(3):
        assert m.record(1.0, 8.0)
    for rate in (3.0, 0.3, 3.0, 0.3, 3.0, 0.3):
        assert not m.record(rate, 8.0)
    assert m.rate(8.0, 1.0) == pytest.approx(1.0)


def test_heat_up_normal_episode_breaks_the_streak():
    m = p.HeatUpModel()
    for _ in range(3):
        assert m.record(1.0, 8.0)
    assert not m.record(3.0, 8.0)
    assert not m.record(3.0, 8.0)
    assert m.record(1.1, 8.0)
    assert not m.record(3.0, 8.0)  # the streak starts again
    assert m.rate(8.0, 1.0) == pytest.approx(1.03)


def test_heat_up_streak_survives_a_restart():
    m = p.HeatUpModel()
    for _ in range(3):
        m.record(3.0, 8.0)
    m.record(1.0, 8.0)
    m.record(1.0, 8.0)
    m = p.HeatUpModel.from_dict(m.as_dict())
    assert m.record(1.0, 8.0)
    assert m.rate(8.0, 1.0) == pytest.approx(1.0)


def test_heat_up_store_without_band_counts():
    old = {"rates": [None, 1.0, 0.5], "episodes": 5, "rejected": 1}
    m = p.HeatUpModel.from_dict(old)
    assert m.counts == [0, 3, 3]
    assert not m.record(3.0, 8.0)  # still judged as before
    few = p.HeatUpModel.from_dict({"rates": [None, 1.0, None], "episodes": 1})
    assert few.counts == [0, 1, 0]
    assert few.record(3.0, 8.0)


# ------------------------------------------------------------ presence fixes
def test_one_person_away_and_one_unknown_counts_as_home():
    """A phone offline must not send the house to the away temperature (no delay either)."""
    c = cfg(presence_enabled=True)
    a, b = p.PersonTracker(), p.PersonTracker()
    a.update(0, False, 12.0)
    b.update(0, None, None)
    snap = p.presence_snapshot({"a": a, "b": b}, None, c)
    assert snap.anyone_home is None
    assert resolve(c, schedule=p.ScheduleState(on=True), presence=snap).reason == p.TargetReason.SCHEDULE_COMFORT
    b.update(0, False, None)  # both known to be away: empty
    assert p.presence_snapshot({"a": a, "b": b}, NOW, c).anyone_home is False


# ------------------------------------------------------------ free cooling
def _cool(tr, start_s, hours, room0=20.0, out=5.0, tau=40.0, daylight=None, step=30.0):
    """Feed an exponential free cooling (sensor in 0.1 °C steps); return the completed episodes."""
    done = []
    n = int(hours * 3600 / step)
    for i in range(n + 1):
        t = i * step
        room = out + (room0 - out) * math.exp(-t / 3600.0 / tau)
        ep = tr.update(start_s + t, round(room, 1), out, False, daylight)
        if ep is not None:
            done.append(ep)
    return done


def test_cooling_tracker_measures_the_time_constant():
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)  # heating until t = 0
    episodes = _cool(tr, 30.0, 7.0, tau=40.0)
    ep = tr.update(30.0 + 7 * 3600 + 30, 19.0, 5.0, True)  # heating again: the episode ends
    assert not episodes and ep is not None
    k, outdoor, details = ep
    assert 1.0 / k == pytest.approx(40.0, rel=0.08)
    assert outdoor == 5.0 and details["hours"] == pytest.approx(6.0, abs=0.05)  # 1 h settle


def test_cooling_tracker_waits_for_the_emitters_and_needs_two_hours():
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    _cool(tr, 30.0, 0.9)
    assert tr.start_time is None  # still settling: the radiators give off heat
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    _cool(tr, 30.0, 2.5)  # 1.5 h of episode
    assert tr.update(3 * 3600.0, 19.5, 5.0, True) is None  # too short


def test_cooling_tracker_ignores_daylight_and_small_differences():
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    assert not _cool(tr, 30.0, 6.0, daylight=True) and tr.start_time is None
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 17.0, True)
    assert not _cool(tr, 30.0, 6.0, out=17.0) and tr.start_time is None  # 3 K above outdoor: no signal


def test_cooling_tracker_ends_at_sunrise_and_after_a_gap():
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    _cool(tr, 30.0, 5.0)
    ep = tr.update(5 * 3600.0 + 60, 18.5, 5.0, False, daylight=True)
    assert ep is not None and ep[2]["hours"] == pytest.approx(4.0, abs=0.05)
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    _cool(tr, 30.0, 4.0)
    ep = tr.update(4 * 3600.0 + 1800, 18.8, 5.0, False)  # 30 min without readings
    assert ep is not None and tr.start_time is not None  # a new episode starts from this reading


def test_cooling_tracker_splits_long_episodes():
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    episodes = _cool(tr, 30.0, 18.0)
    assert len(episodes) == 2 and all(e[2]["hours"] == pytest.approx(8.0, abs=0.05) for e in episodes)


def test_room_that_does_not_cool_gives_the_longest_time_constant():
    tr = p.CoolingTracker()
    tr.update(0.0, 20.0, 5.0, True)
    _cool(tr, 30.0, 5.0, tau=1e9)
    k, outdoor, _ = tr.update(5 * 3600.0 + 60, 20.0, 5.0, True)
    assert k == 0.0
    m = p.CoolingModel()
    m.record(k, outdoor)
    assert m.time_constant(outdoor) == pytest.approx(300.0)


def test_cooling_model_predicts_and_survives_a_restart():
    m = p.CoolingModel()
    assert m.time_constant(5.0) is None and m.cooling_rate(20.0, 5.0) is None and m.predict(20.0, 5.0, 3) is None
    m.record(1 / 40.0, 3.0)
    m.last = {"hours": 6.0, "time_constant": 40.0}
    assert m.time_constant(3.0) == pytest.approx(40.0)
    assert m.time_constant(15.0) == pytest.approx(40.0)  # unknown band -> mean of known
    assert m.cooling_rate(20.0, 0.0) == pytest.approx(0.5)
    assert m.predict(20.0, 0.0, 4.0) == pytest.approx(20.0 * math.exp(-0.1))
    m2 = p.CoolingModel.from_dict(m.as_dict())
    assert m2.time_constant(3.0) == pytest.approx(40.0) and m2.last == m.last
    # an open window (3x faster) is an outlier once the band knows enough
    for _ in range(2):
        m.record(1 / 40.0, 3.0)
    assert not m.record(1 / 12.0, 3.0)
    assert m.time_constant(3.0) == pytest.approx(40.0)


def test_heat_up_model_is_unchanged_by_the_shared_base():
    m = p.HeatUpModel()
    m.record(10.0, 2.0)
    assert m.rate(2.0, 1.0) == p.HeatUpModel.RATE_MAX
    assert p.HeatUpModel.from_dict(m.as_dict()).__class__ is p.HeatUpModel
