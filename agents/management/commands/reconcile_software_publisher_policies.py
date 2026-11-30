import json

from django.core.management.base import BaseCommand

from agents.software_publisher_policy import reconcile_publisher_policy_sync


class Command(BaseCommand):
    help = 'Reconcile centrally signed software publisher policies through existing internal jobs.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--limit', type=int, default=200)

    def handle(self, *args, **options):
        result = reconcile_publisher_policy_sync(limit=options['limit'], dry_run=options['dry_run'])
        self.stdout.write(json.dumps(result, sort_keys=True))
