# PR bearbeiten

Gilt für jeden offenen PR, den der Tick fragt (siehe Tick). Es gibt drei Arten: einen **Sub-PR** (Aufgabe eines Epics, geht in den Epic-Branch) sowie zwei **Haupt-PRs**, die in den Integration-Branch gehen, den **Standalone-PR** (Aufgabe ohne Epic) und den **Epic-PR** (alle Subissues eines Epics zusammen). Bis zum Review ist alles gleich, danach trennt sich der Sub-PR von den Haupt-PRs.

Ein Job beendet den Weg des PRs, ebenso jede Aktion. "Nichts zu tun" heißt: Für diesen PR passiert in diesem Tick nichts, der Tick prüft den nächsten. `needs-human setzen` steht mehrfach im Bild, der Grund hängt an der Frage davor (siehe Tabelle).

```mermaid
flowchart LR
    idle(("nichts zu tun"))
    conflict{"Merge-Konflikt zum Integrations Branch?"}
    resolverLeft{"Resolver-Versuche übrig?"}
    resolve("Konflikt lösen: Job resolve")
    conflict -. ja .-> resolverLeft
    resolverLeft -. ja .-> resolve
    restartsLeft{"Neustarts übrig?"}
    resolverLeft -. nein .-> restartsLeft
    discard("Branch verwerfen, Issue wieder ready")
    discard --> idle
    restartsLeft -. ja .-> discard
    human("needs-human setzen + Kommentar weshalb")
    human --> idle
    restartsLeft -. nein .-> human
    conflict -. nein .-> behind

    behind{"Hinter dem Integration-Branch?"}
    updateBranch("Branch aktualisieren")
    updateBranch --> idle
    behind -. ja .-> updateBranch
    behind -. nein .-> isPipelineRunning

    isPipelineRunning{"Läuft die Pipeline noch?"}
    isPipelineRunning -. ja .-> idle
    isPipelineRunning -. nein .-> pipelineError

    pipelineError{"Hat die Pipeline/Actions Fehler?"}
    pipelineError -. ja .-> pipelineFixesSpent
    pipelineError -. nein .-> openComments
    pipelineFixesSpent{"Sind die Fix-Versuche eines roten Checks aufgebraucht?"}
    pipelineErrorFix("Pipeline-Fehler fixen: Job pipeline-error-fix")
    pipelineFixesSpent -. nein .-> pipelineErrorFix
    pipelineFixesSpent -. ja .-> human

    openComments{"Gibt es am PR noch offene (unresolved) Review-Threads?"}
    openComments -. ja .-> commentRoundsLeft
    openComments -. nein .-> noReview
    commentRoundsLeft{"Kommentar-Runden übrig?"}
    fixComments("Offene Threads fixen und als erledigt markieren: Job fix-comments")
    commentRoundsLeft -. ja .-> fixComments
    commentRoundsLeft -. nein .-> human

    noReview{"Braucht der PR noch einen Agent-Review?"}
    review("Review, Funde als Kommentare am PR: Job review")
    noReview -. ja .-> review
    noReview -. nein .-> isSubPr

    isSubPr{"Geht der PR in einen Epic-Branch? (Sub-PR)"}
    isSubPr -. ja .-> subMergeable
    isSubPr -. nein .-> undescribed

    subMergeable{"Soll der Supervisor mergen und ist der PR mergebar?"}
    mergeSub("Sub-PR in den Epic mergen")
    mergeSub --> idle
    subMergeable -. ja .-> mergeSub
    subMergeable -. nein .-> idle

    undescribed{"Fehlt die PR-Beschreibung?"}
    prDescribe("Beschreibung schreiben: Job pr-describe")
    undescribed -. ja .-> prDescribe
    undescribed -. nein .-> hasLiveReview

    hasLiveReview{"Ist auf dem Head schon ein Live-Review gelaufen?"}
    startLiveReview("Live Review, kommentiert den PR selbst: Job live-review")
    hasLiveReview -. nein .-> startLiveReview
    markAsReady4Merge("markiere pr als ready-for-merge")
    markAsReady4Merge --> idle
    hasLiveReview -. ja .-> markAsReady4Merge
```

Ein Sub-PR ist nach dem Review fertig, der Supervisor mergt ihn (Live-Review gibt es dort nicht). Haupt-PRs (Standalone-PR und Epic-PR) werden **nie** vom Supervisor gemergt: Nach dem Live-Review stehen sie auf `ready-for-merge`, und ein Mensch entscheidet. Ein fehlgeschlagenes Live-Review erscheint als roter Check und wird vorher von der Pipeline-Frage abgefangen. Wird ein Epic-PR gemerged, schließt "Aufräumen" das Epic-Issue.

## Bedingungen der Fragen

Zähler am PR (im Marker): Resolver-Versuche (`resolver_attempts`), Neustarts (`restarts`), Fix-Versuche **pro Check** (`fix_attempts`), Kommentar-Runden (`comment_rounds`). Ein Review ohne Ergebnis fängt der Review-Job selbst ab (zweimal versuchen, dann `needs-human`), deshalb gibt es dafür keine Frage.

Der Grund für `needs-human setzen` (Knoten `human`) hängt an der Frage, von der der Weg kam: `restartsLeft` "Der Konflikt ist auch nach den Neustarts nicht lösbar", `pipelineFixesSpent` "Ein roter Check ist nach den erlaubten Fix-Versuchen noch rot", `commentRoundsLeft` "Die Review-Kommentare sind nach den erlaubten Runden nicht abgearbeitet".

| Knoten | Bedingungen |
|---|---|
| `conflict` | GitHub meldet den Merge-Stand des PRs als `dirty` (Konflikt mit der Basis). |
| `resolverLeft` | Am PR sind weniger Resolver-Versuche gespeichert als die Einstellung `limits.resolver_attempts` erlaubt. |
| `restartsLeft` | Sub-PR oder Standalone-PR zu einem Issue, und am PR sind weniger Neustarts gespeichert als `limits.restarts` erlaubt. Ein Epic-PR wird nie verworfen (er trägt die Arbeit aller Subissues), er geht an `needs-human`. |
| `behind` | Der PR geht in den Integration-Branch (Standalone-PR oder Epic-PR) und der Branch liegt hinter ihm (die Regeln des Projekts verlangen den aktuellen Stand). Die Aktion aktualisiert den Branch über GitHub. Beim Epic-PR (geschützter Branch) merged der Supervisor den Integration-Branch selbst in den Epic-Branch. Ein Konflikt dabei zeigt sich im nächsten Tick als `conflict`. |
| `isPipelineRunning` | Mindestens ein Check des Heads läuft (`pending`). Bei einem PR in den Integration-Branch zählt auch "noch kein Check gemeldet" als laufend. Bei einem Sub-PR nicht (dort gibt es Projekte ohne Checks). Der Status `live-verification` zählt nicht mit. |
| `pipelineError` | Mindestens ein Check ist rot (`failure`, `cancelled`, `timed_out`, `action_required`, `error`, `startup_failure`), oder das Live-Review des Heads ist fehlgeschlagen (Status `live-verification` ist `failure` oder `error`). Ein fehlgeschlagenes Live-Review ist damit ein roter Check namens `live-verification`. |
| `pipelineFixesSpent` | Mindestens ein roter Check hatte schon so viele Fix-Versuche, wie `limits.check_fix_attempts` erlaubt. Der Zähler läuft pro Check, die Fix-Versuche werden im Marker unter dem Namen des Checks gezählt. |
| `openComments` | Am PR gibt es offene (unresolved) Review-Threads, oder das Agent-Review des Heads ist rot (`agent-review: failure`), dessen Funde dann im Text des Reviews stehen, weil GitHub sie nicht als Threads annehmen konnte. |
| `commentRoundsLeft` | Am PR sind weniger Kommentar-Runden gespeichert als `limits.comment_rounds` erlaubt. |
| `noReview` | Auf dem Head gibt es noch keinen Status `agent-review` (weder `success` noch `failure`). Das gilt für **alle** PRs: Das Urteil gehört dem Head, jeder neue Head wird neu reviewt, auch nach Pipeline-Fixes, Kommentar-Fixes, Branch-Updates und gelösten Konflikten. |
| `isSubPr` | Der PR geht in einen Epic-Branch (`epic/…`). |
| `subMergeable` | Nur bei `merge.sub_pr: supervisor`: Das Review des Heads ist grün (`agent-review: success`) und GitHub meldet den PR als mergebar (`clean`, `unstable`, `has_hooks` oder `behind`). Bei `auto-merge` merged GitHub selbst. |
| `undescribed` | Nur bei Haupt-PRs. Pipeline grün und Review bestanden (die Fragen davor), und der PR-Text wurde noch nicht vom `pr`-Skill geschrieben (einmal pro PR, nicht pro Head). Die Kopfzeile `Closes #n` bzw. `Epic #n` und der Provenance-Block bleiben im neuen Text erhalten. |
| `hasLiveReview` | Auf dem Head gibt es den Status `live-verification: success`. Ein fehlgeschlagenes Live-Review ist ein roter Check und wurde schon bei `pipelineError` abgefangen. Das Label `ready-for-merge` setzt die Aktion nur, wenn es noch fehlt (sonst passiert nichts), und merkt sich den Head (`ready_sha`). |

## Wirkung der Aktionen und Jobs

| Knoten | Wirkung |
|---|---|
| `discard` | Schließt den PR mit Kommentar, löscht seinen Branch, erhöht `restarts` am Issue, nimmt `agent:running` und `needs-human` weg und setzt `agent:ready`: Das Ticket beginnt neu von der Basis. |
| `human` | Setzt `needs-human` am PR und an dem, wozu er gehört (Issue, beim Epic-PR das Epic), und kommentiert den Grund. Der Grund hängt an der Frage davor. |
| `resolve` | Startet `resolve`: Die Basis wird in den Head gemergt, der Resolver löst die Konflikte, das Hard Gate prüft, dann der Push (beim Epic-Branch über den geschützten Weg). Der Zähler steigt vor dem Lauf. Scheitert ein Versuch, kommentiert der Job nur, der nächste Tick fragt erneut. |
| `updateBranch` | Bringt den Branch auf den Stand des Integration-Branches: Task-Branches über die GitHub-API, der geschützte Epic-Branch durch einen Merge des Supervisors. Ein Konflikt zeigt sich im nächsten Tick als Merge-Konflikt. |
| `pipelineErrorFix` | Startet `pipeline-error-fix`: erhöht für jeden roten Check `fix_attempts`, sammelt Logs und Berichte (beim Live-Review den Bericht des Verifiers), der Fixer repariert, dann der Push. Danach entscheidet die CI neu. |
| `fixComments` | Startet `fix-comments`: erhöht `comment_rounds`, der Fixer arbeitet die offenen Threads ab, dann antwortet der Supervisor auf jedem Thread und löst die behobenen auf. |
| `review` | Startet `review`: setzt den Status `agent-review` (`pending`, dann `success` oder `failure`) und postet das Urteil als Review. Die Funde erscheinen als Threads an Datei und Zeile. |
| `mergeSub` | Squash-Merge des Sub-PRs in den Epic-Branch, nur wenn der Head noch der geprüfte ist. Ein neuer Head oder ein Konflikt: Der nächste Tick entscheidet neu. |
| `prDescribe` | Startet `pr-describe`: Der Agent schreibt den PR-Text, die Kopfzeile `Closes #n` bzw. `Epic #n` und der Provenance-Block bleiben. Im Marker steht danach `described`. |
| `startLiveReview` | Startet `live-review`: Der Verifier fährt die App durch, ein Kommentar zeigt Urteil, Schritte und Screenshots, der Status `live-verification` wird gesetzt. Ein Misserfolg ist ein roter Check. Der Zähler `live_attempts` läuft pro Head. |
| `markAsReady4Merge` | Setzt das Label `ready-for-merge`, merkt sich den Head (`ready_sha`) und kommentiert. Ist das Label für diesen Head schon gesetzt, passiert nichts. |
