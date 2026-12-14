# Cloud-AI-RoLu – Übung 4 / P4

**Der Campus-Assistent im Cluster · Cloud-native AI · WS 2026/27**

Lösungen zur Aufgabe · Stand: 14.12.2026.

## Start

Voraussetzungen: Docker Desktop mit etwa 8 GB Speicher, `kind`, `kubectl` und Python. Die Befehle gelten für PowerShell mit Python 3.15. Falls der Cluster noch fehlt (`kind get clusters`), zuerst `kind create cluster --name cnai` ausführen. Danach in `uebung_4/`:

```powershell
cd uebung_4
kubectl config use-context kind-cnai
kubectl apply -f k8s/00-namespace.yaml
kubectl config set-context kind-cnai --namespace=campus
kubectl apply -f k8s/10-modelle.yaml
kubectl wait --for=condition=complete job/modell-download --timeout=1800s
```

Nur wenn `llm-key` noch fehlt, einen Key erzeugen und direkt als Secret speichern:

```powershell
$modelKey = py -V:3.15 -c 'import secrets; print(secrets.token_hex(32))'
kubectl create secret generic llm-key --from-literal "LLM_API_KEY=$modelKey"
Remove-Variable modelKey
```

Dann Images und Dienste vorbereiten:

```powershell
docker build -t cnai-app:4.2 app
docker build -t cnai-campus-mcp:4.1.1 campus_mcp
kind load docker-image cnai-app:4.2 cnai-campus-mcp:4.1.1 --name cnai
kubectl apply -f k8s/30-zustand.yaml
kubectl rollout status deployment/zustand --timeout=180s
kubectl apply -f k8s/40-campus-config.yaml -f k8s/20-modell.yaml -f k8s/50-campus-mcp.yaml -f k8s/60-campus-api.yaml
kubectl rollout status deployment/modell --timeout=300s
kubectl rollout status deployment/campus-mcp --timeout=180s
kubectl rollout status deployment/campus-api --timeout=180s
```

Der Key bleibt im Secret. Images haben feste Tags, der Modelldownload eine feste Revision und SHA256-Prüfsumme. Codeänderungen brauchen neue Image-Tags.

Für den Zugriff vom Rechner die API in einem eigenen Terminal weiterleiten. Dieses Terminal offen lassen:

```powershell
kubectl --context kind-cnai -n campus port-forward service/campus-api 8001:8001
```

Die API ist dann unter `http://localhost:8001` erreichbar. Die Weiterleitung nur einmal starten; Port 8001 darf nicht bereits durch einen anderen Prozess belegt sein.

## Teil 1 · Das System im Cluster

### 1. Was ist aus den Services in Compose geworden?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

| Bisher in Compose | Kubernetes in Teil 1 | Was sich ändert |
|---|---|---|
| `ollama` | Deployment und Service `modell` | llama-server übernimmt die Modellanfragen; Ollama entfällt. |
| `modell-laden` | Job `modell-download` | Lädt die GGUF-Modelldatei einmalig herunter. |
| Volume `cnai-ollama-modelle` | PVC `modelle` | Fordert dauerhaften Speicher für die Gewichte an; das Ollama-Volume entfällt. |
| `campus-mcp` | Deployment und Service `campus-mcp` | Stellt die Campus-Werkzeuge im Cluster bereit. |
| Kurzlebige `app`-Aufrufe | Deployment und Service `campus-api` | Der Agent läuft als dauerhafter HTTP-Dienst. `frag.py` ist der Client auf dem Rechner. |
| `.env` | ConfigMap `campus-config` und Secret `llm-key` | Allgemeine Konfiguration und Modell-Key werden getrennt gespeichert. |
| Quellcode-Bind-Mounts | Gebaute Images `cnai-app:4.0` und `cnai-campus-mcp:4.0` | Der Code steckt im Image und wird nicht mehr vom Rechner eingebunden. |

Modell, API und MCP laufen in Teil 1 zunächst mit je einer Replika.

</div>

### 2. Wie begründen wir die Requests und Limits?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Wie groß sind die Modellgewichte?

Die GGUF-Datei belegt **2.104.932.768 Bytes, also rund 1,96 GiB**.

#### Wie groß ist der KV-Cache?

Das Modell hat 36 Schichten, zwei KV-Köpfe und eine Kopfdimension von `2048 / 16 = 128`. Wir verwenden F16, also zwei Bytes pro Wert, und insgesamt 16384 Kontext-Token über vier Slots. Für Key und Value ergibt sich:

```text
KV = 2 × 36 × 2 × 128 × 16384 × 2 Byte
   = 603979776 Byte = 576 MiB
   = 144 MiB je Slot mit 4096 Kontext-Token
```

Das ist ein berechneter Wert aus der Modellkonfiguration. Q4_K_M beschreibt die Gewichte; der KV-Cache bleibt hier F16.

#### Wie viel RAM wurde tatsächlich benötigt?

Beim ersten Start wurden `anon=1.992.998.912` und `file=1.913.946.112` Bytes gemessen; `memory.current` lag bei **3,66 GiB**. Unter Agentenlast stieg der beobachtete Höchststand auf **3,86 GiB**. Neben Gewichten und KV-Cache brauchen Rechenpuffer, Runtime und der auf 512 MiB begrenzte Prompt-Cache zusätzlichen Speicher.

Ein späterer warmer Neustart zeigte nur 2,08 GiB. Dateiseiten können einer anderen cgroup zugerechnet sein; deshalb verwenden wir den höheren ersten Lauf zur Dimensionierung.

#### Welche Requests und Limits haben wir gewählt und warum?

Für das Modell haben wir **4 GiB RAM als Request und 5 GiB als Limit** gewählt. Der gemessene Höchststand von 3,86 GiB ließ beim ursprünglichen 4-GiB-Limit kaum Reserve. Der Request berücksichtigt den normalen Bedarf, das höhere Limit lässt Platz für zusätzlichen Verbrauch unter Last.

Bei der CPU sind es **2 als Request und 4 als Limit**, passend zu den vier Modellthreads. Requests bestimmen die Einplanung auf dem Node; Limits begrenzen den Verbrauch.

Messbelege: [Start und Last](uebung_4/messungen/teil1_speicher_2026-12-13.csv), [erster Ressourcenstand](uebung_4/messungen/teil1_ressourcen_vorher_2026-12-13.json), [angepasste Ressourcen](uebung_4/messungen/teil1_ressourcen_nachher_2026-12-13.json).

</div>

### 3. Warum prüft die API Valkey, aber nicht das Modell?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

**Würde die API-Readiness auch das Modell prüfen, könnten bei dessen Neustart alle API-Pods gleichzeitig aus dem Service fallen.** Dann wären sogar gespeicherte Verläufe unerreichbar, obwohl die API selbst und Valkey noch laufen.

Deshalb prüft `/bereit` den für Sitzungen benötigten Zustandsspeicher, ab Teil 2 also Valkey. `/health` prüft nur den API-Prozess. Modellfragen können während eines Modellneustarts trotzdem scheitern; die übrigen API-Funktionen bleiben erreichbar.

</div>

## Teil 2 · Zustand für mehrere Replikas

### 1. Warum scheitern die Replika-Tests zunächst und was haben wir geändert?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

**Vorher bestanden 4 von 8 Prüfungen, nach der Umstellung 8 von 8.**

#### Welche Prüfungen scheitern und warum?

| Prüfung | Vorher | Änderung beziehungsweise Ergebnis danach |
|---|---|---|
| Zwei API-Pods antworten | OK | Weiterhin zwei bereite Replikas |
| Buchungsfrage wartet | OK | Orchestrator bleibt unverändert |
| Sitzung auf jeder Replika lesbar | Fehler: JSON-Datei nur im bearbeitenden Pod | Gemeinsamer Checkpoint in Valkey |
| Gleichzeitige Bestätigungen | 200 und 200: beide bearbeiten dieselbe Aktion | Sitzungssperre: 200 und 409 |
| Genau ein Werkzeugergebnis | Auf anderer Replika nicht lesbar | Gemeinsamer Checkpoint; Sperre verhindert parallele Ausführung |
| Buchung überall sichtbar | OK bei einem MCP-Pod | Gemeinsame Buchungen funktionieren jetzt auch mit zwei MCP-Pods |
| Gleiche Buchung wiederholen | Dict meldet den Slot bereits als belegt | Gleiche Argumente liefern idempotenten Erfolg |
| Anderer Name am belegten Slot | OK | Weiterhin Fehler, kein Überschreiben |

#### Was haben wir am Zustandsspeicher geändert?

API und MCP wurden auf je zwei Replikas skaliert. Sitzungen und Memory liegen jetzt als JSON in Valkey, Buchungen unter `buchung:<raum>:<datum>:<uhrzeit>`. So sehen beide API- und MCP-Replikas denselben Zustand. Ohne `REDIS_URL` bleibt der lokale Speicher erhalten; bei Ausfall eines konfigurierten Valkey wird nicht auf lokale Ersatzdaten ausgewichen. Die globale Memory-Liste hat keine zusätzliche Sperre für Änderungen aus verschiedenen Sitzungen.

`SET NX` belegt einen freien Buchungsschlüssel atomar. Derselbe Name am selben Slot erhält erneut Erfolg, ein anderer Name einen Fehler; der feste Stundenplan wird vorher geprüft. Die ConfigMap setzt `REDIS_URL`, neue Images mit Tag `4.1.1` starten die Pods mit dieser Umgebung. Eine ConfigMap-Änderung allein aktualisiert laufende Pods nicht.

#### Was passiert mit zwei MCP-Replikas?

Vorher trat `Session terminated` auf, beim Beenden außerdem dreimal `Session termination failed: 404`. Die zu `Mcp-Session-Id` gehörende Protokollsitzung lag nur im jeweiligen MCP-Prozess und fehlte bei der anderen Replika. Mit `stateless_http=True` liefen danach alle acht Werkzeuglisten-Abrufe ohne Fehler. Der neue Endpunkt `/health` pingt Valkey (bei Ausfall 503), und `/zuruecksetzen` löscht auch `buchung:*`.

#### Testausgaben vor und nach der Umstellung

Originalausgabe vor der Umstellung:

```text
✓ Pods hinter campus-api: {'campus-api-5479f7dfc5-brs59': 20, 'campus-api-5479f7dfc5-d86q9': 10}
✓ Frage von Pod campus-api-5479f7dfc5-brs59: Status wartet_auf_bestaetigung {'werkzeug': 'raum_buchen', 'argumente': '{"raum": "O-108", "datum": "2026-11-06", "uhrzeit": "08:00", "name": "Testgruppe 9997"}'}
✗ Sitzung lesen 10-mal: NICHT gefunden auf campus-api-5479f7dfc5-d86q9: 5, gefunden auf campus-api-5479f7dfc5-brs59: 5
    Bestätigung [200] von Pod campus-api-5479f7dfc5-brs59: Der Raum O-108 am 2026-11-06 um 08:00 Uhr ist für die Testgruppe 9997 gebucht.
    Bestätigung [200] von Pod campus-api-5479f7dfc5-brs59: Der Raum O-108 am 2026-11-06 um 08:00 ist leider belegt. Die freien Zeitfenster sind 09:45, 11:30, 1
✗ Zwei gleichzeitige Bestätigungen: Statuscodes [200, 200] (erwartet [200, 409])
✗ Werkzeugergebnisse im Checkpoint, 6-mal gelesen: [None, None, None, None, None, None] (erwartet jedes Mal 1, None = nicht gefunden)
✓ Buchung in raum_frei sichtbar: 6 von 6 Abfragen
✗ raum_buchen zweimal mit denselben Argumenten: Fehler: O-108 ist am 2026-11-06 um 08:00 belegt (gebucht von Testgruppe 9997). Freie Zeitf
✓ raum_buchen mit anderem Namen: Fehler: O-108 ist am 2026-11-06 um 08:00 belegt (gebucht von Testgruppe 9997). Freie Zeitf

4 von 8 Prüfungen bestanden.
```

Originalausgabe nach der Umstellung:

```text
✓ Pods hinter campus-api: {'campus-api-7c9bdc465-6x4tr': 19, 'campus-api-7c9bdc465-7cctw': 11}
✓ Frage von Pod campus-api-7c9bdc465-7cctw: Status wartet_auf_bestaetigung {'werkzeug': 'raum_buchen', 'argumente': '{"raum": "O-108", "datum": "2026-11-06", "uhrzeit": "09:45", "name": "Testgruppe 1724"}'}
✓ Sitzung lesen 10-mal: gefunden auf campus-api-7c9bdc465-6x4tr: 1, gefunden auf campus-api-7c9bdc465-7cctw: 9
    Bestätigung [200] von Pod campus-api-7c9bdc465-7cctw: Der Raum O-108 am 2026-11-06 um 09:45 Uhr wurde für die Testgruppe 1724 gebucht.
    Bestätigung [409] von Pod campus-api-7c9bdc465-6x4tr: Die Sitzung wird gerade bearbeitet (Sperre). Später noch einmal versuchen.
✓ Zwei gleichzeitige Bestätigungen: Statuscodes [200, 409] (erwartet [200, 409])
✓ Werkzeugergebnisse im Checkpoint, 6-mal gelesen: [1, 1, 1, 1, 1, 1] (erwartet jedes Mal 1, None = nicht gefunden)
✓ Buchung in raum_frei sichtbar: 6 von 6 Abfragen
✓ raum_buchen zweimal mit denselben Argumenten: Gebucht: O-108 am 2026-11-06 um 09:45 für Testgruppe 1724. Bestehende Buchung unverändert.
✓ raum_buchen mit anderem Namen: Fehler: O-108 ist am 2026-11-06 um 09:45 belegt (gebucht von Testgruppe 1724). Freie Zeitf

8 von 8 Prüfungen bestanden.
```

Nachweise: [Replika-Test vorher](uebung_4/messungen/teil2_replika_vorher_2026-12-13.txt), [Replika-Test nachher](uebung_4/messungen/teil2_replika_nachher_2026-12-13.txt), [MCP-Abrufe vorher](uebung_4/messungen/teil2_mcp_sitzungen_vorher_2026-12-13.txt), [MCP-Abrufe nachher](uebung_4/messungen/teil2_mcp_sitzungen_nachher_2026-12-13.txt), [Clusterstatus](uebung_4/messungen/teil2_cluster_2026-12-13.txt).

</div>

### 2. Wozu dient die Sitzungssperre und warum verfällt sie?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Wozu dient die Sperre?

Sie verhindert, dass zwei Replikas dieselbe Sitzung gleichzeitig bearbeiten und beide die offene Aktion ausführen.

#### Was würde ohne Sperre passieren?

Doppelklick oder Retry könnten zwei Bearbeitungen derselben Bestätigung auslösen.

#### Warum verfällt sie nach 180 Sekunden?

Die TTL wird beim Setzen der Sperre festgelegt. Stirbt der Pod, wird die Sitzung nach der verbleibenden Zeit wieder frei, auch wenn der Pod die Sperre nicht mehr selbst löschen kann.

</div>

### 3. Welche Grenzen hat unsere Idempotenz und was bringt eine tool_call_id?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Was erkennen wir als Wiederholung?

Derselbe Name am selben Slot bestätigt die bestehende Buchung, statt eine weitere anzulegen.

#### Wo liegt die Grenze?

Gleiche Namen können verschiedene Personen oder Absichten meinen.

#### Wie würde eine tool_call_id helfen?

Sie kennzeichnet den einzelnen Werkzeugaufruf. Wir würden ID und Ergebnis speichern; ein Retry derselben ID erhält dann das gespeicherte Ergebnis zurück.

</div>

### 4. Warum reicht ein gemeinsames ReadWriteOnce-PVC nicht?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

**In kind laufen die Pods auf demselben Node. Deshalb können sie dasselbe ReadWriteOnce-Volume verwenden.**

`ReadWriteOnce` erlaubt Schreibzugriff von einem Node, auch durch mehrere Pods auf diesem Node. Auf verschiedene Nodes verteilte Replikas könnten damit nicht gleichzeitig schreiben. Eine gemeinsame JSON-Datei würde außerdem die konkurrierenden Schreibzugriffe nicht regeln.

</div>

## Teil 3 · Ausfälle provozieren

Alle Versuche liefen am 13.12.2026 im lokalen kind-Cluster. Der mitgelieferte Beobachter fragte `/health` über den Service mit jeweils neuer Verbindung zweimal pro Sekunde ab. Die folgenden Protokolle enthalten Aktionen, Zustände und Ergebnisse.

### 1. Was bleibt nach Pod-Ausfällen erhalten und wie setzen wir fort?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Was bleibt nach dem Löschen beider API-Pods erhalten?

Die offene Buchung blieb in Valkey gespeichert und ließ sich danach auf einem neuen Pod bestätigen. Die Ersatz-Pods waren nach etwa acht Sekunden bereit. Der Beobachter sah 342 erfolgreiche Gesundheitsabfragen und neun Fehler: Der Zustand blieb erhalten, es gab aber eine kurze Unterbrechung.

#### Was passiert beim Löschen des Valkey-Pods?

Valkey lud die AOF vom selben Volume. Alle sieben gespeicherten Sitzungs-/Buchungswerte blieben gleich, auch die offene Buchung ließ sich danach bestätigen. Der Beobachter sah 179 erfolgreiche `/health`-Abfragen; ein `/bereit`-Abruf lieferte 503. Memory war in diesem Versuch noch leer. Der geordnete Neustart belegt keine verlustfreie Wiederherstellung bei jedem harten Ausfall.

#### Was passiert beim harten Abbruch einer laufenden Anfrage?

Wir sprachen einen bekannten API-Pod direkt über seine IP an und löschten ihn während der Antwortgenerierung. Der Client verlor die Verbindung (`RemoteDisconnected`). Der Checkpoint blieb `laeuft`: Mensa- und Raumergebnis waren gespeichert, die Schlussantwort fehlte. Die Sperre hatte noch 168 Sekunden TTL. Der Gesundheitsbeobachter sah trotzdem 357 erfolgreiche Abfragen, weil eine andere Replika weiter antwortete.

#### Warum klappt das Fortsetzen erst später?

Nach `SIGKILL` wird der `finally`-Block nicht mehr ausgeführt. Solange die Sperre lebt, liefert sofortiges Fortsetzen 409. Nach dem TTL-Ablauf erzeugte ein anderer Pod aus dem Checkpoint in **23,39 Sekunden** die Schlussantwort; im gespeicherten Verlauf standen zwei Modellaufrufe und zwei Werkzeugergebnisse.

`--fortsetzen` verwendet den letzten gespeicherten Übergang. Vor dem ersten Checkpoint kann eine neue Frage noch fehlen. Die Sperre wird bei langen Bearbeitungen nicht verlängert.

Nachweise: [API-Neustart](uebung_4/messungen/teil3_api_neustart_2026-12-13.txt), [API-Beobachter](uebung_4/messungen/teil3_api_beobachter_2026-12-13.txt), [Valkey-Neustart und wiederhergestellte Werte](uebung_4/messungen/teil3_valkey_neustart_2026-12-13.txt), [Werte vorher](uebung_4/messungen/teil3_valkey_schluessel_vorher_2026-12-13.txt), [Valkey-Readiness](uebung_4/messungen/teil3_valkey_bereit_2026-12-13.txt), [Abbruch beim Client](uebung_4/messungen/teil3_abbruch_client_2026-12-13.txt), [Checkpoint und sofortiger Konflikt](uebung_4/messungen/teil3_abbruch_checkpoint_2026-12-13.txt), [Fortsetzen nach TTL](uebung_4/messungen/teil3_abbruch_fortsetzen_2026-12-13.txt).

</div>

### 2. Warum scheitert das Modell bei 1 GiB sofort und bei 2304 MiB erst unter Last?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Was passiert bei 1 GiB mit dem neuen und dem alten Pod?

Wir setzten Request und Limit jeweils auf `1Gi`. Der neue Container starb schon beim Start: `OOMKilled`, Exit-Code 137, danach `CrashLoopBackOff`. Der alte Modell-Pod blieb bereit, weil der neue noch nicht übernehmen konnte. Eine Mensafrage wurde deshalb weiterhin mit HTTP 200 in 13,56 Sekunden beantwortet.

#### Warum hilft mmap bei diesem Limit nicht?

Gelesene Dateiseiten brauchen weiterhin RAM, ebenso KV-Cache und Rechenpuffer. Allein `anon` lag beim späteren erfolgreichen Start bei etwa 1,86 GiB; 1 GiB konnte daher nicht reichen.

#### Was passiert mit 2304 MiB unter Last?

Mit Request und Limit von jeweils `2304Mi` startete der neue Pod und ersetzte den alten. Anfangs belegten `anon` etwa 1,86 GiB und `file` 0,38 GiB. Unter Last stieg `anon` auf 2,09 GiB, während weniger Dateicache übrig blieb; zunächst gab es nur Einträge bei `max`, noch keinen OOM.

Der Lauf mit `--anfrage anfrage.json -n 4 --ohne-cache -r 2` schaffte alle acht Anfragen in 447,45 Sekunden, zusätzlich zu 111,19 Sekunden Warmlauf. Beim anschließenden Lauf `-n 8 -r 1 --max-tokens 256 --kein-warmlauf` brachen alle acht Verbindungen ab. Nach **10 Minuten und 38 Sekunden** Laufzeit bestätigte `describe`: **OOMKilled, Exit-Code 137**. Der zusätzliche Warmlauf entfiel, weil der Server bereits warm war.

#### Warum kam der Fehler erst später und was merkt die Person?

Anfangs konnte der Server Dateicache verdrängen. Mit weiteren Puffern und Cache-Zuständen reichte das nicht mehr aus. Die Aufteilung von KV-Cache und Rechenpuffern lässt sich aus `anon` allein nicht ablesen.

Schon vor dem OOM dauerte eine Campusfrage **542,86 Sekunden**, obwohl sie mit HTTP 200 endete. Beim OOM gingen laufende Modellverbindungen verloren, während `/health` der API weiter 200 lieferte. Der Container startete im selben Pod neu; Gewichtsdatei und Valkey-Checkpoints blieben erhalten.

#### Was haben wir danach wiederhergestellt?

**Request 4 GiB und Limit 5 GiB.** Erst nach der Bereitschaft des Modell-Pods ging es weiter.

Nachweise: [1-GiB-Pod mit OOM-Grund](uebung_4/messungen/teil3_oom_1gi_describe_2026-12-13.txt), [erfolgreiche Nutzerfrage über den alten Pod](uebung_4/messungen/teil3_oom_1gi_nutzer_2026-12-13.txt).

Nachweise: [Start bei 2304 MiB](uebung_4/messungen/teil3_oom_2304mi_start_2026-12-13.txt), [Speicherverlauf](uebung_4/messungen/teil3_oom_speicher_fortlaufend_2026-12-13.txt), [Agentenlast](uebung_4/messungen/teil3_oom_last_agent_2026-12-13.txt), [lange Campusfrage](uebung_4/messungen/teil3_oom_2304mi_nutzer_2026-12-13.txt), [acht abgebrochene Anfragen](uebung_4/messungen/teil3_oom_last_8parallel_1_2026-12-13.txt), [OOM-Grund](uebung_4/messungen/teil3_oom_2304mi_abbruch_2026-12-13.txt), [Modelllogs vor dem OOM](uebung_4/messungen/teil3_oom_modell_vor_abbruch_2026-12-13.txt), [wiederhergestellte Ressourcen](uebung_4/messungen/teil3_oom_wiederhergestellt_2026-12-13.txt).

</div>

### 3. Wie verhält sich die API beim Rollout einer neuen Version?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Welche Versionen antworten wann?

Wir setzten `VERSION` auf `1.1`, bauten und luden `cnai-app:4.2` und rollten es mit `kubectl set image deployment/campus-api api=cnai-app:4.2` aus. Manifest und Replika-Test nutzen denselben Tag; MCP bleibt bei `4.1.1`.

Version 1.1 antwortete ab Sekunde 11,1, Version 1.0 noch bis 15,7; ab 16,2 antwortete nur die neue Version.

#### Gab es Fehler und wurde die laufende Frage beantwortet?

Der Beobachter sah **356 erfolgreiche Gesundheitsabfragen und einen Fehler**, verteilt auf vier Pods. Bei Sekunde 16,7 gab es einmal `Connection refused`. Die laufende Frage wurde nach **49,8 Sekunden** noch vom alten Pod mit Version 1.0 beantwortet. Dessen Log zeigt zuerst `Waiting for connections to close`, dann die erfolgreiche POST-Anfrage und erst danach das Herunterfahren.

Fachlich blieb der bekannte Datumsfehler sichtbar: Bei „heute“ wählte das Modell `2023-04-05` statt `2026-11-03`. HTTP 200 bestätigt den abgeschlossenen Ablauf, nicht die richtige Datumswahl.

#### Welche Einstellungen tragen dazu bei?

- **Readiness:** Neue Pods kommen erst bereit in den Service.
- **maxSurge: 1:** Ein zusätzlicher Pod darf starten.
- **maxUnavailable: 0:** Die gewünschte Zahl bereiter Replikas bleibt beim Rollout erhalten.
- **terminationGracePeriodSeconds: 180:** Der alte Pod bekommt Zeit, seine laufende Anfrage zu beenden.

Trotzdem kann beim Umschalten eine einzelne Verbindung scheitern. Der abschließende Replika-Test bestand mit dem neuen Image erneut **8/8**; Modell und Valkey waren `1/1`, API und MCP `2/2` bereit.

Nachweise: [Rollout und gespeicherter Verlauf](uebung_4/messungen/teil3_rollout_2026-12-13.txt), [Beobachter mit Versionswechsel und langer Frage](uebung_4/messungen/teil3_rollout_beobachter_2026-12-13.txt), [Herunterfahren der alten Pods](uebung_4/messungen/teil3_rollout_alte_pods_2026-12-13.txt), [abschließender Replika-Test](uebung_4/messungen/teil3_replika_abschluss_2026-12-13.txt), [gesunder Abschlussstand](uebung_4/messungen/teil3_cluster_abschluss_2026-12-13.txt).

</div>

## Teil 4 · Den eigenen Model Server messen

### 1. Welche Werte ergeben die fünf Messungen?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

| Fall | Anfragen | TTFT p50 / p90 [s] | TPOT p50 / p90 [ms/Token] | Gesamt [Token/s] | Prompt-Token je Anfrage | Davon Cache |
|---|---:|---:|---:|---:|---:|---:|
| Kurze Frage, 1 parallel | 3 | 0,821 / 0,849 | 65,2 / 70,8 | 13,7 | 67 | 32 |
| Kurze Frage, 4 parallel | 12 | 2,971 / 4,563 | 150,6 / 160,2 | 23,0 | 67–68 | 0–32 |
| Agent, Cache, 1 parallel | 3 | 1,410 / 1,465 | 41,6 / 45,3 | 11,1 | 1626 | 1610 |
| Agent, ohne Cache, 1 parallel | 2 | 35,837 / 36,589 | 48,7 / 51,3 | 0,9 | 1626 | 0 |
| Agent, Cache, 4 parallel | 12 | 4,718 / 102,939 | 114,8 / 114,9 | 3,2 | 1626–1627 | 3–1610 |

#### Unter welchen Bedingungen haben wir gemessen?

Am 14.12.2026 im Netzbetrieb: Intel Core i7-1260P (12 Kerne, 16 logische Prozessoren), 16 GB RAM; Docker etwa 7,75 GiB RAM. Modell: Request/Limit 4/5 GiB, CPU-Limit 4, vier Threads und vier Slots mit je 4096 Kontext-Token. VS Code, Codex/ChatGPT und Windows-Dienste liefen parallel. Die Fälle liefen nacheinander, ohne Modellneustart oder zusätzliche Agentenanfragen.

#### Was genau wurde gemessen?

Das mitgelieferte Skript vergleicht eine kurze Frage mit dem Export aus `erste_anfrage.py`: System-Prompt mit Memory, Frage und zehn Werkzeugbeschreibungen. `anfrage.json` bleibt lokal ignoriert.

Die kurze Frage erzeugte 128 Text-Token, der Agenten-Prompt einen Werkzeugaufruf mit 33 Token; `--max-tokens 64` ist nur eine Obergrenze. Werkzeugausführung und anschließende Agentenantwort werden nicht gemessen.

#### Wie wurden die Werte ausgewertet?

Ein Warmlauf je Fall wurde ausgeschlossen. Gemessen wurden drei Runden, ohne Cache zwei. Alle **32 gewerteten Anfragen und fünf Warmläufe** waren erfolgreich. Bei nur 2 bis 12 Anfragen ist p90 eine grobe Schätzung.

#### Wie hoch war der Speicherverbrauch unter Last?

Beim parallelen Agentenfall lag `memory.peak` bei **3.597.430.784 Bytes, rund 3,35 GiB**. Am Ende: `anon=2.613.882.880`, `file=969.138.176` Bytes. Es gab keine OOM-Ereignisse oder Neustarts.

Nachweise: [kurz, 1 parallel](uebung_4/messungen/teil4_1_kurz_1parallel_2026-12-14.txt), [kurz, 4 parallel](uebung_4/messungen/teil4_2_kurz_4parallel_2026-12-14.txt), [Agent, Cache, 1 parallel](uebung_4/messungen/teil4_3_agent_cache_1parallel_2026-12-14.txt), [Agent, ohne Cache](uebung_4/messungen/teil4_4_agent_ohne_cache_1parallel_2026-12-14.txt), [Agent, Cache, 4 parallel](uebung_4/messungen/teil4_5_agent_cache_4parallel_2026-12-14.txt), [Rechnerbedingungen und Speicher](uebung_4/messungen/teil4_umgebung_2026-12-14.txt), [Server-Timingauszug](uebung_4/messungen/teil4_modell_timings_2026-12-14.txt).

</div>

### 2. Was ändert sich bei vier parallelen Anfragen und warum ist die erste Runde langsamer?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Was ändert sich bei der kurzen Frage?

Vier parallele Anfragen erhöhen den Gesamtdurchsatz von **13,7 auf 23,0 Token/s**. Die einzelne Antwort wird aber langsamer: TTFT p50 steigt von 0,821 auf 2,971 Sekunden und TPOT p50 von 65,2 auf 150,6 ms/Token.

#### Was ändert sich beim Agenten-Prompt?

In den warmen parallelen Runden beträgt der Gesamtdurchsatz `264 / (8,57 + 8,72) = 15,3 Token/s`, gegenüber 11,1 bei einer warmen Einzelanfrage. Dafür liegt die warme parallele TTFT bei etwa 4,5–4,7 statt 1,410 Sekunden; TPOT p50 steigt von 41,6 auf 114,8 ms/Token. Die Anfragen teilen sich die Rechenkapazität: mehr Gesamtausgabe, aber längere Wartezeit je Anfrage.

#### Warum ist die erste parallele Agentenrunde langsamer?

Drei Slots verwendeten nur drei Cache-Token, einer bereits 1610. Der lange Prompt musste deshalb für weitere Slots neu berechnet werden; auch die schon warme Anfrage wartete auf diese Prefills. Ein einzelner Warmlauf wärmt nicht alle vier Slots.

Die erste Runde dauerte **107,06 Sekunden**, die nächsten mit jeweils 1610 Cache-Token nur **8,57 und 8,72 Sekunden**. Deshalb liegt der Gesamtdurchsatz über alle Runden nur bei 3,2 Token/s. Die Gewichte wurden dabei nicht neu geladen. Beim seriellen Cache-Fall waren die gewerteten Runden bereits warm; bei Wiederholungen kann auch die erste parallele Runde wärmer ausfallen.

</div>

### 3. Was bringt der Prompt-Cache und was ändert neues Memory?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Wie lange dauert der Prefill und wie schnell ist er?

| Agent, 1 parallel | Prompt gesamt | Cache | Neu berechnet | Prefill p50 [s] | Neu berechnete Token/s |
|---|---:|---:|---:|---:|---:|
| Cache an | 1626 | 1610 | 16 | 0,479 | `16 / 0,479 = 33,4` |
| Cache aus | 1626 | 0 | 1626 | 34,832 | `1626 / 34,832 = 46,7` |

Der warme Fall verarbeitet nur 16 Token neu und spart rund 99 % des Prompts. Die Prefill-Zeit sinkt dadurch um Faktor 72,7. Für den gesamten Prompt entspricht das effektiv `1626 / 0,479 ≈ 3395 Token/s`; die meisten Token werden dabei wiederverwendet, nicht neu berechnet. TTFT enthält zusätzlich Wartezeit und das erste ausgegebene Antwortstück und ist deshalb länger als der reine Prefill.

#### Was gewinnt der Agent bei mehreren Modellaufrufen?

Bei zwei bis vier Aufrufen pro Frage bleiben System-Prompt, Werkzeugbeschreibungen und bisheriger Verlauf weitgehend gleich. Der Server kann den KV-Zustand dieses Anfangs wiederverwenden und nur den neuen Rest berechnen.

#### Was ändert sich durch neues Memory?

Ändert Memory früh den System-Prompt, endet das gemeinsame Präfix schon dort. Der folgende Teil muss dann erneut verarbeitet werden.

</div>

## Teil 5 · Reflexion

Das Repository ist öffentlich; Namen und Matrikelnummern gehören deshalb nur in den Moodle-Abgabetext. Der Autoscaling-Zusatz entfällt laut Gruppenangabe wegen mindestens 80 % Anwesenheit.

### 1. Wo liegt der Zustand und was geht bei einem Pod-Ausfall verloren?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Checkpoints und Memory liegen als JSON in Valkey, Buchungen als einzelne Schlüssel; AOF sichert sie auf dem über das PVC eingebundenen Volume. Bei einem API- oder MCP-Neustart bleibt dieser Zustand erhalten, eine noch nicht gespeicherte API-Bearbeitung geht verloren. Valkey lädt beim Neustart seine AOF; letzte noch nicht dauerhaft gesicherte Änderungen können fehlen. Stirbt der Modell-Pod, gehen KV-/Prompt-Cache und laufende Inferenz verloren, die Gewichtsdatei im Modell-PVC bleibt erhalten.

</div>

### 2. Was bedeutet eine einzelne Valkey-Replika für die Verfügbarkeit?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Eine Valkey-Replika ist ein gemeinsamer Ausfallpunkt: Während ihres Neustarts fehlen Sitzungszugriff und Buchungszustand. AOF und PVC ermöglichen Wiederherstellung, aber keine durchgehende Verfügbarkeit; bei einem harten Ausfall können seit der letzten sekündlichen Sicherung geschriebene Änderungen verloren gehen. In Produktion würden wir einen replizierten Speicher mit automatischem Failover und Backups einsetzen.

</div>

### 3. Warum keine einmalige Ausführung und was garantieren wir stattdessen?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Stirbt die API nach der Buchung, aber vor dem Checkpoint, kann der nächste Bearbeiter nicht sicher wissen, ob das Werkzeug schon ausgeführt wurde. Ein Retry kann den Aufruf wiederholen, weil MCP-Aufruf und Checkpoint keine gemeinsame atomare Transaktion sind. Wir sichern stattdessen eine idempotente Buchungswirkung: `SET NX` schützt den Slot, derselbe Name erhält erneut Erfolg, ein anderer Name einen Konflikt. Die Sitzungssperre schützt zusätzlich vor paralleler Bearbeitung, allerdings nur während ihrer 180 Sekunden Laufzeit.

</div>

### 4. Nach welchen Signalen würden wir skalieren?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Die API würden wir nach gleichzeitig laufenden Anfragen und Antwortlatenz skalieren, wenn sie selbst der Engpass ist. Beim Modell sind Warteschlange (`llamacpp:requests_deferred`), belegte Slots und TTFT aussagekräftiger. CPU-Auslastung kann schon bei einer einzelnen Inferenz hoch sein und zeigt nicht, wie viele Anfragen warten; auch Speicher- und Bandbreitenengpässe spielen eine Rolle. Mehr API-Replikas beschleunigen das gemeinsame Modell nicht; die llama-server-Metriken würden die Skalierungsentscheidung unterstützen.

</div>
