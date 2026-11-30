## Ticket

<!-- e.g. T001: Repo, folder structure & dependencies -->

## What changed

<!-- Short summary of the change and why. -->

## How to test

<!-- Commands to run / steps to verify. -->

```bash
uv run pytest
```

## Checklist

- [ ] Tests added or updated, and `uv run pytest` passes
- [ ] No secrets, API keys or `.env` files committed
- [ ] New env vars added to `.env.example` and documented in the README
- [ ] New dependencies added with `uv add` (updates `pyproject.toml` + `uv.lock`) and mirrored in `requirements.txt`
- [ ] I can explain every line of this change
