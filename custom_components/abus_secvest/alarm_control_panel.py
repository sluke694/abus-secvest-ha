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
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import STATE_PARTSET, STATE_SET, STATE_UNSET, Partition
from .const import CONF_CODE_ARM_REQUIRED
from .coordinator import SecvestConfigEntry, SecvestCoordinator
from .entity import SecvestEntity

STATES = {
    STATE_UNSET: AlarmControlPanelState.DISARMED,
    STATE_PARTSET: AlarmControlPanelState.ARMED_HOME,
    STATE_SET: AlarmControlPanelState.ARMED_AWAY,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SecvestConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Legt die Bedienfelder an."""
    coordinator = entry.runtime_data
    partitions = coordinator.data.usable_partitions or list(
        coordinator.data.partitions.values()
    )
    async_add_entities(
        [
            SecvestSystemPanel(coordinator),
            *(SecvestPartitionPanel(coordinator, p) for p in partitions),
        ]
    )


def _alarm_state(partition: Partition) -> AlarmControlPanelState | None:
    if partition.alarm:
        return AlarmControlPanelState.TRIGGERED
    return STATES.get(partition.state)


def _transition(target: str) -> AlarmControlPanelState:
    if target == STATE_UNSET:
        return AlarmControlPanelState.DISARMING
    return AlarmControlPanelState.ARMING


class SecvestPanel(SecvestEntity, AlarmControlPanelEntity):
    """Gemeinsames Verhalten beider Bedienfelder."""

    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.ARM_AWAY
    )

    def __init__(self, coordinator: SecvestCoordinator, key: str) -> None:
        """Übernimmt den optionalen Code aus den Optionen."""
        super().__init__(coordinator, key)
        options = coordinator.config_entry.options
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

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Unscharf."""
        self._check(code, bool(self._code))
        await self._switch(STATE_UNSET)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Intern scharf."""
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
        super().__init__(coordinator, f"partition_{partition.id}")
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
        return _alarm_state(self._partitions[0])


class SecvestSystemPanel(SecvestPanel):
    """Schaltet alle Teilbereiche gemeinsam, wie "set ... partitions" in FHEM."""

    _attr_translation_key = "system"

    def __init__(self, coordinator: SecvestCoordinator) -> None:
        """Ein Bedienfeld je Anlage."""
        super().__init__(coordinator, "system")

    @property
    def _partitions(self) -> list[Partition]:
        data = self.coordinator.data
        return data.usable_partitions or list(data.partitions.values())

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
        states = {_alarm_state(p) for p in partitions}
        if AlarmControlPanelState.TRIGGERED in states:
            return AlarmControlPanelState.TRIGGERED
        if not states or None in states:
            return None
        if AlarmControlPanelState.DISARMED in states:
            return AlarmControlPanelState.DISARMED
        if AlarmControlPanelState.ARMED_HOME in states:
            return AlarmControlPanelState.ARMED_HOME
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
        }
