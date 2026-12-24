"""Every new matching P2000 alert as an event.

De sensor toont de laatste melding, maar een nieuwe melding met precies
dezelfde tekst als de vorige verandert zijn toestand niet. Een automatisering
op de sensor mist die dus. Deze entiteit vuurt per nieuwe melding.

Wanneer is een melding nieuw?

- Niet eerder gezien, op id én op tekst: dezelfde melding via een andere
  bron (stream, AlarmeringDroid, RSS) heeft een ander id, maar dezelfde
  tekst. Dezelfde tekst binnen tien minuten is dezelfde melding (ook een
  herhaalde oproep); later is het een nieuwe. Wat gezien is, wordt bewaard,
  dus ook over een herstart heen.
- En recent: bij de eerste blik op een bron (na een herstart, een gewijzigd
  filter of een wissel van bron) gaan alleen meldingen van hooguit vijf
  minuten oud af. Zo gaat een melding die tijdens een herstart binnenkwam
  alsnog af, en een melding van een uur geleden niet.

Ontdubbelen en de vijf minuten komen uit V-P2000 van BigDaddy-NL (MIT).
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import (
    P2000Feed,
    alert_fingerprint,
    alert_time,
    find_alerts,
    normalize_text,
    same_alert_time,
)
from .const import DOMAIN
from .coordinator import P2000ConfigEntry
from .entity import P2000Entity

EVENT_ALERT = "melding"
# Per melding een id en een tekst, en ruim meer dan er in een feed passen (de
# stream bewaart er 500, het pollen levert er tot ~100): een melding die nog
# in de feed staat mag niet vergeten zijn, anders gaat hij opnieuw af.
_SEEN_LIMIT = 2000
RECENT = timedelta(minutes=5)
# Meer dan dit in één ronde is geen burst maar een vergissing (een filter
# dat ineens alles doorlaat): dan alleen de nieuwste.
_MAX_PER_UPDATE = 10
STORAGE_VERSION = 1


def seen_store(hass: HomeAssistant, entry_id: str) -> Store[dict]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.gezien")


def test_signal(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_test"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: P2000ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    store = seen_store(hass, entry.entry_id)
    stored = await store.async_load() or {}
    async_add_entities([P2000AlertEvent(entry, store, stored)])


class P2000AlertEvent(P2000Entity, EventEntity):
    _attr_translation_key = "alert"

    def __init__(
        self, entry: P2000ConfigEntry, store: Store[dict], stored: dict
    ) -> None:
        super().__init__(entry)
        self._attr_event_types = [EVENT_ALERT]
        self._attr_name = f"{self._base_name} melding"
        self._attr_unique_id = f"p2000_{entry.entry_id}_melding"
        self._entry_id = entry.entry_id
        self._store = store
        self._seen: OrderedDict[str, None] = OrderedDict.fromkeys(
            stored.get("gezien", [])
        )
        # Tekst -> tijdstip (of None) van de melding met die tekst.
        self._texts: OrderedDict[str, str | None] = OrderedDict(
            stored.get("teksten", {})
        )
        self._primed: set[str] = set()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, test_signal(self._entry_id), self._fire_test
            )
        )
        if self.coordinator.data is not None:
            self._observe(self.coordinator.data)

    async def async_will_remove_from_hass(self) -> None:
        await self._store.async_save(self._stored())

    @property
    def available(self) -> bool:
        # Een event-entiteit die bij een storing unavailable wordt, springt
        # daarna terug naar haar laatste tijdstempel. Een automatisering op
        # die toestandswijziging zou dan een oude melding opnieuw versturen.
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        if self.coordinator.last_update_success and self.coordinator.data:
            self._observe(self.coordinator.data)

    def _stored(self) -> dict:
        return {"gezien": list(self._seen), "teksten": dict(self._texts)}

    def _is_seen(self, fingerprint: str, text: str, timestamp: datetime | None) -> bool:
        if fingerprint in self._seen:
            return True
        if not text or text not in self._texts:
            return False
        earlier = self._texts[text]
        return same_alert_time(
            datetime.fromisoformat(earlier) if earlier else None, timestamp
        )

    def _remember(self, fingerprint: str, text: str, timestamp: datetime | None) -> None:
        self._seen[fingerprint] = None
        if text:
            self._texts[text] = timestamp.isoformat() if timestamp else None
            self._texts.move_to_end(text)

    def _observe(self, feed: P2000Feed) -> None:
        """Fire for every alert not seen before, oldest first."""
        now = dt_util.now()
        new = []
        sources = set()
        changed = False
        for alert in find_alerts(feed, self._filter):
            sources.add(alert["source"])
            fingerprint = alert_fingerprint(alert)
            text = normalize_text(alert.get("melding"))
            timestamp = alert_time(alert)
            if self._is_seen(fingerprint, text, timestamp):
                continue
            changed = True
            self._remember(fingerprint, text, timestamp)
            if alert.get("laat"):
                continue  # te laat doorgestuurd: geschiedenis, geen alarm
            if alert["source"] not in self._primed and (
                timestamp is None or now - timestamp > RECENT
            ):
                continue
            new.append(alert)

        self._primed |= sources
        if not changed:
            return
        for remembered in (self._seen, self._texts):
            while len(remembered) > _SEEN_LIMIT:
                remembered.popitem(last=False)
        self._store.async_delay_save(self._stored, 5)

        for alert in reversed(new[:_MAX_PER_UPDATE]):
            self._trigger_event(EVENT_ALERT, alert)
            self.async_write_ha_state()

    @callback
    def _fire_test(self) -> None:
        now = dt_util.now()
        text = "P 1 TEST Testmelding van de P2000-integratie"
        self._trigger_event(
            EVENT_ALERT,
            {
                "id": f"test-{now.timestamp():.0f}",
                "melding": text,
                "tekstmelding": text,
                "dienstid": "2",
                "dienst": "Brandweer",
                "regio": "",
                "plaats": "Test",
                "capcode": "",
                "capcodes": [],
                "prio": "P1",
                "prio1": "1",
                "datum": now.date().isoformat(),
                "tijd": now.isoformat(),
                "latitude": None,
                "longitude": None,
                "source": "test",
            },
        )
        self.async_write_ha_state()
