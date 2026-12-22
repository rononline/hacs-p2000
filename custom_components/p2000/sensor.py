"""The latest matching P2000 alert as a sensor."""
from __future__ import annotations

import logging

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .api import P2000Feed, find_alert
from .coordinator import P2000ConfigEntry
from .entity import P2000Entity

_LOGGER = logging.getLogger(__name__)
_MAX_STATE_LENGTH = 255


async def async_setup_entry(
    hass: HomeAssistant,
    entry: P2000ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    # Geen update_before_add: de coordinator haalt op de achtergrond op, en
    # tot die tijd toont de sensor zijn laatst bekende melding.
    async_add_entities([P2000Sensor(entry)])


class P2000Sensor(P2000Entity, RestoreEntity, SensorEntity):
    def __init__(self, entry: P2000ConfigEntry) -> None:
        super().__init__(entry)
        self._attr_name = self._base_name
        self._attr_unique_id = f"p2000_{entry.entry_id}"
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}

    async def async_added_to_hass(self) -> None:
        """Restore the latest alert after a restart or config reload."""
        await super().async_added_to_hass()

        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.state not in (
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
        ):
            self._attr_native_value = last_state.state
            self._attr_extra_state_attributes = {
                key: value
                for key, value in last_state.attributes.items()
                if key not in ("friendly_name", "icon")
            }

        # Een coordinator die al door een andere entry gedeeld wordt, heeft
        # misschien al een verse feed: dan die gebruiken.
        if self.coordinator.data is not None:
            self._apply(self.coordinator.data)

    @property
    def available(self) -> bool:
        # Een tijdelijke storing mag de laatst ontvangen melding niet
        # vervangen door unavailable; zonder melding is er niets te tonen.
        return (
            self.coordinator.last_update_success
            or self._attr_native_value is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        if self.coordinator.last_update_success and self.coordinator.data:
            self._apply(self.coordinator.data)
        self.async_write_ha_state()

    def _apply(self, feed: P2000Feed) -> None:
        alert = find_alert(feed, self._filter)
        if alert is None:
            # Een bereikbare bron zonder match is geen storing: de laatste
            # melding blijft staan.
            return

        text = alert.get("tekstmelding") or alert.get("melding")
        if not text:
            _LOGGER.debug("P2000-melding zonder tekst overgeslagen: %s", alert)
            return

        self._attr_extra_state_attributes = alert
        self._attr_native_value = text[:_MAX_STATE_LENGTH]
