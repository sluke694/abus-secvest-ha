# ABUS Secvest für Home Assistant

Bindet die Funkalarmanlage ABUS Secvest lokal in Home Assistant ein: scharf, intern scharf und unscharf schalten, Melder, Störungen und Alarme anzeigen. Die Integration spricht per HTTPS direkt mit der Anlage im Heimnetz, ohne Cloud und ohne Zusatzgerät.

Inoffizielles Projekt, kein Produkt von ABUS. Nutzung auf eigene Gefahr. Die Integration ersetzt weder das Bedienteil noch eine Alarmweiterleitung der Anlage.

## Funktionen

- Alle Teilbereiche gemeinsam oder einzeln schalten
- Zustand jedes Melders, Störungen und Alarme mit den Texten der Anlage
- Anzeige, welcher Melder den letzten Alarm ausgelöst hat
- Ereignis für Automationen, z. B. für eine Nachricht aufs Handy
- Intern scharf wahlweise als „Zu Hause“ oder „Nacht“
- Optionaler Code für die Bedienung in Home Assistant
- Einrichtung komplett über die Oberfläche, auf Deutsch und Englisch

## Voraussetzungen

- ABUS Secvest mit Netzwerkanschluss, erreichbar per HTTPS (ab Werk Port 4433)
- Ein Benutzer der Anlage mit Recht für die gewünschten Teilbereiche, nicht der Errichter
- Home Assistant 2026.10 oder neuer

**Teststand:** Im Einsatz an einer FUAA50000 mit Home Assistant 2026.12 und dort erprobt. Ausnahme: Die Live-Meldung von Alarmen mit Auslöser (ab 1.4.0) ist bisher nur gegen eine simulierte Anlage getestet. Andere Secvest-Modelle sind ungetestet, Rückmeldungen gern als [Issue](https://github.com/sluke694/abus-secvest-ha/issues).

## Installation

1. Einstellungen → **Marketplace** → **Über Link hinzufügen**, `https://github.com/sluke694/abus-secvest-ha` eintragen und hinzufügen. (Vor Home Assistant 2026.11: HACS → ⋮ → Benutzerdefinierte Repositories, Typ Integration.)
2. „ABUS Secvest (lokal)“ herunterladen und Home Assistant neu starten.
3. Einstellungen → Geräte & Dienste → Integration hinzufügen → **ABUS Secvest (lokal)**.
4. IP-Adresse der Anlage, Port, Benutzer und Passwort eingeben. Neuere Firmware erwartet als Benutzer den Benutzer-Code statt des Namens.

Von Hand: Ordner `custom_components/abus_secvest` nach `/config/custom_components/` kopieren und neu starten.

## Einstellungen

Zu finden über das Zahnrad der Integration.

| Einstellung | Standard | Bedeutung |
|---|---|---|
| Intern scharf anzeigen als | Zu Hause | „Zu Hause“ (`alarm_arm_home`) oder „Nacht“ (`alarm_arm_night`); die jeweils andere Aktion gibt es dann nicht |
| Abfrageintervall scharf/unscharf | 10 s | ab 5 s |
| Abfrageintervall Melder, Störungen, Alarme | 30 s | ab 24 s |
| Code für Home Assistant | leer | gilt nur in Home Assistant, unabhängig vom Code der Anlage |
| Code auch zum Scharfschalten verlangen | aus | |

**Ohne Code kann jeder mit Zugriff auf Home Assistant unscharf schalten**, auch Automationen und freigegebene Sprachassistenten.

## Entitäten

| Entität | Bedeutung |
|---|---|
| Alarmpanel „Alle Teilbereiche“ | schaltet alle Teilbereiche mit Meldern nacheinander |
| Alarmpanel je Teilbereich | schaltet nur diesen |
| Binärsensor je Melder | an = offen |
| Binärsensor „Störung“ | an bei Störung, Texte im Attribut `meldungen` |
| Binärsensor „Alarm“ | an bei Alarm, Texte im Attribut `meldungen` |
| Sensor „Alarmauslöser“ | Melder, der den letzten Alarm ausgelöst hat; bleibt bis zum nächsten Alarm stehen |

| Secvest | Home Assistant |
|---|---|
| unscharf | `disarmed` |
| intern scharf | `armed_home`, per Einstellung `armed_night` |
| scharf | `armed_away` |
| Alarm | `triggered` |

„Alle Teilbereiche“ zeigt `disarmed`, sobald ein Teilbereich unscharf ist. Sind alle scharf, aber mindestens einer nur intern, zeigt es intern scharf.

## Automation bei Alarm

Das Ereignis `abus_secvest_alarm` kommt einmal je Alarm. Es meldet auch kurze Alarme, die zwischen zwei Abfragen beginnen und enden, kommt aber meist einige Sekunden später als `triggered`.

| Feld | Inhalt |
|---|---|
| `melder` | Name des auslösenden Melders |
| `meldung` | Text der Anlage |
| `weitere_melder` | Melder, die danach ausgelöst haben |
| `zeit` | Zeitpunkt laut Uhr der Anlage |
| `quelle` | woher die Angabe stammt |

```yaml
triggers:
  - trigger: event
    event_type: abus_secvest_alarm
actions:
  - action: notify.notify
    data:
      title: "Alarm: {{ trigger.event.data.melder }}"
      message: "{{ trigger.event.data.meldung or 'Alarm' }}"
```

## Gut zu wissen

**Schalten**
- Die Anlage kann nicht direkt zwischen intern scharf und scharf wechseln. Die Integration schaltet dazwischen kurz unscharf.
- Ist ein Melder offen, schlägt das Scharfschalten mit einer Meldung fehl, die ihn nennt. Bei „Alle Teilbereiche“ werden die übrigen trotzdem scharf.
- Hat ein Teilbereich keinen intern überwachten Melder, schaltet ihn die Anlage nicht intern scharf. „Alle Teilbereiche“ überspringt ihn und nennt ihn im Attribut `intern_nicht_ueberwacht`.
- Aus Home Assistant wird sofort scharf geschaltet, ohne Ausgangsverzögerung.
- Unscharf quittiert einen anstehenden Alarm. Zurücksetzen geht nur an der Anlage.

**Alarmauslöser**
- Bei Alarm steht dort zuerst „Vermutlich …“ mit dem gerade offenen Melder. Danach liest die Integration das Protokoll der Anlage und zeigt den dort genannten Melder.
- Das Protokoll wird bei Alarm gelesen, einmal pro Minute, solange etwas scharf ist, und nach jedem Unscharfschalten. Ein Schaltbefehl kann währenddessen einige Sekunden warten.
- Alte Alarme werden nach einem Neustart angezeigt, aber nicht als Ereignis gemeldet.
- Die Zeit stammt von der Uhr der Anlage. Wie viele Minuten sie vorgeht, zeigt das Attribut `uhr_abweichung_min` von „Alle Teilbereiche“.

**Abfrage**
- Die Anlage meldet Änderungen über diese Schnittstelle nicht von selbst, deshalb wird sie regelmäßig abgefragt.
- Antwortet sie langsam, hat scharf/unscharf Vorrang, und Melder und Störungen werden seltener gelesen.
- Greifen mehrere Systeme gleichzeitig auf die Anlage zu, kann sie langsamer antworten.

**Sicherheit**
- Lehnt die Anlage das Passwort ab, fragt die Integration nicht weiter ab, sondern bittet um neue Anmeldung. Das vermeidet Sabotagealarm durch Fehlversuche.
- Das Zertifikat der Anlage wird beim Einrichten gespeichert. Ändert es sich, werden keine Zugangsdaten gesendet, bis du es bestätigst.

## Fehlersuche

Einstellungen → Geräte & Dienste → ABUS Secvest → Debug-Protokoll aktivieren. Passwörter werden nicht protokolliert.

## Änderungen

Siehe [CHANGELOG.md](CHANGELOG.md).

## Quellen

Schnittstelle nach dem Modul `58_Secvest.pm` von Peter J. Flathmann und der Doku [secvest-api](https://github.com/thomasdanz/secvest-api).
