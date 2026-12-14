## Tests

Run the tests on your machine with the same commands as CI (`.github/workflows/test.yml`):

```
uv sync --locked
uv run pytest
```

The tests need no secrets and no environment variables. CI runs them on each pull request and on each push to `main`. The front-end tests are separate: `node --test "tests/js/*.test.js"` (Node 18 or later). CI runs them only in `deploy.yml`.

## Agent skills

### Issue tracker

Issues and specs live in Jira, in the default project of your `jira init`, used through the `jira` CLI, with the label `road-test`. Code and pull requests stay on GitHub. Older issues stay in GitHub Issues. When you start or finish a ticket, move its status as in **Ticket lifecycle**. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the five default labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: the glossary is `GLOSSARY.md` at the repo root, and ADRs are in `docs/adr/`. See `docs/agents/domain.md`.
