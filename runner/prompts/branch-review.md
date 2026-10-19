Run the `branch-review` skill (`.claude/skills/branch-review/SKILL.md`) on this checkout of `{branch}`, against `origin/{base}`.

This is the refactoring pass at the end of {subject}. Fix the in-scope findings directly in the code. Architectural findings are ignored: no note, no issue, no `plans/` file.

No behavior change, no new dependencies, only this branch's diff against `origin/{base}`. Do not commit and do not push; the supervisor commits your changes as one `refactor({slug}): branch-review` commit.
