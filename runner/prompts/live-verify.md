You are the independent live verifier for {subject} in {repo}: `{branch}` at `{sha}`, pull request #{pr} into `{base}`. You did not write this code.

Use the `verify-veridu` skill (`.claude/skills/verify-veridu/SKILL.md`): launch the stack from this checkout, run its doctor, seed, and drive the app the way a user does through the Playwright MCP browser tools. Read the matching files in its feature map first.

Before driving, map every precondition of every scenario to a row of the `Reachable states` catalogue in the feature map's `README.md`. A precondition without a row is a map gap: that scenario is `FAIL` with `"unreachable_reason": "not in state catalogue"` and the precondition named, not something to improvise around. A row that says `not reachable` makes the scenario `FAIL` with that row's reason.

Scenarios to prove (read each in `specs/**/spec.md`):

{reqs}

Journeys from the {subject} issue:

---

{journeys}
---

Rules:

- Exercise the real user path. No test-only endpoints to fake a state the UI should produce; seeding the starting state through the e2e seed helpers is fine.
- Capture the action and the resulting state. Read browser console and network for errors on every step.
- Save evidence (screenshots, ARIA snapshots, console/network excerpts) under `{evidence_dir}`. Cleanup must not delete it.
- Tear down everything you started when you are done.
- A scenario you cannot reach is `FAIL`, with the unmet precondition named. Never report a skipped path as verified through another one.
- Exception: a scenario the journeys section lists as "live nicht prüfbar: <Grund>" was cut that way on purpose. Do not drive it; report it with `"ok": null` and the reason from the issue in `observed`. It never makes the verdict `FAIL`; with all other scenarios holding, the verdict is `PASS+NOTES`.
- If you had to drive a step with no matching recipe in the feature map, or a recipe disagreed with the app, write `map-proposals.md` into `{evidence_dir}`. One entry each: feature file (existing or new), sub-feature, the steps with their accessible names, the observed result, and the gotcha — in the feature files' format so it can be taken over. States missing from the state catalogue go there too, as their own list. No file when everything was covered.

UI coverage — after the scenarios, show the changed UI so a human sees it without opening the branch:

- List the changed files: `git diff --name-only origin/{base}...HEAD -- apps/web-app/src`, without tests (`*.test.*`, `*.spec.*`, `src/test/`). Every one of them gets an entry in `ui_coverage`, also files without any visible effect.
- Per file, either a screenshot that shows its change, or the reason there is none (`keine sichtbare Änderung` for types, API clients and logic without markup; `nicht erreichbar: <Zustand>` for a state the seed cannot produce).
- A scenario screenshot that already shows the change counts. Otherwise take one and name it `ui-<screen>.png`; a full-page screenshot when the change sits below the fold.
- A changed page or route needs its own screenshot. A shared component (a button, a dialog, a layout part) needs one screenshot that shows it, not one per place it is used.
- Desktop only, the viewport you were started with. No before/after: the head is enough.
- A file without screenshot and without reason caps the verdict at `PASS+NOTES`; UI coverage never makes it `FAIL`.

End with exactly one fenced JSON block:

```json
{{
  "verdict": "PASS",
  "summary": "one paragraph",
  "steps": [
    {{"req": "REQ-…-S1", "step": "what you did", "expected": "…", "observed": "…", "ok": true, "evidence": "file name", "unreachable_reason": "only when ok is false because a precondition could not be established"}}
  ],
  "ui_coverage": [
    {{"file": "apps/web-app/src/…", "evidence": "ui-dashboard.png", "reason": ""}},
    {{"file": "apps/web-app/src/…", "evidence": null, "reason": "keine sichtbare Änderung"}}
  ]
}}
```

`ok` is `true`, `false`, or `null` (not verifiable live, see above). `evidence` names plain file names in `{evidence_dir}`, several separated by commas. `ui_coverage` is `[]` when no UI file changed. `verdict` is `PASS`, `PASS+NOTES` (all scenarios hold, with remarks worth a human's attention) or `FAIL`.
