# Changelog

Alle nennenswerten Änderungen an Helio. Format nach [Keep a Changelog](https://keepachangelog.com/de/1.1.0/);
Helio hat keine Versionsnummern, die Abschnitte sind nach Datum benannt. Images tragen den Tag
`sha-<commit>`.

## 2026-12-29

### Behoben

- **Gesperrte Ladesteuerung:** Verhindert Helio selbst das Schreiben an die Wallbox (kein synchroner
  Postgres-Standby), kommt nach zehn Minuten eine Meldung, und eine, wenn es wieder geht.
- **Log:** Fehler bei Wetterprognose, Ertragserwartung und Ortssuche nennen nicht mehr die Koordinaten
  der Anlage oder den gesuchten Ort.
- **Wallbox nicht erreichbar** oder im Test erscheint nicht mehr als „Noch nicht eingerichtet“, der
  Lademodus bleibt wählbar.
- **Seite „Laden“** zeigt Änderungen von anderen Geräten ohne Neuladen.
- **„Live“** steht nur noch da, solange neue Messwerte kommen. Nach 30 s ohne neue steht dort ihr Stand.
- **Blättern:** Zahlen des alten Zeitraums stehen nicht mehr unter der neuen Überschrift, und eine
  späte Antwort überschreibt keine neuere. Finanzen und Ereignisse zeigen Ladefehler an.

## 2026-12-28

### Behoben

- **Kurzer Aussetzer der Wallbox** (bis 60 s) pausiert ein laufendes Laden nicht mehr und kürzt die
  Stoppverzögerung nicht ab. Beginnt der Sonnenmangel erst mit dem Aussetzer, pausiert es wie bisher.
- **Wallbox nimmt keine Vorgaben an:** nach 150 s kommt eine Meldung, und eine, wenn sie es wieder
  tut. Lässt sich nur der Timeout nicht schreiben, wird der Ladestrom trotzdem gesetzt.
- **„Mindestens“** lädt nicht mehr mit einem stehengebliebenen Akkustand weiter: Ist der letzte Wert
  älter als 15 Minuten, entscheidet der Lademodus.
- **Kein Hin und Her an den Grenzen der Hausbatterie:** Nach einem beendeten Laden beginnt das
  nächste erst 5 % darüber (oder bei voller Batterie).
- **Fehlercode der Wallbox** wird wieder gemeldet, wenn er weg war und zurückkommt.
- **Grundpreis** zählt vom ersten Tag mit Daten bis heute; „Gesamt“ rechnete ihn für 230 Jahre.
- **Import:** Ein Viertelstunden-Export, der einen Tag nur zum Teil enthält, ersetzt den schon
  importierten Tageswert nicht mehr.
- **Import:** Monatssumme und Viertelstunden desselben Monats werden nicht mehr addiert. Der Rest der
  Summe bleibt als Monatswert, der Monat behält seine Summe, auch bei umgekehrter Reihenfolge und neben
  selbst gemessenen Tagen. Früher doppelt gezählte Monate bleiben, bis dort wieder etwas importiert wird.
- **Log:** Adressen von Telegram und Discord, die ein Geheimnis enthalten, stehen nicht mehr darin.
- **Uhr zurückgestellt:** Lebenszeichen an die Wallbox und Wartezeiten ruhen danach nicht mehr bis
  zur alten Uhrzeit.
- **Wallbox über ein RS485-Gateway:** Eine verspätete Antwort gilt nicht mehr als Wert des nächsten
  Registers.
- **Ladeeinstellungen:** Zwei schnelle Änderungen über zwei Instanzen heben sich nicht mehr auf.
- **`HELIO_CONTROL`** leer gesetzt gilt als nicht gesetzt, mit Postgres bleibt die Steuerung also aus.
- **Ladevorgang:** War die Wallbox über zehn Minuten weg, zählt ihr eigener Zähler für diese Zeit.
- **Meldungen und Wochenbericht** werden nach einem Fehler nach 1, 5 und 15 Minuten erneut gesendet.
- **Import:** Leere Zellen ersetzen keine Schätzung und keine Monatssumme mehr. Spalten in kW in Tages-
  und Monatsdateien werden in Energie umgerechnet. Gezählt werden nur übernommene Zeilen, eine Datei
  ohne Wirkung ist danach nicht gesperrt. Die doppelte Stunde im Oktober stimmt auch, wenn die letzte
  Viertelstunde der Sommerzeit mit 03:00 beschriftet ist.
- **Kosten:** Am Tag der Inbetriebnahme zählt auch der importierte Rest des Tages. Börsenpreise eines
  Ausfalls werden bis zu 30 Tage nachgeholt.
- **Verbrauch je Wochentag** rechnet importierte Monatssummen nicht mehr als einen Tag.
- **Geschätzte Lücken** enthalten auch, was eine Batterie mit eigenem Wechselrichter abgab oder aufnahm.
- **„Simulation löschen“** rechnet den Tag des Wechsels neu.
- **Aufbewahrung** unter einem Tag löscht nicht mehr alles, sondern behält einen Tag.

## 2026-12-26

### Behoben

- **„Nur Sonnenstrom“ startet auch, wenn ein Gerät im Haus taktet:** Ein Herd oder Backofen, der
  alle paar Sekunden an- und ausgeht, setzte die Wartezeit vor dem Start jedes Mal zurück, das
  Auto lud trotz Überschuss nie. Einbrüche bis 30 Sekunden halten die Wartezeit jetzt nur an
  (zusammen höchstens die halbe Wartezeit). Eine nicht
  erreichbare Wallbox zählt als Einbruch. Nach „Aus“, einem Wallbox-Test oder entzogenem
  Schreibzugriff beginnt die Wartezeit neu.

## 2026-12-13

### Geändert

- **Wochenbericht statt Tageszusammenfassung:** sonntags um 21:30 kommt eine gestaltete
  HTML-Mail mit der Bilanz Montag bis Sonntag (Erzeugung, Erzeugung pro Tag, wohin der
  Solarstrom ging, woher der Strom kam, Einzelwerte, Euro). Hell und dunkel, Betreff beginnt
  mit „[Bericht]“, der Link kommt aus `HELIO_PUBLIC_URL`. Discord und Telegram bekommen
  weiter einen kurzen Text. Die Regel heißt jetzt „Wochenbericht“ und ist standardmäßig an.

## 2026-12-08

### Geändert

- **Keine Standortdaten mehr im Code:** Standardwerte sind neutral (Anlagenname leer, kein
  Standort, ein Gebäude „Haus“, Geräteliste ohne Adressen). Gesperrte Adressen kommen aus
  `HELIO_BLOCKED_HOSTS`, der Standard-Absender ist `helio@localhost`. Gespeicherte Einstellungen
  bleiben unverändert. Testdaten anonymisiert.

### Hinzugefügt

- **Laden nach Akkustand des Autos** (Karte *Akku des Autos* auf *Laden*): „Laden bis“ pausiert,
  sobald das Auto den Wert erreicht hat, bis es abgesteckt wird; „Mindestens“ lädt darunter mit
  voller Leistung, auch mit Netzstrom, in jedem Modus außer „Aus“. Es zählt nur ein Akkustand, den
  der OBD-Adapter nach dem Einstecken gemessen hat; ohne ihn entscheidet der Lademodus wie bisher.
  Pausiert wird nur ein Auto, dessen Akkustand beim Laden sichtbar gestiegen ist (so wird kein
  Gastauto wegen eines wach danebenstehenden Autos angehalten). Ohne bestandenen Rückfalltest lädt
  das Auto am Ziel langsam weiter statt zu pausieren. Standard: beides aus.

- **Auto-Akkustand ohne Formel im Adapter:** Liefert helio-obd selbst noch keinen Wert, rechnet
  Helio ihn aus den letzten Antworten der Suchanfragen (`/api/probes`, nur lesend), Standard
  OBD-PID 015B, eigene Formel je Adapter in den Geräte-Einstellungen; angezeigt mit „ca.“. Mit nur
  einem Auto steht dessen letzter Wert auch ohne Ladung am Auto („Stand …“).

- **Auto-Akkustand auf der Startseite:** In der Grafik *Jetzt* (Symbol- und Hausansicht) ist der
  Akkustand des ladenden Autos (OBD-Adapter helio-obd) der große Wert am Auto, wie bei der
  Hausbatterie; darunter die Ladeleistung, „–“ solange unklar ist, welches Auto lädt. Die
  Symbolansicht zeigt ihn zusätzlich als Ring; beide Ansichten nennen das Auto beim Namen (auf dem
  Handy in der Symbolansicht nur das erste Wort) und den Messzeitpunkt („gerade gemessen“).
- Unter der Grafik je Auto eine Zeile: das Auto an der Wallbox mit Messzeitpunkt, die anderen
  gedämpft mit letztem Wert und Alter („Zweitwagen · 81 % · Stand vor 12 min“), oder ein Hinweis,
  wenn der Akkustand des ladenden Autos unbekannt oder das Auto nicht eindeutig ist.
- Die Karte *Wallbox* auf der Startseite nennt Auto und Akkustand.
- Mehrere Adapter (mehrere Autos): Live-Daten mit `vehicles` (Liste, je Auto `at_wallbox`).
  Als ladendes Auto gilt eine Schätzung: die Wallbox lädt und genau ein Adapter antwortet mit wachem
  Auto (Antwort höchstens 90 s alt). Lädt ein Auto ohne Adapter, während ein anderes wach ist,
  liegt sie falsch.
- *Laden → Wallbox* zeigt alle Autos.

### Geändert

- Live-Daten: `vehicle` ist jetzt der erste Adapter (vorher der letzte); das betrifft nur Anlagen
  mit mehreren Adaptern.
- Der Schalter **Sicherheitsmodus aufheben** steht nicht mehr oben in der Karte *Laden → Wallbox*,
  sondern unter *Laden → Ausfallsicherheit → Für Fachleute* bei den Tests an der Wallbox. Die
  Hinweise oben bleiben und nennen den neuen Ort.

## 2026-12-05

### Hinzugefügt

- **Auto-Akkustand über den OBD-Adapter helio-obd**: neuer Gerätetyp
  `helio_obd`, liest `GET /api/state` des Adapters (HTTP, Standardport 8080, dieselbe
  VPN-Freigabe wie die Modbus-Gateways). Nur Anzeige auf *Laden → Wallbox* und als `vehicle` in
  den Live-Daten; die Ladesteuerung nutzt ihn nicht. Der Adapter schläft, solange das
  Auto ruht: Abfrage im Hintergrund (höchstens alle 30 s, 4 s Zeitlimit), letzter Wert mit
  Messzeitpunkt bleibt stehen, keine Offline-Meldungen. Standardliste: Eintrag „Auto“
  (ausgeschaltet, ohne Adresse).
- Akkustand und Bordspannung des Autos als Kanäle in der freien Analyse.

### Geändert

- Messkanäle der Analyse lassen Zeitstempel (`*_time`) aus.
- Geräte-Editor: Felder je nach Typ (Modbus, Speedwire, HTTP); Hinweis, dass der Auto-Adapter
  schlafen darf.

## 2026-12-04

### Hinzugefügt

- **Sicherheitsmodus aufheben** (*Laden → Wallbox*, `charging.safety_override`): erlaubt Pause und
  „Aus“ ohne bestandenen Rückfalltest. Bewusst in Kauf genommen: Stürzt Helio während einer Pause
  ab, bleibt das Auto pausiert, bis Helio wieder läuft. Testergebnisse und der lange Timeout
  bleiben unberührt; Ausschalten geht erst, wenn nicht „Aus“ gewählt ist.
- **Rückfallgrenze der Wallbox** (ABB Terra AC ab Firmware 1.8, Register 4109h/4024h): Helio hält
  sie auf dem Rückfallstrom, damit die Wallbox nach einem Ausfall von Helio mit diesem Strom
  weiterlädt, auch aus einer Pause. Ältere Firmware wird als „nicht unterstützt“ angezeigt.
- Firmware-Version (4004h) und Rückfallgrenze der Wallbox unter *Laden → Ausfallsicherheit*.
- Simulator: Rückfallgrenze, ältere Firmware ohne diese Register und eine Wallbox, die den
  Timeout ignoriert.

### Geändert

- **Rückfalltest** liest vor der Funkstille Timeout (4020h) und Rückfallgrenze zurück. Übernimmt
  die Wallbox sie nicht, ist der Test ungültig und setzt frühere Ergebnisse auf „nicht geprüft“
  zurück. Nach der Pause zählt zusätzlich, ob das Auto wirklich wieder lädt; das Protokoll nennt
  Firmware, Zustand und Leistung.
- `opentelemetry-api` auf 1.45.2 gepinnt: 1.46.0 (von FastAPI ungepinnt mitgezogen) ließ jede
  Anfrage mit einem `TypeError` scheitern, in der CI wie in einem neu gebauten Image.

### Behoben

- Der Rückfalltest konnte „nicht bestanden“ melden, obwohl die Wallbox den kurzen Timeout nie
  übernommen hatte, die Funkstille also nichts beweisen konnte.

### Bekannt

- Manche Wallboxen übernehmen Timeout und Rückfallgrenze, reagieren auf
  die Funkstille aber nicht. Vermutlich fragt ein anderes System sie weiter ab; bis das geklärt
  ist, pausiert Helio nur mit aufgehobenem Sicherheitsmodus.
