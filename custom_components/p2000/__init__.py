"""The P2000 integration."""
from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .api import P2000Filter
from .coordinator import (
    P2000ConfigEntry,
    P2000Data,
    async_acquire_coordinator,
    async_release_coordinator,
)
from .event import seen_store

PLATFORMS = [Platform.SENSOR, Platform.EVENT, Platform.BUTTON, Platform.GEO_LOCATION]


async def async_setup_entry(hass: HomeAssistant, entry: P2000ConfigEntry) -> bool:
    p2000_filter = P2000Filter.from_config(
        {**entry.data, **entry.options},
        center=(hass.config.latitude, hass.config.longitude),
    )
    coordinator = async_acquire_coordinator(
        hass, p2000_filter.capcodes, entry.entry_id
    )
    entry.runtime_data = P2000Data(coordinator, p2000_filter)

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await async_release_coordinator(hass, coordinator, entry.entry_id)
        raise

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: P2000ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await async_release_coordinator(
            hass, entry.runtime_data.coordinator, entry.entry_id
        )
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: P2000ConfigEntry) -> None:
    """Forget which alerts this entry has seen."""
    await seen_store(hass, entry.entry_id).async_remove()


async def _async_update_listener(
    hass: HomeAssistant, entry: P2000ConfigEntry
) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
