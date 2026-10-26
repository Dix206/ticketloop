# Aufräumen

Läuft zu Beginn jedes Ticks, **ohne Slot**, und beendet den Tick nie. Jeder Punkt gilt für jedes passende Item, nicht nur für das erste. Die Bedingungen für "bereit für den Agent" in den Fragen des Ticks setzen voraus, dass dieser Flow schon gelaufen ist.

```mermaid
flowchart LR
    crashed{"Issue mit Label agent:running, aber ohne laufenden Job?"}
    recover("Branch verwerfen, Issue wieder ready")
    crashed -. ja .-> recover
    crashed -. nein .-> contractInvalid
    recover --> contractInvalid

    contractInvalid{"Ready-Issue mit verletztem Vertrag?"}
    reject("Issue ablehnen: Label und Kommentar mit Begründung")
    contractInvalid -. ja .-> reject
    contractInvalid -. nein .-> epicNameInvalid
    reject --> epicNameInvalid

    epicNameInvalid{"Epic ohne gültigen Branch-Namen?"}
    epicHuman("needs-human setzen + Kommentar weshalb")
    epicNameInvalid -. ja .-> epicHuman
    epicNameInvalid -. nein .-> mergedIssue
    epicHuman --> mergedIssue

    mergedIssue{"Offenes Issue, dessen Task-PR oder Epic-PR gemerged wurde?"}
    closeIssue("Issue schließen")
    mergedIssue -. ja .-> closeIssue
    mergedIssue -. nein .-> readyStale
    closeIssue --> readyStale

    readyStale{"PR mit ready-for-merge, dessen Head sich seitdem geändert hat?"}
    unmarkReady("ready-for-merge entfernen")
    readyStale -. ja .-> unmarkReady
    readyStale -. nein .-> flowsForeign
    unmarkReady --> flowsForeign

    flowsForeign{"Flows-PR, der mehr als die Bilddateien ändert?"}
    flowsHuman("needs-human setzen + Kommentar weshalb")
    flowsForeign -. ja .-> flowsHuman
    flowsForeign -. nein .-> flowsUnmarked
    flowsHuman --> flowsUnmarked

    flowsUnmarked{"Flows-PR, der nur Bilddateien ändert und noch keinen Status live-verification hat?"}
    markFlowsPr("Status live-verification: success (nicht anwendbar)")
    flowsUnmarked -. ja .-> markFlowsPr
    flowsUnmarked -. nein .-> ende
    markFlowsPr --> ende
    ende(("weiter mit dem Tick"))
```

## Bedingungen der Fragen

| Knoten | Bedingungen |
|---|---|
| `crashed` | Das Issue hat das Label `agent:running`, aber es läuft kein Job darauf (der Lauf ist abgestürzt: Absturz, OOM, Neustart). Die Aktion verwirft den Branch des Tickets, wenn es keinen offenen PR dazu gibt, nimmt `agent:running` weg, setzt `agent:ready` und kommentiert. |
| `contractInvalid` | Das Issue hat `agent:ready`, aber sein Text verletzt den Vertrag des Projekts (Abschnitt `## Agent` mit `type`, je nach Strategie `reqs` bzw. Akzeptanzkriterien). Die Aktion nimmt `agent:ready` weg, setzt `needs-human` und kommentiert Begründung und Format. Ein Mensch korrigiert, entfernt `needs-human` und setzt `agent:ready`. |
| `epicNameInvalid` | Ein Epic (Issue mit Subissues oder mit `- epic:` im Text), der keinen gültigen Branch-Namen `- epic: epic/<slug>` hat und noch nicht `needs-human` ist. |
| `mergedIssue` | Ein offenes Issue, dessen Task-PR kürzlich gemerged wurde und zu dem kein PR mehr offen ist, oder ein Epic, dessen Epic-PR gemerged wurde. Die Aktion nimmt `agent:running` und `agent:ready` weg und schließt das Issue mit Kommentar. |
| `readyStale` | Ein offener PR hat das Label `ready-for-merge`, aber sein Head ist ein anderer als der, bei dem es gesetzt wurde (Marker `ready_sha`). Das Label gilt dann nicht mehr. |
| `flowsForeign` | Der PR vom Branch `ticketloop/flows` nach develop ändert mehr als `FLOWS.md`, `FLOWS.html` und `mermaid.min.js`, und ist noch nicht `needs-human`. Der Supervisor schlägt nur diese Dateien vor, andere Änderungen sind von jemand anderem. |
| `flowsUnmarked` | Der Flows-PR ändert nur die Bilddateien, ist nicht `needs-human` und hat auf dem Head noch keinen Status `live-verification: success`. Das Setzen verhindert, dass eine geforderte Live-Verifikation einen PR blockiert, der nur das Bild ändert. |

## Wirkung der Aktionen und Jobs

| Knoten | Wirkung |
|---|---|
| `recover` | Löscht den Branch des Tickets (wenn kein PR offen ist), nimmt `agent:running` weg, setzt `agent:ready` und kommentiert. |
| `reject` | Nimmt `agent:ready` weg, setzt `needs-human` und kommentiert Begründung und Format des Vertrags. Ein Mensch korrigiert das Issue, entfernt `needs-human` und setzt `agent:ready`. |
| `epicHuman` | Setzt `needs-human` am Epic und kommentiert, dass der Branch-Name `- epic: epic/<slug>` fehlt oder ungültig ist. |
| `closeIssue` | Entfernt `agent:running` und `agent:ready`, kommentiert und schließt das Issue. Bei einem Epic merkt es sich `merged` im Marker. |
| `unmarkReady` | Entfernt `ready-for-merge` und vergisst den gemerkten Head (`ready_sha`). |
| `flowsHuman` | Setzt `needs-human` am Flows-PR und kommentiert, dass er mehr als die Bilddateien ändert. |
| `markFlowsPr` | Setzt auf dem Head des Flows-PRs den Status `live-verification: success` mit dem Hinweis "nicht anwendbar". |
