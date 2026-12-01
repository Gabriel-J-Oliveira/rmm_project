"""Versioned, bounded contract for the read-only printer inventory job."""
import json
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

MAX_PRINTERS = 200
MAX_RESULT_BYTES = 60 * 1024
_STATUSES = {'available', 'not_present', 'unavailable', 'partial', 'failed'}
_INFO_STATES = {'available', 'unavailable', 'not_present', 'unknown'}
# `shared` remains accepted for already queued v1 contracts. New collectors use
# provider Type to distinguish a local shared queue from a server connection.
_QUEUE_TYPES = {'local', 'shared', 'local_shared', 'remote_connection', 'unknown'}


def validate_printer_inventory_result(job, output):
    payload = job.payload if isinstance(job.payload, dict) else {}
    if (not isinstance(output, dict)
            or set(output) != {'schema_version', 'machine_id', 'read_only', 'collected_at', 'collection_status',
                               'context', 'spooler', 'total_printers', 'printers', 'error_code'}
            or type(output.get('schema_version')) is not int or output['schema_version'] != 1
            or output.get('machine_id') != job.endpoint.machine_id
            or output.get('read_only') is not True
            or output.get('collection_status') not in _STATUSES
            or type(output.get('total_printers')) is not int or not 0 <= output['total_printers'] <= 10000
            or not isinstance(output.get('printers'), list) or len(output['printers']) > MAX_PRINTERS):
        raise ValueError('printer_inventory_invalid')
    collected_at = parse_datetime(output.get('collected_at', '')) if isinstance(output.get('collected_at'), str) else None
    if collected_at is None or not timezone.is_aware(collected_at) or collected_at > timezone.now() + timedelta(minutes=5):
        raise ValueError('printer_inventory_timestamp_invalid')
    context = output['context']
    spooler = output['spooler']
    if (not isinstance(context, dict) or set(context) != {'scope', 'default_printer_status', 'default_printer'}
            or context.get('scope') != 'machine'
            or context.get('default_printer_status') not in {'unavailable', 'unknown'}
            or context.get('default_printer') is not None
            or not isinstance(spooler, dict) or set(spooler) != {'status', 'information_status'}
            or spooler.get('status') not in {'running', 'stopped', 'unknown'}
            or spooler.get('information_status') not in _INFO_STATES):
        raise ValueError('printer_inventory_context_invalid')
    if output['collection_status'] == 'not_present' and (output['total_printers'] != 0 or output['printers']):
        raise ValueError('printer_inventory_absence_invalid')
    if output['collection_status'] == 'available' and output['total_printers'] != len(output['printers']):
        raise ValueError('printer_inventory_incomplete')
    if output['collection_status'] == 'partial' and output['total_printers'] <= len(output['printers']):
        raise ValueError('printer_inventory_partial_invalid')
    if output['collection_status'] in {'available', 'not_present'} and output.get('error_code') is not None:
        raise ValueError('printer_inventory_error_state_invalid')
    if output['collection_status'] in {'failed', 'unavailable'}:
        if not isinstance(output.get('error_code'), str) or output['error_code'] not in {
                'PRINTER_QUERY_UNAVAILABLE', 'PRINTER_QUERY_FAILED', 'PRINTER_OUTPUT_INVALID'}:
            raise ValueError('printer_inventory_error_code_invalid')
    elif output['collection_status'] == 'partial' and output.get('error_code') not in {'PRINTER_LIMIT_REACHED', None}:
        raise ValueError('printer_inventory_error_code_invalid')
    if payload.get('schema_version') != 1 or payload.get('endpoint_machine_id') != job.endpoint.machine_id:
        raise ValueError('printer_inventory_identity_invalid')
    seen = set()
    for row in output['printers']:
        if (not isinstance(row, dict) or set(row) != {'name', 'queue_type', 'server', 'share_name', 'driver',
                                                       'port', 'queue_status', 'context', 'gpo_origin',
                                                       'default_status'}
                or not _text(row.get('name'), 256, required=True)
                or row.get('queue_type') not in _QUEUE_TYPES
                or not _text(row.get('server'), 255) or not _text(row.get('share_name'), 256)
                or row.get('queue_status') not in {'ready', 'printing', 'paused', 'error', 'unknown', 'unavailable'}
                or row.get('context') != 'machine'
                or row.get('gpo_origin') not in {'unknown', 'unavailable'}
                or row.get('default_status') not in {'unavailable', 'unknown'}):
            raise ValueError('printer_inventory_row_invalid')
        key = row['name'].casefold()
        if key in seen:
            raise ValueError('printer_inventory_duplicate_queue')
        seen.add(key)
        driver = row['driver']
        port = row['port']
        if (not isinstance(driver, dict) or set(driver) != {'name', 'version', 'architecture', 'information_status'}
                or not _text(driver.get('name'), 256) or not _text(driver.get('version'), 80)
                or not _text(driver.get('architecture'), 80) or driver.get('information_status') not in _INFO_STATES
                or not isinstance(port, dict) or set(port) != {'name', 'protocol', 'address', 'information_status'}
                or not _text(port.get('name'), 256) or not _text(port.get('protocol'), 80)
                or not _text(port.get('address'), 255) or port.get('information_status') not in _INFO_STATES):
            raise ValueError('printer_inventory_details_invalid')
    encoded = json.dumps(output, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(encoded) > MAX_RESULT_BYTES:
        raise ValueError('printer_inventory_too_large')


def _text(value, maximum, required=False):
    return (isinstance(value, str) and len(value) <= maximum and (not required or bool(value.strip()))) or value is None and not required
