# Changelog

Alle nennenswerten Änderungen an Helio. Format nach [Keep a Changelog](https://keepachangelog.com/de/1.1.0/);
Helio hat keine Versionsnummern, die Abschnitte sind nach Datum benannt. Images tragen den Tag
`sha-<commit>`.

## 2026-12-08

### Geändert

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
