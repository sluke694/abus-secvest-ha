"""ABUS Secvest lokal in Home Assistant."""

from __future__ import annotations

from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
    Platform,
)
from homeassistant.core import HomeAssistant

from .api import SecvestApi
from .const import CONF_FINGERPRINT
from .coordinator import SecvestConfigEntry, SecvestCoordinator

PLATFORMS = [Platform.ALARM_CONTROL_PANEL, Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: SecvestConfigEntry) -> bool:
    """Verbindet sich mit der Anlage und legt die Entitäten an."""
    api = SecvestApi(
        entry.data[CONF_HOST],
        entry.data[CONF_PORT],
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data[CONF_FINGERPRINT],
    )
    coordinator = SecvestCoordinator(hass, entry, api)
    entry.async_on_unload(api.close)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SecvestConfigEntry) -> bool:
    """Entfernt die Entitäten; die Verbindung schließt async_on_unload."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
