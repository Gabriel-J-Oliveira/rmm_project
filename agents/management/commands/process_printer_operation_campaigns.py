"""Run the bounded printer campaign admission step in the existing maintenance flow."""
import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from agents.printer_campaigns import PrinterCampaignError, process_printer_campaigns


class Command(BaseCommand):
    help = 'Admit eligible printer campaign endpoints using the existing maintenance scheduler.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=None)
        parser.add_argument('--dry-run', action='store_true', default=None)

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        if dry_run is None:
            dry_run = bool(getattr(settings, 'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN', True))
        try:
            result = process_printer_campaigns(limit=options['limit'], dry_run=dry_run)
        except (PrinterCampaignError, ValueError) as exc:
            raise CommandError(getattr(exc, 'code', 'printer_campaign_processing_failed')) from None
        self.stdout.write(json.dumps(result, sort_keys=True))
