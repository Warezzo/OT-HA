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
class HeatUpModel:
    """Learned room heat-up rate (°C/h) per outdoor temperature band."""

    rates: list[Optional[float]] = field(default_factory=lambda: [None] * (len(OUTDOOR_BANDS) + 1))
    episodes: int = 0
    rejected: int = 0
    # per band: episodes used, and the outliers in a row on the same side
    counts: list[int] = field(default_factory=lambda: [0] * (len(OUTDOOR_BANDS) + 1))
    pending: list[list[float]] = field(default_factory=lambda: [[] for _ in range(len(OUTDOOR_BANDS) + 1)])

    OUTLIER_FACTOR = 2.0
    OUTLIER_MIN_COUNT = 3  # a band judges outliers only once it has this many episodes
    OUTLIER_REPEAT = 3  # this many outliers in a row on the same side: the rate really changed
    RATE_MIN = 0.1
    RATE_MAX = 6.0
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

    def hours_needed(self, gap: float, outdoor: Optional[float], default: float) -> float:
        if gap <= 0:
            return 0.0
        return gap / self.rate(outdoor, default)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rates": list(self.rates),
            "episodes": self.episodes,
            "rejected": self.rejected,
            "counts": list(self.counts),
            "pending": [list(p) for p in self.pending],
        }

    @classmethod
    def from_dict(cls, data: Any) -> HeatUpModel:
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


def presence_snapshot(
    persons: dict[str, PersonTracker], empty_since: Optional[datetime], cfg: PlannerConfig
) -> PresenceSnapshot:
    states = [p.home for p in persons.values()]
    if not states or all(s is None for s in states):
        return PresenceSnapshot(anyone_home=None)
    if any(s for s in states):
        return PresenceSnapshot(anyone_home=True)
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
        if cfg.schedule_enabled and schedule.on is not None:
            if schedule.on:
                home_target, reason = cfg.comfort_temp, TargetReason.SCHEDULE_COMFORT
            else:
                home_target, reason = cfg.eco_temp, TargetReason.SCHEDULE_ECO
                if cfg.preheat_enabled and schedule.next_event is not None and room is not None:
                    hours = model.hours_needed(cfg.comfort_temp - room, outdoor, cfg.default_heat_rate)
                    lead = timedelta(hours=hours) + timedelta(minutes=cfg.preheat_margin_min)
                    lead = min(lead, timedelta(minutes=cfg.preheat_max_lead_min))
                    start = schedule.next_event - lead
                    if schedule.next_event > now:
                        preheat_start = start
                        latched = preheat_latch is not None and preheat_latch == schedule.next_event
                        if (now >= start or latched) and cfg.comfort_temp > cfg.eco_temp:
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
