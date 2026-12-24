"""A button that fires a test alert, to try out automations."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import P2000ConfigEntry
from .entity import P2000Entity
from .event import test_signal


async def async_setup_entry(
    hass: HomeAssistant,
    entry: P2000ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([P2000TestButton(entry)])


class P2000TestButton(P2000Entity, ButtonEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:bell-ring-outline"

    def __init__(self, entry: P2000ConfigEntry) -> None:
        super().__init__(entry)
        self._attr_name = f"{self._base_name} testmelding"
        self._attr_unique_id = f"p2000_{entry.entry_id}_test"
        self._entry_id = entry.entry_id

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        async_dispatcher_send(self.hass, test_signal(self._entry_id))
