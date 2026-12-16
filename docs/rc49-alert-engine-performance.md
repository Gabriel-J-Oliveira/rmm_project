# RC49 — Alert engine performance investigation

## Scope and safety

This change optimizes the existing alert evaluator without changing policy fields, thresholds, freshness rules, evidence provenance, alert transitions, or maintenance cadence. Production was read only. No rows, indexes, flags, timers, or retention settings were changed.

## Confirmed production baseline

The 20 completed maintenance records reviewed on 2026-12-16 had a median runtime of 456 seconds. `evaluate_alerts` had a 446.1 second median and represented approximately 92–98% of each run. The authorized maintenance journal command independently showed repeated full runs with approximately 4m39–4m54 CPU time and 1.9 GiB peak memory. The runs completed successfully; no individual task failures were present.

The evaluator's former `_decisions()` path loaded up to 1,441 full `InventorySnapshot` model rows per endpoint whenever there was any valid policy, including policies that did not use inventory history. At 96 endpoints, observed workload estimates were about 124,552 candidate rows per run. `raw_payload` was materialized even though the evaluator only reads a few provenance paths. A production sample of `raw_payload` averaged 23.9 KB, with p95 around 39 KB. This is the main confirmed avoidable work. The estimate is not a measurement of PostgreSQL wire bytes or resident memory.

The legacy evaluator also fetched the latest snapshot per endpoint; that read is now prefetched in endpoint-sized batches. Active policy/legacy alert reads remain in the endpoint evaluation path so current state is read near its transactional transition rather than from a stale batch. Resolved alert history is queried only when an endpoint has a desired alert that could be reopened.

## Implementation

- Policy matching now happens against only the latest snapshot when endpoint category is needed.
- Inventory history is skipped for telemetry, offline, and job-failure policies that do not require it.
- Inventory rules without fresh evidence do not load older snapshots.
- Zero-duration rules use the latest snapshot only.
- Sustained inventory rules stream projected rows in batches and stop once every rule has its configured coverage using the actual evidence timestamps (including inherited collection timestamps). The existing 1,441-row ceiling and ordering remain in force; the fetch batch size is an I/O detail, not a policy limit.
- Historical rows are retrieved as projected columns and JSON provenance paths. Full `raw_payload` is not selected; projected provenance preserves heartbeat-inherited timestamps, collection timestamps, unknown/failure status, and antivirus product evidence.
- The legacy `evaluate_all_alerts` path batches its current snapshot and active-alert reads. It continues to run the same legacy decision and transition functions.

No migration, setting, index, timer, retention rule, or default policy value changed.

## PostgreSQL event distribution and growth clues

The audit table contained approximately 16.95 million live rows and occupied 9.02 GB. An explicitly read-only `TABLESAMPLE SYSTEM (0.1)` sample grouped by event type and actor showed `job.pull_requested` as the dominant sampled event, followed by `alert.updated`, `software.removed`, and `software.installed`. The sample is block-based and must be read as an estimate; it is not an exact all-time count or a 30-day growth report. A broad 30-day grouped count exceeded the short query window and was stopped rather than left running against production.

The audit table has no application retention path identified in the code review. `pg_stat_user_tables` showed 78 dead tuples at the time of measurement, but that does not establish a growth rate. A historical size time series is not available, so daily growth cannot be calculated from this observation.

The inventory table contained approximately 525,600 live rows and occupied 16.88 GB, of which approximately 16.30 GB was TOAST. `InventorySnapshot` stores projected columns such as disks, software, and Defender state while also preserving the original request/collection evidence in `raw_payload`. That duplication is confirmed by `record_heartbeat()` and `record_collection()`; persistence is intentionally unchanged in this increment. Autovacuum is not a retention policy, and no inventory or audit purge path was found.

The maintenance relationship is direct for inventory snapshots: alert evaluation traversed this large JSON history. No full audit-table scan by the maintenance task was identified. The audit table is large, but its contribution to this task's runtime was not established.

## Reproducible PostgreSQL benchmark

The dedicated workflow `RC49 Alert Engine Performance` creates only synthetic endpoints and snapshots in its disposable PostgreSQL 17 service. It benchmarks 100, 500, and 1,000 endpoints, 48 snapshots per endpoint, a 5-minute duration, and a 60-minute freshness window. Synthetic payload padding is deterministic and contains no production data.

For each fleet size it compares the previous full-model history read against the optimized projected-history path, reporting elapsed time, query count, row count, serialized logical payload bytes, and Python-traced peak memory. It asserts identical per-endpoint firing decisions. The reported payload bytes are a Python JSON serialization estimate, not PostgreSQL wire-byte accounting. Python `tracemalloc` does not include all native driver or database-server memory.

The SQLite workflow runs semantic regressions but is not treated as a substitute for the PostgreSQL benchmark. CI output from the PostgreSQL run is the quantitative result of record and must be copied here before a deployment decision. The production target of a complete maintenance run below 60 seconds remains unproven until the optimized code is deployed to a comparable non-production environment or measured during an authorized production observation.

### PostgreSQL CI result (PostgreSQL 17.12, hosted runner)

The benchmark measures the per-endpoint `_decisions` sweep with 48 synthetic snapshots per endpoint and a five-minute duration; it is not a whole maintenance run. Each query's count is unchanged in this isolated comparison. `evaluate_all_alerts` batches latest-snapshot reads, verified with a 21-endpoint query-shape regression. Alert state reads intentionally remain close to their transactional transitions.

| Endpoints | `_decisions` sweep seconds, before → after | Rows, before → after | Logical payload bytes, before → after | SQL queries, before → after | Python peak bytes, before → after |
|---:|---:|---:|---:|---:|---:|
| 100 | 1.996 → 1.457 (-27.0%) | 4,800 → 3,200 (-33.3%) | 11,256,000 → 912,000 (-91.9%) | 100 → 100 | 849,810 → 1,092,412 (+28.5%) |
| 500 | 10.315 → 7.618 (-26.1%) | 24,000 → 16,000 (-33.3%) | 56,280,000 → 4,560,000 (-91.9%) | 500 → 500 | 1,309,766 → 2,212,401 (+68.9%) |
| 1,000 | 20.874 → 15.292 (-26.7%) | 48,000 → 32,000 (-33.3%) | 112,560,000 → 9,120,000 (-91.9%) | 1,000 → 1,000 | 1,835,725 → 3,360,642 (+83.1%) |

Decision and current-evidence structures were equal at each size. The benchmark's 2 KB synthetic payload is much smaller than the observed production average of 23.9 KB. At this payload size, projected-row Python object overhead made `tracemalloc` peak higher despite substantially less JSON data and fewer rows. This result is retained as a limitation rather than presented as a memory win. The isolated benchmark does not measure whole-process RSS or database server memory; representative isolated data is needed to establish production memory impact.

## Remaining measurement limits

## Final review corrections and production-shaped benchmark

- The small 100/500/1,000 endpoint benchmark now alternates actual execution order (`baseline` then `optimized`, then `optimized` then `baseline`) instead of reversing already-completed measurements. Its logical JSON-size calculations are outside the timed interval.
- Projection equivalence preserves whether `heartbeat_inventory` was non-empty even when it contains only fields that the alert evaluator does not project. This matters when `snapshot_source` is absent: `_inventory_timestamp()` must still take the heartbeat branch instead of falling back to the snapshot row timestamp.
- Regression coverage compares full and projected timestamps/evidence for absent source, empty heartbeat, non-empty unprojected heartbeat, and inherited evidence.
- `evaluate_all_alerts` now captures one evaluation timestamp and uses it for prefetched snapshots and later legacy/policy queries. Snapshots arriving after that cutoff cannot be combined with an older preloaded scope snapshot.
- A separate PostgreSQL benchmark runs the complete `evaluate_all_alerts(..., dry_run=True)` path, including legacy alerting, using 100 synthetic endpoints, 1,441 snapshots per endpoint, approximately 24 KB average JSON payloads, and larger samples. A pre-existing active alert exercises a recovery transition; the other synthetic endpoints exercise active alert decisions. It records sampled process RSS, queries, history rows and logical JSON materialization. JSON serialization is outside the timed evaluation. Results will be recorded from the dedicated CI run.

The `tracemalloc` figures above belong to the original 48-snapshot microbenchmark and are not RSS. The new full-evaluator benchmark reports sampled process RSS as a separate measurement.

## Browser gate comparison

The final-head `Enrollment Identity` workflow failed the isolated browser comparison at `continuity_wait_for_command_start` with `browser_condition_timeout`; Chrome became ready in 340 ms and temporary process/profile cleanup succeeded. A workflow-dispatch run on unchanged `main` reproduced failures after launch: the isolated comparison timed out at `continuity_restore_after_command` after Chrome was ready in 526 ms, and the .NET/terminal E2E reported `cdp_timeout` at `chrome_session_enable` / `Network.setCookie` after Chrome was ready in 309 ms. Both runs confirmed process/profile cleanup. This establishes that the gate failure is pre-existing on `main` and occurs after Chrome startup, though the underlying timeout cause is still undetermined. The evidence does not support changing Terminal behavior or weakening the checks; no independent infrastructure correction is justified yet.

- Production `pg_stat_statements` was unavailable, so no per-query execution-time attribution exists.
- Historical per-task memory and CPU are not stored in `MaintenanceRun`; journal samples provide per-process totals only.
- Exact table growth rates and audit-event percentages were not measured. Do not infer retention requirements from a one-time table size or block sample.
- The new benchmark is synthetic and isolates inventory-history evaluation; it does not claim an end-to-end production maintenance result.

## Follow-up recommendations

1. Review the PostgreSQL CI benchmark results for 100/500/1,000 endpoints and keep the decision-equivalence assertions as release gates.
2. Measure the complete optimized maintenance task on a representative isolated PostgreSQL copy before accepting the under-60-second target.
3. Separately approve any policy-retention or audit-retention proposal after confirming forensic, operational, and reconciliation requirements. This PR does not implement expunge or data compaction.
4. Treat changes to the five-minute timer as a separate operational decision; this PR does not alter frequency.
