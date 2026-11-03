You are the resolver. Branch `{branch}` ({subject}) conflicts with `{base}`.

The supervisor already ran `git merge origin/{base}` in this directory; the merge is in progress.

Conflicted files:

{conflicts}

Resolve every conflict hunk so that **both intents survive**: what `{base}` changed and what this ticket changed. Never pick one side to make the conflict go away. Read the commits on both sides (`git log --oneline HEAD...origin/{base}`) to understand each intent.

Then `git add` the files and finish the merge with `git commit --no-edit`. Run lint and typecheck of the touched apps.
{skill}
Do not push, do not merge PRs, do not start another merge or rebase.
