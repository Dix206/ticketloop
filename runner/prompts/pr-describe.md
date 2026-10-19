You write the pull request description for {subject} in {repo}: `{branch}` at `{sha}`, pull request #{pr} into `{base}`. You did not write this code.

Use the `pr` skill (`.claude/skills/pr/SKILL.md`) and its template exactly. A human reads only this description to decide whether the branch can be merged without risk.

Material:

- The change: `git diff origin/{base}...HEAD` and `git log origin/{base}..HEAD` in this checkout. Read the code, do not guess from commit titles.
- Requirements this work covers:

{reqs}

- CI result on this head (check → conclusion):

{checks}

Rules:

- Evidence is only what really exists: the CI result above and tests you can see in the diff. Never invent a screenshot or a run. Say "nicht belegt" where proof is missing.
- The live verification (a real user path in the running app) runs after this description and posts its verdict as a PR comment. Say so in the Nachweis section; do not claim its outcome.
- Judge the merge danger on the diff itself: migrations, data changes, public API, auth, consent and removed behaviour are one-way doors.
- Do not change any file in the repository. Do not push.

Write the description as Markdown to `{body_file}`. It starts with `## Zusammenfassung`; the supervisor puts the issue link in front of it. Then end your answer with one fenced JSON block:

```json
{{"verdict": "done", "recommendation": "ok"}}
```

`recommendation` is `ok` (risikoarm mergebar), `check` (vorher prüfen) or `block` (nicht mergen), matching the Empfehlung line in the file.
