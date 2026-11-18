Judge pull request #{pr} of {repo} (head `{head}` at `{sha}`, base `{base}`). {subject_line} {claims_line}

## Steps

1. {skill}
2. Read the change: `git diff origin/{base}...HEAD` (this directory is checked out at the PR head).
3. Take the deliverables one by one, in order. For each, derive the concrete cases it implies (inputs, error paths, boundaries, documentation or configuration it names) and check the diff against them; judge them the way the skill says. An adopted PR has no ticket, so its adopted-review rules apply.

Done when every deliverable is judged with its evidence and your verdict block carries a finding only for a deliverable that falls short of the skill's bar; when none does, the verdict is `pass`.

## Rules

- **The deliverables are the whole contract.** Judge exactly what they demand. What no deliverable demands is not part of this review: do not report it, however wrong it looks.
- **One review, every finding.** Report every finding you can establish now. Do not stop after the first few and do not keep one back for a later round; a finding that was visible in this diff and appears only in a later review is a review failure.
- **Every finding is anchored.** It names the deliverable it falls under in `criterion` (its identifier, or the criterion's text) and says in `body` which concrete case fails: the input and the wrong result. A finding without a deliverable is dropped by the supervisor.
- **Judge the code as it stands.** Judge this diff against the deliverables alone; nothing else counts.

## Issue

---

{issue_text}

---

## Pull request #{pr}

---

{pr_text}

---

## Verdict

End your answer with exactly one fenced JSON block, nothing after it:

```json
{{
  "verdict": "pass",
  "summary": "first line: which deliverables you covered; then the verdict in short, in the form the skill asks for",
  "findings": [
    {{"path": "apps/backend/src/...", "line": 42, "criterion": "the deliverable it falls under", "body": "what is missing or wrong: the input and the wrong result"}}
  ]
}}
```

`verdict` is `pass` or `fail`. `fail` needs at least one finding; every finding names a file, a line in the diff and its `criterion`, and is concrete enough for an implementer to fix without guessing. `pass` has an empty `findings` list.
