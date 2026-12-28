"""Zyklische Abfrage der Anlage und Schaltbefehle."""

from __future__ import annotations

import asyncio
import calendar
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
import logging
import time
from typing import Any, Self

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    STATE_PARTSET,
    STATE_UNSET,
    LogAlarm,
    Partition,
    SecvestApi,
    SecvestAuthError,
    SecvestCertificateError,
    SecvestData,
    SecvestError,
    SecvestNothingToArmError,
    SecvestRefusedError,
)
from .const import (
    CONF_STATUS_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STATUS_INTERVAL,
    DOMAIN,
    KEEPALIVE_RETRY,
    MAX_BACKOFF,
    MIN_STATUS_INTERVAL,
    PARTITION_KEY,
)

_LOGGER = logging.getLogger(__name__)

# Alarme innerhalb dieser Zeit gehören zum selben Vorfall.
ALARM_WINDOW = 600
# Wie weit nach einem Neustart bei anstehendem Alarm zurückgeschaut wird
RESTART_WINDOW = 86400
LOG_ATTEMPTS = 4
LOG_RETRY = 10.0

SOURCE_LOG = "Protokoll der Anlage"
SOURCE_ALARMS = "Alarmliste der Anlage"
SOURCE_GUESS = "vermutet, Melder war bei Alarm offen"
SOURCE_NONE = "nicht ermittelt"

type SecvestConfigEntry = ConfigEntry[SecvestCoordinator]


@dataclass(frozen=True, slots=True)
class AlarmTrigger:
    """Auslöser des letzten Alarms."""

    name: str
    source: str
    time: str | None = None
    text: str | None = None
    others: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Zum Speichern über einen Neustart."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self | None:
        """Aus dem Speicher; None, wenn nichts Brauchbares drin ist."""
        try:
            return cls(**{**data, "others": tuple(data["others"])})
        except (KeyError, TypeError):
            return None


def _panel_now() -> int:
    """Jetzt in der Zeitrechnung des Protokolls: Ortszeit, als wäre sie UTC."""
    return calendar.timegm(dt_util.now().timetuple())


class SecvestCoordinator(DataUpdateCoordinator[SecvestData]):
    """Hält den letzten Stand der Anlage."""

    config_entry: SecvestConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: SecvestConfigEntry, api: SecvestApi
    ) -> None:
        """Übernimmt die Abfrageintervalle aus den Optionen."""
        self._status_interval: int = entry.options.get(
            CONF_STATUS_INTERVAL, DEFAULT_STATUS_INTERVAL
        )
        self._detail_interval: int = entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=self._status_interval),
        )
        self.api = api
        # Laufende Schaltbefehle: Teilbereich -> Ziel
        self.switching: dict[str, str] = {}
        self.last_switch_time: float | None = None
        self._switch_count = 0
        self._details_read: float | None = None
        self._failures = 0
        # Schnellere Abfrage nötig, damit die Verbindung offen bleibt
        self._keepalive = False
        # Seit wann auch das nicht hilft
        self._slow_since: float | None = None
        # Teilbereiche, die die Anlage mangels Melder nicht intern scharf schaltet
        self._nothing_to_arm: set[str] = set()
        self.trigger: AlarmTrigger | None = None
        self._alarm_active = False
        # Ende des vorigen Alarms, damit seine Einträge nicht mehr zählen
        self._alarm_end = 0
        # Teilbereiche, die schon einmal Melder hatten, auch vor dem Neustart.
        # Liefert die Anlage vorübergehend keine, dürfen sie nicht wegfallen.
        prefix = f"{entry.entry_id}_{PARTITION_KEY}"
        self._with_zones = {
            entity.unique_id.removeprefix(prefix)
            for entity in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
            if entity.unique_id.startswith(prefix)
        }

    async def _async_update_data(self) -> SecvestData:
        """Liest jedes Mal die Teilbereiche, den Rest seltener."""
        try:
            data = await self._async_read()
        except (SecvestAuthError, SecvestCertificateError) as err:
            # Beendet die Abfrage und fragt nach neuen Zugangsdaten.
            raise ConfigEntryAuthFailed(str(err)) from err
        except SecvestError as err:
            self._failures += 1
            self._set_interval()
            raise UpdateFailed(str(err)) from err
        self._failures = 0
        self._set_interval()
        return data

    async def _async_read(self) -> SecvestData:
        switch_count = self._switch_count
        async with self.api.sequence():
            partitions = await self.api.get_partitions()
        old: SecvestData | None = self.data
        now = time.monotonic()
        if (
            old is None
            or self._details_read is None
            or now - self._details_read >= self._detail_interval - 1
            or partitions != old.partitions
        ):
            data = await self.api.get_details(
                partitions, None if old is None else self._with_zones
            )
            self._details_read = now
            for partition in partitions.values():
                if partition.zone_ids or data.zones_of(partition):
                    self._with_zones.add(partition.id)
                elif partition.id in self._with_zones:
                    _LOGGER.warning(
                        "Die Anlage liefert für %s gerade keine Melder", partition.name
                    )
        else:
            data = replace(old, partitions=partitions)
        if self.switching or switch_count != self._switch_count:
            # Inzwischen wurde geschaltet: Die gelesenen Zustände sind veraltet.
            data = replace(data, partitions=self.data.partitions)
        self._check_alarm(data, restart=old is None)
        return data

    def _check_alarm(self, data: SecvestData, restart: bool) -> None:
        """Sucht bei einem neuen Alarm den Auslöser."""
        was_active, self._alarm_active = self._alarm_active, data.alarm_active
        if was_active and not data.alarm_active:
            self._alarm_end = _panel_now()
        if was_active or not data.alarm_active:
            return
        named = [m for m in data.alarms if m.zone_id is not None]
        now = dt_util.now().isoformat(timespec="seconds")
        if len(named) == 1:
            self.trigger = AlarmTrigger(
                self._zone_name(data, named[0].zone_id),
                SOURCE_ALARMS,
                now,
                named[0].text,
            )
            return
        if restart:
            # Offene Melder sagen jetzt nichts mehr über den Alarm.
            since = _panel_now() - RESTART_WINDOW
        else:
            since = max(_panel_now() - ALARM_WINDOW, self._alarm_end)
            names = [
                zone.name
                for partition in data.partitions.values()
                if partition.alarm
                for zone in data.zones_of(partition)
                if zone.state == "open" and not zone.omitted
            ]
            # Zeigt sofort etwas an, bis das langsame Protokoll gelesen ist.
            self.trigger = AlarmTrigger(
                f"Vermutlich {names[0]}" if names else "Melder nicht ermittelt",
                SOURCE_GUESS if names else SOURCE_NONE,
                now,
                others=tuple(names[1:]),
            )
        self._start_lookup(since, LOG_ATTEMPTS)

    def _start_lookup(self, since: int | None, attempts: int) -> None:
        # Im Hintergrund, damit der Alarm selbst sofort angezeigt wird.
        self.config_entry.async_create_background_task(
            self.hass, self._async_lookup(since, attempts), f"{DOMAIN} Alarmauslöser"
        )

    async def _async_lookup(self, since: int | None, attempts: int) -> None:
        """Liest den Auslöser aus dem Protokoll."""
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(LOG_RETRY)
            try:
                alarms = await self.api.get_log_alarms(since)
            except (SecvestAuthError, SecvestCertificateError):
                # Darum kümmert sich die nächste Abfrage.
                return
            except SecvestError as err:
                _LOGGER.warning("Protokoll der Anlage nicht lesbar: %s", err)
                continue
            if alarms:
                self.trigger = self._from_log(alarms)
                self.async_update_listeners()
                return

    def _from_log(self, alarms: list[LogAlarm]) -> AlarmTrigger:
        """Der erste Eintrag des letzten Vorfalls ist der Auslöser."""
        newest = max(alarm.timestamp for alarm in alarms)
        alarms = [a for a in alarms if a.timestamp >= newest - ALARM_WINDOW]
        first = alarms[0]
        names = dict.fromkeys(
            a.text if a.zone_id is None else self._zone_name(self.data, a.zone_id)
            for a in alarms
        )
        name, *others = names
        when = datetime.fromtimestamp(first.timestamp, UTC).replace(
            tzinfo=dt_util.get_default_time_zone()
        )
        return AlarmTrigger(
            name, SOURCE_LOG, when.isoformat(), first.text, tuple(others)
        )

    @staticmethod
    def _zone_name(data: SecvestData, zone_id: str | None) -> str:
        zone = data.zones.get(zone_id or "")
        return f"Melder {zone_id}" if zone is None else zone.name

    def async_restore_trigger(self, trigger: AlarmTrigger | None) -> None:
        """Übernimmt den gespeicherten Auslöser oder sucht den letzten Alarm."""
        if self.trigger is not None:
            return
        self.trigger = trigger
        if trigger is None and not self._alarm_active:
            self._start_lookup(None, 1)

    def _set_interval(self) -> None:
        """Hält die Verbindung offen und schont die Anlage.

        Ein voller Handshake dauert rund 7 s und trifft sonst den nächsten
        Schaltbefehl.
        """
        seconds = self._status_interval
        slow = self.api.slow_connects
        now = time.monotonic()
        if self._slow_since is not None and now - self._slow_since > KEEPALIVE_RETRY:
            self._slow_since = None
            self.api.slow_connects = slow = 0
        if self._slow_since is not None or slow >= 5:
            # Die Verbindung bleibt auch bei schneller Abfrage nicht offen.
            self._slow_since = self._slow_since or now
            self._keepalive = False
            seconds = max(seconds, self._detail_interval)
        elif self._status_interval <= DEFAULT_STATUS_INTERVAL and (
            slow >= 2 or self._keepalive
        ):
            self._keepalive = True
            seconds = MIN_STATUS_INTERVAL
        if self._failures:
            seconds = max(seconds, min(seconds * 2**self._failures, MAX_BACKOFF))
        self.update_interval = timedelta(seconds=seconds)

    async def async_switch(self, partition_ids: list[str], target: str) -> None:
        """Schaltet Teilbereiche nacheinander und meldet Fehler gesammelt.

        Beim gemeinsamen internen Scharfschalten werden Teilbereiche ohne
        intern überwachten Melder übersprungen, wie in FHEM.
        """
        started = time.monotonic()
        self._switch_count += 1
        self.api.switching = True
        self.switching.update(dict.fromkeys(partition_ids, target))
        # Zeigt sofort "wird scharf/unscharf geschaltet".
        self.async_update_listeners()
        errors: list[str] = []
        try:
            async with self.api.sequence():
                await self._async_switch(partition_ids, target, errors)
        except (SecvestAuthError, SecvestCertificateError) as err:
            errors.append(str(err))
            self.config_entry.async_start_reauth(self.hass)
        except SecvestError as err:
            errors.append(str(err))
        finally:
            for partition_id in partition_ids:
                self.switching.pop(partition_id, None)
            self.api.switching = bool(self.switching)
            self._switch_count += 1
            self.last_switch_time = round(time.monotonic() - started, 1)
            self.async_update_listeners()
        if errors:
            raise HomeAssistantError("Schalten fehlgeschlagen. " + " | ".join(errors))

    async def _async_switch(
        self, partition_ids: list[str], target: str, errors: list[str]
    ) -> None:
        partitions = await self.api.get_partitions()
        skipped: list[str] = []
        try:
            for partition_id in partition_ids:
                if (current := partitions.get(partition_id)) is None:
                    errors.append(f"Teilbereich {partition_id} fehlt an der Anlage")
                    continue
                name = current.name
                try:
                    partitions[partition_id] = await self.api.switch(current, target)
                except (SecvestAuthError, SecvestCertificateError):
                    raise
                except SecvestNothingToArmError as err:
                    self._nothing_to_arm.add(partition_id)
                    if self.nothing_to_arm_home(current):
                        skipped.append(f"{name}: {err}")
                    else:
                        errors.append(f"{name}: {err}")
                    # Beim Wechsel von scharf ist er jetzt unscharf.
                    if current.state != STATE_UNSET:
                        await self._async_reread(partitions, partition_id)
                except SecvestRefusedError as err:
                    hint = "" if err.reasons else self._open_zones(partition_id, target)
                    errors.append(f"{name}: {err}{hint}")
                    await self._async_reread(partitions, partition_id)
                except SecvestError as err:
                    errors.append(f"{name}: {err}")
                    await self._async_reread(partitions, partition_id)
                else:
                    if target == STATE_PARTSET:
                        self._nothing_to_arm.discard(partition_id)
        finally:
            self.data = replace(self.data, partitions=partitions)
        if len(skipped) == len(partition_ids):
            errors.extend(skipped)
        elif skipped:
            _LOGGER.info("Übersprungen: %s", " | ".join(skipped))

    async def _async_reread(
        self, partitions: dict[str, Partition], partition_id: str
    ) -> None:
        """Liest nach einem Fehler den wirklichen Zustand."""
        with suppress(SecvestError):
            partitions[partition_id] = await self.api.get_partition(partition_id)

    @property
    def poll_seconds(self) -> int | None:
        """Aktuelles Abfrageintervall."""
        interval = self.update_interval
        return None if interval is None else round(interval.total_seconds())

    @property
    def connect_seconds(self) -> int | None:
        """Dauer des letzten Verbindungsaufbaus, 0 bei schneller Wiederaufnahme."""
        seconds = self.api.last_connect_time
        return None if seconds is None else round(seconds)

    def nothing_to_arm_home(self, partition: Partition) -> bool:
        """Bei intern scharf gibt es in diesem Teilbereich nichts zu überwachen."""
        if self.data.without_inner_zones(partition):
            return True
        if partition.id not in self._nothing_to_arm:
            return False
        # Der Ablehnung nur glauben, wenn die Melder ihr nicht widersprechen.
        zones = self.data.zones_of(partition)
        if not zones:
            return not self.data.zones
        return not any(zone.inner for zone in zones)

    @property
    def usable_partitions(self) -> list[Partition]:
        """Teilbereiche mit Meldern. Leere lassen sich nicht scharf schalten."""
        partitions = list(self.data.partitions.values())
        return [p for p in partitions if p.id in self._with_zones] or partitions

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
