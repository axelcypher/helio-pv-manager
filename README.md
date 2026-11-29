# Helio

Dashboard und Ladesteuerung für die PV-Anlage: zeigt alles, was bisher das
SMA Sunny Portal gezeigt hat (Live-Energiefluss, Tages-, Monats-, Jahres- und Gesamtwerte, je
Wechselrichter, Batterie, Autarkie- und Eigenverbrauchsquote, Euro-Auswertung, Ereignisse), nur
lokal und ohne Cloud. Daten kommen per **Modbus TCP direkt von den Geräten**; die ABB-Wallbox wird
nach PV-Überschuss gesteuert und lädt ohne die App weiter wie bisher.

## Geräte

| Gerät | Adresse (der Anlage) | Register |
| --- | --- | --- |
| SMA Sunny Boy 3.0 | 192.0.2.10:502, Unit 3, FC 4 | 30775 AC-Leistung, 30529 Gesamtertrag, 30535 Tagesertrag, DC A/B, Zustand 30201, **30865/30867 Netzbezug/-einspeisung** und 30581/30583 Zähler (vom Sunny Home Manager 2.0) |
| SMA Sunny Boy 4.0 | 192.0.2.11:502, Unit 3, FC 4 | wie oben (zweite Quelle für die Netzwerte) |
| SMA Sunny Tripower 8.0 SE (Hybrid) + Batterie | 192.0.2.12:502, Unit 3, FC 4 | PV = 30773 + 30961 (DC A/B), 30775 AC-Leistung inkl. Batterie, 30845 SoC, 31393/31395 Lade-/Entladeleistung, 30955 Batteriestatus, Netzwerte wie oben; 31397/31401 fehlen (Batterie-Energie wird integriert) |
| ABB Terra AC 11 | Adresse unbekannt (192.0.2.90:8080 ist die Batterie, nicht die Wallbox; die App fragt diese Adresse nie ab) | 4006h–401Eh lesen, 4100h Stromgrenze, 4105h Sitzung, 4106h Timeout (ABB *Terra AC Modbus Communication* v1.7); am Gateway bisher Exception 02, daher deaktiviert und „nicht verifiziert“ |

Der Sunny Home Manager 2.0 spricht selbst kein Modbus; seine Messwerte kommen über die
Wechselrichter. Hausverbrauch = AC aller Wechselrichter (beim Hybrid inkl. Batterie) + Bezug − Einspeisung.
Alle Adressen sind in der Oberfläche unter **Einstellungen → Geräte** änderbar.

## Ladesteuerung

Modi: **Aus**, **Nur PV** (Start/Stopp mit Verzögerung), **Min + PV**, **Sofort**. Einstellbar: ob die
Batterie das Auto mitladen darf und bis zu welchem Ladezustand, bis zu welchem SoC die Batterie
Vorrang hat, Phasen, Mindest-/Höchststrom. Optional sperrt die App die Batterie über die externe
Leistungsvorgabe des Storage (40151/40149), wenn sie nicht ins Auto entladen soll.

**Ausfallsicherheit** (`helio/controller.py`):

- Die App stoppt nie eine Ladesitzung (4105h), sie pausiert nur mit einer Stromgrenze < 6 A.
- Ohne angestecktes Auto und bei jedem Beenden setzt sie den Rückfallstrom (Standard 16 A = wie bisher).
- Sie setzt den Kommunikations-Timeout (4106h) und schreibt die Vorgabe regelmäßig neu.
- Was die Terra AC nach dem Timeout tut, beschreibt ABB nicht. Der **Rückfalltest** unter *Laden →
  Ausfallsicherheit* prüft es am echten Gerät in zwei Schritten: Schweigen während das Auto
  langsam lädt (lädt es weiter? → `timeout_safe`) und Schweigen aus einer Pause (lädt es von
  selbst wieder? → `fallback_verified`). Bis `timeout_safe` gilt, schreibt die App den längsten
  Timeout (65535 s); bis beides bestanden ist, pausiert sie nie. Ein Wechsel der
  Wallbox-Verbindung setzt beides zurück. Danach wird der vorherige Zustand wiederhergestellt.
- Testergebnisse gelten nur für die getestete Wallbox (Adresse, Port, Unit, Transport,
  Registerkarte); ein Test am Simulator erlaubt an der echten Wallbox nichts. Beim Beenden schreibt
  die App den ursprünglichen Timeout der Wallbox zurück.
- Die Batteriesperre (externe Leistungsvorgabe 40151/40149) gibt es nur an einem reinen
  Batteriewechselrichter (Sunny Boy Storage). Am Hybrid (Sunny Tripower SE) begrenzt die Vorgabe
  den ganzen AC-Ausgang samt PV, deshalb sperrt die App dort nicht. Die Sperre wird jede Minute
  erneuert, bei weiterer Entladung schneller; wirkt sie nicht, meldet die App das.
- `HELIO_CONTROL=false` schaltet alle Schreibzugriffe ab (nur Anzeige).

## Simulator

`python -m helio.simulator` startet Modbus-TCP-Server für alle vier Geräte (Ports 1502–1505)
mit realistischen Tageskurven (Sonnenstand, Wolken, Haushalt, Auto mit Ankunftszeiten, Batterie,
Wallbox inkl. Timeout). Mit `HELIO_SIMULATION=true` zeigen die Standardadressen auf den
Simulator, und alle geschriebenen Werte sind als `sim` markiert; *Einstellungen → System* löscht
sie, sobald die echten Geräte angebunden sind. `HELIO_SIM_SEED_DAYS=N` füllt eine leere
Datenbank mit N Tagen simulierter Historie.

## Daten

SQLite (`/data/helio.db`, WAL): Live-Werte im Speicher (alle 5 s, 6 h), Fünf-Minuten-Werte,
Tageswerte; Monate, Jahre, Gesamt sind Summen der Tage. Energie aus den Gerätezählern, wo möglich,
sonst integriert. Rund 330 Byte pro Fünf-Minuten-Zeile, etwa 30–40 MB pro Jahr; der aktuelle
Bedarf steht unter *Einstellungen → System*. Aufbewahrung ist einstellbar (Standard: unbegrenzt).

**Sunny-Portal-Import**: CSV-Export unter *Einstellungen → Import* hochladen, auch mehrere
Dateien auf einmal. Erkannt werden das ennexOS-Format „Analyse Pro“ (Spalten
`<Größe> [kW] / <Gerät>`, Werte je Wechselrichter, Batterie und Ladezustand; doppelte Netzwerte
von Anlage und Home Manager werden nur einmal gezählt) und die klassischen Exporte
(Tag/Monat/Jahr). Vorschau der erkannten Spalten, dann Import. Eine Datei wird nur einmal
importiert, überlappende Wochen ersetzen statt zu addieren, gemessene Werte werden nie überschrieben.
Geschätzte Werte (siehe unten) ersetzt der Import vollständig.

**Aufzeichnungslücken** (`helio/gaps.py`): Fehlt mindestens ein ganzes Fünf-Minuten-Intervall
(VPN weg, Neustart, Absturz), füllt Helio die Lücke nach dem Wiederverbinden aus den Gerätezählern.
Netzbezug und Einspeisung sind die Differenzen der Netzzähler (vom Home Manager über die
Wechselrichter), der Verbrauch ist AC aller Wechselrichter + Bezug − Einspeisung, PV je
Wechselrichter sein Ertrag, beim Hybrid AC-Ertrag minus Netto-Abgabe der Batterie (Ladezustand ×
Kapazität). Diese Summen stimmen; der Verlauf folgt dem mittleren Tagesprofil der letzten 14 Tage,
die Batterie gleicht jedes Intervall aus (ihr Netto über die Lücke ist gemessen, Laden und Entladen
einzeln sind geschätzt). Die Zeilen haben die Quelle `estimate`, das Tagesdiagramm zeigt sie als
„geschätzt“, ein Ereignis nennt die Summen. Annahme: der Gesamtertrag des Hybrids (30529) ist seine
AC-Abgabe inkl. Batterie. Lädt der Hybrid seine Batterie aus dem Netz, zählt das nicht als Verbrauch: nachts
hat er keine PV, tagsüber höchstens seinen üblichen Anteil neben den Sunny Boys (aus dem Verlauf der
letzten 14 Tage; ohne diesen Verlauf wird alles als PV gewertet).

Ein Intervall-Import (z. B. „Analyse Pro – Woche“) ersetzt geschätzte Zeilen; deckt er eine Lücke
nur teilweise ab, wird der Rest neu verteilt, damit die Summe weiter stimmt. Ein Tageswert-Import
ersetzt nur Tage, die vollständig geschätzt sind. Importierte Tageswerte werden nie durch Schätzungen
überschrieben. Nicht geschätzt werden Lücken über 7 Tage, ohne Netzzähler und im Simulator (dann
nennt ein Ereignis den Grund), ebenso wenig der Ausfall einzelner Geräte, solange andere antworten. Ein Auto, das in der Lücke
lädt, zählt dort als Hausverbrauch. Ein Import ersetzt eine geschätzte Zeile ganz, auch Felder, die
die Datei nicht enthält (eine reine PV-Datei löscht also die geschätzten Netzwerte dieser Zeilen; beim Neuverteilen landen
diese dann in den übrigen geschätzten Zeilen der Lücke, die Summe bleibt richtig).
Liegt für einen Tag, den die Lücke nur teilweise berührt, schon ein importierter Tageswert vor, wird
nicht geschätzt. Geräte, die erst nach dem Wiederverbinden antworten, verlieren die Energie bis zu
ihrer ersten Antwort (wenige Minuten).
Die Wechselrichter puffern selbst nur ihren PV-Ertrag; Netz- und Hausverlauf gibt es vollständig nur
im Sunny Portal.

**Euro**: Standard ist der Day-Ahead-Börsenpreis von energy-charts.info (ohne API-Key) plus
Aufschlag und MwSt.; ein fester Preis und die Einspeisevergütung lassen sich eintragen.

## Konfiguration (Umgebung)

| Variable | Bedeutung | Standard |
| --- | --- | --- |
| `HELIO_DATA_DIR` | Datenverzeichnis | `/data` |
| `HELIO_SIMULATION` | Simulationsmodus | `false` |
| `HELIO_SIMULATOR_HOST` | Host des Simulators | `127.0.0.1` |
| `HELIO_SIM_SEED_DAYS` | simulierte Historie für leere DB | `0` |
| `HELIO_EMBEDDED_SIMULATOR` | Simulator im selben Prozess (Entwicklung) | `false` |
| `HELIO_CONTROL` | Ladesteuerung/Schreibzugriffe | `true` |
| `HELIO_POLL_INTERVAL` | Abfrageintervall in s | `5` |
| `HELIO_FETCH_PRICES` | Börsenpreise abrufen | `true` |
| `HELIO_PUBLIC_URL` | Link in Benachrichtigungen | leer |
| `TZ` | Zeitzone | `Europe/Berlin` |
| `TRUST_PROXY_HEADERS` | `X-Forwarded-*` vertrauen (hinter Traefik) | `false` |
| `SECRET_KEY` | Signatur der Sitzungs-Cookies | zufällig je Start |
| `AUTH_MODE` | `none` oder `oidc` | `none` |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_DISCOVERY_URL` | authentik-Provider; Redirect-URI `https://<host>/auth/callback` | leer |
| `OIDC_ALLOWED_GROUP` | nur diese Gruppe darf sich anmelden | leer |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS` | SMTP-Relay | `helio@localhost` |

Benachrichtigungen: E-Mail, Discord-Webhook, Telegram-Bot (weitere Kanäle: eine Klasse in
`helio/notify.py`). Regeln und Empfänger in der Oberfläche.

## Entwicklung

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
cd frontend && npm ci && npm run build && cd ..
HELIO_DATA_DIR=./data HELIO_SIMULATION=true HELIO_EMBEDDED_SIMULATOR=true \
  HELIO_SIM_SEED_DAYS=60 python -m helio   # http://localhost:8080
python -m pytest
```

Frontend mit Hot Reload: `cd frontend && npm run dev` (Proxy auf `localhost:8080`).
API-Dokumentation: `/api/docs`.

## Betrieb

Image `ghcr.io/axelcypher/helio:sha-<commit>` (CI: `.github/workflows/container-image.yml`).
Deployment über `owner/gitops` (`apps/docker/helio/`), Doku in
der Betriebsdoku
