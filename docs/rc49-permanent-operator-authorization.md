# RC49 Permanent Operator Authorization

`agents.use_homologated_operations` is the persistent Django permission for
manual use of the homologated NightOwl endpoint functions. Migration 0083
assigns it to the existing `gabriel.oliveira` account when that account is
present. It can later be assigned to a managed Django group; membership then
provides the same operator access without endpoint-specific grants.

The permission is checked at the API boundary and again when queued jobs are
dispatched. Removing the permission prevents new requests and causes pending
operator jobs to fail closed at dispatch. Django superusers inherit permissions
through Django's normal authorization behavior.

## Preserved authorization boundaries

- Endpoint identity, active lifecycle, recent heartbeat, capabilities, protocol
  version, protected endpoint/service checks, and operation conflicts remain
  independently enforced.
- Windows administrative terminal sessions still require Windows credential
  validation and an elevated process identity. Assisted ConPTY still waits for
  per-session Tray consent. Session expiry, revocation, and audit records remain.
- Automated policies, campaigns, approvals, and their execution permissions
  remain separate from manual operator access.
- Manual agent updates require an explicit release selection. The permission
  permits a compatible signed release to be selected irrespective of endpoint
  channel, release group, rollout percentage, or pause state. This is a
  per-request manual path only; it does not change rollout state or authorize
  automatic campaigns. Revocation, supersedence, signature/trust, package URL,
  version/updater compatibility, identity, endpoint pause, and active-job
  checks remain enforced.
- Global feature flags are emergency/deployment kill switches, not pilot or
  per-endpoint authorization lists. They remain fail-closed when disabled.
- This Django permission does not rewrite installed agent configuration. RC49.5
  may still require local allowed job types, operational-action settings,
  service-operation allowlists, or mode-specific terminal settings before it
  advertises a capability. Availability must be confirmed from the endpoint's
  real heartbeat and local configuration; backend RBAC alone cannot enable a
  missing agent capability.

## Administration

Assign `agents.use_homologated_operations` only to a reviewed operator or a
managed Django group. Revoke it by removing the permission or group membership;
no endpoint grant cleanup is required. The permission does not grant Django
superuser, user-management, catalog approval, policy authoring, release
publishing, or destructive endpoint lifecycle permissions.

Historical terminal grant models and audit rows are retained for traceability.
They are no longer consulted when authorizing new terminal sessions.
