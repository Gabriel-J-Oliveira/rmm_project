# RC49-04B — Intelligent Execution Policies

## Purpose and boundaries

This increment adds versioned execution policies to the existing automation system. A policy is attached one-to-one to an `AutomationDefinition`; its immutable revisions capture the native action contract, normalized parameters, endpoint identity scope, trigger, schedule, time zone, execution window, typed conditions, concurrency limit, offline behavior, and condition handling. `AutomationOccurrence`, `AgentJob`, the existing scheduler command, and the existing dispatcher remain the execution path.

The feature does not create a scheduler, queue, executor, or arbitrary command interface. It does not implement software installation campaigns, Windows Update installation, disk cleanup, reboot, AD scopes, script authoring, or local condition evaluation for mutable actions. Those remain future increments. The 04A closed native-action catalog is authoritative; only actions that advertise the `automation` execution mode are selectable.

## Versioning, audit, and idempotency

`IntelligentExecutionPolicyRevision` stores a canonical snapshot and SHA-256 digest. Revisions are append-only through model `save()` and `delete()` guards and database uniqueness on `(policy, revision)`. Editing advances the underlying automation revision and appends a new policy snapshot; old revisions remain available for history. Each occurrence stores the exact policy revision and digest used, plus a bounded history of changed condition evaluations. Audit events record create, update, control, run request, and evaluation decisions without recording terminal output or credentials.

Manual runs use a caller-supplied UUID as the occurrence window key; the occurrence primary key is deterministic from the automation definition, request UUID, and endpoint UUID. Repeating the same request therefore returns the original occurrence/job rather than creating another. Recurring occurrences use the existing deterministic definition-revision-slot-endpoint key and database uniqueness constraint. A new request UUID deliberately represents a new manual run.

## Condition contract

Conditions are a closed expression with one `all` (AND) or `any` (OR) operator and at most 12 typed rules. Each rule identifies a registered signal, comparator, and bounded expected value. Evaluation is tri-state:

- `met`: sufficient fresh evidence satisfies the expression.
- `not_met`: sufficient fresh evidence does not satisfy it.
- `indeterminate`: evidence is absent, invalid, conflicting, or stale.

AND/OR use fail-closed tri-state behavior. A missing or stale signal is never converted into authorization. The current signal catalog is version 1 and exposes only:

| Signal | Source | Freshness |
| --- | --- | --- |
| `endpoint.online` | Current endpoint status and heartbeat timestamp | 15 minutes |
| `telemetry.cpu_percent` | Continuous telemetry schema v2 sample | 15 minutes |
| `telemetry.memory_used_percent` | Continuous telemetry schema v2 sample | 15 minutes |
| `inventory.disk_min_free_percent` | Validated inventory disk observation with an explicit observation timestamp | 24 hours |

User session, power state, and pending-reboot signals are intentionally not offered: this increment does not have a sufficiently reliable current source for them. A failed/unknown inventory observation, malformed disk values, telemetry with no v2 window end, or expired timestamp evaluates as indeterminate.

When a condition is not met or indeterminate, the policy either records `waiting_condition` for reevaluation inside the occurrence window or `skipped` when configured to ignore that occurrence. Waiting rows are revisited inside the existing `process_job_automations` scheduler round. Expired windows are skipped and never dispatched late.

## Authorization and dispatch safety

The UI/API is session-authenticated and CSRF-protected. Reads require the model view permission; creation and editing require the appropriate definition/policy permissions, `add_agentjob`, `execute_policy`, and every permission declared by the selected native action. Manual execution additionally requires `execute_automation`; pause/resume/cancel additionally require `control_policy` and the existing `control_automation` gate.

Before materialization the existing runner revalidates the exact endpoint UUID, machine identity, endpoint uniqueness, protocol-v2 heartbeat, action version, action permissions, and conditions. Immediately before delivery, the existing scheduled-dispatch validator rechecks active policy state, owner activity and authorization, exact immutable revision/hash, endpoint identity, protocol, typed payload, validity window, and current conditions. Paused/cancelled policies therefore cannot authorize a later dispatch. Jobs already delivered are not represented as cancelled or reversible.

Reevaluation always uses the occurrence's immutable revision, endpoint identity snapshot, original actor, action, normalized parameters, scheduled time, and `expires_at`; edits to the current definition never extend an existing occurrence or transfer its original authorization to a new owner. Before dispatch, the latest revision must still authorize that endpoint and action. If an edit removes the endpoint or changes the action/version, incompatible pending occurrences are blocked and audited, and queued jobs are cancelled; already-dispatched work remains historical and is not misreported as revoked. The legacy automation edit route excludes policy-backed definitions.

Condition changes detected at pull are triaged before sending anything to the agent. `wait` keeps the same queued job and occurrence pending for reevaluation inside the original window; `ignore` cancels that queued job and records a skipped decision. Recovered conditions reuse the same job, without consuming a new run or creating a duplicate. Offline occurrences configured to wait do not create jobs or occupy concurrency slots. Pausing suspends scheduler reevaluation and dispatch but retains in-window pending occurrences for authorized resumption; cancellation remains terminal. A recurring definition may be `finished` after its schedule ends while its final already-authorized occurrence is still delivered within its captured window.

Telemetry and inventory signals require fresh evidence tied to the endpoint's currently unique machine ID and agent version. Telemetry must be newer than the confirming heartbeat; inventory collections must match the same identity. Mismatched or stale evidence is indeterminate, never permission to execute.

The current native automation actions are diagnostic/collection actions. Future mutable actions must add agent-side/local condition revalidation before they are eligible for policy execution; server-side dispatch checks alone are not a substitute for that contract.

RC49-04F adds optional computer scopes from Active Directory. The immutable policy revision stores the AD selectors while each occurrence records the complete, valid scope resolution used at materialization. Explicit GUID/SID-to-endpoint bindings and current-snapshot revalidation are required; details, LDAP limits, incomplete-sync behavior and the read-only catalogue APIs are documented in [RC49-04F — Active Directory policy scopes](rc49-04f-active-directory-policy-scopes.md).

## Interfaces

The existing `/jobs/?tab=automations` screen retains the conventional automation form and history. A separate **Políticas inteligentes** workspace on that screen consumes the 04A native catalog for action parameters and the policy signal API for condition choices. It supports recurring/manual definitions, bounded endpoint search/selection, preview-only eligibility, save as a new revision, revision snapshots, paginated policies and occurrences, and pause/resume/cancel/manual run controls. Preview is read-only and does not create `AgentJob` rows. Actions are identified by policy/revision; the UI does not expose retry, campaign creation, or direct jobs.

Read APIs:

- `GET /jobs/automations/policies/signals/`
- `GET /jobs/automations/policies/` and `GET /jobs/automations/policies/<id>/`
- `POST /jobs/automations/policies/preview/`

Mutation APIs use the same policy collection/detail routes for create, revision update, and state control; `POST /jobs/automations/policies/<id>/run/` performs an explicitly requested manual run. List and history responses are paginated and use related-object selection/batched revision lookup.

## Schema and migration coordination

Migration `agents.0072_intelligent_execution_policies` is based on the current integrated leaf `agents.0071_rc49_software_deployment_campaigns`. It adds policy and immutable revision tables only. It does not alter legacy automation rows, agent contracts, flags, or endpoint records. No migration is applied operationally by this work.

The migration is the reserved 0072 slot for RC49-04B. Coordinate the slot with Codex 2 before integrating any concurrent work; if the shared main advances with another 0072, renumber this migration after the integrated leaf and rerun graph checks. Do not edit an already integrated migration.

## Validation

The focused Django suite covers typed schema validation, AND/OR tri-state semantics, missing/stale signals, identity-bound telemetry and inventory, immutable snapshots, preview read-only behavior, manual request idempotency, recurring runner integration, condition changes between materialization and pull, waiting-condition recovery without duplicate jobs, ignore behavior, concurrency limits, pause/resume/cancel, final recurring occurrence dispatch, action/scope invalidation, original-actor and expiry preservation, dispatch revalidation, RBAC, and separation from the legacy automation API. PostgreSQL concurrency coverage runs with two independent transactions and asserts one occurrence/job for the same manual request. A real-browser test covers dynamic 04A fields, preview-only operation, revisions, pause/resume, XSS-safe rendering, and desktop/mobile overflow.

The workflow runs isolated SQLite tests, a disposable PostgreSQL test database, Django/migration checks, and the authenticated Chrome visual scenario. No production flag, migration, job, deployment, or external endpoint is touched by these checks.
