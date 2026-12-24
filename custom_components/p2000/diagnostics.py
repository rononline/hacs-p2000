"""Diagnostics: what a bug report needs, without the home location."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .api import find_alert
from .coordinator import P2000ConfigEntry

# De thuislocatie, en de afstand tot een melding waarmee je die terugrekent.
TO_REDACT = {"center", "afstand_km"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: P2000ConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data.coordinator
    p2000_filter = entry.runtime_data.filter
    feed = coordinator.data

    return async_redact_data(
        {
            "config": {**entry.data, **entry.options},
            "filter": {
                **asdict(p2000_filter),
                "services": sorted(p2000_filter.services),
            },
            "coordinator": {
                "name": coordinator.name,
                "capcodes": list(coordinator.capcodes),
                "shared_by_entries": len(coordinator.entry_ids),
                "last_update_success": coordinator.last_update_success,
                "last_exception": (
                    str(coordinator.last_exception)
                    if coordinator.last_exception
                    else None
                ),
                **coordinator.api.status(),
            },
            "stream": coordinator.stream.status(),
            "feed": (
                {
                    "source": feed.source,
                    "incidents": len(feed.incidents),
                    "live": len(feed.live),
                    "match": find_alert(feed, p2000_filter),
                }
                if feed is not None
                else None
            ),
        },
        TO_REDACT,
    )
