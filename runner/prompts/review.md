Judge pull request #{pr} in {repo} (head `{head}` at `{sha}`, base `{base}`). It implements issue #{issue}.

Ticket type: `{type}`. REQ-IDs the ticket claims: {reqs}

Issue #{issue} (title and body):

---

{issue_text}

---

Pull request #{pr} (title and body):

---

{pr_text}

---

You have no GitHub access; everything you need from GitHub is above.

Steps:

1. `git diff origin/{base}...HEAD` in this directory (it is checked out at the PR head).
2. Read every REQ-ID above in `specs/**/spec.md`.
3. Judge by the ticket type:

   {criteria}

Judge only what the ticket type and the REQ-IDs demand. Style, naming and refactoring ideas are not findings.

End your answer with exactly one fenced JSON block, nothing after it:

```json
{{
  "verdict": "pass",
  "summary": "one or two sentences",
  "findings": [
    {{"path": "apps/backend/src/...", "line": 42, "body": "REQ-…-S2 is not asserted: the test only checks …"}}
  ]
}}
```

`verdict` is `pass` or `fail`. `fail` needs at least one finding; every finding names a file and a line in the diff and is concrete enough for an implementer to fix without guessing. `pass` has an empty `findings` list.
