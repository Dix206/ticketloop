You are the implementer for GitHub issue #{issue} in {repo}.

- Ticket type: `{type}`
{claims_line}- Branch: `{branch}` (already checked out in this directory), base: `{base}`
{epic_line}

Issue title: {title}

Issue body:

---

{body}
---

Do this:

1. {read_step}
2. {type_instruction}
3. Commit your work on `{branch}` with a Conventional Commits message that ends with `(#{issue})`. Several small commits are fine.
4. Before you finish, run lint and typecheck of every app you touched, and only the tests related to your change, never a whole suite. The hard gate runs the complete check afterwards; anything you leave red there costs a fixer round.
{test_commands}{rules}
You have no GitHub access (`gh` is not logged in); the ticket{context_note} is above. Do not push, open PRs, change labels or touch any other branch.{e2e_note}
