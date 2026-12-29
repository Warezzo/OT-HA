"""MQTT link to an OTGateway (Laxilef firmware).

Topics used, with ``<prefix>`` being the "Prefix" set in the gateway MQTT page:

* ``<prefix>/status``           ``online`` / ``offline`` (last will)
* ``<prefix>/state``            JSON with ``slave`` (boiler) and ``master`` data
* ``<prefix>/settings``         JSON with the gateway settings
* ``<prefix>/settings/set``     partial JSON to change settings
* ``<prefix>/sensors/<name>``   JSON ``{"value": ..., "connected": ...}``
* ``<prefix>/sensors/<name>/set``  ``{"value": ...}``, for the "manual" sensors only
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Optional

from homeassistant.components import mqtt
from homeassistant.components.mqtt.models import ReceiveMessage
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

from .const import (
    FALLBACK_FROST_LIMIT,
    FEEDBACK_RESEND_S,
    GATEWAY_INDOOR_FROZEN_S,
    GATEWAY_INDOOR_SENSOR,
)

_LOGGER = logging.getLogger(__name__)


def _get(data: dict[str, Any], *path: str) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)  # type: ignore[assignment]
    return data


def _float(value: Any) -> Optional[float]:
    """A finite number, or None (JSON payloads may carry NaN or Infinity)."""
    try:
        number = None if value is None else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number is not None and math.isfinite(number) else None


class OTGatewayHub:
    """Keeps the latest gateway data and sends commands."""

    def __init__(self, hass: HomeAssistant, prefix: str, modulation_sensor: str) -> None:
        self.hass = hass
        self.prefix = prefix.strip().rstrip("/")
        self.modulation_sensor = modulation_sensor
        self.state: dict[str, Any] = {}
        self.settings: dict[str, Any] = {}
        self.sensors: dict[str, dict[str, Any]] = {}
        self.online: Optional[bool] = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[str], None]] = []

        self._sent_enabled: Optional[bool] = None
        self._sent_target: Optional[float] = None
        self._sent_at: float = -1e9
        # heating switched on by the gateway itself while our command was off
        self.self_starts: deque[float] = deque()

        # nobody else gives the gateway an indoor value: we keep it up to date
        self.feeds_indoor = False
        # last values sent, after the one found: the gateway may still report an earlier one
        self._indoor_sent: deque[float] = deque(maxlen=5)
        self._indoor_sent_at: float = -1e9
        self._indoor_reported: Optional[float] = None
        self._indoor_changed_at: float = 0.0

    # ------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        p = self.prefix
        self._unsubs.append(await mqtt.async_subscribe(self.hass, f"{p}/status", self._on_status))
        self._unsubs.append(await mqtt.async_subscribe(self.hass, f"{p}/state", self._on_state))
        self._unsubs.append(await mqtt.async_subscribe(self.hass, f"{p}/settings", self._on_settings))
        self._unsubs.append(await mqtt.async_subscribe(self.hass, f"{p}/sensors/+", self._on_sensor))

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def add_listener(self, listener: Callable[[str], None]) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    @callback
    def _notify(self, what: str) -> None:
        for listener in list(self._listeners):
            listener(what)

    # -------------------------------------------------------------- handlers
    @staticmethod
    def _json(msg: ReceiveMessage) -> Optional[dict[str, Any]]:
        if not msg.payload:
            return None
        try:
            data = json.loads(msg.payload)
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    @callback
    def _seen(self, msg: ReceiveMessage) -> None:
        if not msg.retain and self.online is None:
            self.online = True

    @callback
    def _on_status(self, msg: ReceiveMessage) -> None:
        payload = str(msg.payload).strip().lower()
        was_online = self.online
        self.online = payload == "online"
        if self.online and was_online is not True:
            # the gateway came back: make sure it gets our commands again
            self.forget_sent()
        self._notify("status")

    @callback
    def _on_state(self, msg: ReceiveMessage) -> None:
        if (data := self._json(msg)) is not None:
            self._seen(msg)
            self.state = data
            self._notify("state")

    @callback
    def _on_settings(self, msg: ReceiveMessage) -> None:
        if (data := self._json(msg)) is not None:
            self._seen(msg)
            if (
                self._sent_enabled is False
                and _get(self.settings, "heating", "enabled") is False
                and _get(data, "heating", "enabled") is True
            ):
                self.self_starts.append(time.monotonic())
            self.settings = data
            self._notify("settings")

    @callback
    def _on_sensor(self, msg: ReceiveMessage) -> None:
        if (data := self._json(msg)) is None:
            return
        name = msg.topic.rsplit("/", 1)[-1]
        self._seen(msg)
        # only the modulation is used: the other sensors do not wake the entities
        changed = name == self.modulation_sensor and data != self.sensors.get(name)
        self.sensors[name] = data
        if changed:
            self._notify("sensor")

    # ------------------------------------------------------------ properties
    @property
    def has_data(self) -> bool:
        return bool(self.state)

    @property
    def heat_available(self) -> bool:
        """False while heat cannot come: gateway offline, boiler not connected or in fault."""
        connected = _get(self.state, "slave", "connected")  # None: not reported
        return self.online is not False and connected is not False and not self.fault

    @property
    def flame(self) -> Optional[bool]:
        value = _get(self.state, "slave", "flame")
        return None if value is None else bool(value)

    @property
    def dhw_active(self) -> bool:
        return bool(_get(self.state, "slave", "dhw", "active"))

    @property
    def fault(self) -> bool:
        return bool(_get(self.state, "slave", "fault", "active"))

    @property
    def flow_temp(self) -> Optional[float]:
        return _float(_get(self.state, "master", "heating", "currentTemp"))

    @property
    def return_temp(self) -> Optional[float]:
        return _float(_get(self.state, "master", "heating", "returnTemp"))

    @property
    def boiler_min_flow(self) -> Optional[float]:
        """Minimum CH setpoint reported by the boiler (ID 49)."""
        value = _float(_get(self.state, "slave", "heating", "minTemp"))
        return value if value else None

    @property
    def boiler_max_flow(self) -> Optional[float]:
        value = _float(_get(self.state, "slave", "heating", "maxTemp"))
        return value if value else None

    @property
    def settings_min_flow(self) -> Optional[float]:
        return _float(_get(self.settings, "heating", "minTemp"))

    @property
    def settings_max_flow(self) -> Optional[float]:
        return _float(_get(self.settings, "heating", "maxTemp"))

    @property
    def boiler_power_min(self) -> Optional[float]:
        value = _float(_get(self.state, "slave", "power", "min"))
        return value if value else None

    @property
    def boiler_power_max(self) -> Optional[float]:
        value = _float(_get(self.state, "slave", "power", "max"))
        return value if value else None

    @property
    def modulation(self) -> Optional[float]:
        data = self.sensors.get(self.modulation_sensor)
        if not data:
            return None
        return _float(data.get("value"))

    @property
    def frost_limit(self) -> float:
        """At or below this temperature the gateway switches heating on by itself."""
        value = _float(_get(self.settings, "heating", "freezeProtection", "lowTemp"))
        return value if value is not None else FALLBACK_FROST_LIMIT

    @property
    def regulators_enabled(self) -> bool:
        return bool(
            _get(self.settings, "equitherm", "enabled")
            or _get(self.settings, "pid", "enabled")
            or _get(self.settings, "heating", "turbo")
        )

    # -------------------------------------------------------------- commands
    async def async_publish_settings(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data, separators=(",", ":"))
        _LOGGER.debug("OTGateway %s/settings/set <- %s", self.prefix, payload)
        await mqtt.async_publish(self.hass, f"{self.prefix}/settings/set", payload, qos=1, retain=False)

    def clamp_target(self, value: float) -> float:
        """The gateway resets the target to 40 °C if it is outside its limits."""
        low = self.settings_min_flow
        high = self.settings_max_flow
        if low is not None:
            value = max(value, low)
        if high is not None and (low is None or high > low):
            value = min(value, high)
        return value

    @callback
    def forget_sent(self) -> None:
        """Send the next command even if it equals the last one."""
        self._sent_at = -1e9
        self._sent_enabled = None
        self._sent_target = None

    async def async_apply(self, enabled: bool, target: float, frost: bool = False) -> bool:
        """Send heating enable + flow target only when something changed.

        Every accepted settings/set is written to the gateway flash, so the
        caller already rate-limits the target and here duplicates are dropped.
        If the gateway reports different values (changed from its web page or
        after a reboot) they are re-sent at most every FEEDBACK_RESEND_S.

        ``frost``: the house is really freezing.  Heating that the gateway
        frost protection has switched on is then left on.
        """
        target = float(round(self.clamp_target(target)))
        if not enabled and self._sent_target is not None:
            # with heating disabled the target is not used: keep the last one
            # sent, so a setpoint that moves during a pause (low-load off phase,
            # overshoot block) does not cost a flash write.  The new value goes
            # out together with the next enable.
            target = self._sent_target
        now = time.monotonic()
        current_enabled = _get(self.settings, "heating", "enabled")
        current_target = _float(_get(self.settings, "heating", "target"))

        changed = enabled != self._sent_enabled or target != self._sent_target
        drift = bool(self.settings) and (
            (current_enabled is not None and bool(current_enabled) != enabled)
            or (current_target is not None and abs(current_target - target) > 0.01)
            or self.regulators_enabled
        )
        if not changed and frost and not enabled:
            return False
        if not changed and not (drift and now - self._sent_at >= FEEDBACK_RESEND_S):
            return False

        payload: dict[str, Any] = {"heating": {"enabled": enabled, "target": target}}
        if self.regulators_enabled:
            # the target is the flow setpoint only with the gateway regulators off
            _LOGGER.info("Disabling OTGateway equitherm/PID: this integration drives the flow setpoint")
            payload["equitherm"] = {"enabled": False}
            payload["pid"] = {"enabled": False}
            payload["heating"]["turbo"] = False

        self._sent_enabled = enabled
        self._sent_target = target
        self._sent_at = now
        await self.async_publish_settings(payload)
        return True

    async def async_feed_indoor(self, room: Optional[float], last_room: Optional[float]) -> None:
        """Give the gateway the room temperature when it has none of its own.

        A manual "Indoor temp" sensor of the gateway reads 0 °C until somebody
        sends a value, also after every power cut.  The gateway takes that for
        frost: with heating off it switches heating on after 10 minutes, we
        switch it off again, and the burner lights for a few seconds every
        10 minutes.  A fixed value is wrong too: the gateway would not see a
        real frost.  So a value that is 0, or has not moved for hours, is taken
        over and follows the room; one kept up to date by an automation is left
        alone.  Not a setting: nothing is written to the flash, and the gateway
        ignores it for the other types of sensor.

        ``last_room`` is the last known reading: without a current one it is
        still better than 0 °C.
        """
        data = self.sensors.get(GATEWAY_INDOOR_SENSOR)
        if not data or data.get("connected") is False:
            return
        reported = _float(data.get("value"))
        if reported is None:
            return
        now = time.monotonic()
        if reported != self._indoor_reported:
            self._indoor_reported, self._indoor_changed_at = reported, now
        if reported == 0:
            self.feeds_indoor = True
            room = room if room is not None else last_room
        elif not self.feeds_indoor:
            if now - self._indoor_changed_at < GATEWAY_INDOOR_FROZEN_S:
                return
            self.feeds_indoor = True
            self._indoor_sent.clear()
        elif self._indoor_sent and all(abs(reported - sent) > 0.02 for sent in self._indoor_sent):
            self.feeds_indoor = False  # somebody else sets it now
        if not self.feeds_indoor or room is None:
            return
        value = round(room, 1)
        if abs(reported - value) < 0.05 or (
            self._indoor_sent and value == self._indoor_sent[-1] and now - self._indoor_sent_at < FEEDBACK_RESEND_S
        ):
            return
        if not self._indoor_sent:
            self._indoor_sent.append(reported)
        self._indoor_sent.append(value)
        self._indoor_sent_at = now
        await mqtt.async_publish(
            self.hass, f"{self.prefix}/sensors/{GATEWAY_INDOOR_SENSOR}/set", json.dumps({"value": value}), qos=1, retain=False
        )
