"""Bedienfelder: eines je Teilbereich und eines für die ganze Anlage."""

from __future__ import annotations

import hmac
from typing import Any

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.const import CONF_CODE
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import STATE_PARTSET, STATE_SET, STATE_UNSET, Partition
from .const import (
    CONF_CODE_ARM_REQUIRED,
    CONF_INTERNAL_MODE,
    INTERNAL_MODE_NIGHT,
    PARTITION_KEY,
)
from .coordinator import SecvestConfigEntry, SecvestCoordinator
from .entity import SecvestEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SecvestConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Legt die Bedienfelder an, auch für später gemeldete Teilbereiche."""
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def add_new_partitions() -> None:
        new = [p for p in coordinator.usable_partitions if p.id not in known]
        known.update(p.id for p in new)
        if new:
            async_add_entities(SecvestPartitionPanel(coordinator, p) for p in new)

    async_add_entities([SecvestSystemPanel(coordinator)])
    add_new_partitions()
    entry.async_on_unload(coordinator.async_add_listener(add_new_partitions))


def _transition(target: str) -> AlarmControlPanelState:
    if target == STATE_UNSET:
        return AlarmControlPanelState.DISARMING
    return AlarmControlPanelState.ARMING


class SecvestPanel(SecvestEntity, AlarmControlPanelEntity):
    """Gemeinsames Verhalten beider Bedienfelder."""

    def __init__(self, coordinator: SecvestCoordinator, key: str) -> None:
        """Übernimmt Code und Anzeige von "intern" aus den Optionen."""
        super().__init__(coordinator, key)
        options = coordinator.config_entry.options
        if options.get(CONF_INTERNAL_MODE) == INTERNAL_MODE_NIGHT:
            self._internal_state = AlarmControlPanelState.ARMED_NIGHT
            internal_feature = AlarmControlPanelEntityFeature.ARM_NIGHT
        else:
            self._internal_state = AlarmControlPanelState.ARMED_HOME
            internal_feature = AlarmControlPanelEntityFeature.ARM_HOME
        self._attr_supported_features = (
            internal_feature | AlarmControlPanelEntityFeature.ARM_AWAY
        )
        self._code: str = options.get(CONF_CODE, "")
        self._attr_code_arm_required = bool(self._code) and options.get(
            CONF_CODE_ARM_REQUIRED, False
        )
        if self._code:
            self._attr_code_format = (
                CodeFormat.NUMBER if self._code.isdecimal() else CodeFormat.TEXT
            )

    @property
    def _partitions(self) -> list[Partition]:
        raise NotImplementedError

    def _alarm_state(self, partition: Partition) -> AlarmControlPanelState | None:
        if partition.alarm:
            return AlarmControlPanelState.TRIGGERED
        return {
            STATE_UNSET: AlarmControlPanelState.DISARMED,
            STATE_PARTSET: self._internal_state,
            STATE_SET: AlarmControlPanelState.ARMED_AWAY,
        }.get(partition.state)

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Unscharf."""
        self._check(code, bool(self._code))
        await self._switch(STATE_UNSET)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Intern scharf, wenn als "Zu Hause" eingestellt."""
        self._check(code, self._attr_code_arm_required)
        await self._switch(STATE_PARTSET)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        """Intern scharf, wenn als "Nacht" eingestellt."""
        self._check(code, self._attr_code_arm_required)
        await self._switch(STATE_PARTSET)

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Scharf."""
        self._check(code, self._attr_code_arm_required)
        await self._switch(STATE_SET)

    async def _switch(self, target: str) -> None:
        await self.coordinator.async_switch([p.id for p in self._partitions], target)

    def _check(self, code: str | None, required: bool) -> None:
        if required and not hmac.compare_digest(
            (code or "").encode(), self._code.encode()
        ):
            raise ServiceValidationError("Falscher Code")


class SecvestPartitionPanel(SecvestPanel):
    """Bedienfeld eines Teilbereichs."""

    def __init__(self, coordinator: SecvestCoordinator, partition: Partition) -> None:
        """Benennt sich nach dem Teilbereich."""
        super().__init__(coordinator, f"{PARTITION_KEY}{partition.id}")
        self._partition_id = partition.id
        self._attr_name = partition.name

    @property
    def _partitions(self) -> list[Partition]:
        return [self.coordinator.data.partitions[self._partition_id]]

    @property
    def available(self) -> bool:
        """Verfügbar, solange die Anlage den Teilbereich meldet."""
        return (
            super().available and self._partition_id in self.coordinator.data.partitions
        )

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Zustand des Teilbereichs."""
        if target := self.coordinator.switching.get(self._partition_id):
            return _transition(target)
        return self._alarm_state(self._partitions[0])


class SecvestSystemPanel(SecvestPanel):
    """Schaltet alle Teilbereiche gemeinsam."""

    _attr_translation_key = "system"

    def __init__(self, coordinator: SecvestCoordinator) -> None:
        """Ein Bedienfeld je Anlage."""
        super().__init__(coordinator, "system")

    @property
    def _partitions(self) -> list[Partition]:
        return self.coordinator.usable_partitions

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Scharf nur, wenn alle Teilbereiche mindestens intern scharf sind."""
        partitions = self._partitions
        targets = {self.coordinator.switching.get(p.id) for p in partitions}
        if len(targets) == 1 and (target := targets.pop()):
            return _transition(target)
        if any(p.state == STATE_PARTSET for p in partitions):
            # Wo intern nichts zu überwachen ist, bleibt die Anlage unscharf.
            partitions = [
                p
                for p in partitions
                if p.state != STATE_UNSET or not self.coordinator.nothing_to_arm_home(p)
            ]
        states = {self._alarm_state(p) for p in partitions}
        if AlarmControlPanelState.TRIGGERED in states:
            return AlarmControlPanelState.TRIGGERED
        if not states or None in states:
            return None
        if AlarmControlPanelState.DISARMED in states:
            return AlarmControlPanelState.DISARMED
        if self._internal_state in states:
            return self._internal_state
        return AlarmControlPanelState.ARMED_AWAY

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Zustand der einzelnen Teilbereiche."""
        return {
            "teilbereiche": {p.name: p.state for p in self._partitions},
            "intern_nicht_ueberwacht": [
                p.name
                for p in self._partitions
                if self.coordinator.nothing_to_arm_home(p)
            ],
            "letzte_schaltdauer_s": self.coordinator.last_switch_time,
            "abfrageintervall_s": self.coordinator.poll_seconds,
            "verbindungsaufbau_s": self.coordinator.connect_seconds,
            "uhr_abweichung_min": self.coordinator.clock_minutes,
            "tls_wiederaufnahme": self.coordinator.api.session_resumed,
        }
