"""One shared fetch per P2000 feed, for every config entry that reads it.

Elke config entry heeft zijn eigen filters, maar ze lezen allemaal dezelfde
feed. Bij vijf entries met elk een eigen polling waren dat 600 verzoeken per
uur voor vijf keer dezelfde inhoud. Daarom haalt één coordinator per feed op,
en filtert iedere entry dat gedeelde resultaat zelf.

`capcodes` is daarbij de uitzondering: dat filter werkt wél serverzijdig en
levert een heel ander venster (tot een week terug, tegen de laatste minuten
zonder filter). Entries met capcodes krijgen dus een coordinator per set
capcodes.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import P2000Api, P2000CommunicationError, P2000Feed, P2000Filter
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Het interval loopt vanaf het einde van een ronde. Een trage ronde (20 s
# primair plus de backups) schuift de volgende dus op in plaats van ermee te
# botsen, zoals bij de oude polling per sensor.
UPDATE_INTERVAL = timedelta(seconds=30)


class P2000Coordinator(DataUpdateCoordinator[P2000Feed]):
    """Fetch one P2000 feed for all config entries that share it."""

    def __init__(self, hass: HomeAssistant, capcodes: tuple[str, ...]) -> None:
        super().__init__(
            hass,
            _LOGGER,
            # Gedeeld over entries, dus van geen enkele entry in het
            # bijzonder: het opruimen gebeurt via de referenties hieronder.
            config_entry=None,
            name=f"P2000 ({', '.join(capcodes)})" if capcodes else "P2000",
            update_interval=UPDATE_INTERVAL,
        )
        self.capcodes = capcodes
        self.entry_ids: set[str] = set()
        self.first_refresh: asyncio.Task | None = None
        self.api = P2000Api(async_get_clientsession(hass))

    async def _async_update_data(self) -> P2000Feed:
        try:
            return await self.api.fetch_feed(self.capcodes)
        except P2000CommunicationError as exc:
            raise UpdateFailed(str(exc)) from exc


@dataclass
class P2000Data:
    """What one config entry needs at runtime."""

    coordinator: P2000Coordinator
    filter: P2000Filter


type P2000ConfigEntry = ConfigEntry[P2000Data]


@callback
def async_acquire_coordinator(
    hass: HomeAssistant, capcodes: tuple[str, ...], entry_id: str
) -> P2000Coordinator:
    """Return the coordinator for `capcodes`, creating it on first use."""
    coordinators: dict[tuple[str, ...], P2000Coordinator] = hass.data.setdefault(
        DOMAIN, {}
    )
    coordinator = coordinators.get(capcodes)
    if coordinator is None:
        coordinator = coordinators[capcodes] = P2000Coordinator(hass, capcodes)
        # Niet afwachten: de primaire API kan 20 s nodig hebben, en de
        # sensoren hebben hun laatste waarde toch al terug. Het opzetten van
        # de integratie (en dus het opstarten van Home Assistant) hoeft daar
        # niet op te wachten.
        coordinator.first_refresh = hass.async_create_background_task(
            coordinator.async_refresh(), f"{coordinator.name} first refresh"
        )
    coordinator.entry_ids.add(entry_id)
    return coordinator


async def async_release_coordinator(
    hass: HomeAssistant, coordinator: P2000Coordinator, entry_id: str
) -> None:
    """Drop `entry_id`'s claim; shut the coordinator down when none is left."""
    coordinator.entry_ids.discard(entry_id)
    if coordinator.entry_ids:
        return

    coordinators = hass.data.get(DOMAIN, {})
    if coordinators.get(coordinator.capcodes) is coordinator:
        del coordinators[coordinator.capcodes]
    if coordinator.first_refresh is not None and not coordinator.first_refresh.done():
        coordinator.first_refresh.cancel()
    await coordinator.async_shutdown()
