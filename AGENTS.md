# NightOwl engineering guidance

## Project shape

- The backend is Django. Keep domain rules in the owning app/service layer; views and API handlers should remain adapters. Main areas include `agents/`, `dashboard/`, `tickets/`, `access_inventory/`, and `config/`.
- The web UI uses Django templates, plain JavaScript, and CSS under `templates/` and `static/`. Follow the existing component and theme conventions; there is no root frontend package manifest or general animation framework.
- The Windows agent and related tools are separate .NET projects (`NightOwl.Agent.*`). Treat backend contracts, agent capabilities, and installer/updater behavior as coordinated boundaries.
- Read the relevant domain and operational documentation in `docs/` before changing established workflows. Keep new documentation focused and link to existing source-of-truth documents instead of copying them.

## Change discipline

- Inspect the current branch, diff, and owning implementation before editing. Preserve unrelated user changes; do not use destructive Git cleanup or reset commands.
- Keep changes scoped. Do not claim a capability in the backend or UI unless the agent implements and reports it. Preserve identity, authorization, audit, idempotency, and compatibility checks across both backend and agent.
- Do not access or change production, secrets, real endpoints, release state, or operational flags without explicit authorization for that operation. Tests and local tooling must use isolated/synthetic data unless a task says otherwise.
- For schema changes, inspect the migration graph and coordinate with concurrent work before choosing a migration number. Never rewrite an integrated migration.
- For UI motion, consult [`.agents/motion-profile.md`](.agents/motion-profile.md). Reuse present libraries and lifecycle hooks; do not add animation dependencies without a concrete requirement.

## Validation

Use the project's existing environment where available (`venv\Scripts\activate` on Windows). Dependencies are declared in `requirements.txt`; do not create a competing package/dependency system for a narrow task.

Baseline Django checks:

```powershell
python manage.py check --settings=config.settings_test
python manage.py makemigrations --check --dry-run --settings=config.settings_test
```

Run focused Django tests for the changed app/contracts, then the relevant CI workflow. PostgreSQL concurrency tests must run against PostgreSQL; SQLite is not a substitute. Frontend contract tests use the existing Node scripts, for example `node tests/frontend/<test>.cjs`. Windows agent changes should use the relevant `.NET` test project and Windows CI gates. Do not run deployment, migration-apply, release-publish, or real-endpoint commands as validation.

Scale validation to risk: documentation/tooling changes need integrity and diff checks; contract, authorization, schema, concurrency, or agent changes need focused regressions and applicable CI gates.

## References

- Development setup: [`DEV_SETUP.md`](DEV_SETUP.md)
- Product and release roadmap: [`docs/nightowl-visao-produto-roadmap-rc49.md`](docs/nightowl-visao-produto-roadmap-rc49.md)
- Deployment boundaries: [`docs/deploy-RC49.md`](docs/deploy-RC49.md)
- Agent architecture: [`NightOwl.Agent.Windows/README.md`](NightOwl.Agent.Windows/README.md)
- Harness foundation inventory: [`docs/harness-engineering-08a.md`](docs/harness-engineering-08a.md)
- NightOwl design system Skill and Toolkit adoption: [`docs/harness-engineering-09a.md`](docs/harness-engineering-09a.md)
