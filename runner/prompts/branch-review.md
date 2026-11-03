This is the refactoring pass at the end of {subject}: review the diff of this checkout of `{branch}` against `origin/{base}` and fix the in-scope findings directly in the code. Architectural findings are ignored: no note, no issue, no plan file.
{skill}
No behavior change, no new dependencies, only this branch's diff against `origin/{base}`. Do not commit and do not push; the supervisor commits your changes as one `refactor({slug}): branch-review` commit.

{workflow_rule}
