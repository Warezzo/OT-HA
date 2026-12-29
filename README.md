<img src="custom_components/otgateway_thermostat/brand/icon.png" alt="" width="70" align="right">

# OTGateway Smart Thermostat

*[Leggi in italiano](README.it.md)*

A self-learning, weather-compensated room thermostat for **Home Assistant** that drives an OpenTherm boiler through **[OTGateway](https://github.com/Laxilef/OTGateway)** (Laxilef firmware) over MQTT.

OTGateway stays the OpenTherm transport. Everything else runs in Home Assistant and is configured from the UI, with no YAML:

- a heating curve that learns your house;
- a flow temperature that follows the room;
- long, regular burner cycles when the house needs less than the boiler minimum power;
- schedules with optimum start;
- presence, with pre-heating for your arrival.

Each feature has its own on/off switch, and every value can be changed.

> **Status:** see the [changelog](CHANGELOG.md) for the current version. Used on a Riello Residence HM 25 KIS. Simulated and unit-tested (see [Development](#development)). Feedback from other boilers is welcome.

---

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [What it learns, how long it takes, where it is stored](#what-it-learns-how-long-it-takes-where-it-is-stored)
- [Modes and priorities](#modes-and-priorities)
- [Entities](#entities)
- [Migrating existing automations](#migrating-existing-automations)
- [Boiler notes](#boiler-notes)
- [Safety and limitations](#safety-and-limitations)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Features

**Boiler control**

| Feature | What it does | Can be disabled |
|---|---|---|
| Weather-compensated curve | Physical radiator curve `flow = target + offset + gain·(target − outdoor)^(1/n)`, with n = 1.3 for radiators and 1.1 for underfloor | — |
| Self-tuning curve | Moves the long-term correction into the curve's gain and offset while the room is stable, or from 2-hour windows when the room cycles around the target, so the curve learns the house over the season | ✓ |
| Predictive dynamic flow | Room trend in °C/h and predicted room temperature. The flow drops early while the room is already climbing and rises early when it falls | horizon configurable |
| Smooth warm-up | Up to +20 °C above the curve when the room is far below target; it tapers over about two hours as the room gets close (released at once at target), so the boiler does not stop and restart while the walls are still cold | max boost = 0 |
| Overshoot protection | Stops heating at target + 0.4 °C, or when the room is predicted to get there | — |
| Low-load cycling | Below the boiler minimum flow it runs long time-proportional cycles (duty from the radiator heat-emission law) instead of letting the boiler short-cycle | ✓ |
| Adaptive low load | Learns from the flame. If the boiler keeps stopping by itself while modulating (minimum power above the load), low load takes over with one burner run per cycle, started when the room asks. The run flow follows the cycle length and the room peak | — |
| Minimum on/off times | Configurable. Every phase starts when the boiler actually switches | ✓ (values) |
| Flash-friendly writes | Integer setpoint, filtered against sensor noise, at most one change every 5 min (immediate only after a target change), no duplicates | — |

**Planning**

| Feature | What it does | Can be disabled |
|---|---|---|
| Schedule | Comfort inside the periods of a Home Assistant **Schedule** helper, eco outside | ✓ |
| Optimum start (pre-heat) | Starts before the comfort period so the room is warm on time. The lead time comes from the heat-up rate the house really achieves, learned per outdoor-temperature band, and from how much longer a deep set-back takes than a shallow one | ✓ |
| Temporary override | In auto mode with a schedule, a manual temperature or preset lasts until the next schedule change, or a set number of hours. It wins over *away* when set while away | ✓ |
| Presence | Away temperature after a delay when nobody is home. Optional in manual mode | ✓ |
| Arrival pre-heat (geofencing) | Heats again when someone is **heading home** and the estimated arrival time is shorter than the time the house needs to warm up. A person stopped or moving slowly near home does not trigger it | ✓ |

**Monitoring**

| Feature | What it does |
|---|---|
| Sensors | Target reason, effective target, flow setpoint and requested flow, room trend and prediction, duty cycle, estimated boiler power (kW), burner starts in the last hour, flow–return ΔT, learned parameters |
| Diagnostics | Downloadable file with the gateway data, the controller state and the planner state. People, presence and credentials are left out |
| Safe stop | When Home Assistant stops in an orderly way, the gateway is left heating on the plain curve value |

## How it works

```mermaid
flowchart LR
  subgraph HA[Home Assistant]
    S[Schedule helper] --> P
    PR[person.* GPS] --> P
    P[Planner<br/>schedule · pre-heat · presence · arrival · override] -->|room target| C
    R[Room sensor] --> C
    O[Outdoor / weather] --> C
    C[Controller<br/>curve + prediction + PI + warm-up<br/>low-load cycles · self-tuning] -->|enable + flow setpoint| H[MQTT hub]
  end
  H <-->|settings/set · state · sensors| G[OTGateway] <-->|OpenTherm| B[Boiler]
```

A step runs every 30 seconds and whenever an input changes:

1. The **planner** picks the room target and the reason for it (schedule, pre-heat, override, away, arriving…).
2. The **controller** computes the flow temperature: curve, plus a proportional term on the *predicted* room error, plus a conditional integral and the warm-up boost. It then decides whether to modulate or to run low-load cycles.
3. The **hub** sends `heating.enabled` and `heating.target` to `PREFIX/settings/set`. OTGateway's own equitherm, PID and turbo are disabled, so its target is the flow setpoint.

The detailed algorithms are in [docs/architecture.md](docs/architecture.md).

## Requirements

- Home Assistant **2025.3** or newer, with the **MQTT** integration set up.
- **OTGateway** (Laxilef firmware) with MQTT enabled on the same broker.
- A room temperature sensor and an outdoor temperature (a sensor, or a `weather.*` entity).
- Optional: a **Schedule** helper, and `person.*` entities. Arrival pre-heat needs GPS coordinates, for example from the Companion app.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/Warezzo/OT-HA`, category **Integration**.
2. Install **OTGateway Smart Thermostat** and restart Home Assistant.

### Manual

Copy `custom_components/otgateway_thermostat` into `config/custom_components/` and restart Home Assistant.

### Add the integration

Go to **Settings → Devices & services → Add integration → OTGateway Smart Thermostat**.

The setup has two pages. Every field has a short description and a **❓** that opens a longer one. If you do not know the values of the second page, keep the proposed ones.

| Field | Notes |
|---|---|
| OTGateway device prefix | The *Device prefix* field in the MQTT settings of the gateway web page (not the *HomeAssistant discovery prefix*) |
| Room temperature | The sensor of the reference room |
| Outdoor temperature | A sensor or `weather.forecast_home` |
| Heating system | Radiators or underfloor |
| Outdoor / water temperature on the coldest days | Second page. The design point: where the curve starts before it is learned. Example for Rome: 0 °C / 55 °C with radiators, 35 °C underfloor |
| Maximum water temperature | Second page. Hard limit: 65 °C proposed for radiators, 45 °C underfloor. Check what your floor allows |

The integration checks that the gateway publishes on `PREFIX/state` before creating the entry.

## Configuration

Open **Configure** on the integration. The options page has five sections.

### Learning status

The first section shows what has been learned so far:
- what learning is doing now, and why it may be waiting;
- a confidence percentage;
- the learned hours and the outdoor range seen;
- slope, offset and residual correction;
- the flow the curve gives at −5…15 °C outdoor;
- the learned heat-up rates;
- the house time constant (free cooling), per outdoor band.

From here you can turn self-tuning on or off and reset the curve, the heat-up and cooling rates and the boiler adaptation (low-load floor, threshold and run overshoot, for example after replacing the boiler) separately.

### Boiler and control

| Option | Default | Notes |
|---|---|---|
| Minimum water temperature | 0 = from boiler | Lowest flow the boiler accepts (OpenTherm ID 49) |
| Maximum water temperature | 65 °C (underfloor 45) | Hard limit, also when the boiler reports a higher minimum. Only the minimum in OTGateway's own settings can push a command above it |
| Low-load cycling | on | |
| Low-load cycle period | 45 min | Length of one on+off cycle |
| Minimum burner on time / minimum pause | 12 / 10 min | Respected in every mode |
| Room correction gain | 4 | °C of flow per °C of room error |
| Integral time | 120 min | |
| Maximum warm-up boost | 20 °C (underfloor 5) | 0 disables the boost; the room correction keeps working |
| Prediction horizon | 0 = auto | Auto is 30 min for radiators, 90 min for underfloor |
| Modulation sensor name | `modulation_level` | Last part of `PREFIX/sensors/NAME` |
| Boiler min / max power | 2.5 / 20 kW | Only used for the kW estimate |

### Temperatures

Comfort 21 °C (inside the schedule), eco 19 °C (outside), sleep 18 °C, away 16 °C.

### Schedule and pre-heat

| Option | Default | Notes |
|---|---|---|
| Use a schedule | off | |
| Schedule entity | — | A **Schedule** helper (needed for pre-heat), or any on/off entity. If it is missing for more than 5 minutes, eco applies and a warning appears in Repairs |
| Manual changes last until the next schedule change | on | |
| Otherwise, manual changes last | 4 h | 0 = until changed again |
| Pre-heat (optimum start) | off | |
| Maximum pre-heat lead | 180 min | Raise it for slow houses |
| Extra margin | 10 min | |
| Heat-up rate until learned | 1.0 °C/h | Replaced by the learned value |

### Presence and arrival

| Option | Default | Notes |
|---|---|---|
| Use presence | off | |
| People | — | `person.*` entities |
| Away after | 15 min | Avoids switching to away for short trips |
| Apply presence also in manual mode | off | |
| Heat up for arrival (geofencing) | off | Needs GPS |
| Consider arrivals within | 30 km | |
| Minimum approach speed | 10 km/h | Below this a person is not considered to be heading home |
| Arrival margin | 10 min | |

## What it learns, how long it takes, where it is stored

| What | When it learns | How long |
|---|---|---|
| **Heating curve** (slope and offset) | While the room is stable near the target (within 0.3 °C, trend below 0.15 °C/h, for at least 1 h), or from 2-hour windows in which the room cycles around the target (mean within 0.3 °C, no drift, mostly modulating). Never in the 4 h after a target change, during hot water or without an outdoor temperature | Mostly learned after **15–30 stable hours** (2–4 days of normal use). Slope and offset are refined over **1–3 weeks** as the outdoor temperature varies, and the curve keeps adapting through the season |
| **Low-load cycle correction** | 2-hour windows spent mostly in low-load cycles with the room stable near the target: the mean room correction moves into it. The curve is not changed by low load | Starts after the first stable window; follows the season. In a mild climate this is what learns most of the time |
| **Heat-up rate** (for pre-heat and arrival) | Every warm-up of at least 1 °C that reaches the target, per outdoor band (< 5, 5–12, ≥ 12 °C) | Usable after the first warm-up in a band, settled after **3–5** warm-ups |
| **House time constant** (free cooling, observation only) | Nights and absences with the heating off: from 1 h after the last heating (4 h underfloor), with the sun down, the room at least 5 °C above outdoor, for at least 2 h | One value per night (or per 8 h). Not used to control yet: it shows how fast the house cools, for a later optimum stop |
| **Minimum stable flow** (low load) | When the boiler stops by itself during a cycle (+1 °C), or after 6 clean cycles (−1 °C) | A few cycles |

In the closed-loop simulation (seven house and boiler profiles, see `tests/simulation.py`), a design point 10 °C off is corrected to within 3 °C in 12 days with radiators and a boiler that modulates, and with underfloor heating. A curve set 10 °C too high is also corrected with thermostatic valves, a very light (timber) house or a boiler with a high minimum power, through the 2-hour windows. Two cases still learn poorly: a curve set too low with thermostatic valves (the offset is learned, the slope stays about 4 °C off at 3 °C), and a boiler whose minimum power is above the load, where low load hides the curve error: set the design point carefully in those cases. A real house can be faster or slower.

The **Curve learning** sensor shows the current state (*learning*, or what it is waiting for) and has the whole report as attributes. **Curve learning confidence** gives a 0–100 % summary:
- 50 % from learned hours (full at 24 h);
- 30 % from the outdoor range seen (full at 8 °C);
- 20 % from how small the residual correction is.

**Storage**
- **Learned data:** `/config/.storage/otgateway_thermostat.ENTRY_ID`, a JSON file managed by Home Assistant. It holds the curve, the minimum-flow raise, the integral, the heat-up rates, the house time constant, the last room reading and since when the house has been empty. It is written at most every 10 minutes, at shutdown and right before every Home Assistant backup, so backups always contain the latest values.
- **Thermostat state:** mode, manual target and any active override are restored from the climate entity state.
- **Settings:** in the config entry (`/config/.storage/core.config_entries`).
- **Removal:** removing the integration deletes the learned data.
- **Updates:** Home Assistant loads an integration's code only when it starts, so a new version needs a restart (there is no supported way around it). Changing the options does not: the integration reloads on its own. During a restart the gateway keeps heating on the curve and nothing learned is lost.

## Modes and priorities

The climate entity offers **heat** (manual), **off** and, when a schedule or presence is enabled, **auto**.

The room target is chosen in this order (highest priority first):

1. **Off**
2. **Override**: auto mode with a schedule, after a manual temperature or preset change. An override set while someone was home is dropped when the house becomes empty; one set while away (for example from your phone on the way back) is kept
3. **Away**: nobody home for longer than the delay, and nobody arriving
4. **Arriving**: someone is heading home and the house needs at least that long to warm up
5. **Schedule**: comfort or eco
6. **Pre-heat**: comfort starts early before the next period
7. **Manual**: heat mode

In auto mode:
- choosing the preset **none** cancels an override;
- unknown presence (for example a phone without data) counts as *home*, also when the other people are away, so you never end up in a cold house by mistake.

## Entities

| Entity | Description |
|---|---|
| `climate.otgateway_smart_thermostat` | Thermostat. Attributes: reason, override, pre-heat start, presence, flow data, learned parameters |
| Target reason | `manual`, `override`, `schedule_comfort`, `schedule_eco`, `preheat`, `away`, `arriving`, `off` |
| Effective target | Room target currently applied |
| Control mode | `warm_up`, `modulating`, `low_load_on`, `low_load_off`, `satisfied`, `no_sensor`, `off` |
| Flow setpoint sent / requested flow / heating curve flow | °C |
| Room temperature trend / predicted room temperature | °C/h, °C |
| Duty cycle | % (low load) |
| Estimated boiler power | kW, from the modulation and the min/max power |
| Burner starts last hour | Heating starts only, DHW excluded |
| Flow–return ΔT | °C |
| Next pre-heat start | Timestamp. Only when pre-heat is enabled |
| Arrival ETA | Minutes. Only when arrival is enabled |
| Curve learning | `learning` or the reason it is waiting. Attributes: the full learning report |
| Curve learning confidence | 0–100 % |
| Learned curve gain/offset, heat-up rate, minimum stable flow, integral | Diagnostics |
| House time constant | Hours, diagnostics. Attributes: current cooling rate with the heating off, time constant per outdoor band, episodes, the last episode |
| Reset learned curve | Button: resets the learned curve, heat-up and cooling rates |

## Migrating existing automations

At the first start the integration **disables OTGateway's equitherm, PID and turbo**. It then sets `heating.enabled` and `heating.target` itself, and re-sends them within about 2 minutes if something else changes them.

If the gateway has a manual "Indoor temp" sensor, keep the OTGateway automation [Report temp to OpenTherm Gateway](https://github.com/Laxilef/OTGateway/blob/master/assets/ha/report_temp_to_otgateway.yaml) enabled: it is the only one that writes it. The sensor reads 0 °C when nobody feeds it, also after a power cut, and the gateway frost protection then switches heating on every 10 minutes. The integration never writes it, and warns in **Settings → Repairs** when it reads 0 °C or has not moved for a day.

- **Move to the climate entity** any automation that switches OTGateway heating or writes its target: use `climate.turn_on` / `turn_off`, `climate.set_temperature`, `climate.set_preset_mode` or `climate.set_hvac_mode: auto`.
- **Replace presence automations** that set temperatures with the built-in presence and arrival options.
- **Keep as they are** automations that only read gateway sensors, or that send the indoor or outdoor temperature to the gateway.

## Boiler notes

**Riello Residence HM (25/30/35 KIS)**
- In high-temperature mode the minimum CH setpoint is 40 °C (parameter P417). Lowering P417, for example to 30 °C, lets the controller modulate longer before switching to low-load cycles.
- The boiler rejects the maximum modulation (OpenTherm ID 14) and does not report capacity or minimum modulation (ID 15). Set the min/max power in the options: 2.5 / 20 kW for the 25 KIS.
- The pump curve (P405) and the anti-cycle time (P410) are boiler parameters.

Notes for other boilers are welcome as pull requests.

## Safety and limitations

- **Unexpected Home Assistant crash.** OTGateway keeps the last command, which may be the pause of a low-load cycle. Consider an external watchdog. An orderly stop or restart leaves the gateway heating on the curve.
- **Single zone**, with one reference room.
- **Arrival needs GPS.** Location updates from phones can be infrequent, so the arrival time estimate is only as good as those updates.
- **Not a safety device.** Boiler protections (overheat, frost) stay in the boiler and in OTGateway.

## Troubleshooting

- **"No OTGateway data received"**: check the prefix, MQTT in the gateway and the broker, and that `PREFIX/state` contains JSON. MQTT Explorer helps.
- **Power always 0 kW**: the boiler does not report modulation, or the sensor has a different name. Check `PREFIX/sensors/` in MQTT.
- **Many burner starts per hour**: make sure low-load cycling is on, then increase the cycle period or the minimum on time.
- **Nothing is sent just after a start**: without a room reading or the schedule the first command waits for up to 5 minutes.
- **Diagnostics**: integration page → ⋮ → *Download diagnostics*. People, presence and credentials are left out, but read the file again before attaching it to a public issue.
- **Debug logs**:

  ```yaml
  logger:
    logs:
      custom_components.otgateway_thermostat: debug
  ```

## Development

```bash
pip install -r requirements_test.txt       # Python 3.14
pytest                                     # unit, integration (mocked MQTT) and closed-loop tests
python tests/simulation.py                 # every house/boiler profile, controller vs fixed flow
python tests/simulation.py old_controller.py   # compare two controller versions on every profile
```

The control logic (`controller.py`) and the planner (`planner.py`) have no Home Assistant dependency, so they can be tested and simulated on their own. CI runs hassfest and the tests on every push. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits

This integration exists thanks to **[OTGateway](https://github.com/Laxilef/OTGateway)** by **[Laxilef](https://github.com/Laxilef)**: the ESP8266/ESP32 OpenTherm gateway firmware that talks to the boiler and publishes everything over MQTT. OTGateway does the OpenTherm communication; this project only adds the control logic on the Home Assistant side.

- OTGateway is a separate project, licensed under GPL-3.0. This repository contains no code from it: it only uses its documented MQTT interface (`state`, `settings`, `settings/set`, `sensors`).
- If you find this integration useful, please consider starring and supporting [OTGateway](https://github.com/Laxilef/OTGateway) too.
- Thanks also to the OpenTherm community projects that inspired some ideas, in particular [SAT – Smart Autotune Thermostat](https://github.com/Alexwijn/SAT), for low-load control on OpenTherm boilers.

## License

MIT. Independent project, not affiliated with or endorsed by Laxilef/OTGateway, the OpenTherm Association or any boiler manufacturer. All trademarks belong to their owners.
