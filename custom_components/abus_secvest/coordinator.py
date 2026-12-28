"""Zyklische Abfrage der Anlage und Schaltbefehle."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    STATE_PARTSET,
    STATE_UNSET,
    Partition,
    SecvestApi,
    SecvestAuthError,
    SecvestCertificateError,
    SecvestData,
    SecvestError,
    SecvestNothingToArmError,
    SecvestRefusedError,
)
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)

type SecvestConfigEntry = ConfigEntry[SecvestCoordinator]


class SecvestCoordinator(DataUpdateCoordinator[SecvestData]):
    """Hält den letzten Stand der Anlage."""

    config_entry: SecvestConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: SecvestConfigEntry, api: SecvestApi
    ) -> None:
        """Übernimmt das Abfrageintervall aus den Optionen."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.api = api
        # Teilbereiche, die die Anlage mangels Melder nicht intern scharf schaltet
        self._nothing_to_arm: set[str] = set()

    async def _async_update_data(self) -> SecvestData:
        try:
            async with self.api.sequence():
                return await self.api.get_all()
        except (SecvestAuthError, SecvestCertificateError) as err:
            # Beendet die Abfrage und fragt nach neuen Zugangsdaten.
            raise ConfigEntryAuthFailed(str(err)) from err
        except SecvestError as err:
            raise UpdateFailed(str(err)) from err

    async def async_switch(self, partition_ids: list[str], target: str) -> None:
        """Schaltet Teilbereiche nacheinander und meldet Fehler gesammelt.

        Beim gemeinsamen internen Scharfschalten werden Teilbereiche ohne
        intern überwachten Melder übersprungen, wie in FHEM.
        """
        errors: list[str] = []
        skipped: list[str] = []
        fatal: SecvestError | None = None
        async with self.api.sequence():
            partitions = dict(self.data.partitions)
            for partition_id in partition_ids:
                name = partitions[partition_id].name
                try:
                    partitions[partition_id] = await self.api.switch(
                        partition_id, target
                    )
                except (SecvestAuthError, SecvestCertificateError) as err:
                    fatal = err
                    errors.append(f"{name}: {err}")
                    break
                except SecvestNothingToArmError as err:
                    self._nothing_to_arm.add(partition_id)
                    skipped.append(f"{name}: {err}")
                    with suppress(SecvestError):
                        partitions[partition_id] = await self.api.get_partition(
                            partition_id
                        )
                except SecvestRefusedError as err:
                    hint = "" if err.reasons else self._open_zones(partition_id, target)
                    errors.append(f"{name}: {err}{hint}")
                except SecvestError as err:
                    errors.append(f"{name}: {err}")
                else:
                    if target == STATE_PARTSET:
                        self._nothing_to_arm.discard(partition_id)
            if len(skipped) == len(partition_ids):
                errors.extend(skipped)
            elif skipped:
                _LOGGER.info("Übersprungen: %s", " | ".join(skipped))
            self.async_set_updated_data(replace(self.data, partitions=partitions))
        if fatal is not None:
            self.config_entry.async_start_reauth(self.hass)
        else:
            await self.async_request_refresh()
        if errors:
            raise HomeAssistantError("Schalten fehlgeschlagen. " + " | ".join(errors))

    def nothing_to_arm_home(self, partition: Partition) -> bool:
        """Bei intern scharf gibt es in diesem Teilbereich nichts zu überwachen."""
        return partition.id in self._nothing_to_arm or self.data.without_inner_zones(
            partition
        )

    def _open_zones(self, partition_id: str, target: str) -> str:
        """Nennt offene Melder. Eine offene Eingangstür lehnt die Anlage stumm ab."""
        if target == STATE_UNSET:
            return ""
        partition = self.data.partitions[partition_id]
        names = [
            zone.name
            for zone in self.data.zones_of(partition)
            if zone.state != "closed" and not zone.omitted
        ]
        return f" Offen: {', '.join(names)}." if names else ""
