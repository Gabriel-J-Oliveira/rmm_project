# RC49 — Alert engine performance investigation

## Scope and safety

This change optimizes the existing alert evaluator without changing policy fields, thresholds, freshness rules, evidence provenance, alert transitions, or maintenance cadence. Production was read only. No rows, indexes, flags, timers, or retention settings were changed.

## Confirmed production baseline

The 20 completed maintenance records reviewed on 2026-12-16 had a median runtime of 456 seconds. `evaluate_alerts` had a 446.1 second median and represented approximately 92–98% of each run. The authorized maintenance journal command independently showed repeated full runs with approximately 4m39–4m54 CPU time and 1.9 GiB peak memory. The runs completed successfully; no individual task failures were present.

The evaluator's former `_decisions()` path loaded up to 1,441 full `InventorySnapshot` model rows per endpoint whenever there was any valid policy, including policies that did not use inventory history. At 96 endpoints, observed workload estimates were about 124,552 candidate rows per run. `raw_payload` was materialized even though the evaluator only reads a few provenance paths. A production sample of `raw_payload` averaged 23.9 KB, with p95 around 39 KB. This is the main confirmed avoidable work. The estimate is not a measurement of PostgreSQL wire bytes or resident memory.

The legacy evaluator also fetches the latest snapshot per endpoint. It resolves snapshot primary keys with correlated, ordered index lookups and hydrates only the selected rows in one follow-up query. Active policy/legacy alert reads remain in the endpoint evaluation path so current state is read near its transactional transition rather than from a stale batch. Resolved alert history is queried only when an endpoint has a desired alert that could be reopened.

## Implementation

- Policy matching now happens against only the latest snapshot when endpoint category is needed.
- Inventory history is skipped for telemetry, offline, and job-failure policies that do not require it.
- Inventory rules without fresh evidence do not load older snapshots.
- Zero-duration rules use the latest snapshot only.
- Sustained inventory rules stream projected rows in batches and stop once every rule has its configured coverage using the actual evidence timestamps (including inherited collection timestamps). The existing 1,441-row ceiling and ordering remain in force; the fetch batch size is an I/O detail, not a policy limit.
- Historical rows are retrieved as projected columns and JSON provenance paths. Full `raw_payload` is not selected; projected provenance preserves heartbeat-inherited timestamps, collection timestamps, unknown/failure status, and antivirus product evidence.
- The legacy `evaluate_all_alerts` path performs an ordered index lookup per active endpoint for the latest received snapshot (and, only when policy scope needs it, latest collected snapshot). It hydrates the selected models in a single follow-up query, not a window over the full snapshot relation. It continues to run the same legacy decision and transition functions.

No migration, setting, index, timer, retention rule, or default policy value changed.

## PostgreSQL event distribution and growth clues

The audit table contained approximately 16.95 million live rows and occupied 9.02 GB. An explicitly read-only `TABLESAMPLE SYSTEM (0.1)` sample grouped by event type and actor showed `job.pull_requested` as the dominant sampled event, followed by `alert.updated`, `software.removed`, and `software.installed`. The sample is block-based and must be read as an estimate; it is not an exact all-time count or a 30-day growth report. A broad 30-day grouped count exceeded the short query window and was stopped rather than left running against production.

The audit table has no application retention path identified in the code review. `pg_stat_user_tables` showed 78 dead tuples at the time of measurement, but that does not establish a growth rate. A historical size time series is not available, so daily growth cannot be calculated from this observation.

The inventory table contained approximately 525,600 live rows and occupied 16.88 GB, of which approximately 16.30 GB was TOAST. `InventorySnapshot` stores projected columns such as disks, software, and Defender state while also preserving the original request/collection evidence in `raw_payload`. That duplication is confirmed by `record_heartbeat()` and `record_collection()`; persistence is intentionally unchanged in this increment. Autovacuum is not a retention policy, and no inventory or audit purge path was found.

The maintenance relationship is direct for inventory snapshots: alert evaluation traversed this large JSON history. No full audit-table scan by the maintenance task was identified. The audit table is large, but its contribution to this task's runtime was not established.

## Reproducible PostgreSQL benchmark

The dedicated workflow `RC49 Alert Engine Performance` creates only synthetic endpoints and snapshots in its disposable PostgreSQL 17 service. It benchmarks 100, 500, and 1,000 endpoints, 48 snapshots per endpoint, a 5-minute duration, and a 60-minute freshness window. Synthetic payload padding is deterministic and contains no production data.

For each fleet size it compares the previous full-model history read against the optimized projected-history path, reporting elapsed time, query count, row count, serialized logical payload bytes, and Python-traced peak memory. It asserts identical per-endpoint firing decisions. The reported payload bytes are a Python JSON serialization estimate, not PostgreSQL wire-byte accounting. Python `tracemalloc` does not include all native driver or database-server memory.

The SQLite workflow runs semantic regressions but is not treated as a substitute for the PostgreSQL benchmark. The production target of a complete maintenance run below 60 seconds remains unproven until the optimized code is measured against a representative isolated database or during an authorized production observation.

### PostgreSQL CI result (PostgreSQL 17.12, hosted runner)

This benchmark measures the per-endpoint `_decisions` sweep with 48 synthetic snapshots per endpoint and a five-minute duration; it is not a whole maintenance run. Its execution order now alternates across iterations. JSON serialization used for logical-byte estimates is done outside the timed interval. Query count is unchanged in this isolated comparison. `evaluate_all_alerts` batches latest-snapshot reads, verified with a 21-endpoint query-shape regression. Alert state reads intentionally remain close to their transactional transitions.

| Endpoints | `_decisions` sweep seconds, before → after | Rows, before → after | Logical payload bytes, before → after | SQL queries, before → after | Sampled process RSS peak, before → after |
|---:|---:|---:|---:|---:|---:|
| 100 | 0.373 → 0.384 (+2.9%) | 4,800 → 3,200 (-33.3%) | 11,256,000 → 912,000 (-91.9%) | 100 → 100 | 189,526,016 → 189,526,016 |
| 500 | 1.869 → 1.906 (+2.0%) | 24,000 → 16,000 (-33.3%) | 56,280,000 → 4,560,000 (-91.9%) | 500 → 500 | 252,915,712 → 252,862,464 |
| 1,000 | 3.744 → 3.855 (+3.0%) | 48,000 → 32,000 (-33.3%) | 112,560,000 → 9,120,000 (-91.9%) | 1,000 → 1,000 | 370,692,096 → 370,692,096 |

Decision and current-evidence structures were equal at each size. With only 48 snapshots and small synthetic payloads, projection overhead slightly outweighed the saved work and this microbenchmark was 2–3% slower. The production-shaped benchmark below measures the long-history, large-payload case that motivated this optimization. Sampled RSS values in this table are absolute process peaks in the same worker, not fresh-process memory comparisons.

## Final review corrections and production-shaped benchmark

- The small 100/500/1,000 endpoint benchmark now alternates actual execution order (`baseline` then `optimized`, then `optimized` then `baseline`) instead of reversing already-completed measurements. Its logical JSON-size calculations are outside the timed interval.
- Projection equivalence preserves whether `heartbeat_inventory` was non-empty even when it contains only fields that the alert evaluator does not project. This matters when `snapshot_source` is absent: `_inventory_timestamp()` must still take the heartbeat branch instead of falling back to the snapshot row timestamp.
- Regression coverage compares full and projected timestamps/evidence for absent source, empty heartbeat, non-empty unprojected heartbeat, and inherited evidence.
- `evaluate_all_alerts` now captures one evaluation timestamp and uses it for prefetched snapshots and later legacy/policy queries. Snapshots arriving after that cutoff cannot be combined with an older preloaded scope snapshot.
- A separate PostgreSQL benchmark runs the complete `evaluate_all_alerts(..., dry_run=True)` path, including legacy alerting, using 100 synthetic endpoints, 1,441 snapshots per endpoint, approximately 24 KB average JSON payloads, and larger samples. A pre-existing active alert exercises a recovery transition; the other synthetic endpoints exercise active alert decisions. It records sampled process RSS, queries, history rows and logical JSON materialization. JSON serialization is outside the timed evaluation.

### Full-evaluator PostgreSQL result (run 49874093483, PostgreSQL 17.12)

| Metric | Baseline full-row history | Optimized projection |
|---|---:|---:|
| `evaluate_all_alerts(..., dry_run=True)` time (median of 2) | 25.687 s | 9.340 s |
| History rows materialized across 100 endpoints | 144,100 | 100 |
| Logical JSON materialized, including latest-snapshot prefetch | 3,543,352,900 bytes | 2,520,600 bytes |
| SQL queries, including legacy path | 604 | 604 |
| Sampled process RSS peak | 216,514,560 bytes | 187,035,648 bytes |
| RSS increase above that sweep's starting RSS | 38,623,232 bytes | 4,096 bytes |

The synthetic payload average was 24,573 JSON bytes and the largest sample was 128,701 bytes. This workload produced a 63.6% lower evaluator time and 99.93% fewer logical JSON bytes. Baseline and optimized results were equal, including a recovery transition for an existing alert and creation decisions for endpoints with active disk breaches. The enabled/disabled policy set matches the production policy snapshot used to construct the benchmark. Execution order alternated between baseline-first and optimized-first. RSS was sampled every 5 ms in the same process; allocator reuse can affect per-sweep peaks, so the RSS comparison is indicative rather than a fresh-process memory guarantee.

This is the full alert evaluator, not the complete maintenance command. It supports the sub-60-second target for alert evaluation in this synthetic PostgreSQL workload, but does not prove the full production maintenance run will be below 60 seconds.

## Browser gate comparison

The final-head `Enrollment Identity` run 49874093594 on commit `38eaa20` failed the isolated browser comparison at `continuity_restore_after_command` with `browser_condition_timeout`; Chrome became ready in 422 ms, and process/profile cleanup succeeded. An earlier branch run 49871348058 on `513ffc8` timed out at `continuity_wait_for_command_start` after Chrome was ready in 340 ms. A workflow-dispatch run 49866607877 on unchanged `main` reproduced failures after launch: the isolated comparison timed out at `continuity_restore_after_command` after Chrome was ready in 526 ms, and the .NET/terminal E2E reported `cdp_timeout` at `chrome_session_enable` / `Network.setCookie` after Chrome was ready in 309 ms. Cleanup succeeded in these runs. This proves the browser gate failure class exists on clean `main` and the branch, but the underlying cause remains undetermined. The evidence does not support changing Terminal behavior or weakening the checks; no independent infrastructure correction is justified yet.

- Production `pg_stat_statements` was unavailable, so no per-query execution-time attribution exists.
- Historical per-task memory and CPU are not stored in `MaintenanceRun`; journal samples provide per-process totals only.
- Exact table growth rates and audit-event percentages were not measured. Do not infer retention requirements from a one-time table size or block sample.
- The new benchmark is synthetic and isolates inventory-history evaluation; it does not claim an end-to-end production maintenance result.

## Remaining measurement limits

## Follow-up recommendations

1. Review the PostgreSQL CI benchmark results for 100/500/1,000 endpoints and keep the decision-equivalence assertions as release gates.
2. Measure the complete optimized maintenance task on a representative isolated PostgreSQL copy before accepting the under-60-second target.
3. Separately approve any policy-retention or audit-retention proposal after confirming forensic, operational, and reconciliation requirements. This PR does not implement expunge or data compaction.
4. Treat changes to the five-minute timer as a separate operational decision; this PR does not alter frequency.

## Production regression diagnosis (2026-12-21, read-only)

Five natural cycles after deployment of `258ff7f99d6fcce0c5dfc10f5f740ee9e1d12b61` took 1,231.052, 1,234.805, 1,241.771, 1,246.821 and 1,251.083 seconds. The reported `evaluate_alerts` duration was approximately 1,232 seconds; the maintenance process reported 6.465 seconds CPU and a 151.7 MiB peak in the sampled cycle. No application write or schema change was made during this diagnosis.

Read-only PostgreSQL samples during a natural run showed repeated Django `FETCH FORWARD 1` commands. Some samples were waiting on `IO / DataFileRead`; no lock blocker was present. The one-row cursor came from streaming a query already limited to one candidate; that was unnecessary cursor overhead, not the 20-minute cause. The duration-history cursor uses batches of 32 projected rows. The main cost was the query plan: it had `LIMIT 1`, but its JSONB annotations were below the limit in the execution plan.

The post-sync CI run `50813801194` also had a current Windows E2E failure at `continuity_restore_after_command` (`browser_condition_timeout`); the synthetic terminal session was recorded as `closed/disconnected`. Chrome initialized in 328 ms and the separate CDP probe completed with process/profile cleanup. This was not a CDP initialization failure and is kept separate from the PostgreSQL regression.

For the production endpoint with 31,994 inventory snapshots, `EXPLAIN (ANALYZE, BUFFERS)` of the deployed projection query took 36,681.795 ms. Its plan performed a bitmap heap scan of all 31,994 endpoint rows, followed by top-N sort; the scan reported 1,844,923 shared-buffer hits and 94,416 reads. The `Sort` and heap scan carried the projected JSON values, causing repeated JSONB/TOAST reads before the one-row limit. This explains the transfer of work from the Python process to PostgreSQL and matches the observed low Python CPU, though it does not establish an exact per-task database-time sum.

An equivalent read-only plan using a primary-key candidate subquery, followed by the same JSONB projection only for the selected row, returned the same candidate in 205.219 ms for that endpoint. It reported 80 shared-buffer hits and 19,739 reads. Cache state differs between these sequential plans, so this is not a controlled end-to-end A/B measurement; it does demonstrate that separating candidate selection from JSON extraction removes the large TOAST work from the scan. The relation was approximately 522 MiB heap and 17 GiB total including indexes/TOAST; these are point-in-time sizes. Cumulative `pg_stat` counters are not cycle deltas. `pg_stat_statements` is not installed, so query-level historical totals are unavailable.

The per-endpoint implementation now uses an ordered primary-key subquery before evaluating projected fields. It first evaluates only the latest candidate and checks freshness; it reads history only if a fresh rule has a non-zero duration. The single candidate is fetched without a server-side cursor; multirow history still streams in bounded batches. Production `EXPLAIN (ANALYZE, BUFFERS)` also found a separate wide fleet-prefetch cost: the deployed sliced Django prefetch ranked 550,083 rows to return 96, with a full-model width of 882 bytes, 366,656 shared blocks read, and 4.624 seconds in that sample. A read-only plan for correlated latest-PK lookups took 27.285 ms, with 96 one-row index probes and 188 shared blocks read. Sequential plan cache conditions differ, so these values are diagnostic plan samples rather than a controlled end-to-end A/B. The code now uses the correlated lookup and hydrates only those selected rows. No migration, index, retention, timer or production data change is included. The full maintenance target below 60 seconds remains unproven until a corrected build is separately deployed and five natural cycles are measured.

The PostgreSQL regression benchmark includes a skewed endpoint with 32,000 large-payload snapshots, compares the pre-fix direct projection and the corrected candidate-first query, and records `EXPLAIN ANALYZE`, buffers, timing and result equivalence. The production fleet-prefetch change is covered by query-shape and snapshot-selection regressions; the next CI result should provide the updated full-evaluator benchmark after this change. No statement in this report attributes all 20-minute runtime to one query or equates shared-buffer reads with physical device reads. `pg_stat_statements` is unavailable, and query-level cycle totals are not recoverable from existing production stats.

### Scale regression found in CI run 50864704834

The follow-up benchmark exposed a different plan crossover that the previous report did not capture. On the 48-snapshot, small-payload workload, the per-endpoint candidate-ID subquery was slower than the direct bounded projection: 2.060 s versus 0.435 s at 100 endpoints, 44.150 s versus 2.225 s at 500, and 230.605 s versus 4.483 s at 1,000. Decision/evidence outputs were equivalent. The candidate query's correlated plan did unnecessary repeated primary-key probes for this short history. This disproves the assumption that candidate-first is faster for every history size.

The evaluator now takes a single grouped count of snapshots for the active fleet and chooses a query plan without changing candidate ordering, evidence, or policy semantics: short histories (at most 64 rows per endpoint) use bounded full-row reads, which CI measured faster than projected rows for this workload; longer histories retain candidate-ID-first projection to avoid detoasting large JSONB payloads before `LIMIT`. The 64-row crossover is an internal query-plan threshold, not a history truncation: selected results still use the same existing `HISTORY_LIMIT` and completeness checks. The benchmark test follows the actual fleet-count path.

### Hybrid-plan PostgreSQL result (run 50872296609, head 8c55871)

The 48-row short-history sweep now matches the full-row baseline in both query count and payload volume, with equivalent decisions. Median timings on PostgreSQL 17.12 were 0.233/1.167/2.349 seconds for the hybrid path versus 0.225/1.149/2.344 seconds for full-row baseline at 100/500/1,000 endpoints. The short-history branch therefore avoids the candidate-first 230.605-second result previously observed at 1,000 endpoints without claiming a speedup over an already-cheap baseline.

For the complete `evaluate_all_alerts(..., dry_run=True)` case, 100 endpoints × 1,441 snapshots and the same roughly 24.6 KB payload mix measured 18.116 seconds baseline and 6.778 seconds optimized, with exact decision equivalence. History-row materialization fell from 144,100 to 100; logical JSON materialization from 3,543,352,900 to 2,520,600 bytes; SQL count remained 605 (the grouped count is included in both measured paths). For the single 32,000-row skew endpoint, the candidate-first projection plan took 39.632 ms versus 1,195.281 ms for direct JSON projection in this sequential sample, with selected result equivalence. Cache state still differs between these plan runs; these results are diagnostic and synthetic, not production wall-clock guarantees.
