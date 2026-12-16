import gc
import hashlib
import json
import os
import random
from statistics import median
import time
import tracemalloc
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from agents.alert_policy_engine import (
    TYPES, _breach, _decisions, _evidence, _projected_inventory_rows,
)
from agents.models import AgentMachine, AlertPolicy, InventorySnapshot


class QueryCounter:
    def __init__(self):
        self.count = 0

    def __call__(self, execute, sql, params, many, context):
        self.count += 1
        return execute(sql, params, many, context)


@skipUnless(os.environ.get('NIGHTOWL_RUN_ALERT_BENCHMARKS') == '1', 'Dedicated PostgreSQL benchmark only.')
class AlertPolicyPerformancePostgreSQLTests(TestCase):
    databases = {'default'}

    def test_projected_history_benchmark_100_500_1000_endpoints(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Benchmark requires PostgreSQL; SQLite is not a substitute.')

        now = timezone.now().replace(second=0, microsecond=0)
        rule = AlertPolicy.objects.get(pk='disk-critical')
        rule.enabled = True
        rule.threshold = 80
        rule.recovery_threshold = 70
        rule.duration_minutes = 5
        rule.max_age_minutes = 60
        rule.save(update_fields=['enabled', 'threshold', 'recovery_threshold', 'duration_minutes', 'max_age_minutes'])
        generator = random.Random(491208)

        for endpoint_count in (100, 500, 1000):
            endpoints = [AgentMachine(
                hostname=f'alert-bench-{endpoint_count}-{index}',
                agent_token_hash=hashlib.sha256(f'alert-bench-{endpoint_count}-{index}'.encode()).hexdigest(),
                status=AgentMachine.STATUS_ONLINE,
                last_seen_at=now,
            ) for index in range(endpoint_count)]
            AgentMachine.objects.bulk_create(endpoints, batch_size=500)
            endpoints = list(AgentMachine.objects.filter(
                hostname__startswith=f'alert-bench-{endpoint_count}-',
            ).order_by('hostname'))

            snapshots = []
            for endpoint in endpoints:
                for age in range(48):
                    at = now - timedelta(minutes=age)
                    snapshots.append(InventorySnapshot(
                        machine=endpoint, hostname=endpoint.hostname, collected_at=at, received_at=at,
                        disks=[{'name': 'C:', 'size_bytes': 100_000, 'free_bytes': 10_000}],
                        raw_payload={
                            'snapshot_source': 'heartbeat',
                            'heartbeat_inventory': {'observed_fields': ['disks']},
                            'inventory_observations': {'disk': {'status': 'available'}},
                            'collections': {'disk': {'collected_at': at.isoformat()}},
                            'synthetic_raw_payload_padding': generator.randbytes(1024).hex(),
                        },
                    ))
            InventorySnapshot.objects.bulk_create(snapshots, batch_size=500)

            def baseline_sweep():
                rows_read = 0
                logical_bytes = 0
                decisions = {}
                for endpoint in endpoints:
                    rows = list(endpoint.inventory_snapshots.filter(
                        collected_at__lte=now,
                    ).order_by('-collected_at', '-received_at')[:1441])
                    rows_read += len(rows)
                    logical_bytes += sum(
                        len(json.dumps(row.raw_payload, separators=(',', ':')))
                        + len(json.dumps(row.disks, separators=(',', ':')))
                        for row in rows
                    )
                    firing, current = {}, {}
                    for resource, readings in _evidence(rule, endpoint, [], rows, [], now).items():
                        if not readings:
                            continue
                        key = f'{TYPES[rule.metric]}:{resource}' if resource else TYPES[rule.metric]
                        current[key, rule.pk] = (readings[0], rule.recovery_threshold)
                        if rule.enabled and _breach(readings, rule.threshold, rule.duration_minutes):
                            firing.setdefault(key, (rule, resource, readings[0]))
                    decisions[endpoint.pk] = firing, current
                return rows_read, logical_bytes, decisions

            def optimized_sweep():
                totals = {'rows': 0, 'logical_bytes': 0}
                decisions = {}
                original = _projected_inventory_rows

                def measured_projection(*args, **kwargs):
                    rows = original(*args, **kwargs)
                    totals['rows'] += len(rows)
                    totals['logical_bytes'] += sum(
                        len(json.dumps(row.raw_payload, separators=(',', ':')))
                        + len(json.dumps(row.disks, separators=(',', ':')))
                        for row in rows
                    )
                    return rows

                with patch('agents.alert_policy_engine._projected_inventory_rows', side_effect=measured_projection):
                    for endpoint in endpoints:
                        decisions[endpoint.pk] = _decisions(endpoint, [rule], now)
                return totals['rows'], totals['logical_bytes'], decisions

            def measure(sweep):
                gc.collect()
                tracemalloc.start()
                query_counter = QueryCounter()
                started = time.perf_counter()
                try:
                    with connection.execute_wrapper(query_counter):
                        rows_read, logical_bytes, decisions = sweep()
                    seconds = time.perf_counter() - started
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                return {
                    'seconds': seconds, 'queries': query_counter.count,
                    'rows': rows_read, 'logical_payload_bytes': logical_bytes,
                    'peak_python_bytes': peak, 'decisions': decisions,
                }

            baseline_samples, optimized_samples = [], []
            for iteration in range(3):
                measured = [measure(baseline_sweep), measure(optimized_sweep)]
                if iteration % 2:
                    measured.reverse()
                baseline, optimized = measured if iteration % 2 == 0 else (measured[1], measured[0])
                baseline_samples.append(baseline)
                optimized_samples.append(optimized)
                self.assertEqual(baseline['decisions'], optimized['decisions'])
            self.assertTrue(all(
                firing for firing, _current in baseline_samples[0]['decisions'].values()
            ))
            self.assertLess(optimized_samples[0]['rows'], baseline_samples[0]['rows'])
            self.assertLess(
                optimized_samples[0]['logical_payload_bytes'],
                baseline_samples[0]['logical_payload_bytes'],
            )

            def benchmark_summary(samples):
                result = {}
                for key in ('seconds', 'queries', 'rows', 'logical_payload_bytes', 'peak_python_bytes'):
                    result[key] = round(median(sample[key] for sample in samples), 3) if key == 'seconds' else int(
                        median(sample[key] for sample in samples)
                    )
                return result

            baseline_summary = benchmark_summary(baseline_samples)
            optimized_summary = benchmark_summary(optimized_samples)
            print('ALERT_POLICY_BENCHMARK=' + json.dumps({
                'database': connection.vendor,
                'endpoints': endpoint_count,
                'snapshots_per_endpoint': 48,
                'duration_minutes': rule.duration_minutes,
                'max_age_minutes': rule.max_age_minutes,
                'repetitions': 3,
                'reported_statistic': 'median',
                'baseline': baseline_summary,
                'optimized': optimized_summary,
                'decision_equivalence': True,
            }, sort_keys=True))

