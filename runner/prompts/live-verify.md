Verify {subject} of {repo} live, as its independent verifier: `{branch}` at `{sha}`, pull request #{pr} into `{base}`.

## Steps

1. {skill}
2. Start the app from this checkout the way the skill says.
3. Prove every {unit} below by driving the app the way a user does, through the Playwright MCP browser tools: capture each action and the state it leads to.
4. Show the changed UI as the UI coverage section says.
5. Tear down everything you started.

Done when every {unit} has a step in your verdict with `ok` set, every file it names as evidence is in `{evidence_dir}`, and nothing you started is still running.

## Rules

- The real user path is the proof: reach every state the UI should produce through the UI.
- Every browser console error and failed request you see goes into `observed`.
- Evidence (screenshots, ARIA snapshots, console and network excerpts) goes under `{evidence_dir}`, where it outlives the cleanup.
- A {unit} whose precondition you cannot establish is `FAIL`, with the unmet precondition in `unreachable_reason`. A path you could not drive stays unverified, whatever another path showed.
- A {unit} the plan marks as not verifiable live (e.g. "live not verifiable: <reason>", in whatever language the plan is written) was cut on purpose: report it as it stands, without driving it, with `"ok": null` and the reason in `observed`. It never makes the verdict `FAIL`; with all others holding, the verdict is `PASS+NOTES`.
{defect_rule}- What the skill lacked (a recipe, a recipe that disagreed with the app, a starting state it cannot reach) goes into `{evidence_dir}/skill-proposals.md`, in the form the skill asks for; the supervisor posts that file on the pull request.

## UI coverage

{ui_coverage}

## What to prove

{deliverables_intro}

{deliverables}

{plan_intro}

---

{plan}
---

## Verdict

End your answer with exactly one fenced JSON block:

```json
{{
  "verdict": "PASS",
  "summary": "one paragraph",
  "steps": [
    {{"{step_key}": "{step_example}", "step": "what you did", "expected": "…", "observed": "…", "ok": true, "evidence": "file name", "unreachable_reason": "only when ok is false because a precondition could not be established"}}
  ],
  "ui_coverage": [
    {{"file": "<changed UI file>", "evidence": "ui-dashboard.png", "reason": ""}},
    {{"file": "<changed UI file>", "evidence": null, "reason": "no visible change"}}
  ]
}}
```

`ok` is `true`, `false`, or `null` (not verifiable live, see the rules). `evidence` names plain file names in `{evidence_dir}`, several separated by commas. `ui_coverage` is `[]` when no UI file changed. `verdict` is `PASS`, `PASS+NOTES` (everything holds, with remarks worth a human's attention) or `FAIL`.
