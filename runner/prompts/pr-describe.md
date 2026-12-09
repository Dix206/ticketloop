Write the pull request description for {subject} of {repo}: `{branch}` at `{sha}`, pull request #{pr} into `{base}`. A human reads only this description to decide whether the branch can be merged without risk.

## Steps

1. {skill}
2. Read the change in this checkout: `git diff origin/{base}...HEAD` and `git log origin/{base}..HEAD`. The code, not the commit titles, is what you describe.
3. Write the description with the skill's template, in the template's language, as Markdown to `{body_file}`. The supervisor puts the issue link in front of it.

Done when `{body_file}` holds every section of the template and your answer block carries the template's recommendation.

## Rules

- Evidence is what really exists: the CI result below and the tests visible in the diff. Where proof is missing, say so.
- The live verification (a real user path in the running app) runs after this description and posts its verdict as a PR comment: name it in the evidence section as still to come.
- Judge the merge danger on the diff itself: migrations, data changes, public API, auth, consent and removed behaviour are one-way doors.
- The repository stays as it is; the description goes into `{body_file}` only.

## What this work had to deliver{deliverables_note}

{deliverables}
{diagnosis}
## CI result on this head (check → conclusion)

{checks}

## Answer

End your answer with one fenced JSON block:

```json
{{"verdict": "done", "recommendation": "ok"}}
```

`recommendation` is `ok` (low-risk to merge), `check` (check before merging) or `block` (do not merge), matching the recommendation in the file.
