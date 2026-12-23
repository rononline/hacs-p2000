"""Shared base for the P2000 entities of one config entry."""
from __future__ import annotations

from homeassistant.const import CONF_ICON
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEFAULT_ICON, DEFAULT_NAME, DOMAIN
from .coordinator import P2000ConfigEntry, P2000Coordinator


class P2000Entity(CoordinatorEntity[P2000Coordinator]):
    """An entity that filters the shared feed with its entry's filters."""

    # Elke melding draagt de volledige lijst capcodes (met omschrijving) en
    # de ruwe brontekst mee. Handig in een automatisering, maar zonder deze
    # uitzondering ging dat bij elke melding ook de recorder-database in.
    _unrecorded_attributes = frozenset({"capcodes", "capstring", "details"})

    def __init__(self, entry: P2000ConfigEntry) -> None:
        super().__init__(entry.runtime_data.coordinator)
        config = {**entry.data, **entry.options}
        self._filter = entry.runtime_data.filter
        # De titel van de entry, niet het veld `name`: zo werkt de gewone
        # "Naam wijzigen" van Home Assistant, en die herlaadt de entry.
        self._base_name = entry.title or DEFAULT_NAME
        self._attr_icon = config.get(CONF_ICON) or DEFAULT_ICON
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=self._base_name,
            manufacturer="AlarmeringDroid",
            model="P2000 Sensor",
        )
