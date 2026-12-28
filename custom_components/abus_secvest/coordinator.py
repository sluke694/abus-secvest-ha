"""Zyklische Abfrage der Anlage und Schaltbefehle."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    STATE_UNSET,
    SecvestApi,
    SecvestAuthError,
    SecvestCertificateError,
    SecvestData,
    SecvestError,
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
        """Schaltet Teilbereiche nacheinander und meldet Fehler gesammelt."""
        errors: list[str] = []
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
                except SecvestRefusedError as err:
                    hint = "" if err.reasons else self._open_zones(partition_id, target)
                    errors.append(f"{name}: {err}{hint}")
                except SecvestError as err:
                    errors.append(f"{name}: {err}")
            self.async_set_updated_data(replace(self.data, partitions=partitions))
        if fatal is not None:
            self.config_entry.async_start_reauth(self.hass)
        else:
            await self.async_request_refresh()
        if errors:
            raise HomeAssistantError("Schalten fehlgeschlagen. " + " | ".join(errors))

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
