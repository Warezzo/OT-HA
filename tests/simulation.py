"""Closed-loop simulation: house + radiators + modulating boiler + controller.

Run:  python tests/simulation.py

The boiler model mimics a Riello Residence HM 25 KIS: 2.5-20 kW in heating,
flow-temperature PI modulation, burner off at setpoint + 5 °C, on again at
setpoint - 5 °C, 3 minutes anti-cycle wait, heating power ramp after start.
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

DT = 10.0  # simulation step, seconds
MCP = 0.2 * 4.186  # water flow 12 l/min -> kW/K


@dataclass
class House:
    ua: float = 0.22  # kW/K  (4.4 kW at 0 °C outdoor)
    c_house: float = 4.0  # kWh/K
    rad_qn: float = 6.0  # kW at ΔT 50 K (2.5 kW at ~45 °C mean, as in Carlo's log)
    c_water: float = 0.12  # kWh/K
    room: float = 20.0
    water: float = 35.0

    def step(self, outdoor: float, boiler_kw: float, pump: bool, dt: float) -> float:
        delta = max(self.water - self.room, 0.0)
        q_rad = self.rad_qn * (delta / 50.0) ** 1.3
        if not pump:
            q_rad *= 0.35  # no circulation: radiators keep emitting a little
        self.water += (boiler_kw - q_rad) * dt / 3600.0 / self.c_water
        self.room += (q_rad - self.ua * (self.room - outdoor)) * dt / 3600.0 / self.c_house
        return q_rad


@dataclass
class Boiler:
    p_min: float = 2.5
    p_max: float = 20.0
    hyst_off: float = 5.0
    hyst_on: float = 5.0
    anti_cycle_s: float = 180.0
    burner: bool = False
    power: float = 0.0
    off_since: float = -1e9
    on_since: float = 0.0
    starts: int = 0
    burner_seconds: float = 0.0

    def step(self, now: float, enabled: bool, setpoint: float, water: float, dt: float) -> float:
        flow = water + (self.power / (2 * MCP) if self.burner else 0.0)
        if not enabled:
            if self.burner:
                self.burner = False
                self.off_since = now
            self.power = 0.0
            return flow
        if self.burner and flow >= setpoint + self.hyst_off:
            self.burner = False
            self.off_since = now
        elif (
            not self.burner
            and flow <= setpoint - self.hyst_on
            and now - self.off_since >= self.anti_cycle_s
        ) or (not self.burner and self.starts == 0 and flow < setpoint):
            self.burner = True
            self.on_since = now
            self.starts += 1
        if self.burner:
            minutes_on = (now - self.on_since) / 60
            ramp = min(1.0, 0.6 + 0.1 * math.floor(minutes_on / 15))
            cap = self.p_min + (self.p_max - self.p_min) * ramp
            self.power = min(max(self.p_min + 2.0 * (setpoint - flow), self.p_min), cap)
            self.burner_seconds += dt
        else:
            self.power = 0.0
        return flow


def efficiency(return_temp: float, load_ratio: float) -> float:
    """Rough condensing efficiency on Hi (from the manual's 106-109% band)."""
    cond = min(max((55.0 - return_temp) / 25.0, 0.0), 1.0)
    return 0.96 + 0.13 * cond - 0.02 * load_ratio


def outdoor_profile(t_hours: float, mean: float, amp: float) -> float:
    return mean + amp * math.sin((t_hours - 9.0) / 24.0 * 2 * math.pi)


def setback_target(t: float) -> float:
    """20 °C by day, 17 °C from 23:00 to 06:00."""
    hour = (t / 3600) % 24
    return 17.0 if (hour >= 23 or hour < 6) else 20.0


def run(mode: str, mean_out: float, amp: float = 3.0, days: float = 5.0,
        design_flow: float = 55.0, verbose: bool = False, module=None, setback: bool = False,
        **overrides) -> dict:
    mod = module or controller
    house = House()
    boiler = Boiler()
    target = 20.0
    cfg = mod.ControllerConfig(design_flow_temp=design_flow, **overrides)
    ctrl = mod.HeatingController(cfg)
    recover_minutes: list[float] = []
    overshoots: list[float] = []
    recovering_since = None
    day_peak = None
    thermo_on = False
    enabled, setpoint = False, 40.0
    t = 0.0
    errors, ret_w, gas, heat = [], 0.0, 0.0, 0.0
    starts_before = 0
    end = days * 86400
    warmup = 86400  # ignore the first day in the statistics
    last_ctrl = -1e9
    modes: dict[str, float] = {}
    while t < end:
        out = outdoor_profile(t / 3600, mean_out, amp)
        if setback:
            new_target = setback_target(t)
            if new_target > target:
                recovering_since, day_peak = t, None
            target = new_target
            if t >= warmup and target == 20.0:
                if recovering_since is not None and house.room >= target - 0.2:
                    recover_minutes.append((t - recovering_since) / 60)
                    recovering_since = None
                    day_peak = house.room
                elif day_peak is not None and (t / 3600) % 24 < 12:
                    day_peak = max(day_peak, house.room)
                elif day_peak is not None:
                    overshoots.append(day_peak - target)
                    day_peak = None
        if mode == "controller" and t - last_ctrl >= 30:
            last_ctrl = t
            res = ctrl.step(mod.ControlInput(
                now=t, enabled=True, target=target, room_temp=round(house.room, 1),
                outdoor_temp=round(out, 1), flow_temp=None, min_flow_temp=40.0, max_flow_temp=80.0,
                flame=boiler.burner,
            ))
            enabled, setpoint = res.heating_enabled, res.flow_setpoint
            if t >= warmup:
                modes[res.mode] = modes.get(res.mode, 0) + 30
        elif mode == "fixed43":
            # what Carlo has today: fixed 43 °C flow, room on/off ±0.3
            if house.room <= target - 0.3:
                thermo_on = True
            elif house.room >= target + 0.3:
                thermo_on = False
            enabled, setpoint = thermo_on, 43.0
        boiler.step(t, enabled, setpoint, house.water, DT)
        q_boiler = boiler.power
        house.step(out, q_boiler, enabled, DT)
        if t >= warmup:
            if t - warmup < DT:
                starts_before = boiler.starts
            if not setback or target == 20.0:
                errors.append(house.room - target)
            ret = house.water - (q_boiler / (2 * MCP))
            if q_boiler > 0:
                eff = efficiency(ret, q_boiler / boiler.p_max)
                gas += q_boiler / eff * DT / 3600
                heat += q_boiler * DT / 3600
                ret_w += ret * q_boiler * DT / 3600
        t += DT
    hours = (end - warmup) / 3600
    rms = math.sqrt(sum(e * e for e in errors) / len(errors))
    res = {
        "mode": mode,
        "outdoor_mean": mean_out,
        "room_rms": round(rms, 2),
        "room_min": round(min(errors) + 20.0, 2),
        "room_max": round(max(errors) + 20.0, 2),
        "starts_per_hour": round((boiler.starts - starts_before) / hours, 2),
        "avg_return_when_firing": round(ret_w / heat, 1) if heat else None,
        "gas_kwh_per_day": round(gas / (hours / 24), 1),
        "heat_kwh_per_day": round(heat / (hours / 24), 1),
        "learned_gain": round(ctrl.params.gain, 2) if mode == "controller" else None,
        "learned_offset": round(ctrl.params.offset, 2) if mode == "controller" else None,
        "low_load_raise": ctrl.params.low_load_raise if mode == "controller" else None,
        "burner_h_per_day": round(boiler.burner_seconds / 3600 / days, 1),
        "modes_h": {str(k): round(v / 3600, 1) for k, v in modes.items()} if modes else None,
    }
    if setback:
        res["recovery_min"] = [round(x) for x in recover_minutes]
        res["morning_overshoot"] = [round(x, 2) for x in overshoots]
    return res


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


if __name__ == "__main__" and len(sys.argv) > 1:
    old = _load(pathlib.Path(sys.argv[1]), "controller_old")
    for mean in (13.0, 8.0, 2.0):
        for label, module in (("old", old), ("new", controller)):
            r = run("controller", mean, module=module, setback=True)
            r["mode"] = label
            print(r)
    raise SystemExit

if __name__ == "__main__":
    for mean in (13.0, 8.0, 2.0):
        for m in ("fixed43", "controller"):
            print(run(m, mean))
    print("-- learning from a wrong design point (65 °C instead of ~55 °C), 20 days at 8 °C")
    print(run("controller", 8.0, days=20, design_flow=65.0))
