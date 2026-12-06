"""Test fixtures for immutable approved-script catalog records."""
from .models import ApprovedScriptVersion


def ensure_approved_script_record(script):
    """Restore migration-seeded catalog rows after TransactionTestCase flushes."""
    ApprovedScriptVersion.objects.get_or_create(
        script_id=script.script_id,
        version=script.version,
        defaults={
            'name': script.name,
            'description': script.description,
            'category': script.category,
            'sha256': script.sha256,
            'content_path': script.content_file,
            'provenance': script.provenance,
            'trust_binding': script.trust_binding,
            'runtime': script.runtime,
            'execution_context': script.execution_context,
            'execution_modes': list(script.execution_modes),
            'parameter_schema': script.parameter_schema,
            'result_schema': script.result_schema,
            'risk': script.risk,
            'effect': script.effect,
            'timeout_seconds': script.timeout_seconds,
            'max_output_bytes': script.max_output_bytes,
            'automation_approved': script.automation_approved,
            'status': ApprovedScriptVersion.STATUS_APPROVED,
            'approved_by_snapshot': 'approved_script_test_fixture',
        },
    )
