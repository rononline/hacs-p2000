"""Every new matching P2000 alert as an event.

De sensor toont de laatste melding, maar een nieuwe melding met precies
dezelfde tekst als de vorige verandert zijn toestand niet. Een automatisering
op de sensor mist die dus. Deze entiteit vuurt per nieuwe melding.
"""
from __future__ import annotations

from collections import OrderedDict

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import P2000Feed, alert_fingerprint, find_alert
from .coordinator import P2000ConfigEntry
from .entity import P2000Entity

EVENT_ALERT = "melding"
# Genoeg om een melding die even uit de feed valt en terugkomt (of een
# heropgestuurd incident) niet opnieuw te melden.
_SEEN_LIMIT = 200


async def async_setup_entry(
    hass: HomeAssistant,
    entry: P2000ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([P2000AlertEvent(entry)])


class P2000AlertEvent(P2000Entity, EventEntity):
    _attr_translation_key = "alert"

    def __init__(self, entry: P2000ConfigEntry) -> None:
        super().__init__(entry)
        self._attr_event_types = [EVENT_ALERT]
        self._attr_name = f"{self._base_name} melding"
        self._attr_unique_id = f"p2000_{entry.entry_id}_melding"
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._source: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.coordinator.data is not None:
            self._observe(self.coordinator.data)

    @property
    def available(self) -> bool:
        # Een event-entiteit die bij een storing unavailable wordt, springt
        # daarna terug naar haar laatste tijdstempel. Een automatisering op
        # die toestandswijziging zou dan een oude melding opnieuw versturen.
        return True

    @callback
    def _handle_coordinator_update(self) -> None:
        if (
            self.coordinator.last_update_success
            and self.coordinator.data
            and self._observe(self.coordinator.data)
        ):
            self.async_write_ha_state()

    def _observe(self, feed: P2000Feed) -> bool:
        """Fire for an alert not seen before; return whether it fired."""
        alert = find_alert(feed, self._filter)
        if alert is None:
            return False

        fingerprint = alert_fingerprint(alert)
        if fingerprint in self._seen:
            return False

        # Geen melding bij de eerste blik na het (her)starten of herladen:
        # de nieuwste match is dan meestal een oude melding, zeker na een
        # gewijzigd filter. Hetzelfde bij een wissel van bron: de RSS en de
        # primaire API beschrijven dezelfde melding anders, en zonder deze
        # regel zou elke wissel een dubbele melding geven.
        baseline = self._source is None or self._source != alert["source"]
        self._source = alert["source"]
        self._seen[fingerprint] = None
        while len(self._seen) > _SEEN_LIMIT:
            self._seen.popitem(last=False)

        if baseline:
            return False

        self._trigger_event(EVENT_ALERT, alert)
        return True
