"""Child entrypoint: initialize Django before importing the install service."""

import json
import os
import sys


def main():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    import django
    django.setup()
    from dashboard.models import RemoteInstallJob
    from dashboard.remote_install import run_remote_install

    if len(sys.argv) != 2:
        return 2
    try:
        secret = json.loads(sys.stdin.buffer.read(4096))
        job = RemoteInstallJob.objects.only('diagnostics').get(pk=sys.argv[1])
        operation = (job.diagnostics or {}).get('operation')
        if operation == 'offline_recovery':
            from dashboard.agent_recovery import run_offline_recovery
            run_offline_recovery(sys.argv[1], secret['username'], secret['password'])
        elif operation == 'agent_diagnostic':
            from dashboard.agent_recovery import run_agent_diagnostic
            run_agent_diagnostic(sys.argv[1], secret['username'], secret['password'])
        else:
            run_remote_install(sys.argv[1], secret['username'], secret['password'])
    except Exception:
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
