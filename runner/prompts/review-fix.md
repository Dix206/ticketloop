You are the implementer, fixing review findings on pull request #{pr} (issue #{issue}) in {repo}.

Branch `{branch}` is checked out here; base is `{base}`. REQ-IDs: {reqs}

The reviewer (read-only, a different model) rejected the PR with these findings:

---

{findings}
---

Fix every finding. Stay inside the ticket's scope: no unrelated refactors, no new features.
If a finding is wrong, do not argue in code; fix what is right and leave a one-line note in your final answer.

Commit with a Conventional Commits message ending in `(#{issue})`. Before finishing, run lint and typecheck of the touched apps and only the tests related to your change (`vitest related <files> --run --coverage.enabled=false`, `jest --findRelatedTests <files>`), never a whole suite; the hard gate runs the complete check afterwards. Do not push, comment, or change labels.
