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
    Zone,
)
from .const import (
    CONF_STATUS_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STATUS_INTERVAL,
    DOMAIN,
    EVENT_ALARM,
    KEEPALIVE_RETRY,
    MAX_BACKOFF,
    MIN_STATUS_INTERVAL,
    PARTITION_KEY,
)

_LOGGER = logging.getLogger(__name__)

# Alarme innerhalb dieser Zeit gehören zum selben Vorfall.
ALARM_WINDOW = 600
# So weit überlappen sich zwei Lesevorgänge des Protokolls, damit weder das Ende
# der Sommerzeit noch eine etwas falsch gehende Uhr der Anlage einen Alarm verdeckt
LOG_OVERLAP = 7200
# Wie weit nach einem Neustart höchstens zurück gelesen wird
LOG_RESTART = 86400
LOG_ATTEMPTS = 4
LOG_RETRY = 10.0
# So oft wird das Protokoll gelesen, solange etwas scharf ist. Damit fällt ein
# Alarm auch auf, wenn ihn die Anlage im Zustand nicht zeigt.
LOG_INTERVAL = 60
# Eine Anfrage nach Meldern kann an der Anlage viele Sekunden dauern. Danach wird
# erst wieder der Zustand gelesen, bevor weitere Einzelheiten folgen.
DETAIL_BUDGET = 3.0
# Zeigt die Anlage kurz nach der Meldung aus dem Protokoll auch im Zustand Alarm,
# ist es derselbe.
SAME_ALARM = 120

STEP_FAULTS = "/faults/"
STEP_ALARMS = "/alarms/"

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


def _panel_time(when: datetime) -> int:
    """Zeitrechnung des Protokolls: Ortszeit, als wäre sie UTC."""
    return calendar.timegm(when.timetuple())


def _incidents(alarms: list[LogAlarm]) -> list[list[LogAlarm]]:
    """Teilt Alarme in Vorfälle, ein Abbruch oder eine lange Pause trennt sie."""
    incidents: list[list[LogAlarm]] = []
    current: list[LogAlarm] = []
    for alarm in alarms:
        if current and abs(alarm.timestamp - current[-1].timestamp) > ALARM_WINDOW:
            incidents.append(current)
            current = []
        if alarm.restored:
            continue
        if not alarm.abort:
            current.append(alarm)
        elif current:
            incidents.append(current)
            current = []
    if current:
        incidents.append(current)
    return incidents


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
        # Wann welche Einzelheit zuletzt gelesen wurde
        self._steps: dict[str, float] = {}
        self._zones: dict[str, list[Zone]] = {}
        self._failures = 0
        # Schnellere Abfrage nötig, damit die Verbindung offen bleibt
        self._keepalive = False
        # Seit wann auch das nicht hilft
        self._slow_since: float | None = None
        # Teilbereiche, die die Anlage mangels Melder nicht intern scharf schaltet
        self._nothing_to_arm: set[str] = set()
        self.trigger: AlarmTrigger | None = None
        self._alarm_active = False
        # Beginn des letzten bekannten Vorfalls laut Protokoll
        self._incident: int | None = None
        # Schon gelesene Alarmeinträge
        self._seen: set[int] = set()
        # Ortszeit des letzten Lesens. None: seit dem Start noch nicht gelesen.
        self._log_time: int | None = None
        self._log_read = 0.0
        self._lookup: asyncio.Task[None] | None = None
        self._lookup_attempts = 0
        self._reported_at: float | None = None
        # Dann ist der Eintrag, der später im Protokoll auftaucht, schon gemeldet.
        self._reported_without_log = False
        # Der Alarm stand beim Start schon an, sein Eintrag darf älter sein.
        self._restart_alarm = False
        # Es steht ein Alarm an, für den noch kein Auslöser gemeldet wurde.
        self._unreported = False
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
        """Liest zuerst den Zustand und dann, was in der Zeit noch geht."""
        started = time.monotonic()
        switch_count = self._switch_count
        async with self.api.sequence():
            partitions = await self.api.get_partitions()
        first = self.data is None
        if first:
            self.data = SecvestData(partitions)
        elif not self.switching and switch_count == self._switch_count:
            # Sonst wurde inzwischen geschaltet, das Gelesene ist veraltet.
            self._set_partitions(partitions)

        for step in self._due_steps():
            await self._async_step(step, first)
            if not first and time.monotonic() - started > DETAIL_BUDGET:
                break
        if first and self.data.alarm_active:
            self._alarm_started(restart=True)
        elif not first:
            self._check_alarm()
            if self._armed and time.monotonic() - self._log_read >= LOG_INTERVAL:
                self._start_lookup(1)
        return self.data

    def _set_partitions(self, partitions: dict[str, Partition]) -> None:
        """Zeigt neue Zustände sofort an und achtet auf Alarme."""
        old = self.data.partitions
        if partitions == old:
            return
        self.data = replace(self.data, partitions=partitions)
        self._steps.pop(STEP_ALARMS, None)
        self._check_alarm()
        self.async_update_listeners()
        self._check_disarmed(old)

    def _check_disarmed(self, old: dict[str, Partition]) -> None:
        """Sucht nach dem Unscharfschalten kurze Alarme, die sonst niemand sah."""
        new = self.data.partitions
        if any(
            p.state != STATE_UNSET and p.id in new and new[p.id].state == STATE_UNSET
            for p in old.values()
        ):
            self._start_lookup(1)

    def _due_steps(self) -> list[str]:
        """Fällige Einzelheiten, die älteste zuerst."""
        now = time.monotonic()
        steps = [STEP_ALARMS, *self.data.partitions, STEP_FAULTS]
        due = [
            step
            for step in steps
            if step not in self._steps
            or now - self._steps[step] >= self._detail_interval - 1
        ]
        return sorted(due, key=lambda step: self._steps.get(step, 0.0))

    async def _async_step(self, step: str, first: bool) -> None:
        if step == STEP_ALARMS:
            alarms = await self.api.get_messages(step)
            self.data = replace(self.data, alarms=alarms)
        elif step == STEP_FAULTS:
            faults = await self.api.get_messages(step)
            self.data = replace(self.data, faults=faults)
        else:
            zones = await self.api.get_zones(step, first or step in self._with_zones)
            self._zones[step] = zones
            partition = self.data.partitions.get(step)
            if zones or (partition is not None and partition.zone_ids):
                self._with_zones.add(step)
            elif step in self._with_zones:
                _LOGGER.warning(
                    "Die Anlage liefert für Teilbereich %s gerade keine Melder", step
                )
            merged: dict[str, Zone] = {}
            for partition_id in self.data.partitions:
                for zone in self._zones.get(partition_id, ()):
                    merged.setdefault(zone.id, zone)
            self.data = replace(self.data, zones=merged)
        self._steps[step] = time.monotonic()

    def _check_alarm(self) -> None:
        """Erkennt den Beginn eines Alarms."""
        was_active, self._alarm_active = self._alarm_active, self.data.alarm_active
        if self._alarm_active and not was_active:
            self._alarm_started(restart=False)
        elif self._alarm_active and self._unreported:
            self._trigger_from_list()

    def _trigger_from_list(self) -> bool:
        """Übernimmt den Melder, falls ihn die Alarmliste eindeutig nennt."""
        named = [m for m in self.data.alarms if m.zone_id is not None]
        if len(named) != 1:
            return False
        self.trigger = AlarmTrigger(
            self._zone_name(self.data, named[0].zone_id),
            SOURCE_ALARMS,
            dt_util.now().isoformat(timespec="seconds"),
            named[0].text,
        )
        return True

    def _alarm_started(self, restart: bool) -> None:
        """Zeigt sofort eine Vermutung und sucht den Auslöser im Protokoll."""
        self._alarm_active = True
        if self._just_reported:
            self._start_lookup(1)
            return
        self._unreported = True
        self._restart_alarm = restart
        data = self.data
        if not self._trigger_from_list() and not restart:
            # Nach einem Neustart sagen offene Melder nichts mehr über den Alarm.
            names = [
                zone.name
                for partition in data.partitions.values()
                if partition.alarm
                for zone in data.zones_of(partition)
                if zone.state == "open" and not zone.omitted
            ]
            self.trigger = AlarmTrigger(
                f"Vermutlich {names[0]}" if names else "Melder nicht ermittelt",
                SOURCE_GUESS if names else SOURCE_NONE,
                dt_util.now().isoformat(timespec="seconds"),
                others=tuple(names[1:]),
            )
        if not restart:
            # Nach einem Neustart erst, wenn der gespeicherte Auslöser da ist.
            self._start_lookup(LOG_ATTEMPTS)

    def _start_lookup(self, attempts: int) -> None:
        """Liest das Protokoll im Hintergrund, der Zustand wartet nicht darauf."""
        self._lookup_attempts = max(self._lookup_attempts, attempts)
        if self._lookup is None or self._lookup.done():
            self._lookup = self.config_entry.async_create_background_task(
                self.hass, self._async_lookup(), f"{DOMAIN} Protokoll"
            )

    async def _async_lookup(self) -> None:
        """Sucht neue Alarme und meldet sie."""
        while attempts := self._lookup_attempts:
            self._lookup_attempts = 0
            while attempts:
                attempts -= 1
                try:
                    alarms = await self.api.get_log_alarms(self._log_since())
                except (SecvestAuthError, SecvestCertificateError):
                    # Darum kümmert sich die nächste Abfrage.
                    break
                except SecvestError as err:
                    _LOGGER.warning("Protokoll der Anlage nicht lesbar: %s", err)
                else:
                    if self._evaluate_log(alarms):
                        break
                if (
                    self._unreported
                    and self.trigger is not None
                    and self.trigger.source == SOURCE_ALARMS
                ):
                    # Der Melder ist auch ohne Protokoll bekannt.
                    break
                if attempts:
                    await asyncio.sleep(LOG_RETRY)
            if self._unreported and not self._lookup_attempts:
                # Lieber ohne Auslöser melden als gar nicht.
                self._report()

    def _log_now(self) -> int:
        """Jetzt laut Uhr der Anlage."""
        offset = timedelta(seconds=self.api.clock_offset or 0)
        return _panel_time(dt_util.now() + offset)

    def _log_since(self) -> int | None:
        if self._log_time is not None:
            return self._log_time - LOG_OVERLAP
        if self._incident is None:
            return None
        now = self._log_now()
        return max(self._incident, now - LOG_RESTART) - LOG_OVERLAP

    def _evaluate_log(self, alarms: list[LogAlarm]) -> bool:
        """Übernimmt den letzten Vorfall. True, wenn er neu ist."""
        now = self._log_now()
        first_read = self._log_time is None
        self._log_time = now
        self._log_read = time.monotonic()
        seen = self._seen
        self._seen = seen | {alarm.id for alarm in alarms}
        incidents = _incidents(alarms)
        if not incidents:
            return False
        # Wurde die Uhr zurückgestellt, steht der neue Vorfall nicht am Ende.
        unseen = [i for i in incidents if i[0].id not in seen]
        incident = incidents[-1] if first_read or not unseen else unseen[-1]
        start = incident[0].timestamp
        if start == self._incident:
            # Bekannt, eventuell sind weitere Melder dazugekommen.
            if not self._unreported:
                self.trigger = self._from_log(incident)
                self.async_update_listeners()
            return False
        if incident[0].id in seen:
            return False
        self._incident = start
        fresh = abs(now - incident[-1].timestamp) <= ALARM_WINDOW
        if first_read and self._unreported and not fresh and not self._restart_alarm:
            # Ein alter Eintrag, der neue Alarm steht noch nicht im Protokoll.
            return False
        self.trigger = self._from_log(incident)
        late = self._reported_without_log and self._just_reported
        self._reported_without_log = False
        if self._unreported or (not late and (not first_read or fresh)):
            self._report()
        self.async_update_listeners()
        return True

    @property
    def _just_reported(self) -> bool:
        return (
            self._reported_at is not None
            and time.monotonic() - self._reported_at < SAME_ALARM
        )

    def _report(self) -> None:
        """Meldet den Alarm genau einmal als Ereignis für Automationen."""
        self._unreported = False
        self._reported_at = time.monotonic()
        trigger = self.trigger
        self._reported_without_log = trigger is None or trigger.source != SOURCE_LOG
        self.hass.bus.async_fire(
            EVENT_ALARM,
            {
                "entry_id": self.config_entry.entry_id,
                "melder": None if trigger is None else trigger.name,
                "meldung": None if trigger is None else trigger.text,
                "weitere_melder": [] if trigger is None else list(trigger.others),
                "zeit": None if trigger is None else trigger.time,
                "quelle": SOURCE_NONE if trigger is None else trigger.source,
            },
        )

    def _from_log(self, incident: list[LogAlarm]) -> AlarmTrigger:
        """Der erste Eintrag des Vorfalls ist der Auslöser."""
        first = incident[0]
        names = dict.fromkeys(
            a.text if a.zone_id is None else self._zone_name(self.data, a.zone_id)
            for a in incident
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
        """Übernimmt den gespeicherten Auslöser und liest nach, was fehlt.

        Alte Alarme aus der Zeit, in der Home Assistant aus war, werden angezeigt,
        aber nicht gemeldet.
        """
        if self.trigger is None:
            self.trigger = trigger
        if trigger is not None and trigger.source == SOURCE_LOG and trigger.time:
            self._incident = _panel_time(datetime.fromisoformat(trigger.time))
        self._start_lookup(LOG_ATTEMPTS if self._unreported else 1)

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
            if not self._armed:
                seconds = max(seconds, self._detail_interval)
        elif self._status_interval <= DEFAULT_STATUS_INTERVAL and (
            slow >= 2 or self._keepalive
        ):
            self._keepalive = True
            seconds = MIN_STATUS_INTERVAL
        if self.data is not None and self._due_steps():
            # Einzelheiten sind noch offen, der Zustand hatte Vorrang.
            seconds = min(seconds, MIN_STATUS_INTERVAL)
        if self._failures:
            seconds = max(seconds, min(seconds * 2**self._failures, MAX_BACKOFF))
        self.update_interval = timedelta(seconds=seconds)

    async def async_switch(self, partition_ids: list[str], target: str) -> None:
        """Schaltet Teilbereiche nacheinander und meldet Fehler gesammelt.

        Beim gemeinsamen internen Scharfschalten werden Teilbereiche ohne
        intern überwachten Melder übersprungen.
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
        # Ein Alarm seit der letzten Abfrage würde sonst nur quittiert.
        self._set_partitions(dict(partitions))
        old = self.data.partitions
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
            self._steps.pop(STEP_ALARMS, None)
            self._check_disarmed(old)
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
    def _armed(self) -> bool:
        """Mindestens ein Teilbereich ist scharf oder im Alarm."""
        return any(p.state != STATE_UNSET for p in self.data.partitions.values())

    @property
    def poll_seconds(self) -> int | None:
        """Aktuelles Abfrageintervall."""
        interval = self.update_interval
        return None if interval is None else round(interval.total_seconds())

    @property
    def clock_minutes(self) -> int | None:
        """Minuten, um die die Uhr der Anlage vorgeht."""
        offset = self.api.clock_offset
        return None if offset is None else round(offset / 60)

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
