"""Recent matching P2000 alerts on the Home Assistant map.

Alleen als de optie "Toon meldingen op de kaart" aan staat. Elke recente
melding met coördinaten wordt een tijdelijke `geo_location`-entiteit die
verdwijnt zodra de melding uit de feed valt of te oud wordt. Op de kaart:
een kaartkaart met `geo_location_sources: [p2000]`.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.components.geo_location import GeolocationEvent
from homeassistant.const import UnitOfLength
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import alert_fingerprint, find_alerts
from .const import CONF_MAP, DEFAULT_ICON
from .coordinator import P2000ConfigEntry

SOURCE = "p2000"
MAX_ALERTS = 20
MAX_AGE = timedelta(hours=2)
# Kaartentiteiten hebben zelf al `source`, `latitude` en `longitude`; de
# rest van de melding gaat als extra attributen mee.
_ATTRIBUTES = (
    "tekstmelding",
    "dienst",
    "regio",
    "plaats",
    "prio",
    "tijd",
    "capcode",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: P2000ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    if not {**entry.data, **entry.options}.get(CONF_MAP):
        return

    manager = _MapManager(entry, async_add_entities)
    entry.async_on_unload(
        entry.runtime_data.coordinator.async_add_listener(manager.async_update)
    )
    manager.async_update()


def _is_recent(alert, now) -> bool:
    try:
        timestamp = datetime.fromisoformat(alert["tijd"])
    except (TypeError, ValueError):
        return True
    if timestamp.tzinfo is None:
        return True
    return now - timestamp <= MAX_AGE


class _MapManager:
    """Keep one map entity per recent matching alert."""

    def __init__(self, entry: P2000ConfigEntry, async_add_entities) -> None:
        self._entry = entry
        self._add = async_add_entities
        self._entities: dict[str, P2000Location] = {}

    @callback
    def async_update(self) -> None:
        coordinator = self._entry.runtime_data.coordinator
        if not coordinator.last_update_success or coordinator.data is None:
            # Bij een storing de kaart laten staan zoals hij was.
            return

        now = dt_util.now()
        current: dict[str, dict] = {}
        for alert in find_alerts(coordinator.data, self._entry.runtime_data.filter):
            if alert["latitude"] is None or not _is_recent(alert, now):
                continue
            current[alert_fingerprint(alert)] = alert
            if len(current) >= MAX_ALERTS:
                break

        for key in list(self._entities):
            if key not in current:
                self._entities.pop(key).async_remove_self()

        new = []
        for key, alert in current.items():
            if key in self._entities:
                self._entities[key].async_set_alert(alert)
            else:
                self._entities[key] = entity = P2000Location(alert)
                new.append(entity)
        if new:
            self._add(new)


class P2000Location(GeolocationEvent):
    _attr_should_poll = False
    _attr_source = SOURCE
    _attr_icon = DEFAULT_ICON
    _attr_unit_of_measurement = UnitOfLength.KILOMETERS

    def __init__(self, alert: dict) -> None:
        # Geen unique_id: deze entiteiten zijn tijdelijk en horen niet in
        # het entiteitenregister te blijven hangen.
        self._apply(alert)

    def _apply(self, alert: dict) -> None:
        self._attr_name = alert["tekstmelding"][:100] or "P2000"
        self._attr_latitude = alert["latitude"]
        self._attr_longitude = alert["longitude"]
        self._attr_distance = alert.get("afstand_km")
        self._attr_extra_state_attributes = {
            key: alert[key] for key in _ATTRIBUTES if alert.get(key)
        }

    @callback
    def async_set_alert(self, alert: dict) -> None:
        self._apply(alert)
        if self.hass is not None:
            self.async_write_ha_state()

    @callback
    def async_remove_self(self) -> None:
        if self.hass is not None:
            self.hass.async_create_task(self.async_remove(force_remove=True))
