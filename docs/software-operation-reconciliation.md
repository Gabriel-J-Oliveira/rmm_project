# Software Operation Reconciliation and Evidence

## Manual operation reconciliation

`POST /api/software-operations/<operation_id>/reconcile/` is available only to an authenticated operator with `agents.use_homologated_operations`. The request body is `{}`: the server selects the newest complete, authenticated software inventory received after the terminal job result. It will not accept caller-supplied evidence, endpoint identity, package identity, version, or outcome.

The operation, canonical job payload, endpoint UUID, Machine ID, package artifact revision/hash, and immutable profile snapshot are locked and revalidated. Reconciliation is restricted to `SOFTWARE_INSTALLED_STATE_UNCONFIRMED` after the agent reported an accepted installer exit code and verification phase. The software observation's own timestamp must be post-job: a newer snapshot that merely inherited an older software collection is rejected. Evidence must be complete and tied to the same Machine ID. The normal identity path requires an unambiguous exact package-name match and the configured publisher (when present). For legacy snapshots that did not freeze a publisher or usable friendly name, a fallback is allowed only when the immutable profile supplies an explicit target version and a `file_version` detector under a supported Program Files root; exactly one inventory item's `install_location` must match the detector's parent directory. No arbitrary environment variable expansion or substring matching is used. Missing, stale, incomplete, ambiguous, conflicting, or pre-operation evidence is rejected.

An accepted reconciliation creates one immutable `SoftwareOperationReconciliation` per distinct evidence digest and an audit event with the evidence snapshot ID and digest. A replay with the same evidence returns the existing decision; a later authenticated snapshot can add a new decision without changing the earlier one. The outcome says whether the target state was observed; it does not rewrite or claim a new agent execution result. The original `AgentJob`, result receipt, stdout/stderr, error code, finish time, and operation journal are never rewritten. `GET` on the same path returns the sanitized job identity/status and the latest reconciliation record.

## Agent journal gate

An EXE `process_started` journal remains on disk and continues to block another operation for the same package unless the authenticated agent reads the latest operator-audited decision from `GET /api/agent/software-operations/operations/<operation_id>/reconciliation/`. The server scopes this read to the bearer-authenticated endpoint and its current Machine ID, and validates the reconciliation row's job, package, endpoint, Machine ID, outcome, and evidence digest against the operation before returning the operation/job/package binding plus the latest reconciliation ID, outcome, and digest. The agent checks every binding against the original journal and its own Machine ID. Either conclusive outcome (`target_state_reached` or `target_state_not_reached`) with a valid reconciliation ID and SHA-256 digest closes the uncertainty gate; no operation is retried or created by this read. A missing decision, mismatched identity, invalid response, or transport failure remains fail-closed. The journal is not edited or removed. A separately authorized new job still passes the normal profile, trust, identity, and installed-state preconditions.

For the WinSCP operation whose agent verification failed, the current inventory contains a complete authenticated software collection after the failed job, the same endpoint Machine ID, one item at the detector's exact WinSCP install directory, and version `6.7.2` equivalent to the frozen target. The legacy package record lacks a frozen publisher/name, so the constrained detector-path fallback is required. The reconciliation records the result; it does not execute or repeat installation.

## Execution profile version 3

Profiles version 1 and 2 and their historical jobs remain unchanged. Version 3 uses a closed `detection` object:

```json
{
  "mode": "all",
  "checks": [
    {"method": "msi_product_code", "product_code": "11111111-2222-3333-4444-555555555555"},
    {"method": "registry_value", "hive": "HKLM", "view": "registry64", "key": "SOFTWARE\\Vendor\\Product", "value_name": "DisplayVersion"},
    {"method": "file_version", "path": "%ProgramFiles%\\Vendor\\Product\\product.exe", "version_field": "product_version"},
    {"method": "windows_service", "service_name": "VendorService", "expected_status": "any"}
  ]
}
```

One to four distinct checks are allowed. `mode: all` is intentional: every configured check must resolve and agree on presence/absence; unknown evidence is never success. Version comparisons equate bounded dotted numeric components after zero-padding (`6.7.2` equals `6.7.2.0`); when the same suffix is present, only the numeric tuple is padded and the suffix must remain byte-for-byte equal. Different suffixes/prereleases remain distinct. The original expected/reported strings are preserved.

For an expected version, at least one registry/file version check is required and must prove the target. Versionless installs/uninstalls may use exact ProductCode, exact registry identity, file presence, or service identity; all configured checks must confirm the target state. Updates require an explicit target version, because presence alone cannot distinguish the requested state from the pre-update state. MSI ProductCode checks are bound to the configured install/uninstall ProductCode.

The backend requires the agent capability `software_operation_profile:3` in addition to the existing operation capability before a version-3 operation can be materialized/dispatched. RC49.11 agents remain eligible only for profile versions they already support.
