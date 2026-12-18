<p align="center"><img src="custom_components/wattis_bridge/brand/logo@2x.png" alt="WattIs Bridge" width="256"></p>

# WattIs Bridge

Home-Assistant-Integration für die WattIs-Standorte. Sie macht zwei Dinge, mehr nicht:

1. **Daten raus:** Ausgewählte Sensoren werden per MQTT veröffentlicht.
2. **Befehle rein:** Die Zentrale darf ausgewählte Entitäten schalten. Alles läuft über eine Whitelist, die am Standort in der HA-Oberfläche gepflegt wird.

Was nicht ausgewählt ist, ist von außen weder sichtbar noch steuerbar. Der Standort bleibt autonom: Fällt die Verbindung aus, laufen lokale Automationen weiter.

## Installation

**Über HACS:** HACS → Menü → Benutzerdefinierte Repositories → URL dieses Repos, Kategorie *Integration* → installieren → HA neu starten.

**Von Hand:** Ordner `custom_components/wattis_bridge` nach `/config/custom_components/` kopieren und HA neu starten.

Icon und Logo liegen in `custom_components/wattis_bridge/brand/` und werden ab Home Assistant 2026.3 in der Integrationsliste angezeigt (nach dem Neustart, eventuell Browser-Cache leeren). Das Original in voller Auflösung liegt in `docs/brand/`.

Voraussetzung nur beim Modus *über lokales MQTT*: Die MQTT-Integration ist eingerichtet (z. B. Mosquitto-Add-on). Im Modus *direkt zur Zentrale* wird sie nicht gebraucht.

## Einrichtung

Einstellungen → Geräte & Dienste → Integration hinzufügen → *WattIs Bridge*.

Die Einrichtung hat diese Schritte: Standort und Verbindungsart, bei *direkt* die Zentrale (mit Verbindungstest), dann die Messwerte (Hub-Format) bzw. die Entitäten (Format *Voll*), zuletzt im Hub-Format die Stammdaten.

### Messwerte (Hub-Format, ab 0.4.0)

Die Integration kennt die Messwerte des WattIs-Hubs und schlägt passende Sensoren selbst vor. Man prüft die Vorschläge, entfernt falsche und klickt auf Weiter. Namen müssen nicht mehr eingetippt werden.

| Messwert | Einheit | Takt | Typischer Vorschlag |
|---|---|---|---|
| `zaehler_bezug_kwh` (Pflicht) | kWh | 5 min | Zählerstand 1.8.0, z. B. Lesekopf (Tasmota) |
| `zaehler_einspeisung_kwh` | kWh | 5 min | Zählerstand 2.8.0 |
| `netz_leistung_w` | W | 10 s | Leistung am Zähler, + Bezug / − Einspeisung |
| `hausverbrauch_w` | W | 10 s | **berechnet:** Netzleistung + Wirkleistung des Wechselrichters |
| `pv_leistung_w` | W | 10 s | DC-Leistung aller Eingänge (summiert) |
| `pv_ertrag_kwh` | kWh | 5 min | DC-Gesamtenergie aller Eingänge (summiert) |
| `wechselrichter_ertrag_kwh` | kWh | 5 min | AC-Gesamtenergie des Wechselrichters |

- **Mehrere Sensoren in einem Feld werden addiert.** So braucht es keine Template-Sensoren, weder für zwei PV-Eingänge noch für den Hausverbrauch.
- **Einheiten werden umgerechnet:** Wh, kWh, MWh nach kWh, W, kW nach W. Sensoren ohne Einheit (z. B. Tasmota-SML) gelten als kWh bzw. W. Passt eine Einheit gar nicht (z. B. °C), meldet das Formular einen Fehler.
- **Ausfälle:** Bei Leistungen zählt ein nicht verfügbarer Sensor als 0 (Wechselrichter nachts aus). Ein Zählerstand wird nur gesendet, wenn alle Quellen verfügbar sind, damit er nie zurückspringt.
- **Zählerstände fallen nie (ab 0.4.1):** Ein Zählerstand von 0 oder kleiner als der zuletzt gesendete wird nicht gesendet, etwa wenn der Lesekopf neu startet und kurz 0 meldet. Bleibt der Wert sechs Stunden lang niedriger (neuer Zähler), gilt er als neuer Ausgangswert. Beides steht als Warnung im Log.
- Die Vorschläge entstehen aus Geräteklasse, Einheit, Zählertyp, Hersteller (Hoymiles, OpenDTU, Fronius, SMA, Tasmota, Shelly 3EM u. a.) und Namen. Zwischenstecker, Prognosen, Tages- und Jahreswerte werden ausgelassen.
- Unter *Konfigurieren* werden nur Messwerte neu vorgeschlagen, die noch nie gesetzt waren. Was man einmal geleert hat, bleibt leer.
- *Weitere Sensoren* (nur unter Konfigurieren) gehen wie bisher unverändert unter eigenem Namen raus.

Bestehende Einrichtungen aus 0.3.x werden beim Update automatisch übernommen: Sensoren, deren Name ein Hub-Messwert ist, wandern in die neue Zuordnung, alle anderen bleiben weitere Sensoren.

### Felder

| Feld | Bedeutung |
|---|---|
| Verbindung | *Direkt zur Zentrale* (eigene MQTT-Verbindung) oder *über lokales MQTT* (Mosquitto-Bridge, siehe unten) |
| Host, Port, TLS, Benutzer, Passwort | Nur bei *direkt*. Bei WireGuard die VPN-Adresse des Brokers |
| Protokoll, WebSocket-Pfad | *MQTT (TCP)* oder *MQTT über WebSocket* (Pfad Standard `/`) |
| Cloudflare Client ID / Secret | Optional, nur bei einem Cloudflare-Tunnel mit Access-Service-Token. Werden bei WebSocket als Header `CF-Access-Client-Id` und `CF-Access-Client-Secret` mitgeschickt |
| Standort-ID | z. B. `jan`, `rathaus`, `schule` (Kleinbuchstaben, Ziffern, `-`, `_`) |
| Topic-Präfix | Standard `wattis` |
| Topic-Format | *Hub* (Standard) oder *Voll*, siehe unten |
| Messwerte | Nur Hub-Format, siehe oben |
| Sensoren | Nur Format *Voll* (im Hub-Format: *Weitere Sensoren*). `sensor.*`, `binary_sensor.*`, `input_number.*` und `number.*`, die veröffentlicht werden |
| Namen der Messwerte | Eigener Schritt: Name jedes Sensors im Topic (Kleinbuchstaben, Ziffern, `_`) |
| Wiederholung aller Werte | Nur Hub-Format. Standard 300 s, sendet alle Werte regelmäßig neu. 0 = aus |
| Schaltbare Entitäten | `light.*`, `switch.*`, `climate.*`, die die Zentrale steuern darf |
| Befehle gültig für | Standard 60 s, ältere Befehle werden verworfen |
| Mindestabstand | Nur Format *Voll* und weitere Sensoren. Standard 10 s pro Sensor, danach wird der letzte Wert gesendet. Unter *Konfigurieren* zusätzlich pro Sensor einstellbar (leer = Standard, 0 = jede Änderung sofort) |
| Solltemperatur min/max | Grenzen für `climate` (Standard 15 bis 24 °C) |

Die Auswahl und die Intervalle lassen sich später unter *Konfigurieren* ändern. Adresse oder Login der Zentrale ändert man über *Neu konfigurieren* im Menü der Integration.

## Cloudflare-Tunnel ohne eigenen Container

Der Broker bietet zusätzlich einen WebSocket-Listener an, und die Tunnel-Route zeigt per HTTP darauf. Am Standort wird dann nichts außer der Integration gebraucht.

- Broker (`mosquitto.conf`): `listener 9001` und `protocol websockets` (hinter dem Tunnel ohne TLS, das macht Cloudflare).
- Tunnel-Route: `https://<host>` → `http://mosquitto:9001`. Dazu eine Access-Anwendung mit Service-Auth-Richtlinie für den Service-Token.
- Integration: Host `<host>`, Port `443`, TLS an, Protokoll *MQTT über WebSocket*, Client ID und Secret des Service-Tokens, dazu der MQTT-Login. Das Secret liegt im Config-Speicher von HA und damit auch in HA-Backups.
- Ab 0.3.2 prüft der Verbindungstest bei WebSocket zuerst den HTTP-Upgrade und meldet gezielt:
  - *Tunnel erreicht den Broker nicht* (HTTP 502/503/504): Cloudflare lässt durch, aber `cloudflared` kommt nicht an den WebSocket-Listener (Route, Containername, Docker-Netz, `listener 9001`/`protocol websockets`).
  - *Cloudflare Access hat abgelehnt* (HTTP 401/403 oder Weiterleitung zum Login): Service-Token oder Access-Richtlinie.
  - *WebSocket-Aufbau fehlgeschlagen* (andere Antwort, z. B. 400/404): meist falscher WebSocket-Pfad.
  - Nach erfolgreichem Upgrade (HTTP 101) schickt der Test selbst ein MQTT-CONNECT und wertet die Antwort aus (ab 0.3.4). *Benutzer oder Passwort abgelehnt* betrifft dann den Login am Broker.
  - *MQTT-Client kommt nicht durch*: Broker und Login sind in Ordnung, nur der MQTT-Client der Integration (paho) scheitert. Was paho dabei tut, steht mit Zeitangaben im HA-Log.
- Statuszeile und einige Antwort-Header (`Server`, `CF-RAY`, `Location`) stehen als Warnung im HA-Log (`custom_components.wattis_bridge.transport`). Der Token wird nicht geloggt.
- Ohne HA lässt sich der Upgrade so prüfen (101 = Broker erreicht; danach hängt curl bis zum Timeout, das ist normal):

  ```bash
  curl -sS -o /dev/null -D - --http1.1 --max-time 8 https://<host>/ \
    -H "Connection: Upgrade" -H "Upgrade: websocket" -H "Sec-WebSocket-Version: 13" \
    -H "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==" -H "Sec-WebSocket-Protocol: mqtt" \
    -H "CF-Access-Client-Id: <id>" -H "CF-Access-Client-Secret: <secret>"
  ```

## Verbindungsarten

**Direkt zur Zentrale:** Die Integration liest die Entitäten aus Home Assistant und verbindet sich mit einer eigenen MQTT-Verbindung zum zentralen Broker. Das lokale MQTT (Zigbee2MQTT usw.) bleibt unberührt und wird nicht benutzt. Bei einem Ausfall puffert der Client bis zu 500 Nachrichten und sendet nach dem Wiederverbinden alle aktuellen Werte neu. Sicherheitsnetz ist die lokale Historie in HA.

**Über lokales MQTT:** Die Integration schreibt ins lokale MQTT von HA, und eine Mosquitto-Bridge schiebt die Topics zur Zentrale (siehe unten). Das puffert bei Ausfall am zuverlässigsten (`cleansession false`).

## Topic-Format

**Hub** (Standard) ist das Format des WattIs-Hubs: nur Messwerte, keine Steuerung, nichts retained.

| Topic | Payload |
|---|---|
| `<präfix>/<id>/<name>` | `{"ts": "2026-12-16T11:30:00Z", "value": 1234.5, "unit": "W"}` (QoS 1, kein Retain) |

`ts` ist die UTC-Zeit der letzten Änderung (bei Summen die jüngste Quelle). `unit` ist immer die Einheit des Hubs (W bzw. kWh). Nicht numerische Werte werden übersprungen. Quiet gewordene Sensoren erscheinen durch die Wiederholung alle 300 s (einstellbar) weiter im Hub.

**Voll** ist das Format unten mit Status, Beschreibungen, Rückmeldungen und Steuerung. Es ist nur sinnvoll, wenn der Broker die Zusatz-Topics verträgt.

## Topics (Format *Voll*)

Der Name `<name>` ist die Objekt-ID der Entität (`light.buero_lampe` → `buero_lampe`). Bei Namensgleichheit wird die Domain angehängt. **Wer eine Entität umbenennt, ändert ihr Topic.**

| Richtung | Topic | Payload |
|---|---|---|
| raus | `<präfix>/<id>/energie/<name>` (retained) | `{"value": 123.4, "unit": "W", "ts": 1765800000}` |
| raus | `<präfix>/<id>/state/<name>` (retained) | `{"state": "on", "ts": ...}`, bei `climate` zusätzlich `temperature` und `current_temperature` |
| rein | `<präfix>/<id>/cmd/<name>` (nicht retained) | `{"cmd": "on", "ts": 1765800000}` |
| raus | `<präfix>/<id>/status` (retained, mit Last Will) | `{"online": true, "ts": ...}`. Bei der direkten Verbindung setzt der Broker bei einem Abbruch `online: false` |
| raus | `<präfix>/<id>/meta/<name>` (retained) | Beschreibung: `{"domain", "kind", "name", "unit", "device_class", "state_class"}` |
| raus | `<präfix>/<id>/ack/<name>` | `{"ok": true, "cmd": "on", "ts": ...}` oder `{"ok": false, "reason": "..."}` |

### Befehle

| Domain | erlaubte `cmd` |
|---|---|
| `light`, `switch` | `on`, `off`, `toggle` |
| `climate` | `set_temperature` mit `"value": 21.5` (innerhalb der eingestellten Grenzen) |

Alles andere wird abgelehnt. Gründe im Ack: `invalid_json`, `missing_cmd`, `missing_ts`, `ts_out_of_range`, `invalid_value`, `unknown_alias`, `cmd_not_allowed`, `missing_value`, `out_of_range`, `retained_ignored`, `entity_missing`, `service_error`.

`ts` ist die Unix-Zeit in Sekunden. Die Uhren der Rechner müssen ungefähr stimmen, sonst wird zu Recht abgelehnt.

## Mosquitto-Bridge am Standort (nur Modus *über lokales MQTT*)

Die Integration schreibt direkt auf die vollen Topics, die Bridge braucht deshalb keine Präfixe.

```
connection <id>
address <zentral>:8883
remote_username <id>
remote_password ***
cleansession false
topic standort/<id>/energie/# out 1
topic standort/<id>/state/#   out 1
topic standort/<id>/ack/#     out 1
topic standort/<id>/status    out 1
topic standort/<id>/meta/#    out 1
topic standort/<id>/cmd/#     in  1
```

## ACL auf dem zentralen Broker

```
user <id>
topic write standort/<id>/energie/#
topic write standort/<id>/state/#
topic write standort/<id>/ack/#
topic write standort/<id>/status
topic write standort/<id>/meta/#
topic read  standort/<id>/cmd/#

user zentrale
topic write standort/+/cmd/#
topic read  standort/#
```

So sieht ein Standort nur seine eigenen Befehle und schreibt nur in seinen eigenen Bereich.

## Schnelltest

Auf einem Rechner mit Zugang zum Broker:

```
mosquitto_pub -t standort/<id>/cmd/buero_lampe \
  -m "{\"cmd\":\"on\",\"ts\":$(date +%s)}"
mosquitto_sub -t "standort/<id>/ack/#" -v
```

Danach sollte die Lampe angehen und ein Ack mit `"ok": true` kommen. Mit altem `ts` oder unbekanntem `cmd` passiert nichts, und das Ack nennt den Grund.

## Stammdaten (nur Hub-Format)

Bei der Einrichtung (und später unter Konfigurieren) lassen sich Fläche, Personen, PV-Leistung und Speichergröße eintragen. Leere Felder werden nicht gesendet. Sie gehen als `info_flaeche_m2`, `info_personen`, `info_pv_kwp` und `info_speicher_kwh` beim Start, nach jedem Reconnect und mit jeder Wiederholung (Heartbeat) raus. Gibt es einen Sensor mit demselben Namen, hat der Sensor Vorrang.

## Sicherheit

- Befehle gelten nur für Entitäten aus der Auswahl. Die Entität steht nie im Payload, nur im Topic-Namen, und wird gegen die Whitelist geprüft.
- Befehle sind nur kurz gültig und dürfen nicht retained sein.
- Die Integration veröffentlicht nichts außer den ausgewählten Sensoren und dem Zustand der schaltbaren Entitäten.
- Alte retained-Nachrichten bleiben auf dem Broker, wenn eine Entität aus der Auswahl entfernt wird. Auf dem Broker löschen (leere retained Nachricht senden).
- MQTT-Passwort und Cloudflare-Secret werden im Formular nie vorbelegt (ab 0.3.2), sie gehen also nicht an den Browser zurück. Leer lassen heißt: nach einem Fehler gilt der zuletzt eingegebene Wert, bei *Neu konfigurieren* der gespeicherte.

## Entwicklung

```
pip install pytest-homeassistant-custom-component
pytest
```

Die Befehlslogik steht in `logic.py` ohne HA-Abhängigkeit, die Tests dazu laufen auch ohne HA.

Getestet: 92 Tests mit gemocktem MQTT, dazu ein Lauf der direkten Verbindung gegen einen echten Broker (Veröffentlichen, Befehl empfangen, Verbindungstest).
