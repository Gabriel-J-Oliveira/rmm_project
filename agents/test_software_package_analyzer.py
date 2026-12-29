from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from .software_package_analyzer import (
    _normalized_numeric_version, _profile_suggestions, analyze_installer_file,
)


class StaticInstallerAnalysisTests(SimpleTestCase):
    def test_msi_properties_keep_their_exact_source_and_profile_suggestions_are_unapproved(self):
        product = '11111111-1111-4111-8111-111111111111'
        rows = [
            {'Property': 'ProductName', 'Value': 'Sample Product'},
            {'Property': 'Manufacturer', 'Value': 'Sample Vendor'},
            {'Property': 'ProductVersion', 'Value': '2.4.1'},
            {'Property': 'ProductCode', 'Value': '{' + product + '}'},
            {'Property': 'UpgradeCode', 'Value': '{22222222-2222-4222-8222-222222222222}'},
        ]
        table = MagicMock()
        table.iter.return_value = iter(rows)
        package = MagicMock()
        package.__enter__.return_value = package
        package.summary.arch.return_value = 'x64;1033'
        package.get.side_effect = lambda name: table if name == 'Property' else None
        with patch('pymsi.Package', return_value=package):
            result = analyze_installer_file(Path('sample.msi'), 'msi', 2048)

        fields = result['fields']
        self.assertEqual(fields['product_name']['value'], 'Sample Product')
        self.assertEqual(fields['product_name']['source'], 'MSI Property table.ProductName')
        self.assertEqual(fields['product_version']['value'], '2.4.1')
        self.assertIn('não confirma', fields['product_version']['interpretation'])
        self.assertEqual(fields['product_code']['value'], product.upper())
        self.assertEqual(fields['upgrade_code']['value'], '22222222-2222-4222-8222-222222222222')
        self.assertEqual(fields['architecture']['value'], 'x64')
        self.assertIn('x64;1033', fields['architecture']['interpretation'])
        self.assertEqual(result['signature']['validation_status'], 'not_performed')
        self.assertEqual(result['profile_suggestions']['schema_version'], 3)
        self.assertEqual(result['profile_suggestions']['detection']['checks'], [
            {'method': 'msi_product_code', 'product_code': product.upper()},
        ])
        self.assertTrue(result['profile_suggestions']['operations']['install']['review_required'])

    def test_numeric_version_normalization_matches_profile_equivalence_without_erasing_vendor_suffixes(self):
        self.assertEqual(_normalized_numeric_version('06.007.2.0'), '6.7.2')
        self.assertEqual(_normalized_numeric_version('06.7.2.0-beta'), '6.7.2-beta')
        suggestions = _profile_suggestions('msi', {
            'product_code': {'value': '11111111-1111-4111-8111-111111111111'},
            'product_version': {'value': '6.7.2.0'},
        })
        candidate = suggestions['expected_installed_version']
        self.assertEqual(candidate['raw_value'], '6.7.2.0')
        self.assertEqual(candidate['normalized_value'], '6.7.2')
        self.assertEqual(candidate['value'], '6.7.2')
        versionless = _profile_suggestions('msi', {
            'product_code': {'value': '11111111-1111-4111-8111-111111111111'},
            'product_version': {'value': None},
        })
        self.assertEqual(versionless['expected_installed_version']['status'], 'unknown')
        self.assertIsNone(versionless['expected_installed_version']['value'])

    def test_exe_file_version_is_never_used_as_installed_product_version(self):
        fields = {
            'technology': {'value': 'Inno Setup', 'source': 'heuristic:fixture'},
            'product_code': {'value': None},
            'product_version': {'value': '4.2.0'},
        }
        suggestions = _profile_suggestions('exe', fields)
        self.assertEqual(suggestions['operations']['install']['arguments'], [
            '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-',
        ])
        self.assertTrue(suggestions['operations']['install']['review_required'])
        self.assertIsNone(suggestions['expected_installed_version']['value'])
        self.assertEqual(suggestions['expected_installed_version']['status'], 'unknown')

    def test_unknown_or_unsupported_technology_does_not_receive_silent_arguments(self):
        fields = {'technology': {'value': None, 'source': None}, 'product_code': {'value': None},
                  'product_version': {'value': None}}
        self.assertEqual(_profile_suggestions('exe', fields)['operations'], {})

    def test_repository_pe_is_parsed_without_execution_and_unknown_metadata_stays_unknown(self):
        path = Path(__file__).resolve().parents[1] / 'scripts' / 'windows-agent' / 'nssm.exe'
        if not path.is_file():
            self.skipTest('Repository PE fixture is unavailable')
        result = analyze_installer_file(path, 'exe', path.stat().st_size)
        self.assertIn(result['status'], {'complete', 'partial', 'unknown'})
        self.assertIn(result['fields']['architecture']['state'], {'detected', 'unknown'})
        self.assertEqual(result['signature']['validation_status'], 'not_performed')
        self.assertNotIn('install', result['profile_suggestions']['operations'])

    def test_parser_failure_returns_explicit_unknown_fields(self):
        with patch('pymsi.Package', side_effect=ValueError('malformed synthetic MSI')):
            result = analyze_installer_file(Path('malformed.msi'), 'msi', 512)
        self.assertEqual(result['status'], 'partial')
        self.assertIn('static_metadata_unavailable', result['warnings'])
        self.assertIsNone(result['fields']['product_name']['value'])
        self.assertEqual(result['fields']['product_name']['state'], 'unknown')

