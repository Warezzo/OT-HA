"""Closed-loop simulation: house + emitters + modulating boiler + controller.

Run::

    python tests/simulation.py                      # every profile, controller vs fixed flow
    python tests/simulation.py old/controller.py    # compare two controller versions

Nothing here is tuned to one installation.  A run takes a :class:`House` and
a :class:`Boiler` profile (see :data:`PROFILES`) that together describe one
plausible system; the profiles span the range the controller must handle:
light and heavy buildings, radiators with and without thermostatic valves,
underfloor heating, boilers whose minimum power is small or large compared
with the heat loss, combi boilers with hot water draws.

Models
------
House, two thermal nodes (the usual 2R2C building model):

* ``air``: room air plus furniture, small capacity, what the room sensor reads;
* ``mass``: walls, floors, ceilings, large capacity.

Air and mass exchange heat through the internal surfaces (``h_am``); air
loses heat to outdoor by ventilation/windows (``h_ao``), mass by conduction
through the envelope (``h_mo``).  Internal gains (people, appliances) and
solar gains go to air and mass.

Emitters:

* radiators: ``q = qn * ((T_water - T_air) / 50) ** 1.3``, mostly convective
  (to air), partly radiant (to mass).  Optional thermostatic valves throttle
  each radiator when the air is above their setting.
* underfloor: the water heats a screed node, the screed emits
  ``qn * ((T_screed - T_air) / dt_n) ** 1.1`` half to air and half to mass.

Water: one node for the water and metal of the circuit (mean emitter
temperature) and one small node for the boiler heat exchanger, whose outlet
is the flow temperature the boiler regulates.  With the pump running the
exchanger and the circuit exchange ``2 * m * cp * (T_hx - T_water)``; with the
pump stopped the emitters keep emitting from the water they hold.

Boiler: PI modulation of the burner power on the flow temperature between a
minimum and a maximum power, burner off at setpoint + ``hyst_off``, on again
at setpoint - ``hyst_on`` after the anti-cycle time, soft start, pump
post-circulation.  A combi boiler stops heating during a hot water draw: the
diverter valve takes the burner, the exchanger is held at the hot water
temperature, and afterwards the burner waits for the circuit to cool the
exchanger down.

Room sensor: 0.1 °C resolution, a report when the value changes by
``report_delta`` or after ``report_max_s`` at the latest (typical of battery
sensors), so the controller sees the room late and in steps.
"""

from __future__ import annotations

import importlib.util
import math
import pathlib
import sys
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "controller", ROOT / "custom_components" / "otgateway_thermostat" / "controller.py"
)
controller = importlib.util.module_from_spec(_spec)
sys.modules["controller"] = controller
_spec.loader.exec_module(controller)  # type: ignore[union-attr]
_pspec = importlib.util.spec_from_file_location(
    "sim_planner", ROOT / "custom_components" / "otgateway_thermostat" / "planner.py"
)
planner = importlib.util.module_from_spec(_pspec)
sys.modules["sim_planner"] = planner
_pspec.loader.exec_module(planner)  # type: ignore[union-attr]

DT = 10.0  # simulation step, seconds
CONTROL_S = 30.0  # controller period, as in the integration
CP = 4.186  # kJ/(kg K)
TARGET = 20.0


# --------------------------------------------------------------------------- house
@dataclass(frozen=True)
class House:
    """Building and emitters.  Capacities kWh/K, conductances kW/K, powers kW."""

    c_air: float = 0.5
    c_mass: float = 18.0
    h_am: float = 0.8
    h_ao: float = 0.06
    h_mo: float = 0.18
    internal_gain: float = 0.25  # always
    evening_gain: float = 0.3  # 18:00-23:00 (cooking, people)
    solar_peak: float = 0.6  # at noon, mean over a partly cloudy day
    emitter: str = "radiators"  # or "underfloor"
    emitter_qn: float = 7.0  # radiators: kW at ΔT 50 K; underfloor: kW at screed ΔT dt_n
    radiant_fraction: float = 0.3  # radiators: share of the output that goes to the mass
    trv: bool = False  # thermostatic valves on the radiators
    trv_offset: float = 1.0  # valves set this much above the room target
    trv_band: float = 1.0  # from fully open to the minimum opening
    trv_min: float = 0.1
    c_water: float = 0.10  # water + metal of the circuit
    flow_kg_s: float = 0.2  # pump flow (12 l/min)
    # underfloor only
    c_screed: float = 3.0
    k_screed: float = 1.5  # water -> screed, kW/K
    dt_n: float = 8.0  # screed - air for emitter_qn

    @property
    def ua(self) -> float:
        """Steady-state heat loss coefficient, kW/K."""
        return self.h_ao + self.h_am * self.h_mo / (self.h_am + self.h_mo)

    @property
    def exponent(self) -> float:
        return 1.1 if self.emitter == "underfloor" else 1.3


@dataclass(frozen=True)
class Boiler:
    p_min: float = 3.0  # kW, lowest burner power
    p_max: float = 24.0
    p_dhw: float = 24.0
    min_flow: float = 30.0  # lowest CH setpoint the boiler accepts (OpenTherm ID 49)
    max_flow: float = 80.0
    hyst_off: float = 5.0
    hyst_on: float = 5.0
    anti_cycle_s: float = 180.0
    post_circulation_s: float = 120.0
    soft_start_s: float = 600.0  # power cap ramps from soft_start_frac to 1 over this time
    soft_start_frac: float = 0.5
    kp: float = 1.5  # kW/K
    ti_s: float = 120.0
    c_hx: float = 0.004  # exchanger water + metal, kWh/K
    combi: bool = False
    dhw_temp: float = 60.0
    # hot water draws: (hour of day, minutes)
    dhw_draws: tuple[tuple[float, float], ...] = ((7.0, 8.0), (13.0, 3.0), (20.5, 10.0))


@dataclass(frozen=True)
class Profile:
    name: str
    house: House
    boiler: Boiler
    design_outdoor: float = -2.0
    note: str = ""


PROFILES: dict[str, Profile] = {
    p.name: p
    for p in (
        Profile("radiators", House(), Boiler(),
                note="masonry house, radiators sized for ~60 °C, wall-hung boiler 3-24 kW"),
        Profile("old_house_big_boiler", House(c_mass=30.0, h_ao=0.10, h_mo=0.30, emitter_qn=12.0, c_water=0.18),
                Boiler(p_min=5.0, p_max=32.0, p_dhw=32.0, min_flow=40.0),
                note="poorly insulated, large old radiators, floor-standing boiler with a high minimum"),
        Profile("renovated_trv", House(h_ao=0.03, h_mo=0.09, emitter_qn=8.0, trv=True, c_water=0.06,
                                       solar_peak=0.9),
                Boiler(p_min=3.5),
                note="insulated house, oversized radiators with thermostatic valves: minimum power above the load "
                     "most of the season"),
        Profile("light_house", House(c_air=0.3, c_mass=3.0, h_am=0.6, h_ao=0.05, h_mo=0.12, solar_peak=1.2,
                                     emitter_qn=5.0, c_water=0.06),
                Boiler(p_min=2.5, p_max=20.0, p_dhw=20.0, min_flow=25.0),
                note="timber frame: fast to heat, fast to overheat, strong sun"),
        Profile("underfloor", House(c_mass=15.0, h_ao=0.04, h_mo=0.11, emitter="underfloor", emitter_qn=6.0, k_screed=0.4,
                                    c_water=0.12, flow_kg_s=0.25),
                Boiler(p_min=2.5, p_max=20.0, p_dhw=20.0, min_flow=25.0, max_flow=50.0),
                note="underfloor heating in a heavy insulated house"),
        Profile("flat_high_min_power", House(c_air=0.25, c_mass=8.0, h_am=0.5, h_ao=0.03, h_mo=0.06, internal_gain=0.2,
                                             evening_gain=0.2, solar_peak=0.3, emitter_qn=4.0, c_water=0.035,
                                             flow_kg_s=0.15),
                Boiler(p_min=7.0, p_max=24.0),
                note="small flat, little water in the circuit, older boiler with a 7 kW minimum: short cycling"),
        Profile("combi_hot_water", House(), Boiler(combi=True),
                note="as 'radiators', combi boiler with three hot water draws a day"),
    )
}


def gains(t: float, house: House) -> tuple[float, float]:
    """Internal + solar gains (air, mass), kW."""
    hour = (t / 3600.0) % 24.0
    internal = house.internal_gain + (house.evening_gain if 18.0 <= hour < 23.0 else 0.0)
    solar = house.solar_peak * max(0.0, math.sin((hour - 7.0) / 10.0 * math.pi)) if 7.0 <= hour <= 17.0 else 0.0
    # sun on floors and walls: most of it heats the mass
    return 0.7 * internal + 0.3 * solar, 0.3 * internal + 0.7 * solar


def mean_gains(house: House) -> tuple[float, float]:
    n = 24 * 6
    acc = [gains(i * 600.0, house) for i in range(n)]
    return sum(a for a, _ in acc) / n, sum(m for _, m in acc) / n


def needed_flow(profile: Profile, outdoor: float, room: float = TARGET, with_gains: bool = True) -> float:
    """Steady-state flow temperature that holds ``room`` at ``outdoor``.

    Solves the two node balances for the emitter output q and the mass
    temperature, then the emitter law for the water temperature.
    """
    h = profile.house
    g_air, g_mass = mean_gains(h) if with_gains else (0.0, 0.0)
    f_air = 1.0 - h.radiant_fraction if h.emitter == "radiators" else 0.5
    # air:  f_air q + g_air + h_am (Tm - Ta) - h_ao (Ta - To) = 0
    # mass: (1-f_air) q + g_mass - h_am (Tm - Ta) - h_mo (Tm - To) = 0
    # from mass: Tm = (h_am Ta + h_mo To + (1-f_air) q + g_mass) / (h_am + h_mo)
    a = h.h_am + h.h_mo
    # substitute into air and solve the linear equation in q
    coef_q = f_air + h.h_am * (1.0 - f_air) / a
    const = g_air + h.h_am * ((h.h_am * room + h.h_mo * outdoor + g_mass) / a - room) - h.h_ao * (room - outdoor)
    q = max(-const / coef_q, 0.0)
    if q <= 0:
        return room
    if h.emitter == "underfloor":
        screed = room + h.dt_n * (q / h.emitter_qn) ** (1 / 1.1)
        water = screed + q / h.k_screed
    else:
        water = room + 50.0 * (q / h.emitter_qn) ** (1 / 1.3)
    return water + q / (2 * h.flow_kg_s * CP)


def design_flow(profile: Profile) -> float:
    """What a heating engineer would set: steady state at the design outdoor temperature, no gains."""
    return round(needed_flow(profile, profile.design_outdoor, with_gains=False))


# --------------------------------------------------------------------------- state
@dataclass
class _Plant:
    air: float = 20.0
    mass: float = 20.0
    screed: float = 25.0
    water: float = 35.0
    hx: float = 35.0
    burner: bool = False
    power: float = 0.0
    integral: float = 0.0
    on_since: float = 0.0
    off_since: float = -1e9
    pump_until: float = -1e9
    starts: int = 0
    ch_starts: int = 0
    burner_seconds: float = 0.0
    dhw: bool = False
    ch_enabled: bool = False


class Plant:
    """House + emitters + boiler, stepped every DT seconds."""

    def __init__(self, profile: Profile, room: float = 20.0) -> None:
        self.p = profile
        self.h = profile.house
        self.b = profile.boiler
        water = needed_flow(profile, 8.0) - 3.0
        self.s = _Plant(air=room, mass=room, screed=room + 3.0, water=water, hx=water)
        self.mcp = self.h.flow_kg_s * CP  # kW/K
        self.trv_target = TARGET

    # ----------------------------------------------------------- boiler
    def _dhw_active(self, t: float) -> bool:
        if not self.b.combi:
            return False
        hour = (t / 3600.0) % 24.0
        return any(start <= hour < start + minutes / 60.0 for start, minutes in self.b.dhw_draws)

    def _boiler(self, t: float, enabled: bool, setpoint: float) -> None:
        b, s = self.b, self.s
        dhw = self._dhw_active(t)
        if dhw:
            if not s.burner:
                s.burner, s.on_since = True, t
                s.starts += 1
            s.power = b.p_dhw if s.hx < b.dhw_temp else b.p_min
            s.integral = 0.0
            s.dhw = True
            return
        if s.dhw:  # draw just ended: the burner stops, anti-cycle starts now
            s.dhw = False
            s.burner, s.off_since = False, t
        setpoint = min(max(setpoint, b.min_flow), b.max_flow)
        if s.ch_enabled and not enabled:
            s.pump_until = t + b.post_circulation_s
        s.ch_enabled = enabled
        if not enabled:
            if s.burner:
                s.burner, s.off_since = False, t
        elif s.burner and s.hx >= setpoint + b.hyst_off:
            s.burner, s.off_since = False, t
        elif not s.burner and s.hx <= setpoint - b.hyst_on and t - s.off_since >= b.anti_cycle_s:
            s.burner, s.on_since = True, t
            s.integral = 0.0
            s.starts += 1
            s.ch_starts += 1
        if not s.burner:
            s.power = 0.0
            return
        cap_frac = min(1.0, b.soft_start_frac + (1 - b.soft_start_frac) * (t - s.on_since) / max(b.soft_start_s, 1))
        cap = b.p_min + (b.p_max - b.p_min) * cap_frac
        err = setpoint - s.hx
        raw = b.p_min + b.kp * err + s.integral
        power = min(max(raw, b.p_min), cap)
        if raw == power or (raw > cap and err < 0) or (raw < b.p_min and err > 0):  # anti-windup
            s.integral += b.kp * err * DT / b.ti_s
        s.power = power

    # ----------------------------------------------------------- house
    def step(self, t: float, outdoor: float, enabled: bool, setpoint: float) -> None:
        h, s = self.h, self.s
        self._boiler(t, enabled, setpoint)
        if s.burner:
            s.burner_seconds += DT
        pump = (enabled or t < s.pump_until) and not s.dhw

        # exchanger: exact update (time constant ~10 s with the pump)
        if s.dhw:
            # the exchanger feeds the hot water plate: held near the hot water temperature
            s.hx += (self.b.dhw_temp + 5.0 - s.hx) * (1.0 - math.exp(-DT / 60.0))
            to_circuit = 0.0
        elif pump:
            k = 2 * self.mcp
            eq = s.water + s.power / k
            new_hx = eq + (s.hx - eq) * math.exp(-DT / 3600.0 * k / self.b.c_hx)
            # heat carried into the circuit = burner power - energy kept in the exchanger
            to_circuit = s.power - (new_hx - s.hx) * self.b.c_hx * 3600.0 / DT
            s.hx = new_hx
        else:
            s.hx += s.power * DT / 3600.0 / self.b.c_hx
            s.hx += (s.water - s.hx) * (1.0 - math.exp(-DT / 1800.0))  # standing losses / conduction
            to_circuit = 0.0

        # emitters
        if h.emitter == "underfloor":
            q_ws = h.k_screed * (s.water - s.screed) if pump else 0.1 * h.k_screed * (s.water - s.screed)
            d = max(s.screed - s.air, 0.0)
            q = h.emitter_qn * (d / h.dt_n) ** 1.1
            q_air, q_mass = 0.5 * q, 0.5 * q
            s.screed += (q_ws - q) * DT / 3600.0 / h.c_screed
            s.water += (to_circuit - q_ws) * DT / 3600.0 / h.c_water
        else:
            d = max(s.water - s.air, 0.0)
            q = h.emitter_qn * (d / 50.0) ** 1.3
            if h.trv:
                opening = (self.trv_target + h.trv_offset + h.trv_band - s.air) / h.trv_band
                q *= min(max(opening, h.trv_min), 1.0)
            if not pump:
                q *= 0.8  # no forced flow: the radiators cool from the top, emission drops
            q_air, q_mass = (1 - h.radiant_fraction) * q, h.radiant_fraction * q
            s.water += (to_circuit - q) * DT / 3600.0 / h.c_water

        g_air, g_mass = gains(t, h)
        flux_am = h.h_am * (s.mass - s.air)
        s.air += (q_air + g_air + flux_am - h.h_ao * (s.air - outdoor)) * DT / 3600.0 / h.c_air
        s.mass += (q_mass + g_mass - flux_am - h.h_mo * (s.mass - outdoor)) * DT / 3600.0 / h.c_mass

    @property
    def return_temp(self) -> float:
        return 2 * self.s.water - self.s.hx


class RoomSensor:
    """0.1 °C steps, reports on change >= report_delta or every report_max_s."""

    def __init__(self, report_delta: float = 0.2, report_max_s: float = 600.0) -> None:
        self.delta = report_delta
        self.max_s = report_max_s
        self.value: float | None = None
        self.at = -1e9

    def read(self, t: float, actual: float) -> float:
        q = round(actual, 1)
        if self.value is None or abs(q - self.value) >= self.delta - 1e-9 or t - self.at >= self.max_s:
            self.value, self.at = q, t
        return self.value


# --------------------------------------------------------------------------- run
def efficiency(return_temp: float, load_ratio: float) -> float:
    """Rough condensing efficiency on the net calorific value."""
    cond = min(max((55.0 - return_temp) / 25.0, 0.0), 1.0)
    return 0.96 + 0.13 * cond - 0.02 * load_ratio


def outdoor_profile(t_hours: float, mean: float, amp: float) -> float:
    """Daily swing, coldest at 05:00, warmest at 15:00."""
    return mean + amp * math.sin((t_hours - 9.0) / 24.0 * 2 * math.pi)


def setback_target(t: float, day: float = TARGET, night: float = 17.0) -> float:
    """Day target, ``night`` from 23:00 to 06:00."""
    hour = (t / 3600) % 24
    return night if (hour >= 23 or hour < 6) else day


def controller_config(mod, profile: Profile, design: float, **overrides):
    """Controller settings as the integration builds them for this emitter type (thermostat.build_config)."""
    underfloor = profile.house.emitter == "underfloor"
    kw = dict(
        design_outdoor_temp=profile.design_outdoor,
        design_flow_temp=design,
        emitter_exponent=profile.house.exponent,
        prediction_horizon_min=90.0 if underfloor else 30.0,
        trend_window_min=60.0 if underfloor else 30.0,
        outdoor_attenuation_min=360.0 if underfloor else 180.0,
        min_flow_temp=profile.boiler.min_flow,
        max_flow_temp=min(65.0, profile.boiler.max_flow),
    )
    kw.update(overrides)
    return mod.ControllerConfig(**kw)


def run(mode: str = "controller", mean_out: float = 8.0, amp: float = 3.0, days: float = 5.0,
        profile: str | Profile = "radiators", design_flow_temp: float | None = None, design_error: float = 0.0,
        module=None, setback: bool = False, fixed_flow: float | None = None, sensor: RoomSensor | None = None,
        cooling: bool = False, dhw_latch: bool = True, **overrides) -> dict:
    """Simulate ``days`` and return statistics of all days but the first.

    ``mode``: ``controller`` or ``fixed`` (constant flow ``fixed_flow`` with an
    on/off room thermostat ±0.3 °C, the usual setup without weather compensation).
    ``design_error`` shifts the design flow given to the controller (an
    installer's estimate that is off).
    ``cooling`` runs the free-cooling model as the integration does (daylight
    = the hours with sun), on the sensor and, for reference, on the true air
    temperature, and records how well each episode was predicted by the model
    learned on the episodes before it.
    ``dhw_latch``: report hot water seen at any plant step since the last
    control step, as the integration does with every gateway state; False
    samples it only at the control step (a draw shorter than the control
    period can then be missed).
    """
    prof = PROFILES[profile] if isinstance(profile, str) else profile
    mod = module or controller
    plant = Plant(prof)
    sensor = sensor or RoomSensor()
    design = (design_flow_temp if design_flow_temp is not None else design_flow(prof)) + design_error
    ctrl = mod.HeatingController(controller_config(mod, prof, design, **overrides))
    if fixed_flow is None:
        fixed_flow = needed_flow(prof, prof.design_outdoor, with_gains=False) - 10.0

    target = TARGET
    enabled, setpoint = False, prof.boiler.min_flow
    thermo_on = False
    warmup = 86400.0
    end = days * 86400.0
    t = 0.0
    last_ctrl = -1e9
    dhw_seen = False
    errors: list[float] = []
    recover_minutes: list[float] = []
    overshoots: list[float] = []
    recovering_since = None
    warmup_starts: list[int] = []  # burner starts in the 4 hours after each morning target step
    warmup_from: int | None = None
    day_peak = None
    gas = heat = ret_w = 0.0
    starts0 = ch_starts0 = 0
    setpoint_writes = 0
    last_written = None
    modes: dict[str, float] = {}
    learning_states: dict[str, float] = {}
    room_min = room_max = None
    settle = (4 if prof.house.emitter == "underfloor" else 1) * 3600.0
    cool_tr, cool_true = planner.CoolingTracker(settle_s=settle), planner.CoolingTracker(settle_s=settle)
    cool_model, cool_model_true = planner.CoolingModel(), planner.CoolingModel()
    cool_episodes: list[dict] = []
    while t < end:
        out = outdoor_profile(t / 3600, mean_out, amp)
        if setback:
            new_target = setback_target(t)
            if new_target > target:
                recovering_since, day_peak = t, None
                if t >= warmup:
                    warmup_from = plant.s.ch_starts
                    warmup_until = t + 4 * 3600.0
            target = new_target
        plant.trv_target = target
        room = plant.s.air
        if t >= warmup and target == TARGET and setback:
            if recovering_since is not None and room >= target - 0.2:
                recover_minutes.append((t - recovering_since) / 60)
                recovering_since, day_peak = None, room
            elif day_peak is not None and (t / 3600) % 24 < 12:
                day_peak = max(day_peak, room)
            elif day_peak is not None:
                overshoots.append(day_peak - target)
                day_peak = None

        if warmup_from is not None and t >= warmup_until:
            warmup_starts.append(plant.s.ch_starts - warmup_from)
            warmup_from = None
        dhw_seen = dhw_seen or (dhw_latch and plant.s.dhw)
        if t - last_ctrl >= CONTROL_S:
            last_ctrl = t
            measured = sensor.read(t, room)
            dhw_now, dhw_seen = plant.s.dhw or dhw_seen, False
            if mode == "controller":
                res = ctrl.step(mod.ControlInput(
                    now=t, enabled=True, target=target, room_temp=measured, outdoor_temp=round(out, 1),
                    flow_temp=round(plant.s.hx, 1), dhw_active=dhw_now, flame=plant.s.burner,
                    min_flow_temp=prof.boiler.min_flow, max_flow_temp=prof.boiler.max_flow,
                ))
                enabled, setpoint = res.heating_enabled, res.flow_setpoint
                if cooling:
                    heating = enabled or (plant.s.burner and not plant.s.dhw)
                    hour = (t / 3600) % 24
                    daylight = 7.0 <= hour <= 17.0
                    ep = cool_tr.update(t, measured, round(out, 1), heating, daylight)
                    if ep is not None:
                        k, ep_out, det = ep
                        predicted = cool_model.rate(ep_out, 0.0) * det["delta"] if cool_model.known() else None
                        used = cool_model.record(k, ep_out)
                        cool_episodes.append({**det, "k": k, "predicted_rate": predicted, "used": used})
                    ep = cool_true.update(t, room, round(out, 1), heating, daylight)
                    if ep is not None:
                        cool_model_true.record(ep[0], ep[1])
                if (enabled, setpoint) != last_written:
                    setpoint_writes += 1
                    last_written = (enabled, setpoint)
                if t >= warmup:
                    modes[str(res.mode)] = modes.get(str(res.mode), 0.0) + CONTROL_S
                    lstate = str(getattr(ctrl.state, "learning", ""))
                    learning_states[lstate] = learning_states.get(lstate, 0.0) + CONTROL_S
            elif mode == "fixed":
                if measured <= target - 0.3:
                    thermo_on = True
                elif measured >= target + 0.3:
                    thermo_on = False
                enabled, setpoint = thermo_on, round(fixed_flow)
            else:
                raise ValueError(mode)

        plant.step(t, out, enabled, setpoint)
        if t >= warmup:
            if t - warmup < DT:
                starts0, ch_starts0 = plant.s.starts, plant.s.ch_starts
            if not setback or target == TARGET:
                errors.append(room - target)
                room_min = room if room_min is None else min(room_min, room)
                room_max = room if room_max is None else max(room_max, room)
            p = plant.s.power
            if p > 0 and not plant.s.dhw:
                ret = plant.return_temp
                gas += p / efficiency(ret, p / prof.boiler.p_max) * DT / 3600
                heat += p * DT / 3600
                ret_w += ret * p * DT / 3600
        t += DT

    hours = (end - warmup) / 3600
    rms = math.sqrt(sum(e * e for e in errors) / len(errors))
    res = {
        "profile": prof.name,
        "mode": mode,
        "outdoor_mean": mean_out,
        "room_rms": round(rms, 2),
        "room_min": round(room_min, 2),
        "room_max": round(room_max, 2),
        "ch_starts_per_hour": round((plant.s.ch_starts - ch_starts0) / hours, 2),
        "starts_per_hour": round((plant.s.starts - starts0) / hours, 2),
        "avg_return_when_firing": round(ret_w / heat, 1) if heat else None,
        "gas_kwh_per_day": round(gas / (hours / 24), 1),
        "heat_kwh_per_day": round(heat / (hours / 24), 1),
        "setpoint_writes_per_day": round(setpoint_writes / days, 1),
        "design_flow": design,
        "modes_h": {k: round(v / 3600, 1) for k, v in modes.items()},
    }
    if mode == "controller":
        res.update(
            learned_gain=round(ctrl.params.gain, 3),
            learned_offset=round(ctrl.params.offset, 2),
            low_load_raise=ctrl.params.low_load_raise,
            low_load_threshold=getattr(ctrl.params, "low_load_threshold", None),
            low_load_run_overshoot=getattr(ctrl.params, "low_load_run_overshoot", None),
            exponent=prof.house.exponent,
            learned_hours=round(getattr(ctrl.params, "learned_seconds", 0.0) / 3600.0, 1),
            integral_end=round(ctrl.state.integral, 2),
            learning_h={k: round(v / 3600, 1) for k, v in learning_states.items()},
        )
    if cooling:
        res["cooling_episodes"] = cool_episodes
        res["cooling_k"] = cool_model.rate(mean_out, 0.0) if cool_model.known() else None
        res["cooling_k_true_air"] = cool_model_true.rate(mean_out, 0.0) if cool_model_true.known() else None
    if setback:
        res["recovery_min"] = [round(x) for x in recover_minutes]
        res["warmup_starts"] = warmup_starts
        res["morning_overshoot"] = [round(x, 2) for x in overshoots]
    return res


# (start hour, end hour, eco target before it): a deep night set-back and a shallow day one
TWO_PERIODS = ((6.5, 8.5, 17.0), (17.0, 22.5, 19.0))


def run_optimum_start(profile: str | Profile = "radiators", mean_out: float = 0.0, days: int = 12,
                      learn_days: int = 4, periods=TWO_PERIODS, comfort: float = 20.5, max_lead_min: float = 180.0,
                      margin_min: float = 10.0, model=None) -> dict:
    """Schedule with optimum start, as the integration runs it (planner heat-up model and warm-up tracker).

    Before each comfort period the target goes to comfort when the time the
    model needs for comfort - room (plus the margin, capped at the maximum
    lead) reaches the period start.  Statistics after ``learn_days``:
    ``reached`` = periods whose room got within 0.2 °C of comfort before they
    ended, ``early_min`` = mean minutes the room was already warm before the
    period began, ``deficit`` = °C·h per day below comfort - 0.2 inside the periods.
    """
    prof = PROFILES[profile] if isinstance(profile, str) else profile
    plant = Plant(prof, room=18.0)
    sensor = RoomSensor()
    ctrl = controller.HeatingController(controller_config(controller, prof, design_flow(prof)))
    model = model if model is not None else planner.HeatUpModel()
    tracker = planner.WarmUpTracker()
    t, last, enabled, setpoint = 0.0, -1e9, False, prof.boiler.min_flow
    latch = None
    gas = deficit = 0.0
    reached: dict[tuple[int, float], float] = {}
    periods_seen = set()
    while t < days * 86400:
        hour = (t / 3600) % 24
        day = int(t // 86400)
        out = outdoor_profile(t / 3600, mean_out, 3.0)
        current = [p for p in periods if p[0] <= hour < p[1]]
        if t - last >= CONTROL_S:
            last = t
            measured = sensor.read(t, plant.s.air)
            if current:
                target = comfort
            else:
                upcoming = [p for p in periods if p[0] > hour]
                target = (upcoming or periods)[0][2]
                if upcoming:
                    event = upcoming[0][0]
                    lead_h = min(model.hours_needed(comfort - measured, round(out, 1), 1.0) + margin_min / 60,
                                 max_lead_min / 60)
                    if event - hour <= lead_h or latch == (day, event):
                        latch, target = (day, event), comfort
            plant.trv_target = target
            res = ctrl.step(controller.ControlInput(
                now=t, enabled=True, target=target, room_temp=measured, outdoor_temp=round(out, 1),
                flow_temp=round(plant.s.hx, 1), dhw_active=plant.s.dhw, flame=plant.s.burner,
                min_flow_temp=prof.boiler.min_flow, max_flow_temp=prof.boiler.max_flow,
            ))
            enabled, setpoint = res.heating_enabled, res.flow_setpoint
            episode = tracker.update(t, measured, target, round(out, 1), res.heat_demand)
            if episode is not None:
                model.record(episode[0], episode[1], tracker.last_gap, tracker.last_hours)
        plant.step(t, out, enabled, setpoint)
        if day >= learn_days:
            p = plant.s.power
            if p > 0 and not plant.s.dhw:
                gas += p / efficiency(plant.return_temp, p / prof.boiler.p_max) * DT / 3600
            for start, end, _ in periods:
                if start <= hour < end:
                    periods_seen.add((day, start))
                key = (day, start)
                if key not in reached and plant.s.air >= comfort - 0.2 and start - 3.5 <= hour < end:
                    reached[key] = hour - start
            if current and plant.s.air < comfort - 0.2:
                deficit += (comfort - 0.2 - plant.s.air) * DT / 3600
        t += DT
    n_days = days - learn_days
    offsets = list(reached.values())
    return {
        "periods": len(periods_seen),
        "reached": len(offsets),
        "early_min": round(sum(max(-o, 0.0) for o in offsets) * 60 / max(len(offsets), 1), 1),
        "deficit": round(deficit / n_days, 3),
        "gas_kwh_per_day": round(gas / n_days, 1),
        "gap_exponent": round(getattr(model, "exponent", 1.0), 2),
    }


def learned_curve(res: dict, outdoor: float, target: float = TARGET) -> float:
    params = controller.LearnedParams(gain=res["learned_gain"], offset=res["learned_offset"])
    return controller.curve_flow(target, outdoor, params, res["exponent"])


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


_KEYS = ("room_rms", "room_min", "room_max", "ch_starts_per_hour", "gas_kwh_per_day", "avg_return_when_firing",
         "setpoint_writes_per_day", "low_load_raise", "low_load_threshold", "low_load_run_overshoot", "recovery_min", "morning_overshoot")


def _show(label: str, res: dict) -> None:
    print(f"  {label:<10}", {k: res[k] for k in _KEYS if k in res})


if __name__ == "__main__":
    old = _load(pathlib.Path(sys.argv[1]), "controller_old") if len(sys.argv) > 1 else None
    for prof in PROFILES.values():
        print(f"== {prof.name}: {prof.note} (design flow {design_flow(prof)} °C at {prof.design_outdoor} °C)")
        for mean in (12.0, 5.0, 0.0):
            print(f" outdoor mean {mean} °C, night set-back 17 °C")
            if old is not None:
                _show("old", run("controller", mean, profile=prof, module=old, setback=True))
            else:
                _show("fixed", run("fixed", mean, profile=prof, setback=True))
            _show("new" if old else "controller", run("controller", mean, profile=prof, setback=True))
