Conclude the merge of `origin/{base}` into `{branch}` ({subject}). The supervisor started it in this directory; these files conflict:

{conflicts}
{skill}
## Steps

1. Read the commits on both sides (`git log --oneline HEAD...origin/{base}`) for each side's intent.
2. Resolve every conflict hunk so that **both intents survive**: what `{base}` changed and what this branch changed.
3. `git add` the files and conclude the merge with `git commit --no-edit`.
4. Run lint and typecheck of the apps you touched, with the commands `AGENTS.md` and the app guides name.

Done when no conflict marker is left, the merge is committed, `git log --oneline origin/{base} ^HEAD` prints nothing, and lint and typecheck are green.

## Rules

- This one merge is the whole task: the supervisor verifies it and pushes.
