"""Zugriff auf die lokale REST-Schnittstelle der ABUS Secvest.

Die Pfade und Zustände (set/partset/unset) stammen aus dem FHEM-Modul
58_Secvest.pm von Peter J. Flathmann. Dieses Modul hängt nicht von Home
Assistant ab.
"""

from __future__ import annotations

import asyncio
from base64 import b64encode
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import json
import logging
import select
import socket
import ssl
import threading
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

STATE_SET = "set"
STATE_PARTSET = "partset"
STATE_UNSET = "unset"
STATE_ACKNOWLEDGED = "acknowledged"
ARMED_STATES = (STATE_SET, STATE_PARTSET)

# "Zone offen" meldet die Anlage ebenfalls unter /faults/.
FAULT_ZONE_OPEN = "5000"

# Ein voller TLS-Handshake dauert an der Anlage rund 7 s.
CONNECT_TIMEOUT = 20.0
READ_TIMEOUT = 15.0
# Das Protokoll braucht schon gefiltert rund 6 s.
LOG_TIMEOUT = 45.0
# Die Anlage schließt ruhende Verbindungen nach 10 bis 30 s von sich aus.
MAX_IDLE = 20.0
# Ab dieser Ruhezeit gilt eine Wiederverwendung als Beleg, dass sie offen bleibt.
MIN_IDLE_PROOF = 2.0
# Ab hier war es ein voller Handshake statt einer Wiederaufnahme.
SLOW_CONNECT = 2.0


class SecvestError(Exception):
    """Allgemeiner Fehler."""


class SecvestConnectionError(SecvestError):
    """Anlage nicht erreichbar oder Antwort unbrauchbar."""


class SecvestAuthError(SecvestError):
    """Benutzer oder Passwort abgelehnt."""


class SecvestCertificateError(SecvestError):
    """Die Anlage zeigt ein anderes Zertifikat als bei der Einrichtung."""


class SecvestInstallerError(SecvestError):
    """Der Errichter ist an der Anlage angemeldet."""


class SecvestNotFoundError(SecvestError):
    """Pfad an dieser Anlage unbekannt."""


class SecvestRefusedError(SecvestError):
    """Die Anlage hat den Befehl abgelehnt."""

    def __init__(self, message: str, reasons: tuple[str, ...] = ()) -> None:
        """Merkt sich die von der Anlage genannten Gründe."""
        super().__init__(message)
        self.reasons = reasons


class SecvestNothingToArmError(SecvestRefusedError):
    """Der Teilbereich hat keinen Melder, der sich so scharf schalten lässt.

    Die Anlage antwortet dann mit einer leeren Liste.
    """


@dataclass(frozen=True, slots=True)
class Partition:
    """Teilbereich."""

    id: str
    name: str
    state: str
    # None: Die Anlage liefert keine Zonenliste mit.
    zone_ids: tuple[str, ...] | None = None

    @property
    def alarm(self) -> bool:
        """Alarm steht an, auch wenn er schon quittiert ist."""
        return self.state.endswith("alarm") or self.state == STATE_ACKNOWLEDGED


@dataclass(frozen=True, slots=True)
class Zone:
    """Melder."""

    id: str
    name: str
    state: str
    partition_id: str
    omitted: bool = False
    # Wird bei intern scharf überwacht; None: Die Anlage meldet es nicht.
    inner: bool | None = None


@dataclass(frozen=True, slots=True)
class Message:
    """Eintrag aus /faults/ oder /alarms/."""

    type: str
    text: str
    zone_id: str | None = None


@dataclass(frozen=True, slots=True)
class LogAlarm:
    """Alarm aus dem Protokoll der Anlage."""

    id: int
    # Ortszeit der Anlage, als wäre sie UTC in Unix-Sekunden umgerechnet
    timestamp: int
    text: str
    zone_id: str | None = None

    @property
    def abort(self) -> bool:
        """Der Alarm wurde am Bedienteil abgebrochen, das ist kein Auslöser."""
        return self.zone_id is None and "abbruch" in self.text.lower()

    @property
    def restored(self) -> bool:
        """Der Melder ist wieder in Ruhe, z. B. "Einbruch Z202 ok"."""
        return self.text.lower().endswith(" ok")


@dataclass(frozen=True, slots=True)
class SecvestData:
    """Ergebnis einer Abfragerunde."""

    partitions: dict[str, Partition] = field(default_factory=dict)
    zones: dict[str, Zone] = field(default_factory=dict)
    faults: tuple[Message, ...] = ()
    alarms: tuple[Message, ...] = ()

    @property
    def alarm_active(self) -> bool:
        """Alarm in der Alarmliste oder im Zustand eines Teilbereichs."""
        return bool(self.alarms) or any(p.alarm for p in self.partitions.values())

    def zones_of(self, partition: Partition) -> list[Zone]:
        """Melder eines Teilbereichs."""
        if partition.zone_ids is not None:
            return [self.zones[z] for z in partition.zone_ids if z in self.zones]
        return [z for z in self.zones.values() if z.partition_id == partition.id]

    def without_inner_zones(self, partition: Partition) -> bool:
        """Alle Melder sind laut Anlage bei intern scharf nicht überwacht."""
        zones = self.zones_of(partition)
        return bool(zones) and all(z.inner is False for z in zones)


class SecvestApi:
    """Eine einzige, streng sequenzielle HTTPS-Verbindung zur Anlage.

    http.client läuft im Thread, weil asyncio keine TLS-Sessions wieder
    aufnehmen kann und jeder volle Handshake die Anlage etwa 7 s kostet.
    """

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        fingerprint: str | None = None,
    ) -> None:
        """Bereitet die Verbindung vor, sendet aber noch nichts."""
        self.host = host
        self.port = port
        # None: Das erste gezeigte Zertifikat wird übernommen.
        self.fingerprint = fingerprint
        token = b64encode(f"{username}:{password}".encode()).decode("ascii")
        self._headers = {
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self._context: ssl.SSLContext | None = None
        self._legacy_tls = False
        self._session: ssl.SSLSession | None = None
        self._conn: http.client.HTTPSConnection | None = None
        self._last_used = 0.0
        # Volle Handshakes in Folge, ohne dass eine ruhende Verbindung offen blieb
        self.slow_connects = 0
        self.last_connect_time: float | None = None
        self.session_resumed: bool | None = None
        # Sekunden, um die die Uhr der Anlage vorgeht; None: unbekannt
        self.clock_offset: float | None = None
        self._thread_lock = threading.Lock()
        self._sequence_lock = asyncio.Lock()
        # Ein Schaltbefehl läuft oder wartet
        self.switching = False
        # Nach einer Ablehnung wird nichts mehr gesendet, um keinen
        # Sabotagealarm durch Fehlversuche auszulösen.
        self._auth_failed = False
        self._stopped = False
        # Verbindung, auf der gerade gewartet wird, zum Abbrechen beim Entladen
        self._sock: socket.socket | None = None

    @asynccontextmanager
    async def sequence(self) -> AsyncIterator[None]:
        """Hält die Verbindung für zusammengehörige Anfragen."""
        async with self._sequence_lock:
            yield

    async def close(self) -> None:
        """Beendet den Zugriff endgültig.

        Eine laufende Abfrage wird abgebrochen, damit sie sich nicht mit der
        nächsten Verbindung überschneidet. Ein Schaltbefehl läuft zu Ende.
        """
        if self.switching:
            async with self._sequence_lock:
                self._stopped = True
        self._stopped = True
        if (sock := self._sock) is not None:
            with suppress(OSError):
                # Nicht SSLSocket.shutdown: Der andere Thread liest noch.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
        await asyncio.to_thread(self._close_sync)

    # --- Abfragen (Aufrufer hält sequence()) ---

    async def get_partitions(self) -> dict[str, Partition]:
        """Liest alle Teilbereiche."""
        data = await self._request("GET", "/system/partitions/")
        return {p.id: p for p in map(_partition, _list(data))}

    async def get_partition(self, partition_id: str) -> Partition:
        """Liest einen Teilbereich."""
        return _partition(
            await self._request("GET", f"/system/partitions-{partition_id}/")
        )

    async def get_zones(self, partition_id: str, required: bool) -> list[Zone]:
        """Liest die Melder eines Teilbereichs.

        required: Der Teilbereich muss Melder haben. Liefert die Anlage keine,
        wird einmal nachgefragt.
        """
        path = f"/system/partitions-{partition_id}/zones/"
        raw = await self._optional(path)
        if not raw and required:
            raw = await self._optional(path)
        return [_zone(item, partition_id) for item in raw]

    async def get_messages(self, path: str) -> tuple[Message, ...]:
        """Liest /faults/ oder /alarms/."""
        return tuple(map(_message, await self._optional(path)))

    async def _optional(self, path: str) -> list[Any]:
        """Liest eine Liste, die ältere Firmware eventuell nicht kennt.

        Belegt die Verbindung nur für diese Anfrage, damit ein Schaltbefehl
        dazwischen kommt. Der Aufrufer darf sequence() deshalb nicht halten.
        """
        try:
            async with self.sequence():
                return _list(await self._request("GET", path))
        except SecvestNotFoundError:
            _LOGGER.debug("%s gibt es an dieser Anlage nicht", path)
            return []

    async def get_log_alarms(self, since: int | None) -> list[LogAlarm]:
        """Liest Alarme aus dem Protokoll, älteste zuerst.

        since ist Ortszeit der Anlage wie in LogAlarm.timestamp, None liest das
        ganze Protokoll. Dauert an der Anlage mehrere Sekunden.
        """
        path = "/logs/"
        if since is not None:
            path += f"?$filter=timestamp%20ge%20{since}"
        alarms = [a for a in map(_log_alarm, await self._optional(path)) if a]
        # Ob jede Firmware den Filter beachtet, ist nicht bekannt.
        return sorted(
            (a for a in alarms if since is None or a.timestamp >= since),
            key=lambda a: a.id,
        )

    # --- Schalten (Aufrufer hält sequence()) ---

    async def switch(self, current: Partition, target: str) -> Partition:
        """Schaltet einen Teilbereich und prüft den erreichten Zustand.

        current muss gerade erst gelesen worden sein.
        """
        partition_id = current.id
        if current.state == target:
            return current
        if current.alarm:
            if target != STATE_UNSET:
                raise SecvestRefusedError(
                    "Es steht ein Alarm an. Bitte zuerst unscharf schalten."
                )
            if current.state != STATE_ACKNOWLEDGED:
                await self._acknowledge(partition_id)
        elif target in ARMED_STATES and current.state in ARMED_STATES:
            # Direkt zwischen intern und extern wechselt die Anlage nicht.
            await self._put_state(partition_id, STATE_UNSET)
            try:
                return await self._put_state(partition_id, target)
            except SecvestRefusedError as err:
                raise type(err)(
                    f"{err} Achtung: Der Teilbereich ist jetzt unscharf.",
                    err.reasons,
                ) from err
        return await self._put_state(partition_id, target)

    async def _acknowledge(self, partition_id: str) -> None:
        """Quittiert den Alarm. Unscharf wird danach in jedem Fall versucht."""
        try:
            await self._put_state(partition_id, STATE_ACKNOWLEDGED)
        except (SecvestRefusedError, SecvestConnectionError) as err:
            _LOGGER.warning("Alarm ließ sich nicht quittieren: %s", err)

    async def _put_state(self, partition_id: str, target: str) -> Partition:
        path = f"/system/partitions-{partition_id}/"
        try:
            answer = await self._request("PUT", path, {"state": target})
        except SecvestConnectionError as err:
            # Unklar, ob der Befehl ankam: nachsehen statt noch einmal senden.
            _LOGGER.debug("Keine Antwort auf %s: %s", target, err)
        else:
            if isinstance(answer, list):
                raise _refused(answer, target)
            if isinstance(answer, dict) and answer.get("state") == target:
                return _partition(answer)
        partition = await self.get_partition(partition_id)
        if partition.state != target:
            raise SecvestRefusedError(
                f"Die Anlage hat nicht geschaltet, Zustand ist {partition.state!r}."
            )
        return partition

    # --- HTTP ---

    async def _request(
        self, method: str, path: str, body: dict[str, str] | None = None
    ) -> Any:
        if self._auth_failed:
            raise SecvestAuthError("Zugangsdaten wurden bereits abgelehnt")
        status, payload = await asyncio.to_thread(
            self._request_sync, method, path, body
        )
        if status == http.client.OK:
            return _loads(payload)
        if status == http.client.UNAUTHORIZED:
            self._auth_failed = True
            raise SecvestAuthError("Benutzer oder Passwort abgelehnt")
        if status == http.client.FORBIDDEN:
            if b"installer" in payload:
                raise SecvestInstallerError(
                    "Der Errichter ist an der Anlage angemeldet."
                )
            raise SecvestRefusedError(
                "Der Benutzer hat an der Anlage kein Recht für diesen Teilbereich."
            )
        if status == http.client.NOT_FOUND:
            raise SecvestNotFoundError(f"{path} nicht vorhanden")
        if status == http.client.CONFLICT:
            try:
                items = _list(_loads(payload))
            except SecvestConnectionError:
                raise SecvestRefusedError(
                    "Die Anlage hat abgelehnt, der Grund ist nicht lesbar."
                ) from None
            raise _refused(items, (body or {}).get("state"))
        raise SecvestConnectionError(f"Unerwarteter HTTP-Status {status} für {path}")

    def _request_sync(
        self, method: str, path: str, body: dict[str, str] | None
    ) -> tuple[int, bytes]:
        with self._thread_lock:
            # Nur Lesezugriffe werden bei abgerissener Verbindung wiederholt.
            attempts = 2 if method == "GET" else 1
            while True:
                attempts -= 1
                if self._stopped:
                    raise SecvestConnectionError("Verbindung wurde beendet")
                try:
                    return self._send(method, path, body)
                except TimeoutError as err:
                    self._disconnect()
                    raise SecvestConnectionError("Zeitüberschreitung") from err
                except (OSError, http.client.HTTPException) as err:
                    self._disconnect()
                    if not attempts:
                        raise SecvestConnectionError(
                            f"Verbindung fehlgeschlagen: {err or type(err).__name__}"
                        ) from err

    def _send(
        self, method: str, path: str, body: dict[str, str] | None
    ) -> tuple[int, bytes]:
        if self._conn is not None and (
            time.monotonic() - self._last_used > MAX_IDLE or _closed(self._conn)
        ):
            self._disconnect()
        if self._conn is not None:
            # Folgeanfragen derselben Runde sagen nichts über das Offenhalten.
            if time.monotonic() - self._last_used > MIN_IDLE_PROOF:
                self.slow_connects = 0
        else:
            started = time.monotonic()
            self._conn = self._connect()
            self.last_connect_time = time.monotonic() - started
            slow = self.last_connect_time > SLOW_CONNECT
            self.slow_connects = self.slow_connects + 1 if slow else 0
        conn = self._conn
        if conn.sock is not None:
            slow = path.startswith("/logs/")
            conn.sock.settimeout(LOG_TIMEOUT if slow else READ_TIMEOUT)
        conn.request(
            method,
            path,
            body=None if body is None else json.dumps(body).encode(),
            headers=self._headers,
        )
        response = conn.getresponse()
        payload = response.read()
        self._last_used = time.monotonic()
        self._read_clock(response.getheader("Date"))
        if isinstance(conn.sock, ssl.SSLSocket):
            # Bei TLS 1.3 gibt es das Session-Ticket erst nach dem Handshake.
            self._session = conn.sock.session
        if response.will_close:
            self._disconnect()
        return response.status, payload

    def _read_clock(self, date: str | None) -> None:
        with suppress(TypeError, ValueError):
            self.clock_offset = parsedate_to_datetime(date).timestamp() - time.time()

    def _connect(self) -> http.client.HTTPSConnection:
        try:
            sock = self._handshake()
        except ssl.SSLError:
            if self._legacy_tls:
                raise
            _LOGGER.info("TLS-Handshake abgelehnt, versuche ältere Verfahren")
            self._legacy_tls = True
            self._context = None
            self._session = None
            sock = self._handshake()
        self.session_resumed = sock.session_reused
        certificate = sock.getpeercert(binary_form=True) or b""
        fingerprint = hashlib.sha256(certificate).hexdigest()
        if self.fingerprint is None:
            self.fingerprint = fingerprint
        elif self.fingerprint != fingerprint:
            # Vor dem Senden der Zugangsdaten abbrechen.
            sock.close()
            raise SecvestCertificateError("Das Zertifikat der Anlage hat sich geändert")
        sock.settimeout(READ_TIMEOUT)
        conn = http.client.HTTPSConnection(
            self.host, self.port, timeout=READ_TIMEOUT, context=self._context
        )
        conn.sock = sock
        return conn

    def _handshake(self) -> ssl.SSLSocket:
        if self._context is None:
            self._context = _tls_context(self._legacy_tls)
        raw = socket.create_connection((self.host, self.port), CONNECT_TIMEOUT)
        try:
            sock = self._context.wrap_socket(
                raw, session=self._session, do_handshake_on_connect=False
            )
        except BaseException:
            raw.close()
            raise
        self._sock = sock
        try:
            if self._stopped:
                raise ConnectionAbortedError("Verbindung wurde beendet")
            sock.do_handshake()
        except BaseException:
            self._sock = None
            sock.close()
            raise
        return sock

    def _disconnect(self) -> None:
        if self._conn is not None:
            self._sock = None
            self._conn.close()
            self._conn = None

    def _close_sync(self) -> None:
        with self._thread_lock:
            self._disconnect()


def _closed(conn: http.client.HTTPSConnection) -> bool:
    """Ob die Anlage die ruhende Verbindung geschlossen hat (dann ist EOF lesbar)."""
    if conn.sock is None:
        return True
    try:
        return bool(select.select([conn.sock], [], [], 0)[0])
    except (OSError, ValueError):
        return True


def _tls_context(legacy: bool) -> ssl.SSLContext:
    """Die Anlage hat ein selbst signiertes Zertifikat, geprüft wird der Fingerprint."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    if legacy:
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        context.set_ciphers("ALL:@SECLEVEL=0")
    return context


def _loads(payload: bytes) -> Any:
    try:
        # strict=False: In Namen können rohe Steuerzeichen stehen.
        return json.loads(payload.decode("utf-8", errors="replace"), strict=False)
    except ValueError as err:
        raise SecvestConnectionError("Antwort ist kein gültiges JSON") from err


def _list(data: Any) -> list[Any]:
    if not isinstance(data, list):
        raise SecvestConnectionError("Antwort hat ein unerwartetes Format")
    return data


def _partition(data: Any) -> Partition:
    try:
        zones = data.get("zones")
        return Partition(
            id=str(data["id"]),
            name=str(data.get("name") or f"Teilbereich {data['id']}").strip(),
            state=str(data["state"]),
            zone_ids=tuple(map(str, zones)) if isinstance(zones, list) else None,
        )
    except (AttributeError, KeyError, TypeError) as err:
        raise SecvestConnectionError("Teilbereich nicht lesbar") from err


def _zone(data: Any, partition_id: str) -> Zone:
    try:
        return Zone(
            id=str(data["id"]),
            name=str(data.get("name") or f"Melder {data['id']}").strip(),
            state=str(data["state"]),
            partition_id=partition_id,
            omitted=str(data.get("omitted", False)).lower() == "true",
            inner=(str(data["inner"]).lower() == "true" if "inner" in data else None),
        )
    except (AttributeError, KeyError, TypeError) as err:
        raise SecvestConnectionError("Melder nicht lesbar") from err


def _message(data: Any) -> Message:
    if not isinstance(data, dict):
        return Message(type="", text=str(data))
    kind = str(data.get("type", ""))
    zone = data.get("affects-zone")
    return Message(
        type=kind,
        text=str(data.get("ui-string") or f"Meldung {kind}").strip(),
        zone_id=None if zone is None else str(zone),
    )


def _log_alarm(data: Any) -> LogAlarm | None:
    """Alarmeintrag oder None bei anderen und unlesbaren Einträgen."""
    try:
        if data["type"] != "alarm":
            return None
        event = data["events"][0]
        zone = event.get("zone")
        return LogAlarm(
            id=int(data["id"]),
            timestamp=int(event["timestamp"]),
            text=str(data.get("desc") or "Alarm").strip(),
            zone_id=None if zone is None else str(zone),
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


def _refused(items: list[Any], target: str | None) -> SecvestRefusedError:
    reasons = tuple(_message(item).text for item in items)
    if reasons:
        return SecvestRefusedError(f"Blockiert durch: {', '.join(reasons)}.", reasons)
    if target == STATE_PARTSET:
        return SecvestNothingToArmError(
            "Hier gibt es keinen Melder, der intern überwacht wird."
        )
    return SecvestRefusedError("Die Anlage hat abgelehnt, ohne einen Grund zu nennen.")
