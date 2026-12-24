"""One shared fetch per P2000 feed, for every config entry that reads it.

Elke config entry heeft zijn eigen filters, maar ze lezen allemaal dezelfde
feed. Bij vijf entries met elk een eigen polling waren dat 600 verzoeken per
uur voor vijf keer dezelfde inhoud. Daarom haalt één coordinator per feed op,
en filtert iedere entry dat gedeelde resultaat zelf.

`capcodes` is daarbij de uitzondering: dat filter werkt wél serverzijdig en
levert een heel ander venster (tot een week terug, tegen de laatste minuten
zonder filter). Entries met capcodes krijgen dus een coordinator per set
capcodes. Die delen wel één `P2000Api`: de backups (zonder serverzijdig
filter) worden zo één keer per ronde opgehaald, en een storing van de
primaire API zet ze allemaal tegelijk in de wacht.

Daarnaast is er één live stream (V-P2000, zie stream.py). Elk bericht daaruit
gaat meteen naar alle coordinators, die het naast hun laatst gepollde feed
leggen. Het pollen loopt gewoon door: de stream komt van één ontvanger en
mist soms een regio, de gepollde bron vult dat aan.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import P2000Api, P2000CommunicationError, P2000Feed, P2000Filter
from .const import DOMAIN
from .stream import P2000Stream

_LOGGER = logging.getLogger(__name__)

# Het interval loopt vanaf het einde van een ronde. Een trage ronde (20 s
# primair plus de backups) schuift de volgende dus op in plaats van ermee te
# botsen, zoals bij de oude polling per sensor.
UPDATE_INTERVAL = timedelta(seconds=30)
# Een storing van een paar minuten is normaal (de bronnen zijn hobbyprojecten
# en een nieuwsfeed) en staat al in het log. Pas als geen enkele bron meer
# antwoordt, en dat een uur lang, komt er een melding onder Reparaties.
ISSUE_AFTER = timedelta(hours=1)
ISSUE_SOURCES_UNAVAILABLE = "sources_unavailable"
DATA_API = f"{DOMAIN}_api"
DATA_STREAM = f"{DOMAIN}_stream"


class P2000Coordinator(DataUpdateCoordinator[P2000Feed]):
    """Fetch one P2000 feed for all config entries that share it."""

    def __init__(
        self, hass: HomeAssistant, capcodes: tuple[str, ...], stream: P2000Stream
    ) -> None:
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
        self.api: P2000Api = hass.data.get(DATA_API) or hass.data.setdefault(
            DATA_API, P2000Api(async_get_clientsession(hass))
        )
        self._failing_since: datetime | None = None
        self.issue_raised = False
        self.stream = stream
        self._polled: P2000Feed | None = None
        self.remove_stream_listener = stream.add_listener(self._stream_update)

    def _feed(self) -> P2000Feed:
        polled = self._polled
        return P2000Feed(
            polled.source if polled else "vp2000",
            polled.incidents if polled else (),
            live=self.stream.alerts(),
        )

    async def _async_update_data(self) -> P2000Feed:
        try:
            self._polled = await self.api.fetch_feed(self.capcodes)
        except P2000CommunicationError as exc:
            if not self.stream.connected:
                self._note_failure(str(exc))
                raise UpdateFailed(str(exc)) from exc
            # De stream werkt nog: daarop doorgaan, met de laatst gepollde
            # meldingen als geschiedenis.
        self._failing_since = None
        if self.issue_raised:
            self.clear_issue()
        return self._feed()

    @callback
    def _stream_update(self) -> None:
        """A message from the stream: update the entities right away."""
        if not self.last_update_success:
            # Ook de foutstatus opheffen (dat verschuift eenmalig de timer).
            self.async_set_updated_data(self._feed())
            return
        # Niet async_set_updated_data: die schuift de volgende ophaalronde
        # op, en met een bericht om de paar seconden kwam die er nooit.
        self.data = self._feed()
        self.async_update_listeners()

    def _note_failure(self, error: str) -> None:
        now = dt_util.utcnow()
        if self._failing_since is None:
            self._failing_since = now
        elif not self.issue_raised and now - self._failing_since >= ISSUE_AFTER:
            self.issue_raised = True
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_SOURCES_UNAVAILABLE,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_SOURCES_UNAVAILABLE,
                translation_placeholders={
                    "since": dt_util.as_local(self._failing_since).strftime(
                        "%d-%m-%Y %H:%M"
                    ),
                    "error": error,
                },
            )

    @callback
    def clear_issue(self) -> None:
        self.issue_raised = False
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SOURCES_UNAVAILABLE)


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
    stream: P2000Stream | None = hass.data.get(DATA_STREAM)
    if stream is None:
        stream = hass.data[DATA_STREAM] = P2000Stream(
            hass, async_get_clientsession(hass)
        )
        stream.start()
    coordinator = coordinators.get(capcodes)
    if coordinator is None:
        coordinator = coordinators[capcodes] = P2000Coordinator(
            hass, capcodes, stream
        )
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
    if coordinator.issue_raised:
        coordinator.clear_issue()
    coordinator.remove_stream_listener()
    if not coordinators:
        hass.data.pop(DATA_API, None)
        if (stream := hass.data.pop(DATA_STREAM, None)) is not None:
            stream.stop()
    await coordinator.async_shutdown()
