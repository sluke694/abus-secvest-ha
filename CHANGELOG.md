# Änderungen

## 1.4.1
- Behoben: Die Meldung, dass ein Melder wieder in Ruhe ist („Einbruch … ok“), galt als neuer Alarm.
- Behoben: Geht die Uhr der Anlage falsch oder wird sie verstellt, werden neue Alarme trotzdem richtig erkannt.
- Neu: Attribut `uhr_abweichung_min` an „Alle Teilbereiche“.
- README überarbeitet, Änderungsliste ergänzt.

## 1.4.0
- Neu: Ereignis `abus_secvest_alarm`, einmal je Alarm, mit Melder, Text und Zeit.
- Kurze Alarme zwischen zwei Abfragen werden über das Protokoll der Anlage erkannt.
- Scharf/unscharf und Alarm werden immer zuerst gelesen und sofort angezeigt, auch wenn die Anlage langsam antwortet.
- Ein Alarmabbruch zählt nicht mehr als Melder.

## 1.3.0
- Neu: Sensor „Alarmauslöser“.

## 1.2.1
- Behoben: Lieferte die Anlage für einen Teilbereich vorübergehend keine Melder, wurde er bei „Alle Teilbereiche“ ohne Meldung ausgelassen. **Ältere Versionen bitte aktualisieren.**
- Neuladen der Integration wartet nicht mehr auf eine laufende Abfrage.

## 1.2.0
- Neu: Intern scharf wahlweise als „Zu Hause“ oder „Nacht“.
- Die Verbindung zur Anlage wird nach Möglichkeit offen gehalten, damit Befehle schneller ankommen.

## 1.1.0
- Schnelleres Schalten mit sofortiger Anzeige „wird scharf/unscharf geschaltet“.
- Scharf/unscharf wird alle 10 s abgefragt, einstellbar ab 5 s.

## 1.0.1
- „Alle Teilbereiche“ überspringt bei intern scharf Teilbereiche ohne intern überwachten Melder.

## 1.0.0
- Erste Version: Teilbereiche schalten, Melder, Störungen und Alarme anzeigen.
