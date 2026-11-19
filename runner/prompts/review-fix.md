Work off the open review comments on pull request #{pr}{issue_line} of {repo}, on `{branch}` (checked out here, into `{base}`).{claims_line}
{skill}
## Steps

1. Take every comment below in turn: fix what is right, within the scope of the change. A comment that is wrong or out of scope gets an answer that says why, and no code.
2. {check_rule}
3. Commit with a Conventional Commits message{commit_suffix}.

Done when every comment is either fixed and committed or answered, and your answer block has one entry per thread id.

## Rules

- {workflow_rule}

## Comments

They come from the reviewer (read-only, another model) or from a human; a thread id names each of them.

---

{findings}
---

## Answer

End your answer with exactly one fenced JSON block, nothing after it, with one entry per thread id above:

```json
{{"threads": [{{"id": "<thread id>", "fixed": true, "note": "one line: what you changed"}}]}}
```

`fixed` is `true` when your commits address the comment, `false` when you left it alone (the note says why). The supervisor replies on every thread with your note and resolves every thread you answered, whether your commits changed the code or the answer says why they do not. A comment that is not a thread (the text of a red review) needs no entry.
