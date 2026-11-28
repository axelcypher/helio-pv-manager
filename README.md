# Sonnenwerk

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
| ABB Terra AC 11 | Gateway RS485 192.0.2.90:8080, Modbus RTU über TCP, Unit 1 | 4006h–401Eh lesen, 4100h Stromgrenze, 4105h Sitzung, 4106h Timeout (ABB *Terra AC Modbus Communication* v1.7); am Gateway bisher Exception 02, daher deaktiviert und „nicht verifiziert“ |

Der Sunny Home Manager 2.0 spricht selbst kein Modbus; seine Messwerte kommen über die
Wechselrichter. Hausverbrauch = AC aller Wechselrichter (beim Hybrid inkl. Batterie) + Bezug − Einspeisung.
Alle Adressen sind in der Oberfläche unter **Einstellungen → Geräte** änderbar.

## Ladesteuerung

Modi: **Aus**, **Nur PV** (Start/Stopp mit Verzögerung), **Min + PV**, **Sofort**. Einstellbar: ob die
Batterie das Auto mitladen darf und bis zu welchem Ladezustand, bis zu welchem SoC die Batterie
Vorrang hat, Phasen, Mindest-/Höchststrom. Optional sperrt die App die Batterie über die externe
Leistungsvorgabe des Storage (40151/40149), wenn sie nicht ins Auto entladen soll.

**Ausfallsicherheit** (`sonnenwerk/controller.py`):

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
- `SONNENWERK_CONTROL=false` schaltet alle Schreibzugriffe ab (nur Anzeige).

## Simulator

`python -m sonnenwerk.simulator` startet Modbus-TCP-Server für alle vier Geräte (Ports 1502–1505)
mit realistischen Tageskurven (Sonnenstand, Wolken, Haushalt, Auto mit Ankunftszeiten, Batterie,
Wallbox inkl. Timeout). Mit `SONNENWERK_SIMULATION=true` zeigen die Standardadressen auf den
Simulator, und alle geschriebenen Werte sind als `sim` markiert; *Einstellungen → System* löscht
sie, sobald die echten Geräte angebunden sind. `SONNENWERK_SIM_SEED_DAYS=N` füllt eine leere
Datenbank mit N Tagen simulierter Historie.

## Daten

SQLite (`/data/sonnenwerk.db`, WAL): Live-Werte im Speicher (alle 5 s, 6 h), Fünf-Minuten-Werte,
Tageswerte; Monate, Jahre, Gesamt sind Summen der Tage. Energie aus den Gerätezählern, wo möglich,
sonst integriert. Rund 330 Byte pro Fünf-Minuten-Zeile, etwa 30–40 MB pro Jahr; der aktuelle
Bedarf steht unter *Einstellungen → System*. Aufbewahrung ist einstellbar (Standard: unbegrenzt).

**Sunny-Portal-Import**: CSV-Export unter *Einstellungen → Import* hochladen, auch mehrere
Dateien auf einmal. Erkannt werden das ennexOS-Format „Analyse Pro“ (Spalten
`<Größe> [kW] / <Gerät>`, Werte je Wechselrichter, Batterie und Ladezustand; doppelte Netzwerte
von Anlage und Home Manager werden nur einmal gezählt) und die klassischen Exporte
(Tag/Monat/Jahr). Vorschau der erkannten Spalten, dann Import. Eine Datei wird nur einmal
importiert, überlappende Wochen ersetzen statt zu addieren, gemessene Werte werden nie überschrieben.

**Euro**: Standard ist der Day-Ahead-Börsenpreis von energy-charts.info (ohne API-Key) plus
Aufschlag und MwSt.; ein fester Preis und die Einspeisevergütung lassen sich eintragen.

## Konfiguration (Umgebung)

| Variable | Bedeutung | Standard |
| --- | --- | --- |
| `SONNENWERK_DATA_DIR` | Datenverzeichnis | `/data` |
| `SONNENWERK_SIMULATION` | Simulationsmodus | `false` |
| `SONNENWERK_SIMULATOR_HOST` | Host des Simulators | `127.0.0.1` |
| `SONNENWERK_SIM_SEED_DAYS` | simulierte Historie für leere DB | `0` |
| `SONNENWERK_EMBEDDED_SIMULATOR` | Simulator im selben Prozess (Entwicklung) | `false` |
| `SONNENWERK_CONTROL` | Ladesteuerung/Schreibzugriffe | `true` |
| `SONNENWERK_POLL_INTERVAL` | Abfrageintervall in s | `5` |
| `SONNENWERK_FETCH_PRICES` | Börsenpreise abrufen | `true` |
| `SONNENWERK_PUBLIC_URL` | Link in Benachrichtigungen | leer |
| `TZ` | Zeitzone | `Europe/Berlin` |
| `TRUST_PROXY_HEADERS` | `X-Forwarded-*` vertrauen (hinter Traefik) | `false` |
| `SECRET_KEY` | Signatur der Sitzungs-Cookies | zufällig je Start |
| `AUTH_MODE` | `none` oder `oidc` | `none` |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_DISCOVERY_URL` | authentik-Provider; Redirect-URI `https://<host>/auth/callback` | leer |
| `OIDC_ALLOWED_GROUP` | nur diese Gruppe darf sich anmelden | leer |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS` | SMTP-Relay | `sonnenwerk@localhost` |

Benachrichtigungen: E-Mail, Discord-Webhook, Telegram-Bot (weitere Kanäle: eine Klasse in
`sonnenwerk/notify.py`). Regeln und Empfänger in der Oberfläche.

## Entwicklung

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
cd frontend && npm ci && npm run build && cd ..
SONNENWERK_DATA_DIR=./data SONNENWERK_SIMULATION=true SONNENWERK_EMBEDDED_SIMULATOR=true \
  SONNENWERK_SIM_SEED_DAYS=60 python -m sonnenwerk   # http://localhost:8080
python -m pytest
```

Frontend mit Hot Reload: `cd frontend && npm run dev` (Proxy auf `localhost:8080`).
API-Dokumentation: `/api/docs`.

## Betrieb

Image `ghcr.io/axelcypher/helio:sha-<commit>` (CI: `.github/workflows/container-image.yml`).
Deployment über `owner/gitops` (`apps/docker/sonnenwerk/`), Doku in
der Betriebsdoku
