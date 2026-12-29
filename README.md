# Helio

Dashboard und Ladesteuerung für eine PV-Anlage mit SMA-Wechselrichtern: zeigt alles, was bisher das
SMA Sunny Portal gezeigt hat (Live-Energiefluss, Tages-, Monats-, Jahres- und Gesamtwerte, je
Wechselrichter, Batterie, Autarkie- und Eigenverbrauchsquote, Euro-Auswertung, Ereignisse), nur
lokal und ohne Cloud. Daten kommen per **Modbus TCP direkt von den Geräten**; die ABB-Wallbox wird
nach PV-Überschuss gesteuert und lädt ohne die App weiter wie bisher.

## Geräte

Die Adressen trägt jede Installation unter *Einstellungen → Geräte* ein; der Code enthält keine.
Die Standardliste einer neuen Installation hat je einen ausgeschalteten Eintrag für Wechselrichter,
Wallbox und Auto, ohne Adresse.

| Gerät | Verbindung | Register |
| --- | --- | --- |
| SMA Sunny Boy (z. B. 3.0, 4.0) | Modbus TCP 502, Unit 3, FC 4 | 30775 AC-Leistung, 30529 Gesamtertrag, 30535 Tagesertrag, DC A/B, Zustand 30201, **30865/30867 Netzbezug/-einspeisung** und 30581/30583 Zähler (vom Sunny Home Manager 2.0) |
| SMA Sunny Tripower Smart Energy (Hybrid) mit Batterie | Modbus TCP 502, Unit 3, FC 4 | PV = 30773 + 30961 (DC A/B), 30775 AC-Leistung inkl. Batterie, 30845 SoC, 31393/31395 Lade-/Entladeleistung, 30955 Batteriestatus, Netzwerte wie oben; 31397/31401 fehlen (Batterie-Energie wird integriert) |
| ABB Terra AC | Modbus RTU über ein RS485-Gateway (TCP) oder Modbus TCP | 4006h–401Eh lesen, 4100h Stromgrenze, 4105h Sitzung, 4106h/4020h Timeout (ABB *Terra AC Modbus Communication* v1.7); ab Firmware 1.8 (Dokument v1.9+) zusätzlich 4004h Firmware und 4109h/4024h Rückfallgrenze |
| Auto-Akkustand: Adapter **helio-obd** (ESP32 am OBD-Port) | HTTP Port 8080 | kein Modbus: `GET /api/state` (JSON), nur lesend; siehe [Auto-Akkustand](#auto-akkustand-helio-obd) |

Adressen, die Helio nie abfragen darf (etwa die eigene Weboberfläche einer Batterie auf einem
Port, den ein Gerätetyp sonst probiert), stehen in `HELIO_BLOCKED_HOSTS`.

Der Sunny Home Manager 2.0 spricht selbst kein Modbus; seine Messwerte kommen über die
Wechselrichter. Hausverbrauch = AC aller Wechselrichter (beim Hybrid inkl. Batterie) + Bezug − Einspeisung.
Alle Adressen sind in der Oberfläche unter **Einstellungen → Geräte** änderbar.

## Ladesteuerung

Modi: **Aus**, **Nur PV** (Start/Stopp mit Verzögerung), **Min + PV**, **Sofort**. Einstellbar: ob die
Batterie das Auto mitladen darf und bis zu welchem Ladezustand, bis zu welchem SoC die Batterie
Vorrang hat, Phasen, Mindest-/Höchststrom. Optional sperrt die App die Batterie über die externe
Leistungsvorgabe des Storage (40151/40149), wenn sie nicht ins Auto entladen soll.

**Nach Akkustand des Autos** (Karte *Akku des Autos*, `helio/controller.py` `car_rule`, Wert vom
OBD-Adapter [helio-obd](#auto-akkustand-helio-obd)):

- **Laden bis** (`charging.car_target_soc`, 20–100 %, 100 = keine Grenze): Hat das Auto den Wert
  erreicht, pausiert Helio, bis es abgesteckt oder das Ziel geändert wird, in jedem Modus. Die
  Pause ist eine normale Pause: ohne bestandenen Rückfalltest (oder aufgehobenen
  Sicherheitsmodus) lädt das Auto mit dem Mindeststrom weiter.
- **Mindestens** (`charging.car_min_soc`, 0–90 %, 0 = aus, muss unter „Laden bis“ liegen):
  Darunter lädt Helio mit dem Höchststrom, auch mit Netzstrom, in jedem Modus außer „Aus“.
- Es zählt nur ein Akkustand, den der Adapter **nach dem Einstecken** gemessen hat (2 min
  Toleranz für die Uhren): ein älterer Wert kann von vor einer Fahrt stammen, denn der Adapter
  meldet sich nur im WLAN zu Hause. Ohne einen solchen Wert, ohne Adapter oder mit mehreren
  Autos ohne erkanntes Auto an der Wallbox entscheidet allein der Lademodus, wie bisher.
- Als Auto an der Wallbox gilt das mit `at_wallbox`, sonst das einzige Auto mit Adapter (ein
  pausiertes Auto schläft und ist nicht markiert). **Pausieren** darf „Laden bis“ aber nur ein
  Auto, das in diesem Steckvorgang **nachweislich** lud: als `at_wallbox` markiert, und währenddessen
  stieg sein Akkustand um mindestens 2 % (1 % kann Schwankung eines geschätzten Werts sein) und der Sitzungszähler der Wallbox wuchs (ohne Zähler:
  die Wallbox lud mit über 500 W). `at_wallbox` allein ist nur eine Schätzung; ein wach in der
  Einfahrt stehendes Auto wäre markiert, während ein anderes lädt. Wird später ein anderes Auto
  markiert, gilt der Nachweis nicht mehr. „Mindestens“ erhöht nur den Strom und gilt auch für
  das einzige Auto ohne Nachweis; ohne gültigen Wert, oder wenn der letzte älter als 15 min ist,
  endet es, dann entscheidet der Lademodus.
- „Mindestens“ hat 2 % Hysterese: einmal erreicht, beginnt es erst darunter wieder.
- Neu entschieden wird nach dem Abstecken, wenn der Sitzungszähler der Wallbox (401Eh) neu
  beginnt, wenn die Wallbox länger als 2 min nicht erreichbar war, während eines Tests und
  solange nicht geschrieben werden darf (ein Abstecken in der Zeit bliebe sonst unbemerkt).
  Nach einem Neustart von Helio gilt ein erreichtes Ziel als vergessen: das Auto lädt, bis ein
  neuer Wert gemessen ist (lieber laden als stehen bleiben). Ein Messzeitpunkt in der Zukunft
  (falsche Uhr im Adapter) und Werte außerhalb 0–100 % zählen nicht.
- Ein geschätzter Akkustand („ca.“, ohne Formel im Adapter) zählt genauso; die Grenzen können dann
  einige Prozent danebenliegen. Erreichtes Ziel: Ereignis `charge_target` (ohne Benachrichtigung).
- Live-Daten: `control.car` mit `name`, `soc`, `estimated`, `valid` (seit dem Einstecken
  gemessen) und `rule` (`target`, `min` oder `null`).

**Ausfallsicherheit** (`helio/controller.py`):

- Die App stoppt nie eine Ladesitzung (4105h), sie pausiert nur mit einer Stromgrenze < 6 A.
- Fällt die Wallbox kurz aus (bis 60 s), geht ein laufendes Laden danach ohne neue Wartezeit weiter.
  Nimmt sie länger als 150 s keine Vorgabe an, kommt ein Ereignis `control_fallback`; sperrt Helio
  selbst das Schreiben (kein synchroner Postgres-Standby), erst nach 10 min.
- Hat zu wenig Überschuss das Laden beendet, beginnt es erst wieder, wenn die Hausbatterie 5 % über
  ihren Grenzen steht („darf das Auto laden bis“, „hat Vorrang bis“) oder voll ist.
- Ohne angestecktes Auto und bei jedem Beenden setzt sie den Rückfallstrom (Standard 16 A = wie bisher).
- Sie setzt den Kommunikations-Timeout (4106h) und schreibt die Vorgabe regelmäßig neu.
- Ab Wallbox-Firmware 1.8 hat die Terra AC eine eigene **Rückfallgrenze** (4109h, Rücklesen 4024h):
  den Strom, den sie nach dem Timeout nutzt. Die App hält sie auf dem Rückfallstrom, damit die
  Wallbox nach einem Ausfall der App auch aus einer Pause wieder lädt. Ältere Firmware hat sie nicht.
- Der **Rückfalltest** unter *Laden → Ausfallsicherheit* prüft das Verhalten am echten Gerät in
  zwei Schritten: Schweigen während das Auto langsam lädt (lädt es weiter? → `timeout_safe`) und
  Schweigen aus einer Pause (lädt es von selbst wieder? → `fallback_verified`). Vorher liest er
  Timeout (4020h) und Rückfallgrenze zurück: Übernimmt die Wallbox sie nicht, ist der Test
  ungültig und setzt frühere Ergebnisse zurück, denn eine Funkstille unter dem echten Timeout
  beweist nichts. Bewertet wird die Stromgrenze und, wenn das Auto vorher lud, ob es danach
  wirklich wieder lädt. Bis `timeout_safe` gilt, schreibt die App den längsten Timeout
  (65535 s); bis beides bestanden ist, pausiert sie nie. Ein Wechsel der Wallbox-Verbindung
  setzt beides zurück. Danach wird der vorherige Zustand wiederhergestellt (die Rückfallgrenze
  bleibt auf dem Rückfallstrom).
- **Sicherheitsmodus aufheben** (Schalter unter *Laden → Ausfallsicherheit → Für Fachleute*, `charging.safety_override`):
  erlaubt Pause und „Aus“ ohne bestandenen Rückfalltest. Bewusst in Kauf genommen: Stürzt Helio
  während einer Pause ab, bleibt das Auto pausiert, bis Helio wieder läuft. Testergebnisse und
  der lange Timeout bleiben davon unberührt; ausschalten geht erst, wenn nicht „Aus“ gewählt ist.
- Testergebnisse gelten nur für die getestete Wallbox (Adresse, Port, Unit, Transport,
  Registerkarte); ein Test am Simulator erlaubt an der echten Wallbox nichts. Beim Beenden schreibt
  die App den ursprünglichen Timeout der Wallbox zurück.
- Die Batteriesperre (externe Leistungsvorgabe 40151/40149) gibt es nur an einem reinen
  Batteriewechselrichter (Sunny Boy Storage). Am Hybrid (Sunny Tripower SE) begrenzt die Vorgabe
  den ganzen AC-Ausgang samt PV, deshalb sperrt die App dort nicht. Die Sperre wird jede Minute
  erneuert, bei weiterer Entladung schneller; wirkt sie nicht, meldet die App das.
- `HELIO_CONTROL=false` schaltet alle Schreibzugriffe ab (nur Anzeige).

## Auto-Akkustand (helio-obd)

Den Akkustand des Autos liefert der selbstgebaute OBD-Adapter **helio-obd** (eigenes, nicht
veröffentlichtes Projekt: ESP32 + CAN-Transceiver am OBD-Port).
Helio bindet ihn als Gerätetyp `helio_obd` an (`helio/devices.py`, Klasse `HelioObd`):

- **Nur lesend.** Helio fragt `GET http://<host>:<port>/api/state` ab und schreibt nie etwas an
  den Adapter. Die Ladesteuerung nutzt den Wert für „Laden bis“ und „Mindestens“
  (siehe [Ladesteuerung](#ladesteuerung)); er steht auf *Laden → Wallbox* unter dem
  Zustand der Wallbox („Akku Auto: 72 % · gemessen vor 2 min“) und auf der Startseite
  in der Grafik *Jetzt*: für das ladende Auto als großer Wert am Auto (Symbolansicht zusätzlich als
  Ring, Hausansicht mit dem Namen des Autos, „–“ solange unklar); darunter eine Zeile in Worten
  mit dem Auto an der Wallbox und dem Messzeitpunkt und den anderen Autos mit letztem Wert und
  Alter („Zweitwagen · 81 % · Stand vor 12 min“, gedämpft); dazu in der Karte *Wallbox*
  (`frontend/src/vehicles.js`).
- **Akkustand ohne Formel im Adapter:** Solange der Adapter selbst keinen Wert liefert
  (`soc.value` leer, Formel noch nicht gesetzt), liest Helio zusätzlich `GET /api/probes` (die
  letzten Antworten der Suchanfragen, ebenfalls nur lesend) und rechnet den Akkustand selbst, nach
  derselben Regel wie die Firmware (Byte bzw. zwei Bytes × Faktor + Versatz, unplausible Werte
  verworfen). Standard ist die OBD-II-PID `015B` (Akku des Hybrid-/E-Antriebs, A × 100 / 255);
  eine eigene Formel steht je Adapter unter *Einstellungen → Geräte → Verbindung* („Akkustand aus
  Anfrage“, gespeichert als `soc_formula`). Ein so geschätzter Wert trägt `soc_estimated: true`
  und steht mit „ca.“ da; sobald der Adapter einen eigenen Wert liefert, gilt seiner.
- **Mit nur einem Auto** steht dessen letzter Wert auch dann am Auto, wenn es gerade nicht lädt
  (mit „Stand …“); bei mehreren Autos nur der des ladenden.
- **Welches Auto lädt (Schätzung):** Die Wallbox lädt und genau ein Adapter antwortet mit wachem
  Auto (`car_awake`, Antwort höchstens 90 s alt); dieses Auto bekommt `at_wallbox: true`. Antworten zwei wache Autos, schläft
  der Adapter oder ist das Auto nur eingesteckt (voll, pausiert), ist keines markiert. Lädt ein Auto
  ohne Adapter, während ein Auto mit Adapter wach in Reichweite steht, liegt die Schätzung falsch.
- **Der Adapter schläft absichtlich**, solange das Auto ruht (er arbeitet nur, wenn das Auto lädt
  oder eingeschaltet ist). Deshalb:
  - Die Abfrage läuft im Hintergrund, höchstens alle 30 s, mit 4 s Zeitlimit. Ein schlafender
    Adapter verzögert weder die Messrunde noch die Ladesteuerung.
  - Der letzte Akkustand bleibt mit dem Zeitpunkt der Messung stehen (`soc_time`, Uhr des
    Adapters per NTP); die Oberfläche zeigt ihn mit „Stand vor …“.
  - Keine Meldung „nicht erreichbar“/„wieder erreichbar“, und die Startmeldung („Helio gestartet,
    x von y Geräten erreichbar“) zählt ihn nicht mit.
- **Live-Daten:** `vehicles` im Live-Zustand (`/api/live`, Stream), eine Liste mit einem Eintrag je
  Adapter (`id`, `name`, `at_wallbox` und die Werte unten, leer ohne Adapter); `vehicle` ist der erste
  davon (für ältere Oberflächen; bis 08.12. war es der letzte) mit `soc` (%, `null` solange der
  Adapter die Formel noch nicht kennt), `soc_time`, `online`, `last_ok`, `car_awake`,
  `board_volts`, `firmware`, `discovery` (Suchmodus des Adapters noch aktiv) und `soc_error`.
  `vehicle` ist `null`, wenn kein Adapter eingerichtet ist.
- **Analyse:** Akkustand (`soc`) und Bordspannung (`board_volts`) landen wie alle Messwerte als
  Kanäle in der freien Analyse, solange der Adapter erreichbar ist (also während des Ladens).
- **Einrichten:** In der Standardliste steht der Eintrag „Auto“ (`car`, ausgeschaltet,
  ohne Adresse). Unter *Einstellungen → Geräte* die IP eintragen (HTTP-Port 8080) und einschalten. Wer
  eine eigene Geräteliste gespeichert hat, fügt ihn mit „Auto-Akkustand (helio-obd, OBD-Adapter)“
  hinzu. Im Simulator gibt es ihn nicht.
- **Netz:** Helio fragt den Adapter ab, der Adapter verbindet sich nie zu Helio. Nötig ist nur
  der Weg Helio → Adapter auf TCP 8080, also dieselbe VPN-Freigabe wie für die Modbus-Gateways.
  Feste IP per DHCP-Reservierung; `helio-obd.local` (mDNS) löst im
  Container meist nicht auf.

## Simulator

`python -m helio.simulator` startet Modbus-TCP-Server für alle vier Geräte (Ports 1502–1505)
mit realistischen Tageskurven (Sonnenstand, Wolken, Haushalt, Auto mit Ankunftszeiten, Batterie,
Wallbox inkl. Timeout). Mit `HELIO_SIMULATION=true` zeigen die Standardadressen auf den
Simulator, und alle geschriebenen Werte sind als `sim` markiert; *Einstellungen → System* löscht
sie, sobald die echten Geräte angebunden sind. `HELIO_SIM_SEED_DAYS=N` füllt eine leere
Datenbank mit N Tagen simulierter Historie.

## Daten

**Datenbank:** PostgreSQL (CloudNativePG) im Cluster, sonst SQLite (`/data/helio.db`, WAL).
Postgres wird genutzt, sobald `HELIO_DATABASE_URL` (oder `HELIO_DATABASE_URL_FILE`, oder die
libpq-Variablen `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`) gesetzt ist; ohne diese
Variablen bleibt alles wie bisher bei SQLite. Live-Werte im Speicher (alle 5 s, 6 h), Fünf-Minuten-Werte,
Tageswerte; Monate, Jahre, Gesamt sind Summen der Tage. Energie aus den Gerätezählern, wo möglich,
sonst integriert. Rund 330 Byte pro Fünf-Minuten-Zeile, etwa 30–40 MB pro Jahr; der aktuelle
Bedarf steht unter *Einstellungen → System*. Aufbewahrung ist einstellbar (Standard: unbegrenzt).

**Sunny-Portal-Import**: CSV-Export unter *Einstellungen → Import* hochladen, auch mehrere
Dateien auf einmal. Erkannt werden das ennexOS-Format „Analyse Pro“ (Spalten
`<Größe> [kW] / <Gerät>`, Werte je Wechselrichter, Batterie und Ladezustand; doppelte Netzwerte
von Anlage und Home Manager werden nur einmal gezählt) und die klassischen Exporte
(Tag/Monat/Jahr). Vorschau der erkannten Spalten, dann Import. Eine Datei wird nur einmal
importiert, überlappende Wochen ersetzen statt zu addieren, gemessene Werte werden nie überschrieben.
Ein schon importierter Tageswert bleibt, bis ein feinerer Export (fast) den ganzen Tag abdeckt.
Eine Monatssumme zählt neben Viertelstunden oder gemessenen Werten desselben Monats nur noch mit ihrem
Rest (Summe minus Tage, je Messgröße, nie unter 0), egal was zuerst importiert wird (`helio/months.py`).
Die Monatsansicht zeigt den Rest am 1., ebenso wie eine Monatssumme ohne Tage. Was Helio nach dem Import der Summe
misst, zählt dazu. Importierte Tageswerte ersetzen die Monatssumme ganz; einen Monat, den Helio
vollständig selbst aufgezeichnet hat, ändert eine Monatssumme nicht.
Geschätzte Werte (siehe unten) ersetzt der Import vollständig. Leere Zellen ersetzen nichts, und eine
Datei, die nichts geändert hat, lässt sich später noch einmal importieren.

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
| `HELIO_DATABASE_URL` (oder `_FILE`, oder `PGHOST`/`PGUSER`/…) | Postgres statt SQLite, mehrere Replikas möglich | leer (SQLite) |
| `HELIO_REQUIRE_MIGRATION` | Postgres: kein Leader vor der geprüften Migration (`meta.migrated`) | `false` |
| `HELIO_FENCE_SYNC_STANDBY` | Postgres: Gerätezugriffe nur mit synchronem Standby | `false` |
| `POD_NAME` | Name der Instanz in Logs und `leader_lease` | Hostname |
| `HELIO_BLOCKED_HOSTS` | Adressen, die Helio nie abfragt (kommagetrennt) | leer |
| `HELIO_SIMULATION` | Simulationsmodus | `false` |
| `HELIO_SIMULATOR_HOST` | Host des Simulators | `127.0.0.1` |
| `HELIO_SIM_SEED_DAYS` | simulierte Historie für leere DB | `0` |
| `HELIO_EMBEDDED_SIMULATOR` | Simulator im selben Prozess (Entwicklung) | `false` |
| `HELIO_CONTROL` | Ladesteuerung/Schreibzugriffe (leer gilt als nicht gesetzt) | `true`, mit Postgres `false` |
| `HELIO_NOTIFY` | Benachrichtigungen (aus: eine zweite Instanz im Parallelbetrieb meldet nichts doppelt; der Test-Knopf sendet weiter) | `true` |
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
| `<NAME>_FILE` | `SECRET_KEY`, `OIDC_CLIENT_SECRET`, `SMTP_PASSWORD`, `HELIO_DATABASE_URL` und `PGPASSWORD` aus einer Datei, z. B. `SECRET_KEY_FILE=/run/secrets/secret_key`. Ein gesetztes `<NAME>` gewinnt, eine leere Datei gilt als nicht gesetzt, eine unlesbare Datei bricht den Start ab. Das Image läuft als UID 1000: für Dateien mit Gruppe 2000 braucht der Dienst `group_add: ["2000"]` | leer |

Benachrichtigungen: E-Mail, Discord-Webhook, Telegram-Bot (weitere Kanäle: eine Klasse in
`helio/notify.py`). Regeln und Empfänger in der Oberfläche. Scheitert der Versand, versucht Helio es
über diesen Kanal nach 1, 5 und 15 Minuten noch einmal (nicht über einen Neustart hinweg).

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
Betrieb als einzelner Container (SQLite) oder in Kubernetes mit Postgres und mehreren Replikas
(siehe unten). Den Image-Tag erhöht das Deployment-Repository der jeweiligen Installation.

## Mehrere Instanzen (Kubernetes)

Mit Postgres laufen beliebig viele Replikas hinter einem Service. Jede liefert UI und API aus,
genau eine ist **Leader** und misst, bucht und steuert (`helio/cluster.py`):

- **Leaderwahl:** Session-Advisory-Lock (`pg_try_advisory_lock`) auf einer eigenen Verbindung
  direkt zum Primary (`<cluster>-rw`, kein Transaktions-Pooler). Stirbt der Pod oder die
  Verbindung, gibt Postgres den Lock frei, ein anderer Pod bekommt ihn nach höchstens 2 s (geordnetes
  Beenden, Absturz) bzw. nach 15 s bei einem hängenden Pod; gemessen wird nach der Übernahmepause
  (unten), die Live-Werte stehen also rund 14 s bzw. 30 s still. Die
  Lock-Session hat `idle_session_timeout = 15s`, damit auch ein hängender Node den Lock verliert.
- **Fencing:** Vor jedem Modbus-Schreibzugriff beweist der Leader über diese Verbindung, dass er
  den Lock noch hält (`modbus.set_write_guard`). Ohne Bestätigung, oder wenn die letzte älter als
  8 s ist, schreibt er nicht, gibt die Rolle ab und fasst die Geräte nicht mehr an.
- **Lease:** Bei der Wahl schreibt der neue Leader die Zeile `leader_lease` (Epoche und Pod je
  Leaderschaft); die Lock-Prüfungen danach lesen sie nur. Ein hängender synchroner Standby setzt den
  Leader deshalb nicht ab. Die Buchungen (Fünf-Minuten-Werte, Übergabepunkt) warten aber auf die
  synchrone Bestätigung: Bis CNPG den Standby aus der Synchronliste nimmt, können Aufzeichnung
  und Livewerte pausieren; die Pause wird danach aus den Zählerständen überbrückt.
  Gegen einen abgetrennten alten Primary (Split-Brain bei `dataDurability: preferred`) schützt bei Gerätezugriffen `HELIO_FENCE_SYNC_STANDBY=true`: Der
  Leader schreibt nur auf Geräte, solange sein Primary einen synchronen Standby im Streaming hat,
  der in den letzten 5 s geantwortet hat (`pg_stat_replication`, Rolle braucht `pg_read_all_stats`). Ein
  abgetrennter Primary verliert diesen Standby mit dessen Beförderung. Bei zwei Instanzen pausieren
  Steuerbefehle damit auch bei jedem Neustart des Standbys; `required` oder drei Instanzen vor dem
  Einschalten der Wallbox-Steuerung entscheiden. Was ein abgetrennter alter Primary noch bucht,
  geht beim Zurückspulen verloren und wird als Lücke aus den Zählern geschätzt.
- **Abgabe:** Ist der Lock sicher weg (Session abgebrochen, Lease fremd), tritt der Leader sofort
  zurück, nur bei einer langsamen Antwort hat er 4 s Kulanz (Schreibzugriffe bleiben gesperrt).
  Ebenso gibt er die Rolle ab, wenn eine seiner Schleifen mit einem Fehler endet oder 90 s lang
  kein Gerät antwortet (sein Knoten erreicht die Anlage nicht): Er wartet dann 6 s, bevor er es
  selbst wieder versucht, damit eine andere Replika übernimmt. Die 90 s verdoppeln sich bei jeder
  solchen Abgabe (bis 30 min), solange keine Daten kommen; kommt keine Replika durch, bleibt die
  Rolle so irgendwann stehen statt zu pendeln.
  Antwortet im Cluster gar kein Gerät, meldet Helio „nicht erreichbar“ erst, wenn das eine Abgabe
  überdauert hat (gut 2 min): Ein Knoten ohne Weg zur Anlage schickt so keine Fehlalarme.
- **Übernahmepause:** Ein neuer Leader bucht und schreibt erst 12 s nach dem Lock
  (`TAKEOVER_GRACE`): Ein Schreibzugriff des alten Leaders kann noch unterwegs sein, und dessen
  Buchungen enden spätestens 8 s nach seiner letzten guten Prüfung. Datenbankarbeit des alten
  Leaders in Hintergrund-Threads läuft vor der Abgabe zu Ende; `runtime` schreibt er nur, solange
  die Lease seine Epoche trägt.
- **Beenden:** Ab dem Signal beginnt keine neue Leaderschaft mehr; Steuerung stoppen,
  Rückfallstrom schreiben, letzte Buchungen (höchstens 10 s), dann Lock freigeben. Danach
  verweigert der Schreibschutz jeden Zugriff. `terminationGracePeriodSeconds` im Cluster: 45.
- **Übergabe der laufenden fünf Minuten:** Der Leader (auch im Einzelbetrieb mit SQLite) legt sein
  offenes Intervall in jeder Runde in `runtime` ab, beim geordneten Beenden als „geschrieben"
  markiert. Der nächste Lauf setzt es fort, wenn zwischen dem letzten Messpunkt und jetzt kein
  ganzes Fünf-Minuten-Intervall fehlt: Die Pause wird überbrückt (Zählerstände exakt, Leistungen
  linear), über eine Intervallgrenze an der Grenze aufgeteilt. Längere Lücken schätzt die
  Lückenfüllung aus den Zählern; beides überlappt nie.
- Verliert ein Pod die Datenbank, scheitern seine Anfragen nach Sekunden (Timeouts), `/livez`
  antwortet weiter; ohne Datenbank meldet `/readyz` 503.
- **Datenbank-Schreibzugriffe des Leaders** laufen je Runde in einer Transaktion, die nur
  festschreibt, solange `leader_lease` noch seine Epoche trägt; ein abgelöster Leader bucht nichts mehr.
- **Andere Replikas:** lesen die Live-Werte, die der Leader alle 5 s in `runtime` und
  `live_history` schreibt; Wallbox-Tests legen sie als Auftrag in `commands`, der Leader führt sie
  aus; ein Test, der beim Leaderwechsel verloren geht, steht als abgebrochen in der Liste.
  Einstellungen gelten auf allen Replikas nach ein bis zwei Sekunden (Prüfung im Hintergrund).
- **Proben:** `/livez` (Prozess lebt), `/readyz` (Datenbank erreichbar), beide ohne Login.
  `/health` meldet zusätzlich, ob gemessen wird, und die Rolle der Instanz.
- Alle Replikas brauchen denselben `SECRET_KEY` (der Login ist ein signiertes Cookie).

**Vor dem Einschalten der Steuerung im Cluster** (`HELIO_CONTROL=true`):
Registermap der Wallbox verifizieren; `dataDurability` (`preferred`/`required`) bzw. drei Instanzen
entscheiden; `HELIO_FENCE_SYNC_STANDBY` gegen einen echten CNPG-Failover und eine Isolationsübung
testen; restliche Datenbankaufrufe auf dem Event-Loop entfernen (das Zeitbudget eines Schreibzugriffs,
Nachweis + 3 s + 4 s unter der 12-s-Übernahmepause, setzt einen freien Loop voraus); das geordnete
Beenden mit Rückstellung innerhalb von `terminationGracePeriodSeconds` messen.

**Umzug SQLite → Postgres:** `python -m helio.migrate --from /pfad/helio.db` (Ziel aus
`HELIO_DATABASE_URL`). Öffnet die SQLite-Datei nur lesend, prüft sie, verweigert ein Ziel mit
Daten und jede offene Helio-Verbindung zum Ziel (Replikas vorher auf 0), sperrt die Zieltabellen,
kopiert alles in einer Transaktion und vergleicht danach je Tabelle Zeilenzahl, Summen der
Zahlenspalten und einen SHA-256 über alle Zeilen. Exit-Code 0 nur bei voller Übereinstimmung;
`--verify-only` vergleicht nur. `--replace` leert ein Ziel mit Daten (Parallelbetrieb im Cluster vor der
Umstellung) in derselben Transaktion, samt Übergabe-Einträgen und Live-Verlauf, und befüllt es neu; ohne die
Option wird ein Ziel mit Daten abgelehnt. `--not-before <Zeit>` bricht ab, wenn die Quelldatei älter ist
(z. B. ein Dump von vor dem Stopp der alten Instanz). Nur eine abgeschlossene Datei oder ein `sqlite3 .backup`-Dump wird angenommen (eine nicht leere
`-wal`-Datei daneben bricht ab). Nach erfolgreicher Prüfung setzt der Job in derselben
Transaktion die Marke `meta.migrated`. Mit `HELIO_REQUIRE_MIGRATION=true` übernimmt kein Pod die
Leader-Rolle (und `/readyz` meldet 503), bis diese Marke da ist: Pods, die zu früh starten, legen so
keine leere Historie an.

Parallelbetrieb vor der Umstellung: Der Cluster kann neben der alten Instanz (Docker mit SQLite) laufen,
solange beide nur lesen (`HELIO_CONTROL=false`; die alte Instanz kennt den Postgres-Lock nicht) und der
Cluster nichts meldet (`HELIO_NOTIFY=false`). Eine Migration aus einem frischen Dump genügt: Der erste
Leader im Cluster schätzt die Minuten zwischen Dump und seinem Start aus den Zählerständen, danach misst er
selbst; nach der Prüfung wird die alte Instanz gestoppt. `--replace` ist nur für eine zweite Kopie in eine
schon befüllte Datenbank gedacht.
Ihre SQLite-Datei bleibt als Sicherung liegen.

Tests gegen Postgres: `HELIO_TEST_PG=postgresql://… python -m pytest`.

## Lizenz

[MIT](LICENSE). Die mitgelieferte Schrift und die verwendeten Bibliotheken stehen unter eigenen
Lizenzen, siehe [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
