# Tick

Was der Tick für ein Projekt tut, von oben nach unten. Das Diagramm ist die Spezifikation: Die Fragen, ihre Reihenfolge und wohin `ja` und `nein` führen, bestimmt dieses Bild. Was eine Frage genau prüft, steht in der Tabelle darunter und im Code (`ticketloop/rules.py`), ein Test hält beides zusammen.

Regeln der Maschine (`ticketloop/engine.py`):

- Eine Frage, die mehrere Items betrifft (offene PRs, Epics, Issues), gilt für **jedes** passende Item der Reihe nach, kleinste Nummer zuerst. Der Weg des Items endet an seiner Aktion oder seinem Job. Erst danach geht der Tick mit `nein` weiter.
- Eine Aktion ohne Slot (orange im Bild) läuft immer. Ein Job startet nur, wenn ein Slot frei ist; sonst zählt es wie "nichts zu tun". Mit einem Slot (Standard) endet der Tick mit dem ersten Job.
- Ein Unter-Workflow (Doppelrahmen) ist ein eigenes Diagramm. Endet er mit "nichts zu tun", geht der Tick mit der nächsten Frage weiter.

```mermaid
flowchart LR
    workflowChanges{"Gab es Changes am Workflow?"}
    updateWorkflowChart("Workflow-Chart-Update-PR in den Projekten erstellen")
    workflowChanges -. ja .-> updateWorkflowChart
    workflowChanges -. nein .-> cleanup
    updateWorkflowChart --> cleanup

    cleanup[["Aufräumen"]]
    cleanup --> openPR

    openPR{"Offener PR ohne needs-human und ohne aktiven Runner?"}
    workPR[["PR bearbeiten"]]
    openPR -. ja .-> workPR
    openPR -. nein .-> epicToFinish
    workPR -. nichts zu tun .-> epicToFinish

    epicToFinish{"Epic, dessen Subissues alle erledigt sind und zu dem es noch keinen PR gibt?"}
    finishEpic("Epic-PR erstellen und refactoren: Job epic-finish")
    epicToFinish -. ja .-> finishEpic
    epicToFinish -. nein .-> openSubissues

    openSubissues{"Offenes Subissue eines Epics, das ready for agent ist?"}
    implementSubissue("Subissue implementieren: Job implement-subissue")
    openSubissues -. ja .-> implementSubissue
    openSubissues -. nein .-> openMainIssue

    openMainIssue{"Offenes Issue ohne Parent und ohne Subissues, das ready for agent ist?"}
    implementMainIssue("Main Issue implementieren: Job implement-issue")
    openMainIssue -. ja .-> implementMainIssue
    openMainIssue -. nein .-> nothing
    nothing(("Nichts zu tun"))
```

Die Jobs übernehmen alles Weitere selbst:

- `epic-finish`: erstellt den Epic-PR und überarbeitet den Code. Hat er es zweimal ohne PR versucht, setzt er `needs-human`.
- `implement-subissue`: legt den Epic-Branch von develop an, falls er fehlt, implementiert vom Epic-Branch aus und öffnet den PR in den Epic. Ein Branch-Review gibt es hier nicht, das macht später der Epic-PR.
- `implement-issue`: implementiert von develop aus, macht danach Branch-Review und Refactoring und öffnet erst dann den PR in develop.

## Bedingungen der Fragen

"Bereit für den Agent" heißt in den beiden Issue-Fragen: Label `agent:ready`, Vertrag gültig (Aufräumen hat ihn geprüft), kein offener Blocker (keine offene "blocked by"-Abhängigkeit), kein offener PR zum Issue, kein `needs-human`, kein Job darauf, das Modell nicht pausiert (Rate-Limit) und der späteste Wiederholungszeitpunkt (`retry_after`) erreicht.

| Knoten | Bedingungen |
|---|---|
| `workflowChanges` | Das Bild des Workflows, das der Kern mit der Konfiguration des Projekts zeichnet, weicht von dem auf dem Integration-Branch ab, oder ein veralteter Vorschlag (Branch und PR) steht noch offen. |
| `openPR` | PR ist offen und gehört zu einem Issue (Task-Branch, Standalone-Branch oder Epic-Branch). Er hat kein Label `needs-human`, und für ihn läuft kein Job. Mehrere Treffer: der Reihe nach, kleinste PR-Nummer zuerst. |
| `epicToFinish` | Das Issue hat Subissues und **alle** sind geschlossen. Es gibt noch keinen PR vom Epic-Branch nach develop und noch keinen gemergten. Es hat einen gültigen Branch-Namen, ist nicht `needs-human`, hat keine offene "blocked by"-Abhängigkeit, und es läuft kein Job darauf. Mehrere Treffer: kleinste Nummer zuerst. |
| `openSubissues` | Bereit für den Agent, hat ein Parent-Issue (einen Epic), und dieser Epic hat einen gültigen Branch-Namen und ist nicht `needs-human`. Ob der Epic-Branch schon existiert, ist egal: Der Job legt ihn an. Mehrere Treffer: kleinste Nummer zuerst. |
| `openMainIssue` | Bereit für den Agent, hat weder Parent noch Subissues. Mehrere Treffer: kleinste Nummer zuerst. |

## Wirkung der Aktionen und Jobs

| Knoten | Wirkung |
|---|---|
| `updateWorkflowChart` | Schlägt das gezeichnete Workflow-Bild auf dem Branch `ticketloop/flows` vor (`FLOWS.md`, `FLOWS.html`, `mermaid.min.js`) und hält genau einen PR dafür offen, den ein Mensch merged. Ist das Bild auf dem Integration-Branch schon aktuell, werden PR und Branch wieder entfernt. |
| `finishEpic` | Startet `epic-finish`: Der Epic-PR wird erst nach dem Refactoring und dem Hard Gate geöffnet. Am Epic steigt `finish_attempts`; nach zwei Versuchen ohne PR bekommt es `needs-human`. |
| `implementSubissue` | Startet `implement-subissue`: nimmt `agent:ready` weg, setzt `agent:running` und kommentiert den Lauf. Der Branch kommt vom Epic-Branch (der bei Bedarf angelegt wird), das Ergebnis ist ein PR in den Epic. Scheitert der Lauf, bekommt das Issue `needs-human` und einen Postmortem-Kommentar; trifft er das Modell-Limit, geht es zurück in die Warteschlange (`agent:ready`, `retry_after`). |
| `implementMainIssue` | Startet `implement-issue`: wie beim Sub-Issue, aber der Branch kommt von develop. Der Branch wird vor dem PR refactored und geprüft, der PR geht in den Integration-Branch. |
