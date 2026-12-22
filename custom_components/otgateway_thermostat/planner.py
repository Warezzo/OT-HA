"""Target planning: schedule, optimum start, presence and arrival.

Pure Python (no Home Assistant import) so every scenario can be unit tested.

Priority of the room target, from highest to lowest:

1. ``off`` - heating off.
2. **Override** - in auto mode a manual temperature or preset holds until
   the next schedule change (or for ``override_hours``).  An override set
   while somebody was home is dropped when the house becomes empty; one set
   while away (e.g. from the phone on the way back) is honoured.
3. **Away** - presence enabled, nobody home for ``away_delay`` and nobody
   arriving: the away temperature (never higher than what would apply).
4. **Arriving** - nobody home but someone is heading home and will arrive
   within the time the house needs to heat up: the "home" target applies.
5. **Schedule** - comfort inside the schedule, eco outside.
6. **Pre-heat** - outside the schedule, comfort starts early so that the
   room reaches it when the next period begins (learned heat-up rate).
7. **Manual** - heat mode: the temperature set by the user.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Optional


class TargetReason(StrEnum):
    OFF = "off"
    MANUAL = "manual"
    OVERRIDE = "override"
    SCHEDULE_COMFORT = "schedule_comfort"
    SCHEDULE_ECO = "schedule_eco"
    PREHEAT = "preheat"
    AWAY = "away"
    ARRIVING = "arriving"


@dataclass
class PlannerConfig:
    # schedule
    schedule_enabled: bool = False
    comfort_temp: float = 21.0
    eco_temp: float = 19.0
    # optimum start
    preheat_enabled: bool = False
    preheat_max_lead_min: float = 180.0
    preheat_margin_min: float = 10.0
    default_heat_rate: float = 1.0  # °C/h until learned
    # manual changes in auto mode
    override_until_next_event: bool = True
    override_hours: float = 4.0  # when there is no next schedule event
    # presence
    presence_enabled: bool = False
    presence_in_heat_mode: bool = False
    away_temp: float = 16.0
    away_delay_min: float = 15.0
    # arrival (geofencing)
    arrival_enabled: bool = False
    arrival_max_distance_km: float = 30.0
    arrival_min_speed_kmh: float = 10.0
    arrival_margin_min: float = 10.0


# ------------------------------------------------------------ heat-up model
OUTDOOR_BANDS: tuple[float, ...] = (5.0, 12.0)  # <5, 5-12, >=12 °C


def _band(outdoor: Optional[float]) -> int:
    if outdoor is None:
        return 1
    for i, limit in enumerate(OUTDOOR_BANDS):
        if outdoor < limit:
            return i
    return len(OUTDOOR_BANDS)


@dataclass
class BandModel:
    """A learned value per outdoor temperature band, robust to odd episodes."""

    rates: list[Optional[float]] = field(default_factory=lambda: [None] * (len(OUTDOOR_BANDS) + 1))
    episodes: int = 0
    rejected: int = 0
    # per band: episodes used, and the outliers in a row on the same side
    counts: list[int] = field(default_factory=lambda: [0] * (len(OUTDOOR_BANDS) + 1))
    pending: list[list[float]] = field(default_factory=lambda: [[] for _ in range(len(OUTDOOR_BANDS) + 1)])

    OUTLIER_FACTOR = 2.0
    OUTLIER_MIN_COUNT = 3  # a band judges outliers only once it has this many episodes
    OUTLIER_REPEAT = 3  # this many outliers in a row on the same side: the rate really changed
    RATE_MIN = 0.0  # bounds of the value, set by each model
    RATE_MAX = math.inf
    ALPHA = 0.3

    def rate(self, outdoor: Optional[float], default: float) -> float:
        band = _band(outdoor)
        value = self.rates[band]
        if value is None:
            known = [r for r in self.rates if r is not None]
            value = sum(known) / len(known) if known else default
        return min(max(value, self.RATE_MIN), self.RATE_MAX)

    def record(self, rate: float, outdoor: Optional[float]) -> bool:
        """Add a measured episode; returns False if it was rejected as an outlier.

        Episodes far from what the band already knows (less than half or more
        than twice its value, once it has a few episodes) are most likely
        helped or hindered by something else - sun, a fireplace, open windows -
        and are ignored, so the optimum start is not made too optimistic or
        too pessimistic.  When several outliers in a row fall on the same side,
        the house itself changed (or the first episodes were the odd ones): the
        band restarts from their mean instead of rejecting forever.
        """
        rate = min(max(rate, self.RATE_MIN), self.RATE_MAX)
        band = _band(outdoor)
        old = self.rates[band]
        pending = self.pending[band]
        if (
            old is not None
            and self.counts[band] >= self.OUTLIER_MIN_COUNT
            and not (old / self.OUTLIER_FACTOR <= rate <= old * self.OUTLIER_FACTOR)
        ):
            if pending and (pending[-1] > old) != (rate > old):
                pending.clear()  # the other side: not a streak
            pending.append(rate)
            if len(pending) < self.OUTLIER_REPEAT:
                self.rejected += 1
                return False
            self.rates[band] = sum(pending) / len(pending)
            self.counts[band] = len(pending)
            self.episodes += 1
            pending.clear()
            return True
        pending.clear()
        self.rates[band] = rate if old is None else old + self.ALPHA * (rate - old)
        self.counts[band] += 1
        self.episodes += 1
        return True

    def as_dict(self) -> dict[str, Any]:
        return {
            "rates": list(self.rates),
            "episodes": self.episodes,
            "rejected": self.rejected,
            "counts": list(self.counts),
            "pending": [list(p) for p in self.pending],
        }

    @classmethod
    def from_dict(cls, data: Any) -> Any:
        model = cls()
        if isinstance(data, dict) and isinstance(data.get("rates"), list):
            rates = [r if isinstance(r, (int, float)) else None for r in data["rates"]]
            if len(rates) == len(model.rates):
                model.rates = rates
            model.episodes = int(data.get("episodes", 0) or 0)
            model.rejected = int(data.get("rejected", 0) or 0)
            counts = data.get("counts")
            if isinstance(counts, list) and len(counts) == len(model.counts):
                model.counts = [int(c) if isinstance(c, (int, float)) else 0 for c in counts]
            else:
                # stores before 0.6 kept only the total: a known band counts as
                # judged when the total was enough to judge it then
                judged = model.OUTLIER_MIN_COUNT if model.episodes >= model.OUTLIER_MIN_COUNT else model.episodes
                model.counts = [judged if r is not None else 0 for r in model.rates]
            pending = data.get("pending")
            if isinstance(pending, list) and len(pending) == len(model.pending):
                model.pending = [
                    [float(v) for v in band if isinstance(v, (int, float))] if isinstance(band, list) else []
                    for band in pending
                ]
        return model



@dataclass
class HeatUpModel(BandModel):
    """Learned room heat-up rate (°C/h) per outdoor temperature band.

    A warm-up is not a straight line: the first degree comes from the air and
    the furniture, the next ones have to warm walls that cooled during the
    set-back, so a deep set-back takes more than proportionally longer.  In
    the simulation (0 °C outdoor) a radiator house warmed 1.5 °C in 45 minutes
    but 4.7 °C in 150-180.
    The time is modelled as ``(REF_GAP / rate) · (gap / REF_GAP) ** exponent``:
    the rate is kept per band at a reference gap of 2 °C, and the exponent is
    fitted on the last episodes (log time against log gap, within each band).
    With warm-ups of similar size it cannot be told and stays 1, which is the
    plain ``gap / rate`` of earlier versions.
    """

    RATE_MIN = 0.1
    RATE_MAX = 6.0
    REF_GAP = 2.0  # °C: the band rates are rates for a warm-up of this size
    EXPONENT_MIN = 1.0
    EXPONENT_MAX = 2.0
    HISTORY = 12  # episodes kept to fit the exponent
    MIN_SPREAD = 0.1  # sum of squared log-gap deviations needed to fit it

    # (band, gap °C, hours) of the last episodes
    history: list[list[float]] = field(default_factory=list)
    exponent: float = 1.0

    def _fit_exponent(self) -> None:
        by_band: dict[int, list[tuple[float, float]]] = {}
        for band, gap, hours in self.history:
            if gap > 0 and hours > 0:
                by_band.setdefault(int(band), []).append((math.log(gap), math.log(hours)))
        sxx = sxy = 0.0
        n = 0
        for points in by_band.values():
            if len(points) < 2:
                continue
            mx = sum(x for x, _ in points) / len(points)
            my = sum(y for _, y in points) / len(points)
            sxx += sum((x - mx) ** 2 for x, _ in points)
            sxy += sum((x - mx) * (y - my) for x, y in points)
            n += len(points)
        if n >= 4 and sxx >= self.MIN_SPREAD:
            self.exponent = min(max(sxy / sxx, self.EXPONENT_MIN), self.EXPONENT_MAX)
        else:
            self.exponent = 1.0

    def record(
        self, rate: float, outdoor: Optional[float], gap: Optional[float] = None, hours: Optional[float] = None
    ) -> bool:
        """Add an episode: ``rate`` as measured, ``gap`` the target - room at its start, ``hours`` its length."""
        if gap is None or hours is None or gap <= 0 or hours <= 0:
            return super().record(rate, outdoor)
        history, exponent = list(self.history), self.exponent
        self.history.append([float(_band(outdoor)), float(gap), float(hours)])
        del self.history[: -self.HISTORY]
        self._fit_exponent()
        # the rate this episode implies for a warm-up of REF_GAP
        if super().record(rate * (self.REF_GAP / gap) ** (1.0 - self.exponent), outdoor):
            return True
        # an outlier (sun, an open window) must not move the exponent either
        self.history, self.exponent = history, exponent
        return False

    def hours_needed(self, gap: float, outdoor: Optional[float], default: float) -> float:
        if gap <= 0:
            return 0.0
        return gap / self.rate(outdoor, default) * (gap / self.REF_GAP) ** (self.exponent - 1.0)

    def as_dict(self) -> dict[str, Any]:
        data = super().as_dict()
        data["history"] = [list(h) for h in self.history]
        return data

    @classmethod
    def from_dict(cls, data: Any) -> Any:
        model = super().from_dict(data)
        if isinstance(data, dict) and isinstance(data.get("history"), list):
            model.history = [
                [float(v) for v in h]
                for h in data["history"]
                if isinstance(h, list) and len(h) == 3 and all(isinstance(v, (int, float)) for v in h)
            ][-cls.HISTORY:]
            model._fit_exponent()
        return model


@dataclass
class CoolingModel(BandModel):
    """How fast the house cools with no heating, per outdoor temperature band.

    The value is the cooling coefficient k (1/h): with the heating off the room
    falls at about ``k · (room − outdoor)`` °C/h, so the house time constant is
    1/k hours.  It is measured, never used to drive the boiler (yet).
    """

    RATE_MIN = 1.0 / 300.0  # time constant at most 300 h
    RATE_MAX = 1.0 / 3.0  # at least 3 h

    # the last measured episode, for the sensor: hours, rate °C/h, mean
    # room - outdoor, time constant h, outdoor, used or outlier
    last: Optional[dict[str, Any]] = None

    def as_dict(self) -> dict[str, Any]:
        data = super().as_dict()
        data["last"] = self.last
        return data

    @classmethod
    def from_dict(cls, data: Any) -> Any:
        model = super().from_dict(data)
        if isinstance(data, dict) and isinstance(data.get("last"), dict):
            model.last = dict(data["last"])
        return model

    def known(self) -> bool:
        return any(r is not None for r in self.rates)

    def time_constant(self, outdoor: Optional[float]) -> Optional[float]:
        """House time constant in hours, None until an episode was learned."""
        if not self.known():
            return None
        return 1.0 / self.rate(outdoor, self.RATE_MIN)

    def cooling_rate(self, room: float, outdoor: float) -> Optional[float]:
        """°C/h the room would lose now with the heating off."""
        if not self.known():
            return None
        return self.rate(outdoor, self.RATE_MIN) * max(room - outdoor, 0.0)

    def predict(self, room: float, outdoor: float, hours: float) -> Optional[float]:
        """Room temperature after ``hours`` of free cooling at a steady outdoor temperature."""
        if not self.known():
            return None
        return outdoor + (room - outdoor) * math.exp(-self.rate(outdoor, self.RATE_MIN) * max(hours, 0.0))


@dataclass
class CoolingTracker:
    """Detect free-cooling episodes and measure the house cooling coefficient.

    An episode is a stretch with the heating off:
    - it starts ``settle_s`` after the last heating (the radiators or the
      floor keep giving off heat long after the burner stops);
    - it needs the room at least ``min_delta`` above outdoor, a known outdoor
      temperature and no daylight (sun is a gain the model cannot see);
    - it ends when heating resumes, the sun rises, a reading is missing for
      more than ``max_gap_s`` or after ``max_hours``.

    The cooling rate is the least-squares slope of the room temperature over
    the episode (robust to a sensor that reports in 0.1-0.2 °C steps), and
    k = rate / mean(room − outdoor).  A room that does not cool at all (warm
    neighbours, people at home) gives the smallest k, not a rejected episode,
    so the model is not biased towards the cold nights only.
    """

    settle_s: float = 3600.0
    min_hours: float = 2.0
    max_hours: float = 8.0
    min_delta: float = 5.0
    max_gap_s: float = 600.0

    last_heat: Optional[float] = None
    start_time: Optional[float] = None
    last_time: float = 0.0
    n: int = 0
    sum_t: float = 0.0
    sum_v: float = 0.0
    sum_tt: float = 0.0
    sum_tv: float = 0.0
    sum_delta: float = 0.0
    sum_outdoor: float = 0.0

    def _reset(self) -> None:
        self.start_time = None
        self.n = 0
        self.sum_t = self.sum_v = self.sum_tt = self.sum_tv = self.sum_delta = self.sum_outdoor = 0.0

    def _finish(self) -> Optional[tuple[float, float, dict[str, float]]]:
        """(k 1/h, mean outdoor, details) of the episode so far, if it is long enough."""
        start, n = self.start_time, self.n
        hours = (self.last_time - start) / 3600.0 if start is not None else 0.0
        result = None
        if start is not None and n >= 3 and hours >= self.min_hours:
            den = n * self.sum_tt - self.sum_t**2
            if den > 0:
                slope = (n * self.sum_tv - self.sum_t * self.sum_v) / den  # °C/h
                delta = self.sum_delta / n
                k = max(-slope, 0.0) / delta
                result = (
                    k,
                    self.sum_outdoor / n,
                    {"hours": round(hours, 2), "rate": round(-slope, 3), "delta": round(delta, 1)},
                )
        self._reset()
        return result

    def update(
        self,
        now: float,
        room: Optional[float],
        outdoor: Optional[float],
        heating: bool,
        daylight: Optional[bool] = None,
    ) -> Optional[tuple[float, float, dict[str, float]]]:
        """Return (k, mean outdoor, details) when an episode completes.

        ``heating`` is true while heat can reach the rooms: heating enabled
        (the pump runs) or the burner on outside hot water.
        """
        if self.last_heat is None:
            self.last_heat = now  # unknown history: wait the settle time
        if heating:
            self.last_heat = now
        valid = (
            not heating
            and room is not None
            and outdoor is not None
            and daylight is not True
            and now - self.last_heat >= self.settle_s
            and room - outdoor >= self.min_delta
        )
        gap = self.start_time is not None and now - self.last_time > self.max_gap_s
        if self.start_time is not None and (not valid or gap):
            done = self._finish()
            if valid:  # after a gap: a new episode starts from this reading
                self._add(now, room, outdoor)  # type: ignore[arg-type]
            return done
        if not valid:
            return None
        self._add(now, room, outdoor)  # type: ignore[arg-type]
        if self.last_time - self.start_time >= self.max_hours * 3600.0:  # type: ignore[operator]
            return self._finish()
        return None

    def _add(self, now: float, room: float, outdoor: float) -> None:
        if self.start_time is None:
            self.start_time = now
        t = (now - self.start_time) / 3600.0
        self.n += 1
        self.sum_t += t
        self.sum_v += room
        self.sum_tt += t * t
        self.sum_tv += t * room
        self.sum_delta += room - outdoor
        self.sum_outdoor += outdoor
        self.last_time = now


@dataclass
class WarmUpTracker:
    """Detect heat-up episodes and measure their average rate."""

    min_gap: float = 1.0  # °C below target to start an episode
    end_margin: float = 0.2  # episode ends at target - this
    max_hours: float = 8.0
    min_hours: float = 0.25

    start_time: Optional[float] = None
    start_room: float = 0.0
    target: float = 0.0
    outdoor_sum: float = 0.0
    outdoor_n: int = 0
    # the last completed episode: target - room at its start, and its length
    last_gap: Optional[float] = None
    last_hours: Optional[float] = None

    def update(
        self, now: float, room: Optional[float], target: Optional[float], outdoor: Optional[float], heating: bool
    ) -> Optional[tuple[float, Optional[float]]]:
        """Return (rate °C/h, mean outdoor) when an episode completes.

        ``heating`` is the room's heat demand, not the burner command: the off
        phases of low-load cycling are part of the warm-up.
        """
        if room is None or target is None:
            self.start_time = None
            return None
        if self.start_time is None:
            if heating and target - room >= self.min_gap:
                self.start_time, self.start_room, self.target = now, room, target
                self.outdoor_sum, self.outdoor_n = 0.0, 0
            return None
        if abs(target - self.target) > 0.01 or not heating and room < target - self.end_margin:
            self.start_time = None  # interrupted
            return None
        if outdoor is not None:
            self.outdoor_sum += outdoor
            self.outdoor_n += 1
        hours = (now - self.start_time) / 3600.0
        if hours > self.max_hours:
            self.start_time = None
            return None
        if room >= target - self.end_margin:
            self.start_time = None
            if hours < self.min_hours:
                return None
            rate = (room - self.start_room) / hours
            mean_out = self.outdoor_sum / self.outdoor_n if self.outdoor_n else outdoor
            self.last_gap, self.last_hours = self.target - self.start_room, hours
            return rate, mean_out
        return None


# --------------------------------------------------------------- presence
@dataclass
class PersonTracker:
    """Distance history of one person, to tell a real arrival from a pass-by."""

    window_s: float = 900.0
    history: deque[tuple[float, float]] = field(default_factory=deque)
    home: Optional[bool] = None
    distance_km: Optional[float] = None

    def update(self, now: float, home: Optional[bool], distance_km: Optional[float]) -> None:
        self.home = home
        self.distance_km = distance_km
        if distance_km is None or home:
            self.history.clear()
            return
        if not self.history or self.history[-1][1] != distance_km or now - self.history[-1][0] > 60:
            self.history.append((now, distance_km))
        while self.history and now - self.history[0][0] > self.window_s:
            self.history.popleft()

    def approach_speed_kmh(self) -> Optional[float]:
        """Positive when getting closer. Needs at least 3 minutes of data."""
        if len(self.history) < 2:
            return None
        (t0, d0), (t1, d1) = self.history[0], self.history[-1]
        if t1 - t0 < 180:
            return None
        return (d0 - d1) / ((t1 - t0) / 3600.0)

    def eta_min(self, min_speed: float) -> Optional[float]:
        speed = self.approach_speed_kmh()
        if speed is None or speed < min_speed or self.distance_km is None:
            return None
        return self.distance_km / speed * 60.0


@dataclass
class PresenceSnapshot:
    anyone_home: Optional[bool]  # None = unknown (treated as home)
    empty_since: Optional[datetime] = None
    eta_min: Optional[float] = None  # nearest arrival among people heading home
    nearest_km: Optional[float] = None


def anyone_home(persons: dict[str, PersonTracker]) -> Optional[bool]:
    """None = unknown.  The house is empty only when everybody is known to be away.

    Somebody unknown (phone offline, entity unavailable) counts as home.
    """
    states = [p.home for p in persons.values()]
    if any(states):
        return True
    return None if not states or None in states else False


def presence_snapshot(
    persons: dict[str, PersonTracker], empty_since: Optional[datetime], cfg: PlannerConfig
) -> PresenceSnapshot:
    home = anyone_home(persons)
    if home is not False:
        return PresenceSnapshot(anyone_home=home)
    etas = []
    distances = []
    for p in persons.values():
        if p.distance_km is not None:
            distances.append(p.distance_km)
            if p.distance_km <= cfg.arrival_max_distance_km:
                eta = p.eta_min(cfg.arrival_min_speed_kmh)
                if eta is not None:
                    etas.append(eta)
    return PresenceSnapshot(
        anyone_home=False,
        empty_since=empty_since,
        eta_min=min(etas) if etas else None,
        nearest_km=min(distances) if distances else None,
    )


# ----------------------------------------------------------------- resolve
# a running pre-heat holds this long past its event, until the Schedule helper switches on
PREHEAT_SWITCH_GRACE = timedelta(minutes=5)

@dataclass
class Override:
    target: float
    until: Optional[datetime]
    created: Optional[datetime] = None


@dataclass
class ScheduleState:
    on: Optional[bool]  # None = no schedule / unavailable
    next_event: Optional[datetime] = None


@dataclass
class Decision:
    target: Optional[float]  # None = heating off
    reason: TargetReason
    preheat_start: Optional[datetime] = None
    home_target: Optional[float] = None
    # schedule event a running pre-heat is aiming at: the caller passes it back
    # as ``preheat_latch`` so the pre-heat holds until that event
    preheat_until: Optional[datetime] = None


def override_until(now: datetime, schedule: ScheduleState, cfg: PlannerConfig) -> Optional[datetime]:
    """When a manual change made in auto mode ends."""
    if cfg.override_until_next_event and schedule.next_event is not None and schedule.next_event > now:
        return schedule.next_event
    if cfg.override_hours > 0:
        return now + timedelta(hours=cfg.override_hours)
    return None


def resolve(
    *,
    now: datetime,
    hvac: str,  # "off" | "heat" | "auto"
    manual_target: float,
    override: Optional[Override],
    schedule: ScheduleState,
    presence: PresenceSnapshot,
    room: Optional[float],
    outdoor: Optional[float],
    model: HeatUpModel,
    cfg: PlannerConfig,
    preheat_latch: Optional[datetime] = None,
) -> Decision:
    """Room target for now.

    ``preheat_latch`` is the ``preheat_until`` of the previous decision.  Once
    a pre-heat has started it is kept until the schedule event it aims at:
    the start time is recomputed from the current room temperature, so a
    house warming faster than the model would otherwise move the start past
    ``now`` and flip the target between comfort and eco at every step.
    """
    if hvac == "off":
        return Decision(None, TargetReason.OFF)

    preheat_start: Optional[datetime] = None
    preheat_until: Optional[datetime] = None
    presence_applies = cfg.presence_enabled and (hvac == "auto" or cfg.presence_in_heat_mode)
    house_empty = (
        presence_applies
        and presence.anyone_home is False
        and (
            presence.empty_since is None
            or now - presence.empty_since >= timedelta(minutes=cfg.away_delay_min)
        )
    )

    # ---- explicit temporary override (auto mode)
    if hvac == "auto" and override is not None and (override.until is None or now < override.until):
        set_while_home = (
            override.created is not None
            and presence.empty_since is not None
            and override.created < presence.empty_since
        )
        if not (house_empty and set_while_home):
            return Decision(override.target, TargetReason.OVERRIDE, None, override.target)

    # ---- what would apply if somebody is home
    if hvac == "auto":
        if cfg.schedule_enabled:
            if schedule.on:
                home_target, reason = cfg.comfort_temp, TargetReason.SCHEDULE_COMFORT
            else:
                # also when the schedule entity is missing (on is None): eco is
                # safe, the last manual temperature could be anything
                home_target, reason = cfg.eco_temp, TargetReason.SCHEDULE_ECO
                if cfg.preheat_enabled and schedule.next_event is not None and room is not None:
                    hours = model.hours_needed(cfg.comfort_temp - room, outdoor, cfg.default_heat_rate)
                    lead = timedelta(hours=hours) + timedelta(minutes=cfg.preheat_margin_min)
                    lead = min(lead, timedelta(minutes=cfg.preheat_max_lead_min))
                    start = schedule.next_event - lead
                    latched = preheat_latch is not None and preheat_latch == schedule.next_event
                    if schedule.next_event > now:
                        preheat_start = start
                        if (now >= start or latched) and cfg.comfort_temp > cfg.eco_temp:
                            home_target, reason = cfg.comfort_temp, TargetReason.PREHEAT
                            preheat_until = schedule.next_event
                    elif latched and now - schedule.next_event <= PREHEAT_SWITCH_GRACE and cfg.comfort_temp > cfg.eco_temp:
                        # the event has passed but the Schedule helper has not switched
                        # on yet: a step in between would drop to eco for a moment,
                        # stop the boiler and hold it off for the minimum off time
                        home_target, reason = cfg.comfort_temp, TargetReason.PREHEAT
                        preheat_until = schedule.next_event
        else:
            home_target, reason = manual_target, TargetReason.MANUAL
    else:
        home_target, reason = manual_target, TargetReason.MANUAL

    decision = Decision(home_target, reason, preheat_start, home_target, preheat_until)

    # ---- presence
    if not house_empty:
        return decision
    if home_target <= cfg.away_temp:
        return decision

    if cfg.arrival_enabled and presence.eta_min is not None:
        gap = home_target - room if room is not None else 0.0
        need_min = model.hours_needed(gap, outdoor, cfg.default_heat_rate) * 60.0 + cfg.arrival_margin_min
        if presence.eta_min <= need_min:
            return Decision(home_target, TargetReason.ARRIVING, preheat_start, home_target, preheat_until)

    return Decision(cfg.away_temp, TargetReason.AWAY, preheat_start, home_target, preheat_until)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))
