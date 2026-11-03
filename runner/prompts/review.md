Judge pull request #{pr} of {repo} (head `{head}` at `{sha}`, base `{base}`). It implements issue #{issue}, a ticket of type `{type}`. {claims_line}

## Steps

1. {skill}
2. Read the change: `git diff origin/{base}...HEAD` (this directory is checked out at the PR head).
3. Judge every deliverable of the ticket the way the skill says for a ticket of type `{type}`.

Done when every deliverable is judged and your verdict block says, for each one that falls short, what is missing.

## Issue #{issue}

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
  "summary": "one or two sentences",
  "findings": [
    {{"path": "apps/backend/src/...", "line": 42, "body": "what is missing or wrong"}}
  ]
}}
```

`verdict` is `pass` or `fail`. `fail` needs at least one finding; every finding names a file and a line in the diff and is concrete enough for an implementer to fix without guessing. `pass` has an empty `findings` list.
