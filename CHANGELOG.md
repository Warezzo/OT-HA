# Changelog

## 0.7.6 – No more hot start after a Home Assistant restart

### Fixed
- **For some minutes after a restart of Home Assistant the setpoint could go up to the maximum flow, also in mild weather.** The thermostat sent its first command before the outdoor sensor was back, and assumed an outdoor temperature 10 °C above the design one (8 °C with -2 °C). The minimum time between two setpoints then kept that value for 5 minutes. Now the last outdoor reading is saved and used after a restart until the sensor is back, if it is at most 3 hours old, as already done for the room. Nothing is learned from it.

### Notes
- Version 0.7.5 did not save the outdoor reading: the fix works from the second restart, not from the one that installs the update.
- Saved options and learned data do not change.

## 0.7.5 – The gateway room temperature is left to the OTGateway automation

### Changed
- **The thermostat no longer writes the "Indoor temp" sensor of OTGateway**, as 0.7.4 did. OTGateway has its own automation for that ("Report temp to OpenTherm Gateway"), and one writer is enough. **Keep that automation enabled**: without it the sensor goes back to 0 °C at every power cut, and the gateway frost protection may light the burner for a few seconds every 10 minutes while heating is off.

### Added
- **A warning in Settings → Repairs when nobody updates that sensor**: after 2 minutes at 0 °C, before the first burner start, or after a day at the same value.

### Notes
- The other changes of 0.7.4 stay: the gateway frost protection may heat a freezing house, and a warning appears when the gateway keeps switching heating on by itself.
- Saved options and learned data do not change.

## 0.7.4 – No more short burner starts with heating off

### Fixed
- **The burner could light for a few seconds every 10 minutes with no heating or hot water asked for, typically after a power cut.** A manual "Indoor temp" sensor on OTGateway reads 0 °C until somebody sends a value, and it forgets the value at every power cut. With heating off, the gateway frost protection took 0 °C for a freezing house and switched heating on after 10 minutes; the thermostat switched it off within 30 seconds, and so on, all night. The thermostat now sends the room temperature to that sensor and keeps it up to date, when it reads 0 °C or when it has not moved for 3 hours (a number typed once and forgotten, which would also hide a real frost from the gateway). A value that an automation keeps up to date is left alone, and nothing is written to the gateway settings or its flash.
- **With the thermostat off in a freezing house, the gateway frost protection was switched off again within 30 seconds.** Now it may heat until the room is 1 °C above the frost limit of the gateway (5 °C by default).

### Added
- **A warning in Settings → Repairs** when the gateway keeps switching heating on by itself while the thermostat keeps it off (for example, a sensor with another name that reads 0 °C).
- **A permanent check before every release** (`tests/test_idle_burner.py`): the thermostat runs for hours against a simulated gateway with the real frost protection, power cuts, a drifting room and a room sensor that drops out. A single burner start with no heating asked for blocks the release.

### Notes
- Saved options and learned data do not change.

## 0.7.3 – No more deprecation warnings

### Fixed
- **Three warnings in the log since Home Assistant 2026.11** (`OTGClimate provides the deprecated _attr_temperature_unit`, `current_temperature`, `target_temperature`). Home Assistant renamed these fields of climate entities and stops reading the old names in 2027.11. The thermostat now provides the new names, and keeps the old ones for Home Assistant versions before 2026.11.

### Notes
- Nothing else changes: same temperatures, same control, same options and learned data.

## 0.7.2 – The cycle correction also counts on colder days

### Fixed
- **The flow could stay at the boiler minimum when the weather turned colder.** 0.7.1 used the learned cycle correction (`low_load_bias`) only for the length of the on/off cycles. When it was positive (the curve gives less than the house needs) and the boiler had to modulate, the correction was missing from the requested flow, and the room could stay a few tenths of a degree below the target until the room correction had grown again. It also delayed the learning of the curve. Now a positive correction moves into the room correction when the boiler starts to modulate, and back into the cycles when it stops: the heat asked for does not change at the switch, and the curve learns it on colder days. A negative correction works as in 0.7.1.
- **The warning about the room correction near its limit always said to raise the design water temperature.** It now says to raise or to lower it, depending on the side, and that a new value is used only after resetting the learned curve.
- Without the room sensor, the flow keeps a positive cycle correction.

### Notes
- No option changes and nothing learned is lost with the update.

## 0.7.1 – Learning in mild weather

### Added
- **Learning during low-load cycles.** In a mild climate (for example the Rome coast, where 0 °C is rare) the heating works almost always with on/off cycles below the boiler minimum. Those windows were excluded from learning, so the curve never learned and the room correction (integral) could sit at its limit for weeks. Now a stable 2-hour window spent mostly in low load teaches a **cycle correction** (`low_load_bias`, °C added to the request before it becomes a duty cycle). The integral moves into it, so the request stays continuous and the integral regains its margin. The curve is not bent by low load: it keeps the shape for continuous modulation and is learned, as before, when the boiler modulates (colder days).
- **Why it is (not) learning.** The learning report, the *Learning status* page and the *Curve learning* sensor attributes show the recent share of heating time in each learning state (decaying, half-life 3 days), the cycle correction and how long it has learned. A warning appears when the room correction is close to its limit.
- New learning state `learning_low_load`.

### Notes
- In the closed-loop simulation (radiators, 2.5–20 kW combi, 40 °C minimum, 50 °C maximum, outdoor 11 ± 4 °C) the integral that stayed at −11 °C now stays within ±1 °C, with the same comfort, burner starts and gas. All existing closed-loop tests pass unchanged.

### Changed
- **The setup is written for people who are not heating engineers.** The two pages use plain names (for example "Water temperature on the coldest days" instead of "Flow temperature at design conditions"), say which values to keep when in doubt, and point to the exact field of the OTGateway web page for the prefix. Every field has a **❓** that opens a longer explanation with typical values. The same fields in the options (Boiler and control) have the same texts. No value or behaviour changes.

## 0.7.0 – Hard flow limit, safer start, underfloor defaults

### Added
- **Defaults for underfloor heating.** New underfloor installations start from a 35 °C design flow, a 45 °C maximum and a 5 °C warm-up boost, instead of the radiator values (55, 65 and 20 °C). The setup asks for the emitters first and then proposes the curve and the maximum flow that fit them; changing the emitters in the options proposes the new values once before saving. Existing installations keep the values they run with.
- **Warnings in Settings → Repairs** when the schedule entity has been missing for more than 5 minutes, and when the boiler minimum is above the maximum flow set in the options.
- Learning state `boiler_unavailable`.
- Temperatures in °F or K are converted.

### Changed
- **The maximum flow in the options is a hard limit.** A minimum reported by the boiler (OpenTherm ID 49) above that maximum used to win: with a maximum of 45 °C and a reported minimum of 75 °C the command was 75 °C. The maximum now wins. The minimum in OTGateway's own settings still applies to every command, because the firmware resets a target outside its limits to 40 °C.
- **The warm-up boost no longer limits the room correction.** The proportional and integral correction was also cut to the maximum boost: with 0 the room temperature had no effect, and with 5 °C a curve set 12 °C too low could not be corrected (in the simulation the radiator house stayed 1 °C cold; now it is within 0.2 °C). The correction has its own ±20 °C limit. Nothing changes with the default boost of 20 °C, and very little with 10 °C.
- **Without its schedule, auto mode holds the eco temperature.** It used the last manual temperature, whatever it was. A schedule that disappears for less than 5 minutes keeps its last state.
- **Diagnostics leave out people and credentials**: persons, presence, distance and arrival time, and anything in the gateway data that looks like a user, password, key or network address.
- The gateway regulators are disabled in the same message as the first command, instead of one before it. Gateway messages update only the entities that depend on them.

### Fixed
- **One value that is not a number stopped the control.** A sensor or gateway value of `nan` or `inf` was taken as a temperature: an outdoor `nan` made every following step fail until a reload, and could be saved with the learned curve. These values now count as missing, and damaged stored parameters are ignored.
- **A control step that keeps failing no longer leaves the boiler on its last command.** After three failures in a row the gateway is left heating on the plain curve, as at shutdown.
- **A restart with the room sensor not ready could light the boiler.** With no room reading the controller started on the curve alone, also in the eco period with the room warm. The last reading is now kept across a restart (up to 90 minutes old), and without one the first command waits up to 5 minutes for the room sensor and the schedule.
- **Saving the options lit the boiler for a moment.** The reload sent the shutdown command (heating on the curve) before the new instance took over.
- **MQTT not ready at start needed a manual reload.** Home Assistant now retries by itself.
- A control step running while Home Assistant stops could overwrite the shutdown command.
- A burner slow to relight after a pause decided by the controller could count as a boiler that stops by itself.
- The integral, the learning and the warm-up measurement now wait while the boiler is in fault or not connected.
- The preset stayed selected after a change of mode had dropped it.
- An MQTT prefix with the wildcards `+` or `#` is refused at setup.

### Internal
- GitHub Actions pinned to commits, with monthly updates proposed by Dependabot.
- Unused code removed, and the control step split into smaller parts with identical results.

## 0.6.1 – Room sensor dropouts no longer light the boiler

### Fixed
- **A room sensor that drops out for a few minutes no longer lights the boiler.** A wireless sensor (BTHome, Zigbee) that turned `unavailable` even for one minute switched the controller to the curve-only fallback at once, and on the curve alone it heated whenever the curve asked for more than target + 2 °C: in real history the boiler started for 1-5 minutes in the eco period with the room 3 °C above target, a few times a week. The last reading is now kept until it is 90 minutes old, the same limit as a sensor that stops reporting; only then does the curve-only fallback start.

## 0.6.0 – Burner-limited low load, warm-up without relapse, deeper set-backs on time

### Added
- **House time constant (observation only).** Nights and absences with the heating off now teach how fast the house cools: from 1 hour after the last heating (4 hours underfloor), with the sun down and the room at least 5 °C above outdoor, each stretch of at least 2 hours gives the cooling coefficient, kept per outdoor band like the heat-up rate. A new diagnostic sensor shows the time constant in hours, with the current cooling rate, the value per band and the last episode as attributes; the learning page shows it too. Nothing uses it to control yet: it is the base for an optional optimum stop once it has been checked on real houses. In the simulation it matches the true air temperature within 10 % and predicts the next night's cooling within 25 %. Reset together with the heat-up rate.
- **Boilers whose minimum power is far above the load.** Such a boiler cycles by itself even while modulating above its minimum flow (in the simulation, 3–5 starts per hour). When it stops by itself three times in an hour while modulating, stopping hot (flow at the setpoint, not a lockout), outside a warm-up and without a fault, the controller raises the **low-load threshold** just above the current request, so low load takes over. In this *burner-limited* low load each on phase is one burner run, hotter than the request, and the next run starts when the room asks for it (at or below target and falling), not on a timer, because the hot water keeps heating the house long after the burner stops. The run overshoot follows the cycles: higher while starts are closer than the cycle period, lower when a run warms the room more than 0.3 °C. In the simulation this takes the 7 kW, 30-litre case at 5 °C from 3.6 to about 1.4 starts per hour with the room within ±0.5 °C. The threshold comes down after 6 hours of modulating near it without stops, or after 6 clean low-load phases.
- **The curve also learns when the room is never stable.** A room that cycles around the target (a curve set too high, so overshoot blocks alternate with heating; a light house; thermostatic valves) never stays within 0.3 °C and 0.15 °C/h for an hour, so the curve did not learn at all. The integral there still holds the curve error, so the controller now also learns from 2-hour windows: the window's mean integral is moved into the curve at the same rate as the stable path, when the mean error is within 0.3 °C, the room did not drift, low load ran for at most 25 % of the window and the boiler was not burner-limited. In the simulation a curve 10 °C too high is now corrected within 1–2 °C in 12 days on the old house, the house with thermostatic valves and the timber house (before: not at all); with twice the solar gain the windows move the curve at most 0.6 °C lower than before.
- **Reset the boiler adaptation** in the learning options: forgets the low-load floor, threshold and run overshoot (for example after replacing the boiler). It is an action, not a stored option.
- Learning state `learning_window`: the room is not stable step by step, but the last 2-hour window was learned.
- `low_load_threshold` and `low_load_run_overshoot` in the learning report and the diagnostics; `low_load_threshold` as a climate attribute.

### Changed
- **Optimum start knows that a deep set-back takes more than proportionally longer.** One heat-up rate served every warm-up, but the first degree comes from the air and the next ones have to warm cooled walls: in the simulation at 0 °C the radiator house warmed 1.5 °C in 45 minutes but 4.7 °C in 150–180, so with a deep night set-back and a shallow day one the morning started too late and the evening too early. The heat-up time now grows as gap^exponent, with the exponent (1–2) learned from the last 12 warm-ups when their sizes differ; with warm-ups of one size it stays 1 and nothing changes. With a 17 °C night and a 19 °C afternoon at 0 °C outdoor, every comfort period is now reached on time (radiators 13 of 16 before, combi 8 of 16), the light house no longer warms 38 minutes early, and gas is the same. The exponent is shown as `heat_up_gap_exponent` in the learning report; the heat-up rate sensor is now the rate for a 2 °C warm-up.
- **The adaptive floor no longer ratchets.** It used to rise by 1 °C at every stop of the burner, also while modulating; on a boiler that cycles at any flow it climbed to +13 °C and overheated the room. It now follows the length of the cycles that end with the burner stopping and the room peak they cause, and is capped at 15 °C. Stores from 0.5.x keep their floor (clamped) and start without a threshold.
- **A stop of the burner ends the low-load on phase.** Keeping heating enabled only restarted the burner after its anti-cycling time. The off phase is planned from the actual run.
- **The overshoot block keeps low load.** The block is now part of the off phase instead of resetting the cycle.
- An on phase counts as clean (towards lowering the floor) only with at least 5 minutes of flame without a stop.

### Fixed
- **The warm-up boost relapsed after landing.** The boost followed the predicted gap, which closes long before the air reaches target during a fast warm-up: in a few minutes it fell from +20 °C to zero, the setpoint dropped below the water temperature and the boiler stopped while the walls were still cold, so the air fell back by 0.5–1 °C and the boost restarted at full. In the simulation that meant 4–6 burner starts per warm-up on radiators, returns at 58–60 °C and the air oscillating for hours. The boost now still rises at once, but below target it falls by at most its maximum over four prediction horizons (2 h with radiators, 6 h underfloor), never above the share of the design load (less in mild weather), and it is released at once at target or when heating is blocked. It is not held on a burner-limited boiler, whose detection keeps using the plain ramp. In the simulation: warm-up starts on radiators and combi boilers from 4–6 to 0–2, a morning set-back reached in 43–45 min instead of 77–89 (underfloor 112 instead of 218), gas unchanged within 1 %. A deadline-sized (gentler) boost was evaluated and rejected: it saves no gas (a later, faster start uses less), and gentler warm-ups would teach a slower heat-up rate, so pre-heat would start ever earlier.
- **One person away and one unknown emptied the house at once.** With a phone offline (person unavailable) and the other people away, the away temperature applied immediately, without the away delay. Unknown now counts as home in this case too.
- **A restart could heat the empty house to an old override.** The override's creation time was set to the restart time, so an override made at home (and dropped when the house emptied) came back as if made while away. The time is now kept in the climate state; overrides restored from older versions count as made at home.
- **Low-load duty saturated around 80 %.** When the off phase was stretched to the minimum off time, the on phase was not stretched with it, so just below the floor the delivered heat was up to ~15 % short of what was planned (0.95 asked, 0.81 delivered). The on phase is now lengthened in proportion, and above about two cycle periods the boiler simply stays on.
- **Entering low load with the burner on forced an off phase.** The running burner is now the on phase, counted from when heating was switched on.
- **The heat-up rate could lock on a wrong value.** Outliers were judged against a band as soon as the model had two episodes in any band, so a band's first odd episode (a sunny morning) made every later normal one look like an outlier, forever. A band now judges outliers only once it has 3 episodes of its own, and 3 outliers in a row on the same side restart it from their mean. The price: three sunny warm-ups in a row (a sunny spring week) restart a band at the sunny rate, so pre-heat starts late until three normal warm-ups bring it back. Stores from 0.5.x keep their rates.
- **A target change in the middle of a low-load cycle skewed the run adaptation.** The room peak and length of a cycle started under another target are now dropped.
- **Hot water lengthened the heating pause in low load.** A draw shorter than the 30-second control step (washing hands) could fall between two steps: the burner pausing after it then looked like the boiler stopping by itself, so the low-load on phase ended and heating stayed off for at least the minimum off time (in modulation it counted towards raising the low-load threshold). Hot water seen in any gateway state since the last step now counts. A longer draw (a shower) used up the on-phase timer while the boiler heated the tap, not the house, and the full off phase still followed; the on phase now waits during hot water, and the off phase after a burner run is planned from the heating time only. The integral was already frozen during hot water and is unchanged.
- **The setpoint was rewritten to the gateway while heating was off.** During a low-load pause or an overshoot block the flow setpoint kept following the request, and every change was a `settings/set`, which OTGateway saves to flash, for a value the boiler ignores. The last setpoint is now kept while heating stays disabled and the new one goes out with the next enable, in the same write. In the simulation this removes 8–13 % of the writes on most profiles and about 60 % on the burner-limited boiler (about 100 a day at 5 °C).
- **A pre-heat could drop to eco for a moment when the comfort period began.** If a control step ran between the schedule event and the Schedule helper switching on, the pre-heat had already ended and the target fell to eco for that step: with the room at comfort this forced the boiler off and kept it off for the minimum off time. A running pre-heat now holds until the helper switches on, for at most 5 minutes after the event.
- **A minimum flow set in the options ignored the gateway's own minimum.** OTGateway clamps every command to its minimum, so a lower option made low load plan its duty for a flow the boiler never got. The floor is now the higher of the two.
- **A long wait after hot water could still raise the floor.** A burner stop now counts as cycling only after the burner has relit for heating since the last hot water draw (the 10-minute guard stays).

### Tests
- **New simulation model, not tied to one installation.** `tests/simulation.py` now has a two-node house (air and walls), internal and solar gains, radiators with optional thermostatic valves or underfloor heating, a boiler with PI modulation, minimum power, hysteresis, anti-cycle, post-circulation and hot water draws for combi boilers, and a room sensor that reports in steps. Seven profiles cover light and heavy houses, low and high minimum power, small and large water volumes. The closed-loop tests run on all of them; known controller limits found this way are strict `xfail`s.
- Known controller limits found with the new profiles, kept as strict `xfail` until fixed: the curve does not learn a curve set too low with thermostatic valves (slope) or in burner-limited low load; at -2 °C the 7 kW, 30-litre case still needs about 1.7 starts per hour, because fewer starts would need runs that warm the room more than 0.3 °C.
- Burner-limited low load is tested with a coarse and a slow room sensor and with a boiler minimum of 20 °C, and the threshold must rise only on the profile that really cycles.

## 0.5.3 – Warm-up learning, boiler minimum, outdoor sensor

### Fixed
- **Low-load off phases cut warm-up episodes.** The heat-up tracker was given the burner command, so the off phase of a low-load cycle ended the episode and the optimum start lost or shortened its measurement. It now gets the room's heat demand (`ControlOutput.heat_demand`): the off phases are part of the warm-up.
- **The boiler minimum could not go below 40 °C.** With the minimum flow option at 0 (read from the boiler) the 40 °C fallback was still applied as a lower bound, so a boiler reporting 30 °C (ID 49) was held at 40 °C. The boiler value now replaces the fallback; a minimum set in the options is still respected.
- **A lost outdoor sensor was used forever.** When the outdoor entity became unavailable the last value was kept and the curve went on learning on it. The outdoor temperature is now unknown when the entity is unavailable or silent for 3 hours: the curve keeps the last known value, learning pauses (`no_outdoor`).

### Changed
- **Minimum Home Assistant is 2025.3.** The integration uses `AddConfigEntryEntitiesCallback`, which 2025.2 does not have, so it never loaded there although `hacs.json` said 2025.2.0. Now tested in CI on the minimum and on the newest release.

### Tests
- CI runs the tests on Home Assistant 2025.3.0 (Python 3.13) and 2026.10.4 (Python 3.14), pinned in `requirements_test_min.txt` / `requirements_test.txt`, plus a weekly run on whatever Home Assistant is newest. Coverage must stay at or above 90 %.
- `tests/test_review_regressions.py`: warm-up with 12/10 min low-load cycles, ID 49 below 40 °C, outdoor sensor unavailable or silent, and when learning pauses and resumes for a sudden 8 °C change (pauses ≈ 2.9 h, learns again ≈ 4 h after), a gradual 5 °C change over 6 h (no pause) and over 2 h (≈ 1 h pause).
- Closed-loop regression tests (`tests/test_closed_loop.py`) run the simulation with limits on room error, overshoot, burner starts and curve convergence.
- Gateway feedback in the integration tests is now sent the way a broker does (not retained): before, Home Assistant dropped it and `test_no_duplicate_writes` passed without the gateway confirmation ever reaching the hub.
- New tests for the fallback when Home Assistant stops or the integration is unloaded, commands re-sent when the gateway comes back online, rate-limited correction of settings changed on the gateway, presets, a silent room sensor, burner start counting, gateway power limits, restoring learned data, and controller branches that had no test.

### Docs
- The README no longer states a version number: it pointed at 0.4.0.

## 0.5.2 – Backups and restarts

### Fixed
- **Backups could miss up to 10 minutes of learning.** The learned data is saved at most every 10 minutes; it is now also written right before every Home Assistant backup (pre-backup hook).
- **The away delay started over after a restart or reload.** The time the house became empty is now stored with the learned data, so after a restart (for example to install an update) the away preset applies when the delay set in the options is over, not that delay after the restart. It is ignored if someone is home at the first reading.

### Notes
- Updating the integration still needs a Home Assistant restart: Home Assistant loads integration code only at start, and there is no supported way to reload it. Option changes apply without restart.

## 0.5.1 – Pre-heat and adaptive floor fixes

### Fixed
- **Pre-heat flipped between comfort and eco.** The start time was recomputed from the current room temperature at every step, so a house warming faster than the learned rate moved it past *now* and the target alternated comfort/eco every 30–60 s. Each flip also opened the fast setpoint window (about 60 gateway flash writes per hour in simulation instead of 2–4) and interrupted the heat-up measurement, so the rate could never be learned upwards. Once started, pre-heat now holds until the schedule event it aims at.
- **Hot water raised the floor.** After a hot water draw the burner waits for the primary circuit to cool down; this was taken for the boiler cycling at the floor and `low_load_raise` went up by 1 °C. Flame stops are now ignored for 10 minutes after hot water.

### Changed
- A room sensor is considered lost after 90 minutes without reports (was 3 hours).

## 0.5.0 – Controller consistency fixes from external review

### Fixed
- **The flow could not go below the heating curve.** The correction was `max(P + I, boost)` with `boost ≥ 0`, so a negative P + I (room above target, or climbing fast towards it) was cut to zero. The boost is now a floor only while it is active, and the correction can be negative.
- **Integral wind-up at the floor without low-load cycling.** The downward saturation compared the flow with the room *target*. It now uses the lowest heat the output can actually represent: room temperature with low-load cycling (duty 0), the floor without. Upward saturation also covers the boost limit.

### Changed
- **Curve learning pauses during weather transients.** No learning while the outdoor temperature differs by more than 3 °C from its 3-hour attenuated value (6 h for underfloor), so the curve does not learn conditions where the building is not in equilibrium. New learning state `outdoor_changing`.
- **Heat-up rate outlier rejection.** Warm-ups faster or slower than twice / half the learned value (sun, fireplace, open window) are ignored, so the optimum start is neither too optimistic nor too pessimistic. The number of rejected episodes is in the learning report.
- Optional attenuated outdoor temperature for the curve (`outdoor_mix`, not exposed and off by default: in simulation it did not improve control).

### Notes
- Closed-loop simulation against 0.4.2: same comfort and warm-up times after a night set-back, gas use equal or slightly lower.
- New tests for the review properties: flow below the curve, no wind-up at the floor, learning pause, continuity between low load and modulation.

## 0.4.2 – Integration icon

### Added
- Integration icon (`brand/icon.png`, `brand/icon@2x.png`), shown by Home Assistant 2026.3+ and in the Marketplace / HACS listing. The SVG source is in `docs/icon.svg`.

## 0.4.1 – Fixes: minimum flow and warm-up boost

### Fixed
- **Flow setpoint below the boiler minimum.** When the boiler had not reported its minimum CH setpoint yet (OpenTherm ID 49 reads 0, for example right after a gateway reboot), the floor fell back to the gateway's own minimum setting (often 20 °C), so setpoints such as 36 °C could be sent. The floor now uses the last known boiler minimum (persisted) or 40 °C.
- **Flow jumping up while the room is at target.** The warm-up boost (up to +20 °C) could be triggered by the predicted temperature alone, for example when the room cooled briefly after a door was opened. The boost now uses the smaller of the actual and the predicted gap, so near the target only the proportional term reacts to the trend. Warm-up after a set-back is unchanged.

### Added
- `warm_up_boost` attribute on the climate entity.

## 0.4.0 – Learning status page and learning sensors

### Added
- **Learning status** page as the first section of the options. It shows:
  - what learning is doing now, or why it is waiting;
  - a confidence percentage;
  - the learned hours and the outdoor range seen;
  - slope, offset and residual correction;
  - the learned curve at −5…15 °C;
  - the heat-up rate per outdoor band.

  The curve and the heat-up rate can be reset separately.
- **Curve learning** sensor (state plus a full report in its attributes) and **Curve learning confidence** sensor.
- Learned data is deleted when the integration is removed.
- Documentation of what is learned, how long it takes and where it is stored.

### Changed
- Fast-changing attributes of the climate and learning entities are no longer written to the recorder, so the database does not grow.
- Resetting the curve keeps the learned minimum-flow raise, which depends on the boiler rather than the house.

## 0.3.0 – Schedule, optimum start, presence and arrival

### Added
- **Schedule** support through any Home Assistant Schedule helper (or an on/off entity): comfort inside, eco outside, in the new climate **auto** mode.
- **Optimum start / pre-heat**: starts before the next comfort period. The lead time comes from a heat-up rate learned from real warm-up episodes, per outdoor-temperature band.
- **Temporary override** in auto mode with a schedule: a manual temperature or preset lasts until the next schedule change, or for a configurable number of hours. An override set while away wins over *away*; one set while home is dropped when the house empties.
- **Presence**: away temperature when all selected people are away, after a configurable delay. Optional in manual mode.
- **Arrival pre-heat (geofencing)**: GPS distance and approach speed give an ETA. Heating restarts when the ETA is shorter than the time the house needs to warm up. Stationary or slow movement near home does not trigger it.
- Options split into four sections (boiler and control, temperatures, schedule and pre-heat, presence and arrival). Every feature has its own switch.
- Sensors: target reason, effective target, next pre-heat start, learned heat-up rate, arrival ETA.
- Documentation in English and Italian, architecture notes, contribution guide and issue templates.

### Changed
- An orderly stop leaves the gateway on the curve value for the current target (the away temperature when away).

## 0.2.0 – Predictive dynamic flow

- Predictive dynamic flow: room trend, predicted room temperature, proportional term on the predicted error.
- Smooth warm-up boost, conditional integral, predictive overshoot protection.
- Requested flow filtered; fast setpoint path only after a target change.
- Low-load phases start when the boiler actually switches.
- Learning waits 4 h after a target change; the integral is persisted; stale room sensor detection.

## 0.1.0 – First version

- First version: native OTGateway (Laxilef) MQTT link, weather-compensated curve with self-tuning, PI room correction, low-load cycling with adaptive floor, diagnostic sensors.
