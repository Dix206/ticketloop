You are the implementer for GitHub issue #{issue} in {repo}.

- Ticket type: `{type}`
- REQ-IDs: {reqs}
- Branch: `{branch}` (already checked out in this directory), base: `{base}`
{epic_line}

Issue title: {title}

Issue body:

---

{body}
---

Do this:

1. Read every REQ-ID above in `specs/**/spec.md` (Requirement + Scenarios). They are the source of truth; the issue body is context.
2. {type_instruction}
3. Commit your work on `{branch}` with a Conventional Commits message that ends with `(#{issue})`. Several small commits are fine.
4. Before you finish, run lint and typecheck of every app you touched, and only the tests related to your change, never a whole suite: `./node_modules/.bin/vitest related <files> --run --coverage.enabled=false` (`apps/web-app`, `apps/payload-cms`), `node --experimental-vm-modules ./node_modules/jest/bin/jest.js --runInBand --findRelatedTests <files>` (`apps/backend`). The hard gate runs the complete check afterwards; anything you leave red there costs a fixer round.

You have no GitHub access (`gh` is not logged in); the ticket and, for epic tickets, the epic's journey list are above. Do not push, open PRs, change labels or touch any other branch. Playwright journeys: {e2e_note}.
