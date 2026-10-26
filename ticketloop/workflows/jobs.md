# Jobs

Zu jedem Job, den der Tick startet (siehe Tick und PR bearbeiten), steht hier, was in ihm passiert: auf der Supervisor-Seite (GitHub lesen und schreiben) und im Container (Agent, Prüfungen). Raute = Frage, Rechteck = Schritt, Doppelrahmen = Unter-Workflow. Der Kasten "Im Container" fasst die Schritte zusammen, die im isolierten Container laufen, alles außerhalb läuft beim Supervisor.

Die Diagramme zeigen den **fachlichen** Ablauf. Technische Fehler und Buchhaltung (Zähler, Marker, Clone und Installation, Status während des Laufs) sind nicht eingezeichnet. Sie stehen unter "Rahmen" in Tabellen.

| Job | Gestartet von | Ändert Code? |
|---|---|---|
| `implement-issue` | Tick: Main Issue | ja (Branch, PR) |
| `implement-subissue` | Tick: Subissue | ja (Branch, PR) |
| `epic-finish` | Tick: Epic abschließen | ja (Refactoring) |
| `resolve` | PR bearbeiten: Merge-Konflikt | ja |
| `pipeline-error-fix` | PR bearbeiten: Pipeline-Fehler | ja |
| `fix-comments` | PR bearbeiten: offene Review-Threads | ja |
| `review` | PR bearbeiten: Agent-Review | nein (liest nur) |
| `pr-describe` | PR bearbeiten: PR-Beschreibung fehlt | nein (schreibt nur den PR-Text) |
| `live-review` | PR bearbeiten: Live-Review | nein (liest nur) |

Außerdem: der **Rahmen**, den jeder Job gemeinsam hat, der **Hard Gate**, den alle Jobs benutzen, die Code ändern, und am Ende die **Aktionen** ohne Slot.

## Rahmen

Alles hier passiert in jedem Job, deshalb steht es in den einzelnen Flows nicht noch einmal.

```mermaid
flowchart TB
    start(("Job startet"))
    container("Container starten")
    run("Flow des Jobs")
    result("Ergebnis auf GitHub schreiben: Push, Labels, Status, Kommentar")
    start --> container
    container --> run
    run --> result
```

### Technische Fehler: nicht eingezeichnet

Technische Fehler können an jedem Schritt jedes Jobs auftreten und sind deshalb nirgends gezeichnet. Die Umsetzung behandelt sie so:

| Fehler | Was passiert |
|---|---|
| Container oder Infrastruktur gescheitert (Container weg, Dienste nicht bereit) | Neuer Container, bis zu `infra_retries` Mal. Der Zähler aus dem Rahmen wird zurückgegeben, damit ein reiner Infrastrukturfehler keine Runde verbraucht. Danach: Fehler wie unten. |
| Modell-Limit erreicht | Das Modell wird für **alle** Projekte pausiert (`rate_limit_pause_sec`), das Item geht zurück in die Warteschlange (`retry_after` im Marker, bei Issues wieder `ready`), Kommentar mit dem frühesten nächsten Versuch. Kein `needs-human`. |
| Zeitbudget verbraucht (`gate_timeout_sec`) | Zählt wie "Hard Gate nicht grün". |
| Absturz im Job (unerwartete Exception) | Wie jeder gescheiterte Job: Zustand des Branches pushen, Label `needs-human`, Postmortem-Kommentar mit Log und Ausgabe. |

Gescheitert ist auch alles, was bei den fachlichen Zweigen unten als "gescheitert" steht (Gate rot, nichts committet). Das Ergebnis dort ist dasselbe Postmortem.

### Umsetzungsdetails: Buchhaltung der Jobs, nicht eingezeichnet

Gilt für **alle** Jobs: Im Container wird beim jeweiligen Stand geklont und die Abhängigkeiten werden installiert (`review` ohne Installation, `live-review` mit). Zähler werden **vor** dem Lauf hochgezählt, damit ein von außen beendeter Job seine Runde verbraucht hat.

| Job | Vor dem Lauf | Nach dem Lauf |
|---|---|---|
| `implement-issue` | Label `ready` weg, `agent:running` setzen, Kommentar "Run gestartet" mit Branch, Log und Container. Clone bei develop. | Marker am PR (`run_id`, `restarts`). `agent:running` weg. |
| `implement-subissue` | Wie oben. Clone beim Epic-Branch. | Wie oben. |
| `epic-finish` | Marker am Epic: `finish_attempts` + 1. Clone beim Epic-Branch. | Marker am Epic: `pr` = Nummer (ein gemergter Epic-PR schließt das Epic). Marker am PR: `epic` = Nummer des Epics. |
| `resolve` | Marker: `resolver_attempts` + 1. Clone beim PR-Head. | – |
| `pipeline-error-fix` | Marker: pro rotem Check `fix_attempts` + 1, die Runde in `fix_rounds`. Logs und Berichte der roten Checks einsammeln und zu Befunden aufbereiten. Clone beim PR-Head. | Marker: Befund-Digest und Commit-Bereich (`last_fix_range`) merken. |
| `fix-comments` | Marker: Kommentar-Runden + 1. Clone beim PR-Head. | – |
| `review` | Status `agent-review: pending` ("Reviewer läuft"). Checkout des Heads. | – (der Status am Head ist das Ergebnis) |
| `pr-describe` | Checkout des Heads, ohne Installation. | Marker: `described` = `true`. Die Kopfzeile `Closes #n` bzw. `Epic #n` und der Provenance-Block bleiben im neuen Text. |
| `live-review` | Marker: `live[Head]` = `running`, `live_attempts[Head]` + 1. Checkout des Heads. | Marker: `live[Head]` = `pass` oder `fail`. |

## Hard Gate

Die Schleife, die jeder Job mit Code-Änderung vor dem Push durchläuft (im Code `GATE` in `jobflows.py`). Technische Zweige (Dienste nicht bereit, Zeitbudget, Stack gestorben) sind weggelassen, siehe Rahmen.

```mermaid
flowchart TB
    autofix("Autofix")
    autofix --> verify

    verify("Prüfen")
    verify --> red

    red{"Ist etwas rot?"}
    red -. nein .-> green(("Ergebnis: grün"))
    red -. ja .-> roundsLeft

    roundsLeft{"Runden übrig?"}
    roundsLeft -. ja .-> fix
    roundsLeft -. nein .-> redEnd(("Ergebnis: rot"))

    fix{{"Fixer-Agent"}}
    fix --> recheck
    recheck("Erneut prüfen")
    recheck --> red
```

| Knoten | Bedingungen |
|---|---|
| `roundsLeft` | Es sind weniger Runden gelaufen, als die Einstellung `gate_rounds` erlaubt. Die Schleife bricht auch ohne Fortschritt ab: Hat dreimal derselbe Befund bestanden, ist Schluss. |

| Knoten | Wirkung |
|---|---|
| `autofix` | prettier und eslint --fix laufen über den Code, Änderungen werden committet. |
| `verify` | Statische Checks, betroffene Tests und Coverage laufen. |
| `fix` | Der Fixer bekommt alle Befunde und behebt sie, die Änderungen werden committet. Hat er nichts geändert, kostet es trotzdem eine Runde. |
| `recheck` | Autofix, dann das Rote und das Geänderte erneut prüfen. Rote Dateien laufen einmal erneut (flaky). Ist danach nur Flaky rot, zählt das Gate als grün. |

Details, die nicht eingezeichnet sind: Rote Dateien werden einmal erneut gelaufen (flaky). Ist danach **nur** Flaky rot, zählt das Gate als grün. Hat der Fixer nichts geändert, kostet das trotzdem eine Runde. Hat dreimal derselbe Befund bestanden, bricht die Schleife ab.

## implement-issue

Für ein Issue ohne Parent und ohne Subissues. Das Branch-Review (Refactoring) läuft **im selben Job vor dem Öffnen des PRs**, weil kein Epic es später übernimmt.

```mermaid
flowchart TB
    start(("Job startet"))
    labels("Run starten")
    start --> labels

    subgraph container["Im Container"]
        implementer{{"Implementer-Agent"}}
        commit("Committen")
        implementer --> commit
        commit --> committed{"Hat der Agent etwas committet?"}
        committed -. ja .-> gate[["Hard Gate"]]
        gate --> gateOk{"Gate grün?"}
        gateOk -. ja .-> merge
        merge{"Lässt sich develop mergen?"}
        merge -. ja .-> refactor
        refactor{{"Refactoring-Agent"}}
        refactor --> gate2[["Hard Gate"]]
        gate2 --> gate2Ok{"Gate grün?"}
    end
    labels --> implementer

    committed -. nein .-> failed
    gateOk -. nein .-> failed
    gate2Ok -. nein .-> failed
    merge -. nein .-> conflict
    conflict("needs-human setzen")

    failed("needs-human setzen")
    gate2Ok -. ja .-> openPr("PR öffnen")
    openPr --> done("agent:running weg")
```

| Knoten | Wirkung |
|---|---|
| `labels` | Nimmt das Label `agent:ready` weg, setzt `agent:running` und kommentiert, dass der Run gestartet ist. |
| `implementer` | Der Agent bekommt den Issue-Text und implementiert die Aufgabe. |
| `refactor` | Branch-Review: Der Agent überarbeitet den Diff des Branches, die Änderungen werden committet. |
| `conflict` | Setzt `needs-human` und kommentiert, dass sich develop nicht mergen lässt. |
| `failed` | Setzt `needs-human`, nimmt `agent:running` weg und kommentiert die Begründung. |
| `openPr` | Pusht den Branch und öffnet den PR in develop: Titel mit Issue-Nummer, Body mit `Closes #n`. |

Nach dem Refactoring läuft noch einmal das Hard Gate: Das Refactoring ändert Code, und eine rote Pipeline kostet mehr Fix-Runden als ein Gate-Lauf.

## implement-subissue

Für ein Subissue eines Epics. Der Epic-Branch wird bei Bedarf angelegt, und develop kommt vor jedem Ticket in den Epic.

```mermaid
flowchart TB
    start(("Job startet"))
    labels("Run starten")
    start --> labels
    labels --> exists

    exists{"Gibt es den Epic-Branch auf GitHub?"}
    create("Epic-Branch von develop anlegen")
    exists -. nein .-> create
    exists -. ja .-> sync
    create --> sync

    subgraph container["Im Container"]
        sync("develop in den Epic mergen")
        syncOk{"Lässt sich develop mergen?"}
        sync --> syncOk
        syncOk -. nein .-> skip("Sync überspringen")
        syncOk -. ja .-> pushEpic("Epic-Branch pushen")
        implementer{{"Implementer-Agent"}}
        commit("Committen")
        skip --> implementer
        pushEpic --> implementer
        implementer --> commit
        commit --> committed{"Hat der Agent etwas committet?"}
        committed -. ja .-> gate[["Hard Gate"]]
        gate --> gateOk{"Gate grün?"}
    end

    committed -. nein .-> failed
    gateOk -. nein .-> failed
    failed("needs-human setzen")

    gateOk -. ja .-> openPr("PR öffnen")
    openPr --> done("agent:running weg")
```

| Knoten | Wirkung |
|---|---|
| `labels` | Nimmt das Label `agent:ready` weg, setzt `agent:running` und kommentiert, dass der Run gestartet ist. |
| `sync` | `git merge` von develop in den Epic-Branch, kein Agent. |
| `skip` | Der Merge ist gescheitert. Die Konflikte bleiben für den Epic-PR liegen, der Job macht ohne den Sync weiter. |
| `implementer` | Der Agent bekommt den Issue-Text und den Epic-Text und implementiert die Aufgabe. |
| `failed` | Setzt `needs-human`, nimmt `agent:running` weg und kommentiert die Begründung. |
| `openPr` | Pusht den Branch und öffnet den PR in den Epic-Branch. |

Anmerkungen:
- Ein Branch-Review gibt es hier nicht, das macht später `epic-finish` über den ganzen Epic.
- Je nach Projekt (`merge.sub_pr`) schaltet der Job beim Öffnen des PRs Auto-Merge ein (GitHub merged), oder der Supervisor merged später selbst (Aktion `merge-sub-pr` im PR-Flow).

## epic-finish

Alle Subissues eines Epics sind fertig. Der Job führt sie zusammen, überarbeitet den Code als Ganzes und öffnet den Epic-PR.

```mermaid
flowchart TB
    start(("Job startet"))

    subgraph container["Im Container"]
        merge{"Lässt sich develop mergen?"}
        merge -. ja .-> refactor
        refactor{{"Refactoring-Agent"}}
        refactor --> gate[["Hard Gate"]]
        gate --> gateOk{"Gate grün?"}
    end
    start --> merge

    merge -. nein .-> conflict
    conflict("needs-human setzen")
    gateOk -. nein .-> gateRed
    gateRed("needs-human setzen")

    gateOk -. ja .-> openPr("Epic-PR öffnen")
```

| Knoten | Wirkung |
|---|---|
| `refactor` | Branch-Review: Der Agent überarbeitet den Diff des ganzen Epics, die Änderungen werden committet. |
| `conflict` | Setzt `needs-human` und kommentiert, dass sich develop nicht mergen lässt. |
| `gateRed` | Setzt `needs-human` und kommentiert, dass das Gate nach dem Refactoring rot ist. |
| `openPr` | Pusht den Epic-Branch und öffnet den Epic-PR in develop: Liste der Subissues, Journeys oder Live-Verifikation, Hinweis, dass nicht automatisch gemerged wird. |

Das Limit gilt im Job: Hat `epic-finish` schon zweimal ohne PR geendet (Marker `finish_attempts`), setzt er `needs-human`, statt wieder anzufangen. Gibt es den Epic-PR schon, wird er wiederverwendet statt neu angelegt.

## resolve

Der PR hat einen Merge-Konflikt mit seiner Basis.

```mermaid
flowchart TB
    start(("Job startet"))

    subgraph container["Im Container"]
        merge{"Lässt sich die Basis ohne Konflikt mergen?"}
        merge -. ja .-> gate
        merge -. nein .-> resolver
        resolver{{"Resolver-Agent"}}
        resolver --> check{"Merge sauber?"}
        check -. ja .-> gate
        gate[["Hard Gate"]]
    end
    start --> merge

    check -. nein .-> failed
    gate --> gateOk{"Gate grün?"}
    gateOk -. nein .-> failed
    gateOk -. ja .-> push("Branch pushen")
    failed("Versuch gescheitert")
```

| Knoten | Bedingungen |
|---|---|
| `check` | Der Merge ist abgeschlossen, es gibt keine Konfliktmarker mehr, und keine Commits der Basis sind verloren gegangen. |

| Knoten | Wirkung |
|---|---|
| `resolver` | Der Agent löst die Merge-Konflikte. |
| `failed` | Kommentiert am PR, dass der Versuch gescheitert ist, mit Begründung. |

Bei einem Fehlschlag passiert nichts weiter: Der Zähler ist gestiegen, und der nächste Tick sieht den Konflikt noch und fragt "Resolver-Versuche übrig?". Nach einem erfolgreichen `resolve` ist der Head neu, also läuft auch ein neues Review.

## pipeline-error-fix

Ersetzt `pr-fix` und `epic-fix`. Ein Job für **jeden** roten Check, egal welcher Pipeline-Job fehlgeschlagen ist. Der Fix-Zähler läuft pro Check (max 2).

```mermaid
flowchart TB
    start(("Job startet"))
    start --> stuck
    stuck{"Dieselben Befunde wie in den zwei Runden davor?"}
    stuck -. ja .-> noProgress
    noProgress("needs-human setzen")
    stuck -. nein .-> pre

    subgraph container["Im Container"]
        pre{"Sind dieselben Fehler auch auf develop rot?"}
        pre -. ja .-> preexisting(("Ergebnis: preexisting"))
        pre -. nein .-> fixer
        fixer{{"Implementer-Agent"}}
        fixer --> commit("Committen")
        commit --> committed{"Hat der Agent etwas committet?"}
        committed -. nein .-> empty(("Ergebnis: leer"))
    end

    preexisting --> humanPre
    humanPre("needs-human setzen")
    empty --> noChange
    noChange("Kommentar: nichts geändert")
    committed -. ja .-> push("Branch pushen")
```

| Knoten | Wirkung |
|---|---|
| `noProgress` | Setzt `needs-human` und kommentiert, dass es keine Fortschritte gibt. |
| `fixer` | Der Agent bekommt die roten Checks (Logs, bei einem Live-Review den Bericht des Verifiers). Danach prüft er lokal, was sich lokal prüfen lässt. |
| `humanPre` | Setzt `needs-human` und kommentiert, dass die Fehler auch auf develop rot sind und nicht in diesen PR gehören. |
| `noChange` | Kommentiert am PR, dass diese Runde nichts geändert hat. |
| `push` | Pusht den Branch. Die CI am PR entscheidet danach. |

Hinweise:
- Das Limit "hat ein roter Check schon 2 Fix-Versuche" steht in der Frage `pipelineFixesSpent` im Workflow PR bearbeiten. Der Zähler läuft pro Check (`fix_attempts` im Marker).
- Ein fehlgeschlagenes Live-Review ist ein roter Check ohne CI-Logs. Der Fixer bekommt statt der Logs den Kommentar des Verifiers (Verdict-Tabelle) als Befund.

## fix-comments

Ersetzt `review-fix`. Arbeitet **alle** offenen Review-Threads des PRs ab, egal ob sie vom Agent-Review oder von Menschen stammen.

```mermaid
flowchart TB
    start(("Job startet"))
    start --> threads
    threads("Offene Threads lesen")

    subgraph container["Im Container"]
        implementer{{"Implementer-Agent"}}
        commit("Committen")
        implementer --> commit
        commit --> gate[["Hard Gate"]]
        gate --> gateOk{"Gate grün?"}
    end
    threads --> implementer

    gateOk -. nein .-> human
    human("needs-human setzen")
    gateOk -. ja .-> push("Branch pushen")
    push --> reply("Threads beantworten")
    reply --> next("Nächster Tick")
```

| Knoten | Wirkung |
|---|---|
| `threads` | Liest die offenen (unresolved) Review-Threads des PRs: Datei, Zeile, Text. |
| `implementer` | Der Agent bekommt alle offenen Threads und entscheidet pro Thread: behoben, oder nicht behoben mit Begründung. Seine Antworten liefert er als JSON zurück. |
| `human` | Setzt `needs-human` (auch am Issue) und kommentiert, dass das Gate rot ist. |
| `reply` | Der Supervisor antwortet auf jedem Thread. Behobene Threads markiert er zusätzlich als erledigt (resolve), die übrigen bleiben offen. |
| `next` | Der Push ergibt einen neuen Head, deshalb läuft das Review im nächsten Tick neu. |

## review

Der Agent liest den PR, ohne etwas zu ändern. Das Ergebnis sind Kommentare am PR, keine eigene Fix-Runde.

```mermaid
flowchart TB
    start(("Job startet"))

    subgraph container["Im Container"]
        reviewer{{"Reviewer-Agent"}}
        reviewer --> verdict{"Brauchbares Urteil?"}
        verdict -. nein .-> again{"Zweiter Versuch?"}
        again -. ja .-> reviewer
    end
    start --> reviewer

    again -. nein .-> noVerdict
    noVerdict("needs-human setzen")

    verdict -. ja .-> pass{"Urteil pass?"}
    pass -. ja .-> green
    green("Review grün")
    pass -. nein .-> red
    red("Review rot")
```

| Knoten | Bedingungen |
|---|---|
| `again` | Es ist erst ein Versuch gelaufen, erlaubt sind zwei. |

| Knoten | Wirkung |
|---|---|
| `reviewer` | Der Agent liest den PR nur und liefert ein JSON-Urteil mit Funden. |
| `noVerdict` | Setzt den Status `agent-review: error` und `needs-human` und kommentiert, dass zweimal kein Urteil kam. |
| `green` | Setzt den Status `agent-review: success` und postet das Review `green` mit Zusammenfassung. |
| `red` | Setzt den Status `agent-review: failure`, legt die Funde als Review-Threads an Datei und Zeile an und postet die Zusammenfassung. |

Hinweise:
- Der Status `agent-review` am Head ist das maschinenlesbare Zeichen: Die Frage "Braucht der PR noch einen Agent-Review?" ist `ja`, solange er auf dem Head fehlt. Das gilt für alle PRs, jeder neue Head wird neu reviewt.
- Ein Review ohne Ergebnis fängt der Job selbst ab (zwei Versuche, dann `needs-human`). Dafür gibt es im PR-Flow keine eigene Frage.
- Im selben Container läuft nach einem Review mit offenen Kommentaren gleich `fix-comments`, wenn der Tick es als Nächstes starten würde und noch Runden übrig sind (Verkettung, ein Implementierungsdetail).

## pr-describe

Der `pr`-Skill schreibt den PR-Text für den Menschen, der entscheidet, ob gemerged wird. Läuft nur bei Haupt-PRs, nachdem Pipeline und Review grün sind.

```mermaid
flowchart TB
    start(("Job startet"))

    subgraph container["Im Container"]
        describer{{"Describer-Agent"}}
    end
    start --> describer

    describer --> written{"PR-Text geschrieben?"}
    written -. nein .-> failed("Fehler: kein PR-Text")
    written -. ja .-> body("PR-Text setzen")
    body --> recommendation("Empfehlung vermerken")
```

| Knoten | Wirkung |
|---|---|
| `describer` | Claude Code schreibt mit dem `pr`-Skill des Projekts den PR-Text aus Diff, Commits, Liefergegenständen und den Checks. |
| `failed` | Der Job schlägt fehl und kommentiert die Ausgabe. |
| `body` | Setzt den neuen PR-Text. Die Kopfzeile `Closes #n` bzw. `Epic #n` und der Provenance-Block bleiben erhalten. |
| `recommendation` | Vermerkt die Empfehlung des Skills (zum Beispiel merge) im Ergebnis des Jobs. |

Der Text hat keinen Einfluss auf die Entscheidung des Ticks, er liefert nur Lesestoff. Im selben Container läuft danach, wenn der PR noch kein Live-Review hat, gleich `live-review` (Verkettung, ein Implementierungsdetail).

## live-review

Der unabhängige Verifier fährt die App im Browser durch und beurteilt, ob der PR hält, was das Ticket verspricht.

```mermaid
flowchart TB
    start(("Job startet"))

    subgraph container["Im Container"]
        verifier{{"Verifier-Agent"}}
    end
    start --> verifier

    verifier --> verdict{"Brauchbares Urteil?"}
    verdict -. ja .-> evidence
    verdict -. nein .-> noVerdict
    noVerdict("Kommentar: kein Urteil")
    evidence("Screenshots hochladen")
    evidence --> comment("Kommentar am PR")
    comment --> body("PR-Body ergänzen")
    body --> passed
    noVerdict --> passed

    passed{"PASS oder PASS+NOTES?"}
    passed -. ja .-> ok("Status live-verification: success")
    passed -. nein .-> fail("Status failure")
```

| Knoten | Wirkung |
|---|---|
| `verifier` | Claude Code fährt die App mit Playwright und dem `verify`-Skill des Projekts durch. |
| `noVerdict` | Kommentiert, dass der Verifier kein Urteil gab, mit seiner Ausgabe. |
| `evidence` | Lädt die Screenshots in das Evidence-Repo hoch. |
| `comment` | Kommentar mit Urteil, Tabelle der Schritte, Abdeckung und Screenshots. |
| `body` | Fügt dem PR-Body einen Abschnitt mit der Live-Verifikation hinzu. |
| `fail` | Setzt den Status `live-verification: failure` mit Begründung. Das ist ein roter Check. |

Hinweise:
- Ein Live-Review ohne Ergebnis oder ohne PASS setzt nur den roten Check (`live-verification: failure`). Den Rest bis `needs-human` übernimmt `pipeline-error-fix`.
- `pr-describe` und `live-review` sind zwei Jobs. Die Beschreibung kommt vor dem Live-Review, so dass der Mensch beim Merge-Entscheid beides sieht. Wegen der Verkettung (`CHAINS`) laufen sie im selben Container nacheinander.

## Aktionen

Kein Container, nur GitHub-Aufrufe des Supervisors. Alle laufen immer, egal ob ein Slot frei ist.

| Aktion | Gestartet von | Was passiert genau |
|---|---|---|
| Workflow-Chart-Update-PR | Hauptdiagramm | Bild des Workflows (`FLOWS.md`, `FLOWS.html`, `mermaid.min.js`) auf eigenem Branch vorschlagen. Der Flows-PR bekommt den Status `live-verification: success` ("nicht anwendbar"). |
| Abgestürzter Agent bereinigen | Aufräumen | Hat das Issue keinen offenen PR: Branch löschen. `agent:running` weg, `ready` setzen, Kommentar. |
| Vertrag verletzt ablehnen | Aufräumen | `ready` weg, `needs-human` setzen, Kommentar mit der Begründung und dem Format. Danach muss ein Mensch es korrigieren, `needs-human` entfernen und `ready` setzen. |
| Epic ohne gültigen Branch-Namen | Aufräumen | `needs-human` am Epic, Kommentar weshalb. |
| Issue schließen | Aufräumen | Labels `running` und `ready` entfernen, Issue schließen mit Kommentar. Bei einem Epic-PR zusätzlich Marker `merged = true`. |
| Branch aktualisieren (`update-branch`) | PR bearbeiten | GitHub-API "update branch" mit dem Head-Stand. Scheitert sie an einem Konflikt, wird der PR im nächsten Tick `dirty` und geht an `resolve`. |
| Branch verwerfen (`discard`) | PR bearbeiten | PR schließen mit Kommentar, Branch löschen. Am Issue: `restarts` + 1, `running` und `needs-human` entfernen, `ready` setzen. |
| `needs-human` setzen | PR bearbeiten | Label am PR und am Issue (bei einem Epic-PR am Epic-Issue), Kommentar mit Begründung. |
| Sub-PR mergen (`merge-sub-pr`) | PR bearbeiten | Squash-Merge in den Epic, **nur wenn der Head noch der geprüfte ist** (`sha` als Guard). Ein neuer Head oder ein Konflikt: der nächste Tick entscheidet neu. |
| Als `ready-for-merge` markieren | PR bearbeiten | Label am PR, damit ein Mensch merged. Der Head wird im Marker gemerkt (`ready_sha`), ein Kommentar nennt ihn. |
| `ready-for-merge` entfernen | Aufräumen | Hat sich der Head seit dem Markieren geändert, gilt das Label nicht mehr: Es wird entfernt. |
