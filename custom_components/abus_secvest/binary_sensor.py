"""Melder sowie Sammelmeldungen für Störung und Alarm."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import FAULT_ZONE_OPEN, Message, Zone
from .coordinator import SecvestConfigEntry, SecvestCoordinator
from .entity import SecvestEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SecvestConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Legt die Sensoren an, auch für später hinzugefügte Melder."""
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def add_new_zones() -> None:
        new = [z for z in coordinator.data.zones.values() if z.id not in known]
        known.update(z.id for z in new)
        if new:
            async_add_entities(SecvestZoneSensor(coordinator, z) for z in new)

    async_add_entities(
        [SecvestFaultSensor(coordinator), SecvestAlarmSensor(coordinator)]
    )
    add_new_zones()
    entry.async_on_unload(coordinator.async_add_listener(add_new_zones))


class SecvestZoneSensor(SecvestEntity, BinarySensorEntity):
    """Ein Melder: an = offen."""

    # Die Anlage verrät nicht, ob es Tür, Fenster oder Bewegungsmelder ist.
    _attr_device_class = BinarySensorDeviceClass.OPENING

    def __init__(self, coordinator: SecvestCoordinator, zone: Zone) -> None:
        """Benennt sich nach dem Melder."""
        super().__init__(coordinator, f"zone_{zone.id}")
        self._zone_id = zone.id
        self._attr_name = zone.name

    @property
    def available(self) -> bool:
        """Verfügbar, solange die Anlage den Melder meldet."""
        return super().available and self._zone_id in self.coordinator.data.zones

    @property
    def is_on(self) -> bool | None:
        """Offen oder geschlossen; andere Zustände (z. B. Sabotage) sind unbekannt."""
        state = self.coordinator.data.zones[self._zone_id].state
        return {"open": True, "closed": False}.get(state)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Rohzustand und Zuordnung."""
        data = self.coordinator.data
        zone = data.zones[self._zone_id]
        return {
            "melder": zone.id,
            "teilbereiche": [
                p.name for p in data.partitions.values() if zone in data.zones_of(p)
            ],
            "zustand": zone.state,
            "ausgeblendet": zone.omitted,
            "intern_ueberwacht": zone.inner,
        }


class SecvestFaultSensor(SecvestEntity, BinarySensorEntity):
    """An, sobald die Anlage eine Störung meldet."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "fault"

    def __init__(self, coordinator: SecvestCoordinator) -> None:
        """Ein Sensor je Anlage."""
        super().__init__(coordinator, "fault")

    @property
    def _messages(self) -> list[Message]:
        # Offene Melder sind keine Störung und haben eigene Sensoren.
        return [m for m in self.coordinator.data.faults if m.type != FAULT_ZONE_OPEN]

    @property
    def is_on(self) -> bool:
        """Mindestens eine Störung."""
        return bool(self._messages)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Texte der Anlage."""
        return {"meldungen": [m.text for m in self._messages]}


class SecvestAlarmSensor(SecvestEntity, BinarySensorEntity):
    """An, solange ein Alarm ansteht."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_translation_key = "alarm"

    def __init__(self, coordinator: SecvestCoordinator) -> None:
        """Ein Sensor je Anlage."""
        super().__init__(coordinator, "alarm")

    @property
    def is_on(self) -> bool:
        """Alarm in der Alarmliste oder im Zustand eines Teilbereichs."""
        data = self.coordinator.data
        return bool(data.alarms) or any(p.alarm for p in data.partitions.values())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Texte der Anlage und betroffene Teilbereiche."""
        data = self.coordinator.data
        return {
            "meldungen": [m.text for m in data.alarms],
            "teilbereiche": [p.name for p in data.partitions.values() if p.alarm],
        }
