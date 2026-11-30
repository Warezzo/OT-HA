"""Fixtures for Home Assistant tests."""

import asyncio

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util.async_ import get_scheduled_timer_handles

from custom_components.otgateway_thermostat.const import DOMAIN


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/ from the repository."""
    yield


def _is_mqtt_client_timer(handle: asyncio.TimerHandle) -> bool:
    """Timers scheduled by Home Assistant's MQTT client (not by this integration)."""
    callback = getattr(handle, "_callback", None)
    owner = getattr(callback, "__self__", None)
    module = type(owner).__module__ if owner is not None else getattr(callback, "__module__", "")
    return (module or "").startswith("homeassistant.components.mqtt")


@pytest.fixture
async def mqtt_mock(hass: HomeAssistant, mqtt_mock):
    """The plugin's MQTT mock, shut down cleanly at the end of the test.

    With the mocked paho client the MQTT socket is never closed, so on some
    Home Assistant versions the MQTT client's own periodic timer is still
    scheduled when the test ends and the plugin fails the test for a
    lingering timer.  Our entry and the MQTT entry are unloaded the normal
    way, then only timers that belong to the MQTT client are cancelled: the
    lingering-timer check keeps applying to everything this integration
    schedules.
    """
    yield mqtt_mock
    for domain in (DOMAIN, "mqtt"):
        for entry in hass.config_entries.async_entries(domain):
            if entry.state is ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for handle in get_scheduled_timer_handles(hass.loop):
        if not handle.cancelled() and _is_mqtt_client_timer(handle):
            handle.cancel()
