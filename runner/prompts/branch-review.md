Run the refactoring pass at the end of {subject}: the diff of `{branch}` (checked out here) against `origin/{base}`, before it goes to a human.

## Steps

1. {skill}
2. Review the diff against `origin/{base}` the way the skill says, and fix every in-scope finding directly in the code.

Done when every in-scope finding of the diff is fixed. The supervisor commits your changes as one `refactor({slug}): branch-review` commit, and the gate checks them.

## Rules

- The pass keeps behaviour and dependencies as they are, and it stays inside this branch's diff against `origin/{base}`.
- An architectural finding stays out of the pass: no fix, no note, no issue, no plan file.
- {workflow_rule}
