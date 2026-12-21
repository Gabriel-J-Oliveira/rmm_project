import gc
import hashlib
import json
import os
import random
from threading import Event, Thread
from statistics import median
import time
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection
from django.db.models import Subquery
from django.test import TestCase
from django.utils import timezone

from agents.alert_policy_engine import (
    HISTORY_LIMIT, TYPES, _breach, _decisions, _evidence, _inventory_projection_expressions,
    _projected_inventory_rows,
)
from agents.alerting import evaluate_all_alerts
from agents.models import AgentMachine, AlertPolicy, EndpointAlert, InventorySnapshot


class QueryCounter:
    def __init__(self):
        self.count = 0

    def __call__(self, execute, sql, params, many, context):
        self.count += 1
        return execute(sql, params, many, context)


class RssPeakSampler:
    """Sample this Linux CI process RSS without serializing benchmark payloads."""
    def __init__(self, interval_seconds=0.005):
        self.interval_seconds = interval_seconds
        self.stop_event = Event()
        self.start_bytes = 0
        self.peak_bytes = 0
        self.thread = None

    @staticmethod
    def read_rss_bytes():
        with open('/proc/self/statm', encoding='ascii') as statm:
            resident_pages = int(statm.read().split()[1])
        return resident_pages * os.sysconf('SC_PAGE_SIZE')

    def __enter__(self):
        self.start_bytes = self.read_rss_bytes()
        self.peak_bytes = self.start_bytes

        def sample():
            while not self.stop_event.wait(self.interval_seconds):
                self.peak_bytes = max(self.peak_bytes, self.read_rss_bytes())

        self.thread = Thread(target=sample, name='alert-benchmark-rss', daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.stop_event.set()
        self.thread.join()
        self.peak_bytes = max(self.peak_bytes, self.read_rss_bytes())


@skipUnless(os.environ.get('NIGHTOWL_RUN_ALERT_BENCHMARKS') == '1', 'Dedicated PostgreSQL benchmark only.')
class AlertPolicyPerformancePostgreSQLTests(TestCase):
    databases = {'default'}

    def test_full_evaluate_alerts_100_endpoints_24kb_1441_snapshot_comparison(self):
        """Compare the legacy full-row sweep with the full optimized evaluator."""
        if connection.vendor != 'postgresql':
            self.skipTest('Benchmark requires PostgreSQL; SQLite is not a substitute.')

        now = timezone.now().replace(second=0, microsecond=0)
        endpoint_count = 100
        snapshot_count = HISTORY_LIMIT
        generator = random.Random(491216)
        padding_normal = ''.join(generator.choices('abcdef0123456789', k=23800))
        padding_large = ''.join(generator.choices('abcdef0123456789', k=128000))
        options = {
            'offline_warning_hours': 1, 'offline_critical_hours': 24,
            'disk_critical_free_percent': 10, 'disk_warning_free_percent': 15,
            'uptime_warning_days': 15, 'uptime_critical_days': 30,
            'stale_inventory_hours': 24,
        }
        policies = list(AlertPolicy.objects.prefetch_related('endpoints'))
        inventory_rules = [rule for rule in policies if rule.metric in ('disk', 'uptime', 'antivirus')]
        self.assertTrue(inventory_rules, 'Expected seeded inventory alert policies in the test database.')

        endpoints = [AgentMachine(
            hostname=f'alert-full-{index:03d}',
            agent_token_hash=hashlib.sha256(f'alert-full-{index:03d}'.encode()).hexdigest(),
            status=AgentMachine.STATUS_ONLINE, last_seen_at=now,
        ) for index in range(endpoint_count)]
        AgentMachine.objects.bulk_create(endpoints, batch_size=100)
        endpoints = list(AgentMachine.objects.filter(hostname__startswith='alert-full-').order_by('hostname'))
        full_bytes_by_age = {}
        large_age = snapshot_count - 1

        for endpoint in endpoints:
            batch = []
            for age in range(snapshot_count):
                at = now - timedelta(minutes=age)
                padding = padding_large if age == large_age else padding_normal
                raw_payload = {
                    'snapshot_source': 'collection',
                    'synthetic_age_minutes': age,
                    'collections': {
                        'disk': {'collected_at': at.isoformat()},
                        'system': {'collected_at': at.isoformat()},
                        'security': {'collected_at': at.isoformat()},
                    },
                    'inventory_observations': {
                        'disk': {'status': 'available'},
                        'system': {'status': 'available'},
                        'security': {'status': 'available'},
                    },
                    'synthetic_payload_padding': padding,
                }
                disks = [
                    {'name': f'{letter}:', 'size_bytes': 1_000_000_000_000,
                     'free_bytes': 500_000_000_000 if endpoint.hostname.endswith('-000')
                     else 50_000_000_000}
                    for letter in ('C', 'D', 'E')
                ]
                if age not in full_bytes_by_age:
                    raw_bytes = len(json.dumps(raw_payload, separators=(',', ':')))
                    disks_bytes = len(json.dumps(disks, separators=(',', ':')))
                    defender = {
                        'enabled': True, 'real_time_protection_enabled': True,
                        'raw': {'defender_present': True, 'state': 'present'},
                    }
                    installed_software = []
                    ips = []
                    full_bytes_by_age[age] = (
                        raw_bytes + disks_bytes
                        + len(json.dumps(defender, separators=(',', ':')))
                        + len(json.dumps(installed_software, separators=(',', ':')))
                        + len(json.dumps(ips, separators=(',', ':')))
                    )
                batch.append(InventorySnapshot(
                    machine=endpoint, hostname=endpoint.hostname,
                    collected_at=at, received_at=at,
                    disks=disks, uptime_seconds=40 * 86400,
                    defender_status={
                        'enabled': True, 'real_time_protection_enabled': True,
                        'raw': {'defender_present': True, 'state': 'present'},
                    },
                    installed_software=[], raw_payload=raw_payload,
                ))
                if len(batch) == 200:
                    InventorySnapshot.objects.bulk_create(batch, batch_size=200)
                    batch.clear()
            if batch:
                InventorySnapshot.objects.bulk_create(batch, batch_size=200)

        EndpointAlert.objects.create(
            endpoint=endpoints[0], alert_type='disk_low', severity=EndpointAlert.SEVERITY_WARNING,
            title='Synthetic active alert', description='Existing alert to exercise recovery transition.',
            status=EndpointAlert.STATUS_OPEN, first_seen_at=now - timedelta(minutes=10),
            last_seen_at=now - timedelta(minutes=1), source='alert_policy',
            metadata={
                'dedupe_key': 'disk_low:C:', 'policy': 'disk-critical',
                'reading_at': (now - timedelta(minutes=1)).isoformat(),
                'quality': 'current', 'notify_visual': True, 'notify_sound': False,
            },
        )

        self.assertEqual(
            InventorySnapshot.objects.filter(machine__hostname__startswith='alert-full-').count(),
            endpoint_count * snapshot_count,
        )
        logical_total = endpoint_count * sum(full_bytes_by_age.values())
        logical_average = logical_total / (endpoint_count * snapshot_count)
        self.assertGreaterEqual(logical_average, 23_000)
        self.assertLessEqual(logical_average, 26_000)
        self.assertGreater(max(full_bytes_by_age.values()), 128_000)

        projected_sample = _projected_inventory_rows(
            endpoints[0], inventory_rules, latest=None, now=now,
        )[0]
        projected_row_bytes = len(json.dumps(
            projected_sample.raw_payload, separators=(',', ':')
        )) + sum(len(json.dumps(value, separators=(',', ':'))) for value in (
            projected_sample.disks, projected_sample.defender_status,
            projected_sample.installed_software,
        ))
        latest_prefetch_bytes = full_bytes_by_age[0] * endpoint_count

        baseline_rows = 0
        baseline_bytes = 0
        optimized_rows = 0
        optimized_bytes = 0
        original_projection = _projected_inventory_rows

        def baseline_full_history(endpoint, metrics, *, latest, now):
            nonlocal baseline_rows, baseline_bytes
            if not metrics:
                return []
            rows = list(endpoint.inventory_snapshots.filter(
                collected_at__lte=now,
            ).order_by('-collected_at', '-received_at')[:HISTORY_LIMIT])
            baseline_rows += len(rows)
            for row in rows:
                # Fixture creation takes minutes. Use its explicit age marker
                # for materialization accounting, not wall-clock drift.
                age = row.raw_payload['synthetic_age_minutes']
                baseline_bytes += full_bytes_by_age[age]
            return rows

        def optimized_projection(endpoint, metrics, *, latest, now):
            nonlocal optimized_rows, optimized_bytes
            rows = original_projection(endpoint, metrics, latest=latest, now=now)
            optimized_rows += len(rows)
            optimized_bytes += len(rows) * projected_row_bytes
            return rows

        def measure(sweep_name):
            gc.collect()
            query_counter = QueryCounter()
            started = time.perf_counter()
            with RssPeakSampler() as rss, connection.execute_wrapper(query_counter):
                result = evaluate_all_alerts(options, dry_run=True)
            return {
                'seconds': time.perf_counter() - started,
                'queries': query_counter.count,
                'rss_start_bytes': rss.start_bytes,
                'peak_rss_bytes': rss.peak_bytes,
                'peak_rss_delta_bytes': max(0, rss.peak_bytes - rss.start_bytes),
                'result': result,
                'sweep': sweep_name,
            }

        samples = {'baseline': [], 'optimized': []}
        execution_orders = []
        for iteration in range(2):
            order = (
                ('baseline', 'optimized') if iteration == 0 else ('optimized', 'baseline')
            )
            execution_orders.append(list(order))
            for sweep_name in order:
                if sweep_name == 'baseline':
                    baseline_rows = baseline_bytes = 0
                    with patch('agents.alert_policy_engine._projected_inventory_rows', side_effect=baseline_full_history):
                        measured = measure(sweep_name)
                    measured['history_rows'] = baseline_rows
                    measured['logical_materialized_json_bytes'] = (
                        baseline_bytes + latest_prefetch_bytes
                    )
                else:
                    optimized_rows = optimized_bytes = 0
                    with patch('agents.alert_policy_engine._projected_inventory_rows', side_effect=optimized_projection):
                        measured = measure(sweep_name)
                    measured['history_rows'] = optimized_rows
                    measured['logical_materialized_json_bytes'] = (
                        optimized_bytes + latest_prefetch_bytes
                    )
                samples[sweep_name].append(measured)
            self.assertEqual(samples['baseline'][-1]['result'], samples['optimized'][-1]['result'])

        def summary(rows):
            return {
                field: round(median(row[field] for row in rows), 3)
                if field == 'seconds' else int(median(row[field] for row in rows))
                for field in (
                    'seconds', 'queries', 'history_rows', 'rss_start_bytes', 'peak_rss_bytes',
                    'peak_rss_delta_bytes', 'logical_materialized_json_bytes',
                )
            }

        baseline_summary = summary(samples['baseline'])
        optimized_summary = summary(samples['optimized'])
        self.assertLess(optimized_rows, baseline_rows)
        self.assertEqual(samples['baseline'][0]['result'].resolved, 1)
        self.assertEqual(samples['optimized'][0]['result'].resolved, 1)
        self.assertTrue(samples['baseline'][0]['result'].created)
        self.assertLess(
            optimized_summary['logical_materialized_json_bytes'],
            baseline_summary['logical_materialized_json_bytes'],
        )
        print('ALERT_POLICY_FULL_EVALUATE_ALERTS_BENCHMARK=' + json.dumps({
            'database': connection.vendor,
            'endpoints': endpoint_count,
            'snapshots_per_endpoint': snapshot_count,
            'average_full_snapshot_json_bytes': round(logical_average),
            'largest_full_snapshot_json_bytes': max(full_bytes_by_age.values()),
            'policy_configuration': [{
                'key': rule.key, 'metric': rule.metric, 'enabled': rule.enabled,
                'duration_minutes': rule.duration_minutes, 'max_age_minutes': rule.max_age_minutes,
            } for rule in policies],
            'repetitions': 2,
            'reported_statistic': 'median',
            'execution_orders': execution_orders,
            'serialization_included_in_timing': False,
            'baseline': baseline_summary,
            'optimized': optimized_summary,
            'decision_equivalence': all(
                samples['baseline'][index]['result'] == samples['optimized'][index]['result']
                for index in range(2)
            ),
        }, sort_keys=True))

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
            for endpoint in endpoints:
                # Model the one-time fleet count annotation used by
                # evaluate_all_alerts to select the direct short-history plan.
                endpoint._alert_snapshot_count = 48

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

            representative_full = endpoints[0].inventory_snapshots.order_by(
                '-collected_at', '-received_at').first()
            full_row_logical_bytes = len(json.dumps(
                representative_full.raw_payload, separators=(',', ':'))
            ) + len(json.dumps(representative_full.disks, separators=(',', ':')))
            representative_projected = _projected_inventory_rows(
                endpoints[0], [rule], latest=None, now=now,
            )[0]
            projected_row_logical_bytes = len(json.dumps(
                representative_projected.raw_payload, separators=(',', ':'))
            ) + len(json.dumps(representative_projected.disks, separators=(',', ':')))

            def baseline_sweep():
                rows_read = 0
                decisions = {}
                for endpoint in endpoints:
                    rows = list(endpoint.inventory_snapshots.filter(
                        collected_at__lte=now,
                    ).order_by('-collected_at', '-received_at')[:1441])
                    rows_read += len(rows)
                    firing, current = {}, {}
                    for resource, readings in _evidence(rule, endpoint, [], rows, [], now).items():
                        if not readings:
                            continue
                        key = f'{TYPES[rule.metric]}:{resource}' if resource else TYPES[rule.metric]
                        current[key, rule.pk] = (readings[0], rule.recovery_threshold)
                        if rule.enabled and _breach(readings, rule.threshold, rule.duration_minutes):
                            firing.setdefault(key, (rule, resource, readings[0]))
                    decisions[endpoint.pk] = firing, current
                return rows_read, decisions

            def optimized_sweep():
                totals = {'rows': 0}
                decisions = {}
                original = _projected_inventory_rows

                def measured_projection(*args, **kwargs):
                    rows = original(*args, **kwargs)
                    totals['rows'] += len(rows)
                    return rows

                with patch('agents.alert_policy_engine._projected_inventory_rows', side_effect=measured_projection):
                    for endpoint in endpoints:
                        decisions[endpoint.pk] = _decisions(endpoint, [rule], now)
                return totals['rows'], decisions

            def measure(sweep):
                gc.collect()
                query_counter = QueryCounter()
                started = time.perf_counter()
                with RssPeakSampler() as rss:
                    with connection.execute_wrapper(query_counter):
                        rows_read, decisions = sweep()
                    seconds = time.perf_counter() - started
                return {
                    'seconds': seconds, 'queries': query_counter.count,
                    'rows': rows_read, 'peak_rss_bytes': rss.peak_bytes, 'decisions': decisions,
                }

            baseline_samples, optimized_samples = [], []
            execution_orders = []
            for iteration in range(3):
                order = (
                    [('baseline', baseline_sweep), ('optimized', optimized_sweep)]
                    if iteration % 2 == 0 else
                    [('optimized', optimized_sweep), ('baseline', baseline_sweep)]
                )
                measured = {}
                execution_orders.append([name for name, _sweep in order])
                for name, sweep in order:
                    measured[name] = measure(sweep)
                baseline, optimized = measured['baseline'], measured['optimized']
                baseline['logical_payload_bytes'] = baseline['rows'] * full_row_logical_bytes
                optimized['logical_payload_bytes'] = optimized['rows'] * projected_row_logical_bytes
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
                for key in ('seconds', 'queries', 'rows', 'logical_payload_bytes', 'peak_rss_bytes'):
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
                'projection_plan': 'direct_bounded_rows_for_histories_at_or_below_64',
                'repetitions': 3,
                'reported_statistic': 'median',
                'execution_orders': execution_orders,
                'baseline': baseline_summary,
                'optimized': optimized_summary,
                'decision_equivalence': True,
            }, sort_keys=True))

    def test_production_skewed_latest_projection_avoids_jsonb_toast_before_limit(self):
        """Reproduce the production heavy-tail endpoint and compare its SQL plan."""
        if connection.vendor != 'postgresql':
            self.skipTest('Benchmark requires PostgreSQL; SQLite is not a substitute.')

        now = timezone.now().replace(second=0, microsecond=0)
        snapshot_count = 32_000
        generator = random.Random(20261221)
        padding = ''.join(generator.choices('abcdef0123456789', k=23_800))
        endpoint = AgentMachine.objects.create(
            hostname='alert-production-skew-32000',
            agent_token_hash=hashlib.sha256(b'alert-production-skew-32000').hexdigest(),
            status=AgentMachine.STATUS_ONLINE,
            last_seen_at=now,
        )
        snapshots = []
        for age in range(snapshot_count):
            at = now - timedelta(minutes=age)
            snapshots.append(InventorySnapshot(
                machine=endpoint,
                hostname=endpoint.hostname,
                collected_at=at,
                received_at=at,
                uptime_seconds=age * 60,
                disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': 5}],
                raw_payload={
                    'snapshot_source': 'collection',
                    'collections': {
                        'disk': {'collected_at': at.isoformat()},
                        'system': {'collected_at': at.isoformat()},
                    },
                    'inventory_observations': {
                        'disk': {'status': 'available'},
                        'system': {'status': 'available'},
                    },
                    'synthetic_payload_padding': padding,
                },
            ))
            if len(snapshots) == 500:
                InventorySnapshot.objects.bulk_create(snapshots, batch_size=500)
                snapshots.clear()
        if snapshots:
            InventorySnapshot.objects.bulk_create(snapshots, batch_size=500)

        annotations, fields = _inventory_projection_expressions({'disk', 'uptime'})
        direct_candidates = endpoint.inventory_snapshots.filter(collected_at__lte=now)
        baseline_query = direct_candidates.annotate(**annotations).order_by(
            '-collected_at', '-received_at')[:1].values(*fields, *annotations.keys())
        candidate_ids = direct_candidates.order_by('-collected_at', '-received_at').values('pk')[:1]
        optimized_query = InventorySnapshot.objects.filter(pk__in=Subquery(candidate_ids)).annotate(
            **annotations,
        ).order_by('-collected_at', '-received_at')[:1].values(*fields, *annotations.keys())

        samples = {'baseline': [], 'optimized': []}

        def measure(queryset):
            counter = QueryCounter()
            started = time.perf_counter()
            with connection.execute_wrapper(counter):
                rows = list(queryset.all())
            return {'seconds': time.perf_counter() - started, 'queries': counter.count, 'rows': rows}

        for order in (('baseline', 'optimized'), ('optimized', 'baseline')):
            for name in order:
                measured = measure(baseline_query if name == 'baseline' else optimized_query)
                samples[name].append(measured)
        self.assertEqual(samples['baseline'][0]['rows'], samples['optimized'][0]['rows'])
        self.assertEqual(samples['baseline'][1]['rows'], samples['optimized'][1]['rows'])

        baseline_plan = baseline_query.explain(analyze=True, buffers=True)
        optimized_plan = optimized_query.explain(analyze=True, buffers=True)
        print('ALERT_POLICY_PRODUCTION_SKEW_BENCHMARK=' + json.dumps({
            'database': connection.vendor,
            'snapshots_for_one_endpoint': snapshot_count,
            'logical_payload_bytes_per_snapshot': len(json.dumps(
                {'synthetic_payload_padding': padding}, separators=(',', ':'),
            )),
            'execution_orders': [['baseline', 'optimized'], ['optimized', 'baseline']],
            'baseline_seconds': round(median(item['seconds'] for item in samples['baseline']), 3),
            'optimized_seconds': round(median(item['seconds'] for item in samples['optimized']), 3),
            'baseline_queries': int(median(item['queries'] for item in samples['baseline'])),
            'optimized_queries': int(median(item['queries'] for item in samples['optimized'])),
            'decision_equivalence': True,
            'baseline_explain_analyze_buffers': baseline_plan,
            'optimized_explain_analyze_buffers': optimized_plan,
        }, sort_keys=True))
