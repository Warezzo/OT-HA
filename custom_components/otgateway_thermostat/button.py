"""Reset learning button."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import OTGThermostatConfigEntry
from .entity import OTGThermostatEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OTGThermostatConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ResetLearningButton(entry.runtime_data)])


class ResetLearningButton(OTGThermostatEntity, ButtonEntity):
    _attr_translation_key = "reset_learning"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, thermostat) -> None:
        super().__init__(thermostat, "reset_learning")

    async def async_press(self) -> None:
        await self.thermostat.async_reset_learning(curve=True, heat_up=True)
