# Cloud-AI-RoLu – Übung 4 / P4

**Der Campus-Assistent im Cluster · Cloud-native AI · WS 2026/27**

Lösungen zur [Aufgabe](uebung_4.md) · Stand: 14.12.2026.

## Start

Voraussetzungen: Docker Desktop mit etwa 8 GB Speicher, `kind`, `kubectl` und Python. Die Befehle gelten für PowerShell mit Python 3.15. Falls der Cluster noch fehlt (`kind get clusters`), zuerst `kind create cluster --name cnai` ausführen. Danach in `uebung_4/`:

```powershell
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

## Teil 1 · Das System im Cluster

### 1. Was ist aus den Services in Compose geworden?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Modell, API und MCP laufen zunächst mit je einer Replika im Namespace `campus`. Sitzungen und Memory liegen noch in lokalen Dateien, Buchungen im Arbeitsspeicher des MCP-Servers.

| Compose aus Übung 3 | Teil 1 im Cluster |
|---|---|
| `ollama` | Deployment und Service `modell` mit llama-server |
| `modell-laden` mit `ollama pull` | Download-Job `modell-download`, feste GGUF-Revision und SHA256 |
| Docker-Volume `cnai-ollama-modelle` | Eigenes PVC `modelle`, 3 GiB; Ollama-Volume wird hier nicht benutzt |
| `campus-mcp` | Deployment und Service `campus-mcp`, eine Replika |
| Kurzlebige `app`-CLI | Deployment und Service `campus-api`, Client `frag.py` auf Windows |
| `.env` | ConfigMap `campus-config` plus Secret `llm-key` |
| Quellcode-Bind-Mounts | Versionierte Images `cnai-app:4.0` und `cnai-campus-mcp:4.0` |

Die Agent-Schleife und die Bestätigungslogik aus Übung 3 blieben unverändert.

Die Konfiguration steht in [20-modell.yaml](k8s/20-modell.yaml), [40-campus-config.yaml](k8s/40-campus-config.yaml), [50-campus-mcp.yaml](k8s/50-campus-mcp.yaml) und [60-campus-api.yaml](k8s/60-campus-api.yaml). Die ConfigMap enthält Service-Adressen, Modellalias und Übungsdatum. Innerhalb des Clusters werden `modell` und `campus-mcp` angesprochen; `localhost` würde auf den eigenen Container zeigen. Der Modell-Key liegt im Secret `llm-key`: Der Server liest ihn als `LLAMA_API_KEY`, die App als `LLM_API_KEY`.

Für API und MCP wurden die Images mit Tag `4.0` gebaut und in kind geladen.

</div>

### 2. Wie begründen wir die Requests und Limits?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

| Deployment | CPU Request / Limit | RAM Request / Limit |
|---|---|---|
| Modell | 2 / 4 CPU | 4 / 5 GiB |
| API | 100m / 1 CPU | 256 / 512 MiB |
| MCP | 100m / 500m CPU | 128 / 256 MiB |

Requests bestimmen die Einplanung auf dem Node, Limits begrenzen den Verbrauch. Das Modell nutzt vier Threads bei bis zu vier CPU-Zeitäquivalenten; API und MCP brauchen vor allem Kapazität für Netzwerkzugriffe und Ablaufsteuerung.

Die Gewichte belegen **2.104.932.768 Bytes, rund 1,96 GiB**. Aus den [Qwen-Modellabmessungen](https://huggingface.co/Qwen/Qwen2.5-3B-Instruct/raw/main/config.json) und F16 für Key und Value ergibt sich:

```text
Kopfdimension = 2048 / 16 = 128
KV = 2 × 36 Schichten × 2 KV-Köpfe × 128 × 16384 Token × 2 Byte
   = 603979776 Byte = 576 MiB, also 144 MiB je Slot
```

Das Startlog bestätigt vier Slots mit je 4096 Kontext-Token. Die 576 MiB sind berechnet, nicht aus dem Log abgelesen. Q4_K_M beschreibt die Gewichte; der KV-Cache verwendet F16. Rechenpuffer, Runtime und der auf 512 MiB begrenzte Prompt-Cache brauchen zusätzlich Speicher; siehe [llama-server-Parameter](https://github.com/ggml-org/llama.cpp/blob/b12407/tools/server/README.md).

Beim ersten Start lagen `anon` bei 1.992.998.912 und `file` bei 1.913.946.112 Bytes, `memory.current` bei **3,66 GiB**. Unter Agentenlast wurden **3,86 GiB** beobachtet. Deshalb haben wir den Request von 3 auf **4 GiB** und das Limit von 4 auf **5 GiB** erhöht. Für den Wechsel wurde der alte Modell-Pod zuerst beendet, damit nicht zwei große Modelle gleichzeitig laden.

Nach einem Neustart mit warmem Dateicache zeigte die neue cgroup nur **2,08 GiB**. Gemeinsam genutzte Dateiseiten können einer anderen cgroup zugerechnet sein; der niedrigere Wert reicht daher nicht zur Dimensionierung. Das erklärt die [Kernel-Dokumentation zur Memory Ownership](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory-ownership).

`anon` und `file` erfassen große Teile des Verbrauchs; `memory.current` enthält zusätzlich weitere Speicherarten.

</div>

### 3. Warum prüft die API Valkey, aber nicht das Modell?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Die Startup-Probe des Modells erlaubt mit 60 Versuchen alle fünf Sekunden etwa fünf Minuten Ladezeit. Bis sie erfolgreich ist, bleiben Readiness und Liveness ausgesetzt. Danach steuert Readiness die Aufnahme in den Service; wiederholte Liveness-Fehler lösen einen Neustart aus. Siehe [Kubernetes-Probes](https://kubernetes.io/docs/concepts/workloads/pods/probes/).

Die API prüft mit `/health` nur das Prozessleben. `/bereit` prüft zusätzlich den Zustandsspeicher, sobald Valkey in Teil 2 eingerichtet ist. Würde sie auch das gemeinsame Modell prüfen, könnten bei dessen Neustart alle API-Pods gleichzeitig aus dem Service fallen; selbst gespeicherte Verläufe wären darüber unerreichbar. Modellfragen können währenddessen trotzdem scheitern.

MCP wird hier per TCP-Port 8000 geprüft. Eine erfolgreiche Probe sagt noch nicht, ob eine Buchung fachlich richtig ist.

Beim API-Rollout erlauben `maxSurge: 1` und `maxUnavailable: 0` zunächst einen zusätzlichen bereiten Pod. Die Beendigungsfrist von 180 Sekunden gibt laufenden Anfragen Zeit zum Abschluss.

#### Prüfprotokoll vom 13.12.2026

**12 von 12 technischen Integrationsprüfungen erfolgreich.** Das bewertet HTTP, Authentifizierung und Ablauf, nicht automatisch jede Fachantwort.

| Prüfung | Beobachtung |
|---|---|
| Modell `/health` | 200 |
| `/v1/models` ohne / mit Key | 401 / 200, Alias korrekt |
| API `/health` und `/bereit` | 200, `speicher: dateien` |
| MCP | `raeume_auflisten`, `raum_frei`, `raum_buchen`, `mensa_speiseplan` verfügbar |
| „Mensa heute“ | Ablauf fertig nach 43,87 s; fachlich falsch wegen Datum `2023-04-05` |
| Explizit `2026-11-03` | Richtiger Dienstagsspeiseplan, 43,32 s nach Modellneustart |
| Raum O-108, 06.11., 14:00 | Frei, richtige Werkzeugargumente; 10,49 s |
| Buchungswunsch | Wartet auf Bestätigung; Argumente vor Ausführung geprüft; 7,69 s |
| Bestätigen | Erfolgreiches `raum_buchen`, Status fertig; 5,66 s |
| Verlauf / erneute Bestätigung | Verlauf vorhanden / HTTP 409 |
| Abschließender Clusterstand | Alle drei Deployments 1/1, keine Containerneustarts in den aktuellen Pods |

Rohdaten: [HTTP- und Ablaufprüfung](messungen/teil1_pruefung_2026-12-13.json), [explizite Mensafrage](messungen/teil1_mensa_iso_2026-12-13.json), [Buchung im MCP-Server](messungen/teil1_raum_nach_buchung_2026-12-13.txt), [Speicher unter Anfragen](messungen/teil1_speicher_2026-12-13.csv), [erster Ressourcenstand](messungen/teil1_ressourcen_vorher_2026-12-13.json), [finaler Ressourcenstand](messungen/teil1_ressourcen_nachher_2026-12-13.json), [Startlog initial](messungen/teil1_modellstart_2026-12-13.txt), [Startlog final](messungen/teil1_modellstart_final_2026-12-13.txt), [Clusterstatus](messungen/teil1_cluster_2026-12-13.txt).

</div>

## Teil 2 · Zustand für mehrere Replikas

### 1. Warum scheitern die Replika-Tests zunächst und was haben wir geändert?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

API und MCP laufen jetzt mit je zwei Replikas und nutzen Valkey als gemeinsamen Speicher. Valkey hat eine Replika mit eigenem PVC, 50m CPU-Request und 64/256 MiB RAM-Request/-Limit; ein CPU-Limit ist in der Vorlage nicht gesetzt. Beide Images wurden für diesen Teil auf `4.1.1` aktualisiert.

`sitzung.py` und `memory.py` speichern JSON über den vorhandenen Client aus `speicher.py`. MCP nutzt einen eigenen Redis-Client. Ohne konfigurierte URL bleibt der lokale Speicher erhalten. Fällt ein konfigurierter Valkey aus, wird nicht auf abweichende lokale Daten ausgewichen.

| Schlüssel | Inhalt |
|---|---|
| `sitzung:<id>` | Vollständiger Checkpoint, einschließlich offener Aktion |
| `memory` | Gemeinsame Faktenliste |
| `sperre:<id>` | Sitzungssperre mit Eigentümer-Token und 180 Sekunden TTL |
| `buchung:<raum>:<datum>:<uhrzeit>` | Name der Person oder Gruppe |

[`SET ... NX`](https://valkey.io/commands/set/) trägt eine Buchung nur ein, wenn der Schlüssel noch frei ist. Derselbe Name am selben Slot erhält erneut Erfolg, ein anderer Name einen Fehler; der feste Stundenplan wird vorher geprüft. MCP läuft mit `stateless_http=True`, `/health` prüft Valkey (bei Ausfall HTTP 503), und `/zuruecksetzen` löscht auch `buchung:*`. Die ConfigMap setzt `REDIS_URL`; neue Image-Tags starten die Pods mit dieser Umgebung neu. Eine ConfigMap-Änderung allein aktualisiert laufende Pods nicht.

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

Mit zwei alten MCP-Replikas trat `Session terminated` auf, beim Beenden außerdem dreimal `Session termination failed: 404`. Die zu `Mcp-Session-Id` gehörende Protokollsitzung lag nur im jeweiligen MCP-Prozess und fehlte bei der anderen Replika. Mit `stateless_http=True` liefen danach alle acht Werkzeuglisten-Abrufe ohne Fehler.

Nachweise: [Replika-Test vorher](messungen/teil2_replika_vorher_2026-12-13.txt), [Replika-Test nachher](messungen/teil2_replika_nachher_2026-12-13.txt), [MCP-Abrufe vorher](messungen/teil2_mcp_sitzungen_vorher_2026-12-13.txt), [MCP-Abrufe nachher](messungen/teil2_mcp_sitzungen_nachher_2026-12-13.txt), [Clusterstatus](messungen/teil2_cluster_2026-12-13.txt).

</div>

### 2. Wozu dient die Sitzungssperre und warum verfällt sie?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Die Sperre verhindert, dass zwei Replikas dieselbe Sitzung gleichzeitig bearbeiten und beide die offene Aktion ausführen. Ohne sie können etwa Doppelklick und Retry zwei Bestätigungen auslösen. Beim Setzen erhält sie 180 Sekunden TTL; nach einem Absturz wird die Sitzung nach der verbleibenden Zeit wieder frei. Beim normalen Freigeben wird der Eigentümer-Token geprüft, damit keine inzwischen neu vergebene Sperre gelöscht wird.

</div>

### 3. Welche Grenzen hat unsere Idempotenz und was bringt eine tool_call_id?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Für die Demo erkennen wir eine Wiederholung an demselben Namen und Slot und bestätigen die bestehende Buchung. Gleiche Namen können aber verschiedene Personen oder Absichten meinen. Ein Schlüssel aus der `tool_call_id` würde stattdessen den einzelnen Werkzeugaufruf kennzeichnen: Schlüssel und Ergebnis werden gespeichert, und ein Retry derselben ID erhält das gespeicherte Ergebnis zurück.

</div>

### 4. Warum reicht ein gemeinsames ReadWriteOnce-PVC nicht?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

`ReadWriteOnce` erlaubt Schreibzugriff von einem Node, auch durch mehrere Pods auf diesem Node. Auf unserem kind-Node würde das funktionieren. Für gleichzeitig auf mehrere Nodes verteilte Replikas reicht dieser Zugriffsmodus nicht; eine gemeinsame JSON-Datei würde außerdem konkurrierende Schreibzugriffe nicht lösen. Siehe [Kubernetes-Zugriffsmodi](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes).

Valkey bleibt mit einer Replika ein gemeinsamer Ausfallpunkt. Das globale Memory wird als ganze Liste geschrieben; die Sperre pro Sitzung schützt daher keine gleichzeitigen Memory-Änderungen aus verschiedenen Sitzungen.

</div>

## Teil 3 · Ausfälle provozieren

Alle Versuche liefen am 13.12.2026 im lokalen kind-Cluster. Der mitgelieferte Beobachter fragte `/health` über den Service mit jeweils neuer Verbindung zweimal pro Sekunde ab. Die folgenden Protokolle enthalten Aktionen, Zustände und Ergebnisse.

### 1. Was bleibt nach Pod-Ausfällen erhalten und wie setzen wir fort?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

| Versuch | Tatsächliche Beobachtung | Auswirkung auf die Person |
|---|---|---|
| Beide API-Pods gelöscht | Ersatz-Pods nach etwa 8 Sekunden bereit; Beobachter: 342 erfolgreiche Abfragen, 9 Fehler | Kurz keine Verbindung; offene Buchung danach auf neuem Pod bestätigbar |
| Valkey-Pod gelöscht | AOF vom selben PVC geladen; alle sieben vorhandenen Sitzungs-/Buchungswerte vor und nach dem Neustart identisch | `/health` 179-mal erfolgreich, aber ein `/bereit`-Abruf 503; offene Buchung danach bestätigbar |
| Bearbeitenden API-Pod hart gelöscht | Client: `RemoteDisconnected`; Checkpoint `laeuft` mit zwei Werkzeugergebnissen; Sperre noch 168 Sekunden | Anfrage abgebrochen, sofortiges Fortsetzen 409; nach TTL-Ablauf Fortsetzen auf anderem Pod erfolgreich |

Vor dem Löschen warteten die Testbuchungen für O-108 am 06.11.2026 um 11:30 und 15:45 auf Bestätigung. Sie blieben nach API- und Valkey-Neustart erhalten. Valkey lud seine AOF vom PVC; Memory war in diesem Versuch noch leer. Der geordnete Neustart belegt keine verlustfreie Wiederherstellung bei jedem harten Ausfall.

Für den harten Abbruch haben wir einen bekannten API-Pod direkt über seine IP angesprochen und während der Antwortgenerierung gelöscht. Mensa- und Raumergebnis waren bereits gespeichert, die Schlussantwort fehlte noch. Nach Ablauf der Sperre konnte ein anderer Pod daraus in **23,39 Sekunden** eine fertige Antwort erzeugen. Im Checkpoint standen danach zwei Modellaufrufe und zwei Werkzeugergebnisse. Der Gesundheitsbeobachter sah 357 erfolgreiche Abfragen, obwohl die einzelne laufende Anfrage abgebrochen war.

Nach `SIGKILL` wird der `finally`-Block nicht mehr ausgeführt; die Sperre bleibt bis zum TTL-Ablauf bestehen. `--fortsetzen` arbeitet am letzten Checkpoint weiter. Vor dem ersten Checkpoint kann die neue Frage noch fehlen; außerdem wird die 180-Sekunden-Sperre bei langen Anfragen nicht verlängert.

Nachweise: [API-Neustart](messungen/teil3_api_neustart_2026-12-13.txt), [API-Beobachter](messungen/teil3_api_beobachter_2026-12-13.txt), [Valkey-Neustart und wiederhergestellte Werte](messungen/teil3_valkey_neustart_2026-12-13.txt), [Werte vorher](messungen/teil3_valkey_schluessel_vorher_2026-12-13.txt), [Valkey-Readiness](messungen/teil3_valkey_bereit_2026-12-13.txt), [Abbruch beim Client](messungen/teil3_abbruch_client_2026-12-13.txt), [Checkpoint und sofortiger Konflikt](messungen/teil3_abbruch_checkpoint_2026-12-13.txt), [Fortsetzen nach TTL](messungen/teil3_abbruch_fortsetzen_2026-12-13.txt).

</div>

### 2. Warum scheitert das Modell bei 1 GiB sofort und bei 2304 MiB erst unter Last?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

#### Speicherlimit 1 GiB

Mit Request und Limit von jeweils `1Gi` starb der neue Container schon beim Start: `OOMKilled`, Exit-Code 137, danach `CrashLoopBackOff`. Der alte Modell-Pod blieb bereit, weil der neue noch nicht übernehmen konnte. Eine Mensafrage wurde deshalb weiterhin mit HTTP 200 in 13,56 Sekunden beantwortet.

`mmap` macht die Gewichte nicht speicherfrei: Gelesene Dateiseiten brauchen RAM, ebenso KV-Cache und Rechenpuffer. Allein `anon` lag beim späteren erfolgreichen Start bei etwa 1,86 GiB; 1 GiB konnte daher nicht reichen. Die Speicherarten erklärt die [Linux-cgroup-Dokumentation](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html#memory).

Nachweise: [1-GiB-Pod mit OOM-Grund](messungen/teil3_oom_1gi_describe_2026-12-13.txt), [erfolgreiche Nutzerfrage über den alten Pod](messungen/teil3_oom_1gi_nutzer_2026-12-13.txt).

#### Speicherlimit 2304 MiB und Last

Mit `2304Mi` startete der neue Pod und ersetzte den alten. Anfangs belegten `anon` etwa 1,86 GiB und `file` 0,38 GiB. Unter Last stieg `anon` auf 2,09 GiB, während weniger Dateicache übrig blieb; `memory.events` meldete zunächst nur Einträge bei `max`, noch keinen OOM.

Der Agentenlasttest mit `--anfrage anfrage.json -n 4 --ohne-cache -r 2` schaffte alle acht Anfragen in 447,45 Sekunden, zusätzlich zu 111,19 Sekunden Warmlauf. Eine gleichzeitige Campusfrage endete mit HTTP 200, dauerte aber **542,86 Sekunden**. Beim anschließenden Lauf `-n 8 -r 1 --max-tokens 256 --kein-warmlauf` brachen alle acht Verbindungen ab. Nach **10 Minuten und 38 Sekunden** Laufzeit bestätigte `describe` den Grund: **OOMKilled, Exit-Code 137**. Der zusätzliche Warmlauf entfiel, weil der Server bereits warm war.

Zunächst konnte der Server Dateicache verdrängen. Mit weiteren Puffern und Cache-Zuständen unter Last reichte das nicht mehr aus. `anon` zeigt dabei keine getrennten Werte für KV-Cache und Rechenpuffer. Der Container startete im selben Pod neu; Gewichtsdatei und Valkey-Checkpoints blieben erhalten. Laufende Modellverbindungen gingen verloren, während die API-Gesundheitsabfragen weiterhin 200 lieferten. Für die Person bedeutet das lange Wartezeiten oder abgebrochene Modellanfragen trotz erreichbarer API.

Danach haben wir **Request 4 GiB und Limit 5 GiB** wiederhergestellt und den bereiten Modell-Pod abgewartet. Mit diesen Normalwerten lief Teil 4.

Nachweise: [Start bei 2304 MiB](messungen/teil3_oom_2304mi_start_2026-12-13.txt), [Speicherverlauf](messungen/teil3_oom_speicher_fortlaufend_2026-12-13.txt), [Agentenlast](messungen/teil3_oom_last_agent_2026-12-13.txt), [lange Campusfrage](messungen/teil3_oom_2304mi_nutzer_2026-12-13.txt), [acht abgebrochene Anfragen](messungen/teil3_oom_last_8parallel_1_2026-12-13.txt), [OOM-Grund](messungen/teil3_oom_2304mi_abbruch_2026-12-13.txt), [Modelllogs vor dem OOM](messungen/teil3_oom_modell_vor_abbruch_2026-12-13.txt), [wiederhergestellte Ressourcen](messungen/teil3_oom_wiederhergestellt_2026-12-13.txt).

</div>

### 3. Wie verhält sich die API beim Rollout einer neuen Version?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Wir haben `VERSION` in `app/api.py` auf `1.1` gesetzt, `cnai-app:4.2` gebaut und geladen und mit `kubectl set image deployment/campus-api api=cnai-app:4.2` ausgerollt. Manifest und Replika-Test nutzen denselben Tag; MCP bleibt bei `4.1.1`.

Version 1.1 antwortete ab Sekunde 11,1, Version 1.0 noch bis 15,7; ab 16,2 antwortete nur die neue Version. Bei Sekunde 16,7 gab es einmal `Connection refused`: insgesamt **356 erfolgreiche Gesundheitsabfragen und ein Fehler**, verteilt auf vier Pods. Die laufende Frage wurde nach **49,8 Sekunden** noch vom alten Pod mit Version 1.0 beantwortet. Dessen Log zeigt zuerst `Waiting for connections to close`, dann die erfolgreiche POST-Anfrage und erst danach das Herunterfahren.

Readiness nimmt neue Pods erst bereit in den Service auf. `maxSurge: 1` erlaubt einen zusätzlichen Pod, `maxUnavailable: 0` hält die gewünschte Zahl bereiter Replikas aufrecht. Die 180 Sekunden Beendigungsfrist ließen die alte Anfrage fertig werden. Trotzdem gab es beim Wechsel einen Verbindungsfehler; die Einstellungen garantieren nicht den Erfolg jeder einzelnen HTTP-Anfrage.

Der bekannte Datumsfehler blieb sichtbar: Bei „heute“ wählte das Modell `2023-04-05` statt `2026-11-03`. HTTP 200 bestätigt also den abgeschlossenen Ablauf, nicht die fachliche Richtigkeit. Der Replika-Test bestand danach erneut **8/8**; Modell und Valkey waren `1/1`, API und MCP `2/2` bereit.

Nachweise: [Rollout und gespeicherter Verlauf](messungen/teil3_rollout_2026-12-13.txt), [Beobachter mit Versionswechsel und langer Frage](messungen/teil3_rollout_beobachter_2026-12-13.txt), [Herunterfahren der alten Pods](messungen/teil3_rollout_alte_pods_2026-12-13.txt), [abschließender Replika-Test](messungen/teil3_replika_abschluss_2026-12-13.txt), [gesunder Abschlussstand](messungen/teil3_cluster_abschluss_2026-12-13.txt).

</div>

## Teil 4 · Den eigenen Model Server messen

### 1. Welche Werte ergeben die fünf Messungen?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Gemessen am 14.12.2026 im Netzbetrieb auf einem Intel Core i7-1260P (12 Kerne, 16 logische Prozessoren) mit 16 GB RAM. Docker hatte etwa 7,75 GiB RAM; das Modell nutzte Request/Limit 4/5 GiB, CPU-Limit 4, vier Threads und vier Slots mit je 4096 Kontext-Token. VS Code, Codex/ChatGPT und Windows-Hintergrunddienste liefen parallel. Die fünf Fälle liefen nacheinander, ohne Modellneustart oder weitere absichtliche Agentenanfragen.

In Teil 4 stieg `memory.peak` von 3.246.718.976 auf **3.597.430.784 Bytes, rund 3,35 GiB**. Am Ende lagen `anon` bei 2.613.882.880 und `file` bei 969.138.176 Bytes; es gab keine OOM-Ereignisse oder Neustarts. Das normale Limit bleibt wegen des höheren ersten Laufs bei 5 GiB. [Speicherstände aus Teil 4](messungen/teil4_umgebung_2026-12-14.txt).

Das mitgelieferte Skript maß die kurze Frage und einen echten Agenten-Prompt aus `erste_anfrage.py`: zwei Nachrichten mit System-Prompt/Memory und Frage sowie zehn Werkzeugbeschreibungen. `anfrage.json` bleibt lokal ignoriert. Gemessen wird nur der erste Modellaufruf: 128 Text-Token bei der kurzen Frage, 33 Token für den Werkzeugaufruf beim Agenten. Werkzeuge und Schlussantwort werden dabei nicht ausgeführt; `--max-tokens 64` ist eine Obergrenze.

TTFT ist die Zeit bis zum ersten ausgegebenen Antwortstück, TPOT die Zeit je weiterem Output-Token nach Definition des Skripts. Der Gesamtdurchsatz zählt alle Output-Token pro Messzeit. Je Fall wurde ein Warmlauf ausgeschlossen; Standard waren drei Runden, ohne Cache zwei. Bei nur 2 bis 12 Anfragen ist p90 eine grobe Schätzung.

| Fall | Anfragen | TTFT p50 / p90 [s] | TPOT p50 / p90 [ms/Token] | Gesamt [Token/s] | Prompt-Token je Anfrage | Davon Cache |
|---|---:|---:|---:|---:|---:|---:|
| Kurze Frage, 1 parallel | 3 | 0,821 / 0,849 | 65,2 / 70,8 | 13,7 | 67 | 32 |
| Kurze Frage, 4 parallel | 12 | 2,971 / 4,563 | 150,6 / 160,2 | 23,0 | 67–68 | 0–32 |
| Agent, Cache, 1 parallel | 3 | 1,410 / 1,465 | 41,6 / 45,3 | 11,1 | 1626 | 1610 |
| Agent, ohne Cache, 1 parallel | 2 | 35,837 / 36,589 | 48,7 / 51,3 | 0,9 | 1626 | 0 |
| Agent, Cache, 4 parallel | 12 | 4,718 / 102,939 | 114,8 / 114,9 | 3,2 | 1626–1627 | 3–1610 |

Alle **32 gewerteten Anfragen und fünf Warmläufe** waren erfolgreich, ohne Modellneustart oder OOM. Bei Wiederholungen kann der Cache bereits wärmer sein.

Nachweise: [kurz, 1 parallel](messungen/teil4_1_kurz_1parallel_2026-12-14.txt), [kurz, 4 parallel](messungen/teil4_2_kurz_4parallel_2026-12-14.txt), [Agent, Cache, 1 parallel](messungen/teil4_3_agent_cache_1parallel_2026-12-14.txt), [Agent, ohne Cache](messungen/teil4_4_agent_ohne_cache_1parallel_2026-12-14.txt), [Agent, Cache, 4 parallel](messungen/teil4_5_agent_cache_4parallel_2026-12-14.txt), [Rechnerbedingungen und Speicher](messungen/teil4_umgebung_2026-12-14.txt), [Server-Timingauszug](messungen/teil4_modell_timings_2026-12-14.txt).

</div>

### 2. Was ändert sich bei vier parallelen Anfragen und warum ist die erste Runde langsamer?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Vier parallele kurze Fragen steigerten den Gesamtdurchsatz von 13,7 auf 23,0 Token/s (Faktor 1,68). Dafür stiegen TTFT p50 um Faktor 3,62 und TPOT p50 um Faktor 2,31. Insgesamt wird mehr ausgegeben, aber jede einzelne Person wartet länger.

Beim Agenten dauerte die erste parallele Runde **107,06 Sekunden**: Drei Slots nutzten nur drei Cache-Token, einer bereits 1610. Auch dessen Antwort wartete auf die übrigen Prefills. In Runde 2 und 3 kamen überall 1610 Token aus dem Cache; die Runden dauerten nur noch **8,57 und 8,72 Sekunden**. Über alle Runden waren es 3,2 Token/s, nur für die warmen Runden `264 / (8,57 + 8,72) = 15,3 Token/s`, gegenüber 11,1 bei einer warmen Einzelanfrage. Die warme parallele TTFT lag bei 4,5–4,7 Sekunden; die einzelne Anfrage blieb schneller.

Ein Warmlauf wärmt nicht alle vier Slots. Beim seriellen Cache-Fall waren die gewerteten Runden schon warm; im parallelen Fall mussten zuerst weitere Slots den langen Prompt berechnen. Die Gewichte wurden dabei nicht neu geladen.

</div>

### 3. Was bringt der Prompt-Cache und was ändert neues Memory?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

| Agent, 1 parallel | Prompt gesamt | Cache | Neu berechnet | Prefill p50 [s] | Neu berechnete Token/s |
|---|---:|---:|---:|---:|---:|
| Cache an | 1626 | 1610 | 16 | 0,479 | `16 / 0,479 = 33,4` |
| Cache aus | 1626 | 0 | 1626 | 34,832 | `1626 / 34,832 = 46,7` |

Der Cache spart hier rund 99 % der Prompt-Token und verkürzt den Prefill um Faktor 72,7. Für den gesamten Prompt ergibt das effektiv `1626 / 0,479 ≈ 3395 Token/s`; die meisten Token werden dabei wiederverwendet, nicht neu berechnet. TTFT ist länger als der reine Prefill, weil Wartezeit und das erste ausgegebene Antwortstück hinzukommen.

Bei den zwei bis vier Modellaufrufen einer Agentenfrage bleibt viel Anfang gleich: System-Prompt, Werkzeugbeschreibungen und bisheriger Verlauf. Der Server kann den KV-Zustand wiederverwenden und nur den neuen Rest berechnen. Ändert Memory früh den System-Prompt, bricht das gemeinsame Präfix dort ab; der folgende Teil muss erneut verarbeitet werden. Siehe [llama-server-Dokumentation](https://github.com/ggml-org/llama.cpp/blob/b12407/tools/server/README.md).

</div>

## Teil 5 · Reflexion

Das Repository ist öffentlich; Namen und Matrikelnummern gehören deshalb nur in den Moodle-Abgabetext. Der Autoscaling-Zusatz entfällt laut Gruppenangabe wegen mindestens 80 % Anwesenheit.

### 1. Wo liegt der Zustand und was geht bei einem Pod-Ausfall verloren?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Checkpoints und Memory liegen als JSON in Valkey, Buchungen als einzelne Schlüssel; AOF sichert sie auf dem über das PVC eingebundenen Volume. Bei einem API- oder MCP-Neustart bleibt dieser Zustand erhalten, eine noch nicht gespeicherte API-Bearbeitung geht verloren. Valkey lädt beim Neustart seine AOF; letzte noch nicht dauerhaft gesicherte Änderungen können fehlen. Stirbt der Modell-Pod, gehen KV-/Prompt-Cache und laufende Inferenz verloren, die Gewichtsdatei im Modell-PVC bleibt erhalten.

</div>

### 2. Was bedeutet eine einzelne Valkey-Replika für die Verfügbarkeit?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Eine Valkey-Replika ist ein gemeinsamer Ausfallpunkt: Während ihres Neustarts fehlen Sitzungszugriff und Buchungszustand. AOF und PVC ermöglichen Wiederherstellung, aber keine durchgehende Verfügbarkeit; bei einem harten Ausfall können seit der letzten sekündlichen Sicherung geschriebene Änderungen verloren gehen. In Produktion würden wir einen replizierten Speicher mit automatischem Failover und Backups einsetzen; siehe [Valkey-Persistenz](https://valkey.io/topics/persistence/).

</div>

### 3. Warum keine einmalige Ausführung und was garantieren wir stattdessen?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Stirbt die API nach der Buchung, aber vor dem Checkpoint, kann der nächste Bearbeiter nicht sicher wissen, ob das Werkzeug schon ausgeführt wurde. Ein Retry kann den Aufruf wiederholen, weil MCP-Aufruf und Checkpoint keine gemeinsame atomare Transaktion sind. Wir sichern stattdessen eine idempotente Buchungswirkung: `SET NX` schützt den Slot, derselbe Name erhält erneut Erfolg, ein anderer Name einen Konflikt. Die Sitzungssperre schützt zusätzlich vor paralleler Bearbeitung, allerdings nur während ihrer 180 Sekunden Laufzeit.

</div>

### 4. Nach welchen Signalen würden wir skalieren?

<div style="border: 2px solid green; padding: 12px; border-radius: 6px;">

Die API würden wir nach gleichzeitig laufenden Anfragen und Antwortlatenz skalieren, wenn sie selbst der Engpass ist. Beim Modell sind Warteschlange (`llamacpp:requests_deferred`), belegte Slots und TTFT aussagekräftiger. CPU-Auslastung kann schon bei einer einzelnen Inferenz hoch sein und zeigt nicht, wie viele Anfragen warten; auch Speicher- und Bandbreitenengpässe spielen eine Rolle. Mehr API-Replikas beschleunigen das gemeinsame Modell nicht; die [llama-server-Metriken](https://github.com/ggml-org/llama.cpp/blob/b12407/tools/server/README.md#get-metrics-prometheus-compatible-metrics-exporter) würden die Skalierungsentscheidung unterstützen.

</div>
