"""Gemeinsame Basis aller Entitäten."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SecvestCoordinator


class SecvestEntity(CoordinatorEntity[SecvestCoordinator]):
    """Entität am Gerät der Anlage."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SecvestCoordinator, key: str) -> None:
        """Setzt eindeutige ID und Gerät."""
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
            name="Secvest",
            manufacturer="ABUS",
            model="Secvest",
            configuration_url=f"https://{coordinator.api.host}:{coordinator.api.port}",
        )
