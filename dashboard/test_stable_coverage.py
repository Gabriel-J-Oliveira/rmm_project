import uuid
from time import perf_counter
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from agents.models import (AgentMachine, AgentRolloutAttempt, AgentRolloutCampaign,
                           AgentRolloutCoverageRound, AgentRolloutTarget)
from agents.services import publish_agent_release
from agents.test_stable_coverage import CoverageFixture


@override_settings(NIGHTOWL_STABLE_DESKTOP_ROLLOUT_ENABLED=True,
                   NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED=True,
                   NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED=True)
class StableCoverageApiTests(CoverageFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.actor)

    def test_coverage_page_is_added_without_replacing_campaign_controls(self):
        response = self.client.get(reverse('agent-rollouts'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Cobertura Stable')
        self.assertContains(response, 'rollout-control-form')
        self.assertContains(response, 'campaigns-panel')

    def test_empty_release_scope_is_not_reported_as_full_coverage(self):
        empty_release = self.newer(status='published')
        response = self.client.get(reverse('api-stable-coverage'), {'release': str(empty_release.pk)})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['release']['id'], str(empty_release.pk))
        self.assertEqual(payload['summary']['eligible'], 0)
        self.assertIsNone(payload['summary']['percentage'])
        self.assertEqual(payload['summary']['covered'], 0)
        self.assertEqual(payload['scope'], 'observed_only')

    def test_permission_is_required_for_read_apis(self):
        user = get_user_model().objects.create_user('stable-readonly')
        self.client.force_login(user)
        response = self.client.get(reverse('api-stable-coverage'))
        self.assertEqual(response.status_code, 403)

    def test_pagination_and_invalid_filters_are_read_only(self):
        job_count = self.original.targets.filter(agent_job__isnull=False).count()
        response = self.client.get(reverse('api-stable-coverage'), {
            'release': str(self.release.pk), 'page_size': 1, 'state': 'not-a-state',
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.original.targets.filter(agent_job__isnull=False).count(), job_count)
        self.assertEqual(self.client.get(reverse('api-stable-coverage-attempts',
                                                 args=[self.release.pk, uuid.uuid4()])).status_code, 404)

    def test_approved_target_deduplicates_observation_and_history_survives_offline(self):
        target = self.original.targets.filter(eligibility_at_selection=True).first()
        endpoint = target.endpoint
        AgentRolloutTarget.objects.filter(pk=target.pk).update(
            state='already_current', completed_at=timezone.now())
        AgentMachine.objects.filter(pk=endpoint.pk).update(status=AgentMachine.STATUS_OFFLINE)
        excluded_endpoint = self.clone()
        AgentMachine.objects.filter(pk=excluded_endpoint.pk).update(hostname='STABLE-EXCLUDED-SYNTHETIC')
        AgentRolloutCoverageRound.objects.create(
            campaign=self.original, sequence=1, cohort_schema=1, cohort_hash='a' * 64,
            evaluated_at=timezone.now(), target_snapshot=[
                {'endpoint_id': str(endpoint.pk), 'version': 'old', 'outcome': 'included', 'reason': 'round_duplicate'},
                {'endpoint_id': str(excluded_endpoint.pk), 'version': 'old', 'outcome': 'excluded', 'reason': 'protected_group'},
            ], reason='synthetic', total_candidates=2, eligible_count=1, excluded_count=1,
            already_current_count=0, created_by=self.actor,
        )

        payload = self.client.get(reverse('api-stable-coverage'), {'release': str(self.release.pk)}).json()

        self.assertEqual(payload['summary']['observed'], 2)
        self.assertEqual(payload['summary']['eligible'], 1)
        self.assertEqual(payload['summary']['covered'], 1)
        covered = next(item for item in payload['items'] if item['id'] == str(endpoint.pk))
        self.assertEqual(covered['state'], 'already_current')
        self.assertEqual(covered['heartbeat'], 'offline')
        self.assertEqual(payload['summary']['counts']['excluded'], 1)

    def test_included_observation_without_target_links_to_execution_campaign(self):
        self.complete(self.original)
        executor = AgentRolloutCampaign.objects.create(
            release=self.release, release_snapshot={'stable_desktop_profile': True,
                                                    'stable_coverage_origin_id': str(self.original.pk)},
            channel_snapshot=self.release.channel, cohort_schema=1, cohort_hash='b' * 64,
            preview_generated_at=timezone.now(), freshness_seconds=900, target_group_ids_snapshot=[],
            wave_plan=[], total_candidates=0, eligible_count=0, excluded_count=0,
            created_by=self.actor, administrative_reason='Synthetic complementary execution campaign',
        )
        endpoint = self.clone()
        AgentRolloutCoverageRound.objects.create(
            campaign=self.original, execution_campaign=executor, sequence=1, cohort_schema=1,
            cohort_hash='c' * 64, evaluated_at=timezone.now(),
            target_snapshot=[{'endpoint_id': str(endpoint.pk), 'version': '0.9.0',
                              'outcome': 'included', 'reason': 'stable_catch_up_eligible'}],
            reason='synthetic round', total_candidates=1, eligible_count=1,
            excluded_count=0, already_current_count=0, created_by=self.actor,
        )

        payload = self.client.get(reverse('api-stable-coverage'), {'release': str(self.release.pk)}).json()

        item = next(row for row in payload['items'] if row['id'] == str(endpoint.pk))
        self.assertEqual(item['state'], 'awaiting_dispatch')
        self.assertEqual(item['campaign_id'], str(executor.pk))
        self.assertEqual(payload['summary']['eligible'], 2)
        rounds = self.client.get(reverse('api-stable-coverage-rounds', args=[self.release.pk])).json()
        self.assertEqual(rounds['items'][0]['execution_campaign']['id'], str(executor.pk))
        self.assertNotIn('target_snapshot', rounds['items'][0])

    def test_attempt_history_is_bounded_and_sanitizes_free_form_evidence(self):
        target = self.original.targets.filter(eligibility_at_selection=True).first()
        self.assertIsNotNone(target)
        for ordinal in range(1, 5):
            AgentRolloutAttempt.objects.create(
                target=target, ordinal=ordinal, outcome='retry_scheduled',
                reason_code=f'download_failure_{ordinal}', retry_after=timezone.now() + timedelta(minutes=ordinal),
                evidence={'health_confirmed': True, 'credential': 'never-return-this',
                          'stdout': 'private terminal output'},
            )
        response = self.client.get(reverse('api-stable-coverage-attempts', args=[self.release.pk, target.pk]))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload['items']), 4)
        self.assertEqual(payload['items'][0]['evidence'], {'health_confirmed': True})
        self.assertNotContains(response, 'never-return-this')
        self.assertNotContains(response, 'private terminal output')

    def test_projection_paginates_a_thousand_synthetic_endpoints_with_bounded_queries(self):
        now = timezone.now()
        AgentMachine.objects.filter(pk=self.machine.pk).update(update_channel='development')
        endpoints = AgentMachine.objects.bulk_create([AgentMachine(
            hostname=f'STABLE-SYNTH-{index:04d}', machine_id=str(uuid.uuid4()),
            agent_token_hash=f'{index + 1:064x}', status=AgentMachine.STATUS_ONLINE,
            last_seen_at=now, agent_version='0.0.9', updater_version='0.1.1.0-rc38',
            agent_lifecycle_status='installed', update_channel=AgentMachine.UPDATE_CHANNEL_STABLE,
            update_policy=AgentMachine.UPDATE_POLICY_AUTOMATIC, auto_update_enabled=True,
            os_name='Microsoft Windows 11 Pro', manufacturer='Synthetic', model='Desktop',
        ) for index in range(1000)], batch_size=250)
        self.group.endpoints.add(*endpoints)
        release = self.newer(status='draft')
        release = publish_agent_release(release, self.actor, 'Synthetic 1000 endpoint benchmark',
                                        rollout_percentage=100, rollout_paused=False)
        campaign = AgentRolloutCampaign.objects.get(release=release)
        self.assertEqual(campaign.eligible_count, 1000,
                         list(campaign.targets.values_list('reason_code', flat=True).distinct()))

        started = perf_counter()
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse('api-stable-coverage'), {
                'release': str(release.pk), 'page_size': 50,
            })
        elapsed = perf_counter() - started
        payload = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload['summary']['eligible'], 1000,
                         (payload['release'], payload['campaign'], payload['summary']))
        self.assertEqual(payload['summary']['counts']['excluded'], 1)
        self.assertEqual(len(payload['items']), 50)
        self.assertEqual(payload['pagination']['total'], 1001)
        self.assertLessEqual(len(captured), 16, [query['sql'] for query in captured.captured_queries])
        print(f'Stable coverage synthetic benchmark: endpoints=1000 page_size=50 queries={len(captured)} api_seconds={elapsed:.4f}')
