# Architecture

```
custom_components/otgateway_thermostat/
├── __init__.py       setup / unload
├── config_flow.py    initial setup + options menu (control, temperatures, schedule, presence)
├── const.py          option keys and defaults
├── hub.py            MQTT link to OTGateway (state, settings, sensors, commands)
├── planner.py        room target: schedule, pre-heat, override, presence, arrival   (no HA imports)
├── controller.py     flow temperature and on/off decisions                          (no HA imports)
├── thermostat.py     runtime: reads HA entities, runs planner + controller, persists learning
├── climate.py        thermostat entity (heat / auto / off, presets)
├── sensor.py         diagnostic sensors
├── button.py         reset learning
└── diagnostics.py    diagnostics download
```

`planner.py` and `controller.py` are pure Python. Every behaviour below is covered by `tests/test_planner.py`, `tests/test_controller.py` and the closed-loop `tests/test_closed_loop.py`, which runs `tests/simulation.py` on seven house and boiler profiles.

## Control step

Every 30 s, and on any change of the room, outdoor, schedule or person entities:

```
planner.resolve()  ->  room target + reason
controller.step()  ->  heating enabled + flow setpoint
hub.async_apply()  ->  PREFIX/settings/set {"heating": {"enabled": .., "target": ..}}
```

A value that is not a finite number (`nan`, `inf`) counts as missing. If a step fails three times in a row, the gateway is left heating on the plain curve until a step works again.

**Start.** The first command waits for the room sensor, and in auto mode for the schedule, for at most 5 minutes; then control starts without them. The last room reading is stored and used after a restart while it is at most 90 minutes old. So is the last outdoor reading, for at most 3 hours: the curve uses it until the sensor is back (instead of assuming the design outdoor temperature + 10 °C), without learning from it. Saving the options reloads the integration without any command in between. On an orderly stop the step in progress ends first, then the plain curve value is sent and no other step follows.

## Planner

### Priority

`off` > `override` > `away` > `arriving` > `schedule_comfort` / `schedule_eco` > `preheat` > `manual`.

An override set while somebody was home is dropped once the house has been empty for `away_delay`. An override set while away is honoured, so changing the temperature from the phone on the way back works.

The planner first works out what would apply if somebody were home (the *home target*). Presence can then replace it with the away temperature.

### Optimum start

```
gap          = comfort − room
hours_needed = (gap / heat_up_rate(outdoor)) · (gap / 2 °C)^(exponent − 1)
lead         = min(hours_needed + margin, max_lead)
preheat when now ≥ next_event − lead
```

Once started, pre-heat holds until `next_event`, and past it until the Schedule helper switches on (at most 5 minutes), so a step in between never drops to eco. Recomputing the start from the current room temperature would otherwise move it past now as soon as the house warms faster than the model, and flip the target between comfort and eco.

`next_event` is the `next_event` attribute of the Schedule helper.

A schedule entity that is missing keeps its last state for 5 minutes. After that the eco temperature applies and a warning appears in Repairs.

The **heat-up rate** is learned from real episodes. Once a band has 3 episodes, episodes below half or above twice its value are treated as outliers and ignored (sun, a fireplace or open windows during the warm-up). Three outliers in a row on the same side mean the house really changed, or the first episodes were the odd ones: the band restarts from their mean, so it cannot lock on a wrong value.
- an episode starts when the target is at least 1 °C above the room and the room asks for heat (the off phases of low-load cycling count as asking);
- it ends at target − 0.2 °C, and its average °C/h is stored;
- the value is kept per outdoor-temperature band (< 5, 5–12, ≥ 12 °C) with an exponential average (α = 0.3);
- unknown bands fall back to the mean of the known ones, then to the configured default.

**Gap exponent.** A warm-up is not a straight line: the first degree comes from the air and the furniture, the next ones have to warm walls that cooled during the set-back. In the simulation at 0 °C outdoor the radiator house warmed 1.5 °C in 45 minutes but 4.7 °C in 150–180, the light house 1.3 °C in 20 minutes but 4.2 °C in 255, so one rate learned from a deep night set-back and a shallow day one starts the morning too late and the evening too early. The time is modelled as `gap^exponent`:
- the band rates are kept for a warm-up of 2 °C: each episode is converted with the current exponent before it enters the band average and the outlier test;
- the exponent is the least-squares slope of log(time) against log(gap) over the last 12 episodes, within each band (so the outdoor temperature does not leak into it), clamped to 1–2;
- it needs at least 4 episodes and gaps that really differ; otherwise it is 1, which is the plain `gap / rate`, so a schedule with warm-ups of one size behaves exactly as before.

With comfort at 06:30 after a night at 17 °C and at 17:00 after a day at 19 °C, at 0 °C outdoor, the radiator house now reaches every comfort period (13 of 16 before), the combi every morning (none before), and the light house stops warming 38 minutes early on average (11 now). Gas is unchanged (±0.6 %); in mild weather the gaps are too similar to fit and nothing changes.

### Free cooling (observation only)

How fast the house cools with the heating off, measured on nights and absences and shown as the **house time constant** sensor. Nothing uses it to control yet.

```
room falls at  k · (room − outdoor) °C/h        time constant = 1 / k hours
```

- an episode starts 1 h after the last heating (4 h underfloor: the emitters keep giving off heat), with the sun down (`sun.sun`), the room at least 5 °C above outdoor and both temperatures known;
- heating is "heating enabled" (the pump runs) or the burner on outside hot water;
- it ends when heating resumes, at sunrise, after 10 min without a step, or after 8 h; it counts if it lasted at least 2 h;
- k = least-squares slope of the room temperature over the episode / mean (room − outdoor); a room that does not cool gives the smallest k (300 h), not a rejected episode;
- per outdoor band, with the same outlier rules as the heat-up rate (an open window is an outlier once a band has 3 episodes).

It is an effective time constant: internal gains, the walls still warm from the day and, in a flat, the neighbours make it longer than the envelope alone. In the simulation the sensor (0.1 °C steps) gives the same value as the true air temperature within 10 %, and the value learned on earlier nights predicts the next night's cooling rate within 25 %. With a short eco setback in cold weather the room reaches eco in 1–2 h, so most episodes come from mild nights, long setbacks and absences.

### Presence and arrival

Each `person.*` is either home, away (`not_home` or any other zone) or unknown. Unknown counts as home: the house is empty only when everybody is known to be away.

An override keeps the time it was made across a restart (`override_created`), so one made at home stays dropped while the house is empty. An override restored from before 0.6 counts as made at home.

The away temperature applies when everybody is away for longer than `away_delay`.

For arrival, the distance from `zone.home` is computed from the person's GPS coordinates and kept over a 15-minute window. Then:

```
approach_speed = (first distance − last distance) / elapsed     (needs ≥ 3 min of data)
eta            = distance / approach_speed                       (only if speed ≥ min_speed and distance ≤ max_distance)
arriving       when eta ≤ hours_needed(home_target − room) + margin
```

A person who is stopped, slow, or moving away near home has no ETA, so a visit to neighbours or a pass-by never starts the heating.

### Override

In auto mode with a schedule, a temperature or preset change becomes an override. It lasts until the schedule's `next_event`, or for `override_hours`, or forever if that is 0. In heat mode, or in auto mode with presence only, the change simply becomes the new manual target.

## Controller

### Heating curve

```
flow = target + offset + gain · max(target − outdoor, 0)^(1/n)        n = 1.3 radiators, 1.1 underfloor
```

The initial `gain` passes through the design point (design outdoor temperature, design flow temperature at 20 °C).

### Prediction and correction

```
trend      = least-squares slope of the room temperature over 30 min (60 min underfloor), °C/h, clamped ±3
predicted  = room + clamp(trend · horizon, ±1 °C)
P          = kp · (target − predicted)
ramp       = max_boost · ramp(min(target − room, target − predicted); 0.1 → 0.6 °C)
boost      = ramp when it rises, at target, when blocked, or on a burner-limited boiler;
             otherwise max(ramp, min(previous − max_boost · dt / (4 · horizon),
                                     max_boost · clamp((target − outdoor) / (design room − design outdoor), 0, 1)))
I         += kp · error · dt / Ti        only if |error| < 1 °C, the trend is not already closing the gap,
                                         not blocked, no DHW, heat available, and the output is not saturated:
                                           upward:   curve + correction ≥ max flow, or correction = +max_correction,
                                                     or boost = max_boost
                                           downward: curve + correction ≤ lowest representable heat
                                                     (room temperature with low-load cycling, the floor without),
                                                     or correction = −max_correction
correction = clamp(P + I, ±max_correction)      20 °C; can be negative: flow below the curve
if boost > 0: correction = max(correction, boost)
requested  = first-order filter (5 min) of curve + correction    (reset on target change)
```

The boost rises at once but, below target, falls by at most max_boost over four prediction horizons (2 h with radiators). The ramp alone collapses from full to zero in a few minutes during a fast warm-up, because the predicted gap closes long before the air arrives: the setpoint then dropped below the water temperature, the boiler stopped, the still-cold walls pulled the air back and the ramp restarted at full (4–6 burner starts per warm-up in the simulation). The held tail is capped by the share of the design load, since in mild weather the walls need little extra. Burner-limited detection keeps using the ramp, so a held boost cannot hide a boiler that cycles by itself.

Overshoot block: when room ≥ target + 0.4, or room ≥ target and predicted ≥ target + 0.4. It is released at target + 0.1 once the prediction is back below target + 0.4.

### Self-tuning

Learning pauses while the actual outdoor temperature differs by more than 3 °C from its 3-hour attenuated value (6 h for underfloor). This avoids learning during weather transients, when the building is not in equilibrium with the outdoor temperature. A sudden 8 °C change pauses it for about 2.9 h (then 1 h to settle); a 5 °C change spread over 6 h does not pause it.

An outdoor entity that is unavailable or silent for 3 hours counts as unknown: the curve keeps the last known value and learning pauses (`no_outdoor`).

When the room has been stable for 60 min (|error| < 0.3 °C and |trend| < 0.15 °C/h) and the target has not changed for 4 h:

```
x       = (target − outdoor)^(1/n)
gain   += μ · I · x / (1 + x²)
offset += μ · I / (1 + x²)
I      -= Δgain · x + Δoffset        (output stays continuous)
```

**Averaged windows.** A room that cycles around the target (the curve set too high, so overshoot blocks alternate with heating; a light house; thermostatic valves) never passes that gate, although in the simulation the integral there converges to the curve error within about 1 °C. So the controller also collects windows of 2 h (`learning_window_min`), starting 4 h after a target change, paused during hot water and dropped when the outdoor temperature swings. At the end of a window it takes the same step with the window's mean I, x and outdoor, for the time of the window not already learned step by step (no double counting), if:
- the mean error is within 0.3 °C and the room moved less than 0.3 °C from start to end;
- low load ran for at most 25 % of the window (`learning_max_low_load_share`): the low-load duty law absorbs part of the curve error into I, so I is biased there;
- the boiler was never burner-limited in the window (runs start when the room asks, the curve error cannot be seen).

A cheaper signal, the equivalent flow from the measured or commanded flow, was tried and rejected: it misses the heat the water gives off after the burner stops and was 3–14 °C low in the simulation.

Sun is a known bias: on a sunny day a window can pass with I pushed down by solar gains. In the simulation with twice the solar gain, the windows move the curve at most 0.6 °C lower than the step path alone (radiators at 3 °C: −2.2 → −2.8 °C), while correcting curves set 10 °C too high that the step path never touched.

### Learning state and confidence

Every step sets a learning state:
- `learning` when a learning step is taken;
- `learning_window` while the room is not stable step by step but the last 2-hour window was learned;
- otherwise the reason it is waiting: `disabled`, `heating_off`, `no_room_sensor`, `no_outdoor`, `boiler_unavailable`, `hot_water`, `room_not_stable`, `settling`, `after_target_change`, `outdoor_changing`.

The parameters also record the learned seconds, the outdoor min/max seen while learning and the time of the last learning step.

```
confidence = 100 · (0.5 · min(learned_h / 24, 1) + 0.3 · min(outdoor_span / 8, 1) + 0.2 · (1 − min(|I| / 2, 1)))
```

Each learning step moves the fraction μ = 0.002 of the integral into the curve. That is a time constant of about 4 hours of stable operation, so the curve follows the house within days and keeps adapting through the season. A 2-hour window moves 0.002 × 240 ≈ 48 % of its mean integral in one step; the 240 compounded steps of the stable path would move about 38 %. Slightly faster, still well below one, so stable.

### Low-load cycle correction

In low load the request becomes a duty cycle through the radiator law (`duty = ((request + low_load_bias − room) / (on_flow − room))^n`). That mapping has an error of its own (boiler overshoot above the on-phase setpoint, minimum times, self-cycling), which the integral absorbs. A 2-hour window with more than 25 % of low-load time, the room stable (mean error within 0.3 °C, no drift) and not burner-limited moves part of its mean integral into `low_load_bias` (k = learning_rate · 0.5 · seconds / 30) and takes the same amount out of the integral, so the request does not jump. Windows that are mostly modulating teach the curve as before. The curve is therefore never bent by the duty mapping.

A **positive** correction means that the house needs more than the curve gives, also when the boiler modulates. So it lives where the current regime uses it: in low load it is added to the duty, otherwise the integral carries it (`bias_in_integral`, part of the integral, within its limit). Low load is entered and left on the request that includes it, and the heat asked for is the same on both sides of the switch. While the boiler modulates the curve learns the whole integral, correction included; the next low-load windows then lower the correction. Without this the flow would drop back to the bare curve on a colder day. A **negative** correction stays in the duty only: it describes cycles that deliver more than the duty law expects, which says nothing about modulation.

### Modulating or low load

Heat is *available* unless the gateway is offline, the boiler is not connected or it reports a fault. While it is not, the integral, the learning and the warm-up measurement wait.

The maximum flow in the options is a hard limit: a higher minimum reported by the boiler is cut to it, with a warning in Repairs. Only the minimum in the gateway's own settings can push a command above it, because the firmware resets a target outside its limits to 40 °C.

The floor is the boiler minimum flow plus the learned `low_load_raise`. The boiler minimum is the option if set (never below the gateway's own minimum, to which every command is clamped), otherwise OpenTherm ID 49, whatever its value (it may be below 40 °C). While ID 49 reads 0 (for example after a gateway reboot), the last known value (persisted) or 40 °C is used, never the lower gateway setting.

Low load is used below the **threshold** = minimum + max(`low_load_threshold`, `low_load_raise`), and left at threshold + 2 °C.

- **requested ≥ threshold + 2 °C**: modulating. The setpoint is the requested flow, clamped between the floor and the maximum.
- **requested < threshold**: low load, in one of two ways.

**Classic** (`low_load_threshold` = 0): time-proportional cycles at the floor.

```
duty    = ((requested − room) / (floor − room))^n      radiator emission ∝ ΔT^n
on      = max(min_on, duty · period)
off     = on · (1 − duty) / duty                       if below min_off: off = min_off, on stretched to keep the duty
```

Phase timers start when the boiler actually switches, so minimum times never shorten a phase. If the burner stops by itself during the on phase, that run was the on phase: heating is switched off and the off phase is planned from the actual run.

**Burner-limited** (`low_load_threshold` > 0, the boiler has been seen cycling by itself while modulating):

```
run flow = max(floor, requested + 2) + low_load_run_overshoot      latched for the run
```

Each on phase is one burner run: it ends when the burner stops by itself (or after a cycle period). The water then keeps heating the house far longer than the duty model expects, so the next run starts when the room asks for it: room ≤ target and predicted error > 0.05 °C, or room more than 0.15 °C below target, after at least `min_off`, never during hot water, and anyway after `max_off` unless the room is more than 0.1 °C above target.

The overshoot block (room ≥ target + 0.4, or predicted) does not leave low load: it is part of the off phase.

Adaptation, learned from the flame:
- **threshold**: three stops of the burner in 60 minutes while modulating raise it to just above the current request (cap 30 °C). A stop counts only if the flow was at the setpoint (minus 1 °C) when it stopped, outside a warm-up boost, more than 3 minutes after a target change and without a boiler fault. It is lowered by 1 °C after 6 hours of modulating near it without stops, or after 6 clean low-load phases;
- **run flow**: the cycles that end with the burner stopping (or a block) are judged three at a time. A mean room peak above target + 0.3 °C lowers it, a mean cycle shorter than the cycle period (45 min) raises it, longer than two periods lowers it. In burner-limited mode the run overshoot moves in proportion (cap 20 °C); in classic mode the floor moves by 1 °C (cap 15 °C);
- **clean phases**: an on phase with at least 5 minutes of flame and no stop. After 6 in a row the threshold (if any), otherwise the floor, is lowered by 1 °C;
- flame stops during hot water, and in the 10 minutes after it, are ignored (the burner waits for the hot primary circuit to cool down); a stop counts only after the burner has relit for heating.

### Writes to the gateway

Every accepted `settings/set` is written to the gateway flash, so:
- the setpoint is an integer and changes at most every 5 min;
- a change of 3 °C or more goes out immediately, but only within 3 min of a target change;
- duplicates are not sent;
- while heating stays disabled the setpoint is not sent again (the boiler ignores it): the new one goes out with the next enable;
- values the gateway reports back differently are re-sent at most every 2 min.

In the simulation, with a battery room sensor that reports in 0.2 °C steps, this gives from about 10 to 210 writes per day (0.5–9 per hour) depending on the house and the weather.

## Gateway (MQTT)

| Topic | Use |
|---|---|
| `PREFIX/status` | `online` / `offline`. When the gateway comes back online the commands are re-sent |
| `PREFIX/state` | Boiler data: flame, temperatures, min/max flow (ID 48/49), power, fault |
| `PREFIX/settings` | Gateway settings, used to check that our commands were applied and that equitherm and PID are off (if not, the next command also disables them) |
| `PREFIX/settings/set` | Commands. The target is clamped to the gateway's own min/max, otherwise the firmware resets it to 40 °C |
| `PREFIX/sensors/NAME` | Modulation level and other configured sensors |

## Persistence

`.storage/otgateway_thermostat.ENTRY_ID` holds:
- the learned curve with its statistics;
- the low-load floor raise, threshold and run overshoot;
- the integral, and how much of it is the cycle correction;
- the heat-up model;
- the free-cooling model;
- the last room and outdoor readings and their times (saved along with the rest, they do not cause a write by themselves);
- since when the house has been empty (presence), so a restart or reload does not start the away delay over.

It is saved at most every 10 minutes, on shutdown and before every backup (`backup.py`, Home Assistant's pre-backup hook), included in backups, and deleted when the integration is removed. A stored empty-since time is used only if the house is still empty at the first presence reading after start.

The climate entity restores the mode, the manual target and an active override.
