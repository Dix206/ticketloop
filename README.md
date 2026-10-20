# ticketloop

Turns GitHub issues into reviewed, verified pull requests: a supervisor pulls labelled issues,
runs coding agents in isolated containers, enforces hard checks, has a second agent judge the
result, verifies the running app, and hands every pull request into the integration branch to a
human.

Design: [docs/design.md](docs/design.md) · Lifecycles (generated): [docs/flows/lifecycles.md](docs/flows/lifecycles.md) · Operations: [docs/operations.md](docs/operations.md) · Decisions: [docs/adr/](docs/adr/README.md) · Terms: [docs/glossary.md](docs/glossary.md) · Example projects: [examples/](examples)

## Development

```bash
uv sync
uv run pytest
uv run ruff check .
uv run mypy
uv run python -m ticketloop graph --source-link ../../ticketloop/lifecycles.py --out docs/flows/lifecycles.md   # after changing lifecycles.py
```
