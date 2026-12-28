# ABUS Secvest für Home Assistant

Spricht die Secvest (FUAA50000) direkt per HTTPS im Heimnetz an. FHEM, MQTT und Cloud sind nicht nötig. Inoffiziell, kein Produkt von ABUS. Pfade und Befehle stammen aus dem FHEM-Modul `58_Secvest.pm` von Peter J. Flathmann, Details zu Meldern, Störungen und Alarmen aus der Doku [secvest-api](https://github.com/thomasdanz/secvest-api).

## Installation

1. Einstellungen → **Marketplace** → **Über Link hinzufügen**, `https://github.com/sluke694/abus-secvest-ha` eintragen und hinzufügen. (Vor Home Assistant 2026.11: HACS → ⋮ → Benutzerdefinierte Repositories, Typ Integration.)
2. „ABUS Secvest (lokal)“ herunterladen und Home Assistant neu starten.
3. Einstellungen → Geräte & Dienste → Integration hinzufügen → **ABUS Secvest (lokal)**.
4. IP-Adresse der Anlage, Port 4433 und die Zugangsdaten aus FHEM eingeben. Der Errichter-Code funktioniert nicht.
5. Optional: Zahnrad der Integration → Code für Home Assistant und Abfrageintervall setzen. Ohne Code kann jeder mit Zugriff auf Home Assistant unscharf schalten, auch Automationen und freigegebene Sprachassistenten.

Alternativ von Hand: Ordner `custom_components/abus_secvest` nach `/config/custom_components/` kopieren und neu starten.

Getestet mit Home Assistant 2026.10 und 2026.12 gegen eine simulierte Anlage. Rückmeldungen von echten Anlagen sind willkommen.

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
| unscharf (`unset`) | `disarmed` |
| intern scharf (`partset`) | `armed_home`, per Option `armed_night` |
| scharf (`set`) | `armed_away` |
| Alarm | `triggered` |

„Alle Teilbereiche“ zeigt `disarmed`, sobald ein Teilbereich unscharf ist. Sind alle scharf, aber mindestens einer nur intern, zeigt es `armed_home`.

Unter Zahnrad → „Intern scharf anzeigen als“ wählst du „Zu Hause“ oder „Nacht“. Entsprechend heißt die Aktion `alarm_arm_home` oder `alarm_arm_night`; die jeweils andere gibt es dann nicht.

## Verhalten

- **Intern ↔ extern:** Die Anlage kann nicht direkt wechseln. Die Integration schaltet dazwischen kurz unscharf.
- **Teilbereich ohne intern überwachten Melder:** Die Anlage schaltet ihn nicht intern scharf. „Alle Teilbereiche“ überspringt ihn und zeigt trotzdem `armed_home`; er steht im Attribut `intern_nicht_ueberwacht`. Sein eigenes Alarmpanel meldet beim Versuch einen Fehler.
- **Offener Melder:** Das Scharfschalten schlägt mit einer Meldung fehl, die den Melder nennt. Bei „Alle Teilbereiche“ werden die übrigen trotzdem scharf.
- **Alarm:** Unscharf quittiert zuerst den Alarm. Das Rücksetzen danach geht nur an der Anlage.
- **Alarmauslöser:** Bei Alarm steht dort sofort „Vermutlich …“ mit dem gerade offenen Melder. Danach liest die Integration das Protokoll der Anlage (mehrere Sekunden) und zeigt den dort genannten Melder. Zeit, Text der Anlage, weitere Melder und Herkunft stehen in den Attributen. Beim ersten Start wird der letzte Alarm aus dem Protokoll übernommen. Solange etwas scharf ist, liest sie das Protokoll einmal pro Minute und außerdem nach jedem Unscharfschalten. So fallen auch kurze Alarme auf, die `triggered` nie gezeigt hat.
- **Automation bei Alarm:** Das Ereignis `abus_secvest_alarm` kommt einmal je Alarm, mit `melder`, `meldung`, `weitere_melder`, `zeit` und `quelle`. Es meldet auch kurze Alarme und ist deshalb zuverlässiger als `triggered`, kommt aber einige Sekunden später.
- **Keine Ausgangsverzögerung:** Laut der genannten Doku schaltet die Anlage über diese Schnittstelle sofort scharf.
- **Schalten:** Das Panel zeigt sofort `arming` bzw. `disarming` und wechselt, sobald die Anlage bestätigt. Dauer des letzten Befehls: Attribut `letzte_schaltdauer_s`.
- **Abfrage:** Scharf/unscharf alle 10 s (einstellbar ab 5 s), Melder, Störungen und Alarme alle 30 s (ab 24 s). Antwortet die Anlage langsam, hat scharf/unscharf Vorrang, und die übrigen Werte werden seltener gelesen. Die Anlage meldet Änderungen über diese Schnittstelle nicht von selbst. Schließt die Anlage die Verbindung zwischen den Abfragen, kostet der Neuaufbau rund 7 s. Die Integration fragt dann alle 5 s ab, um sie offen zu halten. Hilft das nicht oder antwortet die Anlage nicht, fragt sie seltener ab.
- **Falsches Passwort:** Nach einer Ablehnung fragt die Integration nicht weiter ab, sondern bittet um neue Anmeldung. Das vermeidet Sabotagealarm durch Fehlversuche.
- **Zertifikat:** Beim Einrichten wird das Zertifikat der Anlage gespeichert. Ändert es sich, werden keine Zugangsdaten gesendet und du musst neu bestätigen.

## Umstieg von FHEM

1. In FHEM das Abfragen abschalten (`attr <Gerätename> pollingInterval 0`) oder den FHEM-Raspberry ausschalten, damit nicht zwei Systeme gleichzeitig zugreifen.
2. Je Teilbereich testen: intern, unscharf, scharf, unscharf. Danach „Alle Teilbereiche“. Zustand jeweils am Bedienteil vergleichen.
3. Dashboard, Automationen und Sprachassistenten auf die neue Entität umstellen. Die Zustände können anders heißen als bei der bisherigen MQTT-Entität.
4. Erst dann die MQTT-Entität löschen und den Raspberry abbauen.

## Fehlersuche

Einstellungen → Geräte & Dienste → ABUS Secvest → Debug-Protokoll aktivieren. Passwörter werden nicht protokolliert.
