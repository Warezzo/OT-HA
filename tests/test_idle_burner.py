"""No heating asked for = the burner stays off, whatever happens around the thermostat.

The release guard for repeated short burner starts.  The thermostat runs for
hours against a gateway that behaves like the real firmware (OTGateway 1.5/1.6):
it applies ``settings/set``, forgets the values of its manual sensors at a power
cut (they read 0 °C) and switches heating on by itself when a temperature stays
at or below its frost limit for 10 minutes.

2026-12-28: after a power cut the gateway read 0 °C indoors, switched heating on
every 10 minutes and the thermostat switched it off again within 30 s: a burner
start of 6-18 s every 10 minutes, all night.  Feeding that sensor is the job of the
OTGateway automation, simulated here too: the thermostat must never write it, and
must say so when nobody does, before the burner lights.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Optional

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
)

from custom_components.otgateway_thermostat.const import DOMAIN

from .test_integration import DATA, PREFIX, SETTINGS, STATE

STEP_S = 30
FROST_LIMIT = 5.0
FROST_DELAY_S = 600
CELSIUS = {"unit_of_measurement": "°C", "device_class": "temperature"}


class Gateway:
    """The parts of the gateway firmware that can start the burner."""

    def __init__(self, hass: HomeAssistant, mqtt_mock: Any, indoor: Optional[float], name: str = "indoor_temp") -> None:
        self.hass = hass
        self.indoor = indoor  # manual "Indoor temp" sensor, None: not enabled (the firmware default)
        self.name = name
        self.settings = json.loads(json.dumps(SETTINGS))
        self.settings["heating"] |= {"enabled": False, "freezeProtection": {"lowTemp": 5, "thresholdTime": 600}}
        self.online = True
        self.starts: list[float] = []  # heating switched from off to on
        self.self_starts = 0  # of these, by the frost protection
        self.automation = True  # "Report temp to OpenTherm Gateway", every 30 s
        self.writes: list[str] = []  # topics written by the thermostat
        self._frost_since: Optional[float] = None
        mqtt_mock.async_publish.side_effect = self._receive

    async def _receive(self, topic: str, payload: Any, *_args: Any, **_kwargs: Any) -> None:
        self.writes.append(topic)
        if not self.online:
            return
        if topic == f"{PREFIX}/settings/set":
            was = self.settings["heating"]["enabled"]
            for group, values in json.loads(payload).items():
                self.settings[group] |= values
            if self.settings["heating"]["enabled"] and not was:
                self.starts.append(time.monotonic())

    def _frost_protection(self) -> None:
        if self.settings["heating"]["enabled"] or self.indoor is None or self.indoor > FROST_LIMIT:
            self._frost_since = None
        elif self._frost_since is None:
            self._frost_since = time.monotonic()
        elif time.monotonic() - self._frost_since > FROST_DELAY_S:
            self._frost_since = None
            self.settings["heating"]["enabled"] = True
            self.starts.append(time.monotonic())
            self.self_starts += 1

    async def report(self) -> None:
        if not self.online:
            return
        room = self.hass.states.get("sensor.room").state
        if self.automation and self.indoor is not None and room != "unavailable":
            self.indoor = float(room)
        self._frost_protection()
        state = json.loads(json.dumps(STATE))
        state["slave"]["flame"] = state["slave"]["heating"]["active"] = self.settings["heating"]["enabled"]
        state["master"]["heating"] |= {"enabled": self.settings["heating"]["enabled"], "currentTemp": 20, "returnTemp": 20}
        async_fire_mqtt_message(self.hass, f"{PREFIX}/state", json.dumps(state))
        async_fire_mqtt_message(self.hass, f"{PREFIX}/settings", json.dumps(self.settings))
        if self.indoor is not None:
            async_fire_mqtt_message(
                self.hass, f"{PREFIX}/sensors/{self.name}", json.dumps({"connected": True, "value": self.indoor})
            )
        await self.hass.async_block_till_done()

    async def power(self, on: bool) -> None:
        self.online = on
        if on:
            self._frost_since = None
            if self.indoor is not None:
                self.indoor = 0.0
        async_fire_mqtt_message(self.hass, f"{PREFIX}/status", "online" if on else "offline")
        await self.hass.async_block_till_done()


async def _start(hass: HomeAssistant, gateway: Gateway, room: str = "19.5") -> MockConfigEntry:
    hass.states.async_set("sensor.room", room, CELSIUS)
    hass.states.async_set("sensor.outdoor", "9", CELSIUS)
    entry = MockConfigEntry(domain=DOMAIN, data=DATA, unique_id=PREFIX)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, f"{PREFIX}/status", "online")
    await gateway.report()
    await entry.runtime_data.async_set_target(17.0)
    await gateway.report()
    gateway.starts.clear()  # the first target was 20 °C
    return entry


async def _run(
    hass: HomeAssistant, freezer: Any, entry: MockConfigEntry, gateway: Gateway, minutes: int,
    each_step: Optional[Callable[[int], None]] = None,
) -> None:
    for i in range(minutes * 60 // STEP_S):
        freezer.tick(timedelta(seconds=STEP_S))
        if each_step:
            each_step(i)
        elif (room := hass.states.get("sensor.room")).state != "unavailable":
            # a silent sensor is ignored after 90 minutes, and the curve alone may ask for heat
            hass.states.async_set("sensor.room", room.state, room.attributes, force_update=True)
        await gateway.report()
        await entry.runtime_data.async_step()
        await hass.async_block_till_done()


def _issue(hass: HomeAssistant, entry: MockConfigEntry, key: str = "gateway_starts_heating") -> Any:
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{entry.entry_id}")


def _only_settings_written(gateway: Gateway) -> bool:
    return set(gateway.writes) <= {f"{PREFIX}/settings/set"}


@pytest.mark.parametrize("off", [False, True], ids=["target_reached", "thermostat_off"])
@pytest.mark.parametrize("indoor", [None, 0.0, 19.4], ids=["no_indoor_sensor", "indoor_never_set", "indoor_set"])
async def test_no_burner_start_after_a_power_cut(hass: HomeAssistant, mqtt_mock, freezer, indoor, off) -> None:
    gateway = Gateway(hass, mqtt_mock, indoor)
    entry = await _start(hass, gateway)
    if off:
        await entry.runtime_data.async_set_hvac_mode("off")
    await _run(hass, freezer, entry, gateway, 60)
    await gateway.power(False)
    await _run(hass, freezer, entry, gateway, 5)
    await gateway.power(True)
    await _run(hass, freezer, entry, gateway, 180)
    assert gateway.starts == []
    assert _issue(hass, entry) is None and _issue(hass, entry, "gateway_indoor_not_fed") is None
    assert _only_settings_written(gateway)


async def test_no_burner_start_in_a_day_with_the_room_above_target(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """24 h with a room that drifts, a room sensor that drops out and a power cut every 5 hours."""
    gateway = Gateway(hass, mqtt_mock, 0.0)
    entry = await _start(hass, gateway)

    def surroundings(i: int) -> None:
        minute = i * STEP_S // 60
        room = 19.5 - 1.5 * minute / 1440 + 0.05 * (minute % 7)
        gone = minute % 97 < 6
        hass.states.async_set("sensor.room", "unavailable" if gone else f"{room:.2f}", {} if gone else CELSIUS)
        hass.states.async_set("sensor.outdoor", f"{9 + minute % 5 * 0.5:.1f}", CELSIUS)

    for _ in range(5):
        await _run(hass, freezer, entry, gateway, 288, surroundings)
        await gateway.power(False)
        await gateway.power(True)
    assert gateway.starts == []


@pytest.mark.parametrize("off", [False, True], ids=["target_reached", "thermostat_off"])
async def test_warning_before_the_first_start_when_nobody_feeds_the_gateway(
    hass: HomeAssistant, mqtt_mock, freezer, off
) -> None:
    """28 December: the automation is off and the power goes away."""
    gateway = Gateway(hass, mqtt_mock, 20.9)
    gateway.automation = False
    entry = await _start(hass, gateway)
    if off:
        await entry.runtime_data.async_set_hvac_mode("off")
    await _run(hass, freezer, entry, gateway, 60)
    assert _issue(hass, entry, "gateway_indoor_not_fed") is None
    await gateway.power(False)
    await gateway.power(True)
    await _run(hass, freezer, entry, gateway, 5)
    assert gateway.starts == [] and _issue(hass, entry, "gateway_indoor_not_fed") is not None

    # the user switches the automation on: warning gone, no start at all
    gateway.automation = True
    await _run(hass, freezer, entry, gateway, 120)
    assert gateway.starts == [] and _issue(hass, entry, "gateway_indoor_not_fed") is None
    assert _only_settings_written(gateway)


async def test_warning_for_a_forgotten_indoor_value(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """A number that stays the same for a day: at the next power cut it becomes 0."""
    gateway = Gateway(hass, mqtt_mock, 20.9)
    gateway.automation = False
    entry = await _start(hass, gateway)
    await _run(hass, freezer, entry, gateway, 23 * 60)
    assert _issue(hass, entry, "gateway_indoor_not_fed") is None
    await _run(hass, freezer, entry, gateway, 65)
    assert _issue(hass, entry, "gateway_indoor_not_fed") is not None
    assert gateway.indoor == 20.9 and gateway.starts == []


async def test_real_frost_is_heated_without_short_starts(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """Thermostat off in a freezing house: the gateway protection heats it, in long runs."""
    gateway = Gateway(hass, mqtt_mock, 0.0)
    entry = await _start(hass, gateway)
    await entry.runtime_data.async_set_hvac_mode("off")
    room, coldest, on_steps = 5.5, 5.5, 0

    def house(_i: int) -> None:
        nonlocal room, coldest, on_steps
        on = gateway.settings["heating"]["enabled"]
        on_steps += on
        room += (0.8 if on else -0.4) * STEP_S / 3600
        coldest = min(coldest, room)
        hass.states.async_set("sensor.room", f"{room:.2f}", CELSIUS)

    await _run(hass, freezer, entry, gateway, 24 * 60, house)
    assert coldest > 4.5
    assert 1 <= len(gateway.starts) <= 8
    assert on_steps * STEP_S / 60 / len(gateway.starts) > 45  # minutes per run
    assert _issue(hass, entry) is None


async def test_warning_when_the_gateway_starts_heating_by_itself(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    """A reading of 0 °C on a sensor with another name: the user is told after a few starts."""
    gateway = Gateway(hass, mqtt_mock, 0.0, name="living_room")
    gateway.automation = False
    entry = await _start(hass, gateway)
    await _run(hass, freezer, entry, gateway, 15)
    assert gateway.self_starts == 1 and _issue(hass, entry) is None  # once can be anything
    await _run(hass, freezer, entry, gateway, 30)
    assert gateway.self_starts >= 3 and _issue(hass, entry) is not None

    gateway.indoor = 20.0
    await _run(hass, freezer, entry, gateway, 65)
    assert _issue(hass, entry) is None


async def test_no_warning_for_our_own_commands(hass: HomeAssistant, mqtt_mock, freezer) -> None:
    gateway = Gateway(hass, mqtt_mock, None)
    entry = await _start(hass, gateway)
    for target in (21.0, 17.0) * 4:
        await entry.runtime_data.async_set_target(target)
        await _run(hass, freezer, entry, gateway, 4)
    assert gateway.starts and _issue(hass, entry) is None
