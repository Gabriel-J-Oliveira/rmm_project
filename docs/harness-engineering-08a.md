# Harness Engineering 08A — NightOwl Foundation

## Scope

This foundation adds repository guidance and the pinned Controlsul AI Toolkit motion Skills. It does not change application behavior, database schema, Windows agents, or production infrastructure.

## Repository inventory

- **Backend:** Django 6.x with Django REST Framework; PostgreSQL is the production database, with isolated test settings and SQLite usage in some test workflows. Domain code is divided among Django apps such as `agents`, `dashboard`, `tickets`, `access_inventory`, and shared `config`.
- **Frontend:** Django templates with plain JavaScript and CSS in `templates/` and `static/`. There is no root `package.json`; focused frontend/browser contracts are driven by scripts under `tests/frontend/` and GitHub Actions. Bootstrap Icons and Lucide are used. CSS is largely shared through `static/css/nightowl.css`, with module stylesheets for some areas.
- **Windows components:** .NET 8 projects under `NightOwl.Agent.*` cover the Windows service, Tray, updater, shared contracts, and test harnesses. Backend, updater, and agent capability contracts must remain aligned.
- **Design and motion:** The product uses the Night Owl dark palette, purple brand accents, semantic operational colors, compact tables, drawers/modals, and responsive operational layouts. Existing transitions typically use short 130-220 ms timings; some modules provide reduced-motion overrides, but coverage is not universal.
- **Documentation:** `DEV_SETUP.md`, the product/release roadmap, deployment guides, agent README, API contracts, and focused domain runbooks are existing references. This document records the engineering map and points to those sources rather than reproducing their implementation details.
- **Repository instructions:** No root `AGENTS.md` or existing `.agents/` skill package was present on the clean main checkout at the start of this work.
- **Validation:** `python manage.py check` and migration consistency checks are used in CI; Django tests include SQLite and PostgreSQL concurrency gates. Node-based frontend contracts and browser tests are run by focused workflows. .NET test projects and Windows-specific workflows cover agent behavior.
- **Parallel work:** The initial user checkout was dirty on another branch with unrelated WinRM and endpoint-list changes. This task was isolated in a clean worktree based on `origin/main`; those edits were left untouched.

## Toolkit integration

Installed `motion-design`, `motion-engineering`, and `motion-review` using the toolkit's official `scripts/sync_skills.py` procedure. The source was a clean checkout at toolkit tag `v1.0.0`, commit `5c1c8fd4d5dd96df92cc37d3b0cc86253e910420`. `.agents/controlsul-ai-toolkit.lock.json` pins that version and source commit and contains per-file SHA-256 values. The toolkit Skills remain generic; NightOwl-specific decisions live in `.agents/motion-profile.md`.

To verify or check the local copy from a clean toolkit checkout at the pinned version:

```powershell
python scripts/sync_skills.py verify --source C:\path\to\controlsul-ai-toolkit
python scripts/sync_skills.py check --source C:\path\to\controlsul-ai-toolkit --target C:\path\to\rmm_project
```

Do not update the consumer lock implicitly when updating the toolkit. Review a requested version and sync it explicitly.

## Skill opportunities

The `nightowl-design-system` candidate below was implemented in Harness Engineering 09A. Other entries remain candidates for later, task-specific guidance:

- **`rmm-architecture`:** Django app boundaries, API/service layering, endpoint identity, permissions, audit, jobs, migrations, and release constraints.
- **`windows-agent-engineering`:** .NET service/Tray/updater boundaries, capabilities, IPC, Windows identity/session rules, signing, and agent test harnesses.
- **`policies-and-campaigns`:** rollout, execution policies, campaign snapshots, reconciliation, locking, retries, and PostgreSQL concurrency contracts.
- **`endpoint-diagnostics`:** evidence quality, freshness, identity binding, safe diagnostics, and distinction between negative, failed, and indeterminate results.

Create a future Skill only when repeated work reveals stable guidance not already covered by authoritative project documentation. Keep operational secrets and environment-specific values out of Skills.

See [`docs/harness-engineering-09a.md`](harness-engineering-09a.md) for the NightOwl Design System Skill and Toolkit v1.1.0 consumer update.

## Boundaries

This change does not install dependencies into the NightOwl runtime, alter any application or agent code, create migrations, change feature flags, run production commands, merge a branch, or deploy.
