"""Bounded, non-executing static metadata extraction for MSI and PE installers.

Every reported fact includes its source. The result describes the uploaded file,
not a product installed on an endpoint, and never validates a digital signature.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path


ANALYSIS_SCHEMA_VERSION = 1
MAX_EXE_ANALYSIS_BYTES = 256 * 1024 * 1024
MAX_MSI_PROPERTY_ROWS = 4096
MAX_CERTIFICATE_BYTES = 2 * 1024 * 1024
MAX_CERTIFICATE_PEM_BYTES = 64 * 1024
MAX_CERTIFICATES = 8
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean(value, limit=512):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    value = _CONTROL.sub('', str(value)).strip()
    return value[:limit] or None


def _fact(value=None, source=None, *, state=None, interpretation=None):
    return {
        'value': _clean(value),
        'state': state or ('detected' if _clean(value) is not None else 'unknown'),
        'source': source if _clean(value) is not None else None,
        'interpretation': interpretation or '',
    }


def _version_parts(value):
    value = _clean(value, 120)
    return value if value and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.+_ -]{0,119}', value) else None


def _normalized_numeric_version(value):
    """Canonical display candidate matching the v3 numeric-version equivalence rule.

    Keep the original version as a separate fact. Normalize numeric components
    while preserving any vendor/prerelease suffix exactly.
    """
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d+(?:\.\d+){0,15})(.*)', value)
    if not match:
        return None
    numeric, suffix = match.groups()
    if suffix and not suffix.startswith(('-', '+')):
        return None
    parts = [part.lstrip('0') or '0' for part in numeric.split('.')]
    while len(parts) > 1 and parts[-1] == '0':
        parts.pop()
    return '.'.join(parts) + suffix


def _guid(value):
    value = _clean(value, 80)
    if not value:
        return None
    value = value.strip('{}')
    if re.fullmatch(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', value):
        return value.upper()
    return None


def _unknown_fields():
    return {name: _fact() for name in (
        'product_name', 'manufacturer', 'product_version', 'file_version',
        'architecture', 'technology', 'product_code', 'upgrade_code',
        'original_filename', 'file_description', 'internal_name',
    )}


def _signer_metadata_from_msi(package):
    """Extract embedded MSI certificate candidates; this is not signature validation."""
    candidates = {}
    try:
        table = package.get('MsiDigitalCertificate')
        if table is None:
            return []
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography import x509

        for row in table.iter(True):
            if len(candidates) >= MAX_CERTIFICATES:
                break
            try:
                stream_name = f"MsiDigitalCertificate.{row.get('DigitalCertificate')}"
                encoded = __import__('pymsi.streamname', fromlist=['encode_unicode']).encode_unicode(stream_name, False)
                if not package.ole.exists(encoded) or package.ole.get_size(encoded) > MAX_CERTIFICATE_BYTES:
                    continue
                data = package.get_row_datastream_bytes(table, row)
                if not data or len(data) > MAX_CERTIFICATE_BYTES:
                    continue
                cert = x509.load_der_x509_certificate(data)
                fingerprint = cert.fingerprint(hashes.SHA256()).hex()
                candidates[fingerprint] = {
                    'certificate_pem': cert.public_bytes(serialization.Encoding.PEM).decode('ascii'),
                    'fingerprint_sha256': fingerprint,
                    'subject': cert.subject.rfc4514_string()[:1000],
                    'issuer': cert.issuer.rfc4514_string()[:1000],
                    'serial_number': format(cert.serial_number, 'x')[:160],
                    'not_before': cert.not_valid_before_utc.isoformat(),
                    'not_after': cert.not_valid_after_utc.isoformat(),
                    'extraction': 'msi_digital_certificate_candidate_not_verified',
                }
            except Exception:
                continue
    except Exception:
        return []
    return list(candidates.values())


def _analyze_msi(path):
    from pymsi import Package

    fields = _unknown_fields()
    warnings = []
    with Package(Path(path), strict=False) as package:
        raw_architecture = _clean(package.summary.arch(), 120)
        architecture_token = raw_architecture.split(';', 1)[0].strip() if raw_architecture else None
        architecture = {
            'intel': 'x86', 'x86': 'x86', 'x64': 'x64', 'amd64': 'x64',
            'arm': 'arm', 'arm64': 'arm64',
        }.get((architecture_token or '').casefold(), architecture_token)
        fields['architecture'] = _fact(architecture, 'msi_summary_information.Template',
            interpretation=(f'Arquitetura declarada no resumo do MSI ({raw_architecture}); '
                            'não comprova compatibilidade do endpoint.'))
        table = package.get('Property')
        if table is None:
            warnings.append('property_table_unavailable')
            properties = {}
        else:
            properties = {}
            for index, row in enumerate(table.iter(True)):
                if index >= MAX_MSI_PROPERTY_ROWS:
                    warnings.append('property_table_limit_reached')
                    break
                key, value = _clean(row.get('Property'), 128), _clean(row.get('Value'))
                if key and key in {'ProductName', 'Manufacturer', 'ProductVersion', 'ProductCode', 'UpgradeCode'}:
                    properties[key] = value
        for key, field_name in (
            ('ProductName', 'product_name'), ('Manufacturer', 'manufacturer'),
            ('ProductVersion', 'product_version'),
        ):
            value = properties.get(key)
            if key == 'ProductVersion':
                value = _version_parts(value)
            fields[field_name] = _fact(value, f'MSI Property table.{key}',
                interpretation='Metadado declarado no pacote; não confirma a versão atualmente instalada.' if key == 'ProductVersion' else None)
        fields['product_code'] = _fact(_guid(properties.get('ProductCode')), 'MSI Property table.ProductCode')
        fields['upgrade_code'] = _fact(_guid(properties.get('UpgradeCode')), 'MSI Property table.UpgradeCode')
        fields['technology'] = _fact('Windows Installer (MSI)', 'Arquivo validado como estrutura MSI')
        signers = _signer_metadata_from_msi(package)
    return fields, signers, warnings


def _analyze_exe(path, size_bytes):
    fields = _unknown_fields()
    warnings = []
    if size_bytes > MAX_EXE_ANALYSIS_BYTES:
        warnings.append('exe_analysis_size_limit')
        return fields, [], warnings

    import pefile
    pe = pefile.PE(name=str(path), fast_load=True)
    try:
        machine = pe.FILE_HEADER.Machine
        architecture = {0x014c: 'x86', 0x8664: 'x64', 0xaa64: 'arm64', 0x01c0: 'arm', 0x01c4: 'arm'}.get(machine)
        fields['architecture'] = _fact(architecture, 'PE COFF FileHeader.Machine',
            interpretation='Arquitetura do executável; não comprova compatibilidade do produto instalado.')

        try:
            directory = pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_RESOURCE']
            pe.parse_data_directories(directories=[directory])
        except Exception:
            warnings.append('pe_version_info_unavailable')
        info = getattr(pe, 'FileInfo', None) or []
        values = {}
        for group in info:
            for block in group:
                if getattr(block, 'Key', b'') != b'StringFileInfo':
                    continue
                for string_table in getattr(block, 'StringTable', []):
                    for raw_key, raw_value in getattr(string_table, 'entries', {}).items():
                        key = _clean(raw_key, 80)
                        if key and key not in values:
                            values[key] = _clean(raw_value)
        mapping = {
            'ProductName': 'product_name', 'CompanyName': 'manufacturer',
            'ProductVersion': 'product_version', 'FileVersion': 'file_version',
            'OriginalFilename': 'original_filename', 'FileDescription': 'file_description',
            'InternalName': 'internal_name',
        }
        for key, field_name in mapping.items():
            value = values.get(key)
            if field_name in {'product_version', 'file_version'}:
                value = _version_parts(value)
            fields[field_name] = _fact(value, f'PE VERSIONINFO.StringFileInfo.{key}',
                interpretation='Versão declarada no arquivo do instalador; não comprova a versão instalada.'
                if field_name in {'product_version', 'file_version'} else None)

        technology = None
        marker_source = None
        data = pe.__data__
        markers = (
            (b'Inno Setup Setup Data', 'Inno Setup', 'heuristic:PE bytes contain Inno Setup marker'),
            (b'Nullsoft.NSIS', 'NSIS', 'heuristic:PE bytes contain Nullsoft.NSIS marker'),
            (b'NSIS Error', 'NSIS', 'heuristic:PE bytes contain NSIS Error marker'),
        )
        for marker, label, source in markers:
            if data.find(marker) >= 0:
                technology, marker_source = label, source
                break
        fields['technology'] = _fact(technology, marker_source,
            state='detected' if technology else 'unknown',
            interpretation='Reconhecimento heurístico; confirme com o fornecedor antes de usar sugestões.')
    finally:
        pe.close()
    return fields, [], warnings


def _profile_suggestions(package_type, fields):
    product_code = fields['product_code']['value']
    product_version = fields['product_version']['value']
    expected_version = {
        'value': _normalized_numeric_version(product_version) or product_version,
        'raw_value': product_version,
        'normalized_value': _normalized_numeric_version(product_version),
        'source': 'MSI Property table.ProductVersion' if product_version else None,
        'status': 'candidate' if product_version else 'unknown',
        'note': ('Versão declarada pelo pacote; confirme a versão registrada após instalar. '
                 'A forma numérica normalizada remove zeros finais e zeros à esquerda; sufixos permanecem exatos.'),
    }
    if package_type == 'msi':
        operations = {}
        detection = {'status': 'manual_required', 'mode': 'all', 'checks': [],
                     'note': 'Adicione somente evidências de instalação que o fornecedor ou a instalação confirmar.'}
        if product_code:
            operations = {
                'install': {'status': 'suggested', 'method': 'msi', 'arguments': [], 'product_code': product_code,
                            'source': 'MSI Property table.ProductCode', 'review_required': True},
                'update': {'status': 'suggested', 'method': 'msi_upgrade', 'arguments': [], 'product_code': product_code,
                           'source': 'MSI Property table.ProductCode', 'review_required': True},
                'uninstall': {'status': 'suggested', 'method': 'msi_product_code', 'product_code': product_code,
                              'source': 'MSI Property table.ProductCode', 'review_required': True},
                'detection': {'status': 'suggested', 'method': 'msi_product_code', 'product_code': product_code,
                              'source': 'MSI Property table.ProductCode', 'review_required': True},
            }
            detection = {'status': 'suggested', 'mode': 'all',
                         'checks': [{'method': 'msi_product_code', 'product_code': product_code}],
                         'source': 'MSI Property table.ProductCode', 'review_required': True}
        return {'schema_version': 3, 'operations': operations, 'detection': detection,
                'expected_installed_version': expected_version}

    technology = fields['technology']['value']
    arguments = {'Inno Setup': ['/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-'], 'NSIS': ['/S']}.get(technology)
    operations = {}
    if arguments:
        operations['install'] = {
            'status': 'suggested', 'method': 'exe', 'arguments': arguments,
            'source': fields['technology']['source'], 'review_required': True,
            'note': 'Sugestão heurística; valide os argumentos na documentação do fornecedor.',
        }
    return {'schema_version': 3, 'operations': operations,
            'detection': {'status': 'manual_required', 'mode': 'all', 'checks': [],
                          'note': 'A análise não conhece a identidade instalada. Configure evidências exatas de registro, arquivo ou serviço.'},
            'expected_installed_version': {
                'value': None, 'raw_value': None, 'normalized_value': None,
                'source': None, 'status': 'unknown',
                'note': 'A versão do executável do instalador não estabelece a versão instalada do produto.',
            }}


def analyze_installer_file(path, package_type, size_bytes, signer_candidates=None):
    """Return JSON-safe facts and suggestions. All parser failures fail to unknown."""
    warnings = []
    signers = list(signer_candidates or [])
    try:
        if package_type == 'msi':
            fields, msi_signers, warnings = _analyze_msi(path)
            signers.extend(msi_signers)
        elif package_type == 'exe':
            fields, _, warnings = _analyze_exe(path, int(size_bytes))
        else:
            fields = _unknown_fields()
            warnings.append('unsupported_package_type')
    except Exception:
        fields = _unknown_fields()
        warnings.append('static_metadata_unavailable')

    unique_signers = {}
    for candidate in signers:
        fingerprint = _clean(candidate.get('fingerprint_sha256'), 64)
        certificate_pem = candidate.get('certificate_pem')
        if (fingerprint and re.fullmatch(r'[0-9a-fA-F]{64}', fingerprint)
                and isinstance(certificate_pem, str)
                and len(certificate_pem.encode('utf-8')) <= MAX_CERTIFICATE_PEM_BYTES):
            unique_signers[fingerprint.casefold()] = {
                'certificate_pem': certificate_pem,
                'fingerprint_sha256': fingerprint.casefold(),
                'subject': _clean(candidate.get('subject'), 1000),
                'issuer': _clean(candidate.get('issuer'), 1000),
                'serial_number': _clean(candidate.get('serial_number'), 160),
                'not_before': _clean(candidate.get('not_before'), 64),
                'not_after': _clean(candidate.get('not_after'), 64),
                'extraction': _clean(candidate.get('extraction'), 100),
            }
    candidates = list(unique_signers.values())[:MAX_CERTIFICATES]
    detected = any(item['state'] == 'detected' for item in fields.values())
    return {
        'schema_version': ANALYSIS_SCHEMA_VERSION,
        'analyzed_at': datetime.now(timezone.utc).isoformat(),
        'artifact_size_bytes': int(size_bytes),
        'status': 'partial' if warnings else ('complete' if detected else 'unknown'),
        'fields': fields,
        'signature': {
            'metadata_present': bool(candidates),
            'validation_status': 'not_performed',
            'candidates': candidates,
            'note': 'Metadados de certificado foram extraídos; assinatura, cadeia, revogação e publisher autorizado não foram validados por esta análise.',
        },
        'profile_suggestions': _profile_suggestions(package_type, fields),
        'warnings': sorted(set(warnings)),
    }
