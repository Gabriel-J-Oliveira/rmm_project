from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.shortcuts import render

from config.authz import is_nightowl_technical_user
from agents.models import ApprovedScriptVersion
from agents.script_library import CATALOG, _record, _serialize


@login_required
def approved_script_library(request):
    user = request.user
    if not user.is_active or not is_nightowl_technical_user(user) or not user.has_perm('agents.view_approvedscriptversion'):
        raise PermissionDenied
    records = {(item.script_id, item.version): _record(item) for item in CATALOG.values()}
    return render(request, 'dashboard/approved_script_library.html', {
        'active_nav': 'approved_scripts',
        'approved_scripts': [_serialize(script, records.get(key)) for key, script in CATALOG.items()],
        'can_approve_scripts': user.has_perm('agents.approve_approvedscriptversion'),
        'can_revoke_scripts': user.has_perm('agents.revoke_approvedscriptversion'),
        'can_execute_scripts': (user.has_perm('agents.execute_approvedscriptversion')
                                and getattr(settings, 'NIGHTOWL_APPROVED_SCRIPTS_ENABLED', False)),
    })
