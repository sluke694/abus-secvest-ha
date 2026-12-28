"""Sensor für den Auslöser des letzten Alarms."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .coordinator import AlarmTrigger, SecvestConfigEntry, SecvestCoordinator
from .entity import SecvestEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SecvestConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Legt den Sensor an."""
    async_add_entities([SecvestTriggerSensor(entry.runtime_data)])


class _StoredTrigger(ExtraStoredData):
    def __init__(self, trigger: AlarmTrigger | None) -> None:
        self._trigger = trigger

    def as_dict(self) -> dict[str, Any]:
        return {} if self._trigger is None else self._trigger.as_dict()


class SecvestTriggerSensor(SecvestEntity, RestoreEntity, SensorEntity):
    """Nennt den Melder, der den letzten Alarm ausgelöst hat.

    Bleibt nach dem Quittieren und nach einem Neustart stehen.
    """

    _attr_translation_key = "alarm_trigger"

    def __init__(self, coordinator: SecvestCoordinator) -> None:
        """Ein Sensor je Anlage."""
        super().__init__(coordinator, "alarm_trigger")

    async def async_added_to_hass(self) -> None:
        """Übernimmt den gespeicherten Auslöser."""
        await super().async_added_to_hass()
        stored = await self.async_get_last_extra_data()
        self.coordinator.async_restore_trigger(
            None if stored is None else AlarmTrigger.from_dict(stored.as_dict())
        )

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        """Wird beim Beenden gespeichert."""
        return _StoredTrigger(self.coordinator.trigger)

    @property
    def native_value(self) -> str | None:
        """Name des Melders oder Text der Anlage."""
        trigger = self.coordinator.trigger
        return None if trigger is None else trigger.name[:255]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Zeitpunkt und Herkunft der Angabe."""
        trigger = self.coordinator.trigger
        attributes: dict[str, Any] = {"alarm_aktiv": self.coordinator.data.alarm_active}
        if trigger is not None:
            attributes |= {
                "zeit": trigger.time,
                "meldung": trigger.text,
                "weitere_melder": list(trigger.others),
                "quelle": trigger.source,
            }
        return attributes
