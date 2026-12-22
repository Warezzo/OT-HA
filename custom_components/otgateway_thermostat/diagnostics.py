"""Diagnostics download.

The file is meant to be attached to public issues: who is home and anything
that looks like a credential or a network address is left out.
"""

from __future__ import annotations

import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from . import OTGThermostatConfigEntry
from .const import CONF_PERSONS
from .planner import TargetReason

# target reasons that tell nobody is home
_PRIVATE_REASONS = (TargetReason.AWAY, TargetReason.ARRIVING)
_PRIVATE_KEYS = frozenset({CONF_PERSONS, "anyone_home", "empty_since", "eta_min", "nearest_km"})
# whole words of a key, so "user" and "mqttUser" match but "min_flow" does not
_SECRET_WORDS = frozenset(
    {"user", "username", "login", "auth", "key", "server", "host", "hostname", "ip", "mac", "gateway", "subnet", "dns"}
)
_SECRET_PARTS = ("pass", "secret", "token", "ssid")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")


def _is_private(key: str) -> bool:
    if key in _PRIVATE_KEYS or any(part in key.lower() for part in _SECRET_PARTS):
        return True
    return any(word.lower() in _SECRET_WORDS for word in _WORD.findall(key))


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            # the gateway sections of diagnostics() are data, not an address
            k: REDACTED if v not in (None, "") and not str(k).startswith("gateway_") and _is_private(str(k)) else _redact(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return REDACTED if value in _PRIVATE_REASONS else value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: OTGThermostatConfigEntry
) -> dict[str, Any]:
    return _redact(
        {
            "entry_data": dict(entry.data),
            "entry_options": dict(entry.options),
            "runtime": entry.runtime_data.diagnostics(),
        }
    )
