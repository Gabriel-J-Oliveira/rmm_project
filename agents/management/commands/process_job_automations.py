import json
from django.core.management.base import BaseCommand, CommandError
from agents.automation import automation_scheduler_enabled, scheduler_round


class Command(BaseCommand):
    help = 'Process one bounded, transactional round of remote job automations.'

    def add_arguments(self, parser):
        parser.add_argument('--limit',type=int,default=20)
        parser.add_argument('--analysis-dry-run', action='store_true',
                            help='Preview due persisted telemetry analysis work without writes.')

    def handle(self,*args,**options):
        if type(options['limit']) is not int or not 1 <= options['limit'] <= 100:
            raise CommandError('invalid_batch_limit')
        if not options['analysis_dry_run'] and not automation_scheduler_enabled():
            # A provisioned recurring unit remains healthy while every
            # operational scheduler gate is off. This is an intentional no-op,
            # not an error and not a general automation dry-run.
            self.stdout.write(json.dumps({
                'mode': 'disabled', 'reason': 'scheduler_flags_disabled',
                'processed': 0, 'failed': 0,
            }, sort_keys=True))
            return
        try:
            result=scheduler_round(limit=options['limit'], analysis_dry_run=options['analysis_dry_run'])
        except ValueError as error:
            raise CommandError(str(error)) from None
        self.stdout.write(json.dumps(result,sort_keys=True))
        if result['failed']:
            raise CommandError('scheduler_partial_failure')
