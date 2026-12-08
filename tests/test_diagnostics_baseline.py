"""Freeze legacy behavior before the companion diagnostics route is added."""
from collections import namedtuple
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import mock_open, patch

import nodance_check as checker
import nodance_compare as comparator


FIXTURES = Path(__file__).with_name('fixtures') / 'diagnostics_contracts'
OBSERVED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)
ROSTER = ['cpu', 'memory', 'disk', 'time_sync', 'service']


class FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return OBSERVED_AT


def load_fixture(name):
    return decode_json((FIXTURES / name).read_text(encoding='utf-8'))


def decode_json(text):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate JSON object key')
        return result

    return json.loads(text, object_pairs_hook=unique_object)


def capture_report(entry, args):
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = entry(args)
    if stderr.getvalue():
        raise AssertionError('Expected empty stderr for a report')
    return status, stdout.getvalue()


def run_json(entry, args):
    status, stdout = capture_report(entry, args)
    return status, decode_json(stdout)


def typed_json(report):
    # Normalize whitespace while retaining nested JSON types and key order.
    # Comparing parsed dictionaries alone would equate true, 1, and 1.0.
    return json.dumps(report, allow_nan=False)


class OutputDecoderTests(unittest.TestCase):
    def test_rejects_duplicate_keys_at_multiple_depths(self):
        for payload in ('{"status":"first","status":"second"}',
                        '{"metrics":[{"value":0,"value":null}]}'):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, 'Duplicate JSON object key'):
                    decode_json(payload)


class CheckerBaselineTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(checker, 'datetime', FrozenClock))
        stack.enter_context(patch.object(checker.platform, 'system', return_value='Linux'))
        stack.enter_context(patch.object(checker.os, 'cpu_count', return_value=8))
        stack.enter_context(patch('builtins.open', mock_open(read_data=(
            'MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n'
        ))))
        usage = namedtuple('Usage', 'total used free')(100 * 2**30, 60 * 2**30, 40 * 2**30)
        stack.enter_context(patch.object(checker.shutil, 'disk_usage', return_value=usage))
        self.command = stack.enter_context(patch.object(checker.subprocess, 'run'))
        self.command.side_effect = [
            CompletedProcess(['timedatectl'], 0, 'yes\n'),
            CompletedProcess(['systemctl'], 0, 'LoadState=loaded\nActiveState=active\n'),
        ]

    def test_exact_snapshot_payload_matches_release_fixture(self):
        expected = load_fixture('snapshot-v2-release.json')
        expected['version'] = checker.VERSION
        rc, report = run_json(checker.main, ['--json', '--role', 'primary',
                                             '--min-disk-percent', '0'])
        self.assertEqual(rc, 0)
        self.assertEqual(typed_json(report), typed_json(expected))
        self.assertEqual([entry['check'] for entry in report['checks']], ROSTER)

    def test_comparator_reads_actual_checker_snapshot(self):
        rc, stdout = capture_report(checker.main, ['--json', '--role', 'primary',
                                                   '--min-disk-percent', '0'])
        self.assertEqual(rc, 0)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'emitted.json'
            path.write_text(stdout, encoding='utf-8')
            report = comparator.read_snapshot(path)
        self.assertEqual(report['metadata']['schema_version'], 2)
        self.assertEqual(report['metadata']['role'], 'primary')
        self.assertEqual(list(report['checks']), ROSTER)

    def test_unique_long_prefixes_preserve_legacy_arguments(self):
        rc, report = run_json(checker.main, [
            '--j', '--ch=monad', '--r', 'backup', '--d', 'diagnostics',
            '--min-c', '8', '--min-r', '16', '--min-disk-g', '40',
            '--min-disk-p=40', '--s', 'diagnostics',
        ])
        self.assertEqual((rc, report['chain_label'], report['role']), (0, 'monad', 'backup'))
        cpu, memory, disk, time_sync, service = report['checks']
        self.assertEqual([cpu['status'], memory['status'], disk['status'],
                          time_sync['status'], service['status']], ['PASS'] * 5)
        self.assertEqual(cpu['thresholds'], {'min_logical_cpus': 8.0})
        self.assertEqual(memory['thresholds'], {'min_total_gib': 16.0})
        self.assertEqual(disk['thresholds'], {'min_free_gib': 40.0, 'min_free_percent': 40.0})
        checker.shutil.disk_usage.assert_called_once_with('diagnostics')
        self.assertEqual(self.command.call_args.args[0][-2:], ['--', 'diagnostics'])
        self.assertNotIn('diagnostics', json.dumps(report))

    def test_legacy_help_and_version_prefixes(self):
        for flag, text in [('--h', 'usage:'), ('--v', checker.VERSION)]:
            with self.subTest(flag=flag), redirect_stdout(StringIO()) as out:
                with self.assertRaises(SystemExit) as result:
                    checker.main([flag])
                self.assertEqual(result.exception.code, 0)
                self.assertIn(text, out.getvalue())
        self.command.assert_not_called()

    def test_legacy_positional_before_early_exit(self):
        for flag, text in [('--help', 'usage:'), ('-h', 'usage:'),
                           ('--version', checker.VERSION), ('--v', checker.VERSION)]:
            with self.subTest(flag=flag), redirect_stdout(StringIO()) as out, \
                    redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    checker.main(['diagnostics', flag])
                self.assertEqual(result.exception.code, 0)
                self.assertEqual(err.getvalue(), '')
                if flag in ('-h', '--help'):
                    self.assertTrue(out.getvalue().startswith(text))
                    self.assertIn('--chain', out.getvalue())
                else:
                    self.assertEqual(out.getvalue(), text + '\n')
        checker.os.cpu_count.assert_not_called()
        checker.shutil.disk_usage.assert_not_called()
        self.command.assert_not_called()

    def test_legacy_positional_and_end_of_options_remain_errors(self):
        for args in (['diagnostics'], ['diag'], ['--', 'diagnostics'],
                     ['diagnostics', '--', '--version']):
            with self.subTest(args=args), redirect_stdout(StringIO()) as out, \
                    redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit) as result:
                    checker.main(args)
                self.assertEqual(result.exception.code, 2)
                self.assertEqual(out.getvalue(), '')
                self.assertIn('unrecognized arguments', err.getvalue())
        checker.os.cpu_count.assert_not_called()
        self.command.assert_not_called()

    def test_ambiguous_legacy_prefix_is_usage_error(self):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            with self.assertRaises(SystemExit) as result:
                checker.main(['--json', '--min-disk', '1'])
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('ambiguous option', err.getvalue())
        self.command.assert_not_called()

    def test_warning_precedes_unknown_and_disk_minimum_is_inclusive(self):
        for minimum, expected in [('40', (2, 'INCOMPLETE')), ('40.00000000000001', (1, 'WARN'))]:
            with self.subTest(minimum=minimum):
                self.command.side_effect = None
                self.command.return_value = CompletedProcess(['timedatectl'], 1, '')
                rc, report = run_json(checker.main, ['--json', '--min-disk-percent', minimum])
                self.assertEqual((rc, report['status']), expected)
                self.assertEqual(report['checks'][3]['status'], 'UNKNOWN')


class SnapshotConsumerBaselineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.left = Path(directory.name) / 'left.json'
        self.right = Path(directory.name) / 'right.json'
        self.left.write_bytes((FIXTURES / 'snapshot-v2-release.json').read_bytes())

    def compare(self, mode, role, *options):
        report = load_fixture('snapshot-v2-release.json')
        report.update(role=role, timestamp_utc=(OBSERVED_AT + timedelta(seconds=1)).isoformat())
        self.right.write_text(json.dumps(report), encoding='utf-8')
        with patch.object(comparator, 'datetime', FrozenClock):
            return run_json(comparator.main, [
                '--json', '--mode', mode, str(self.left), str(self.right), *options,
            ])

    def test_primary_backup_reported_policy_matches_v1_fixture(self):
        rc, report = self.compare('primary-backup', 'backup')
        self.assertEqual(rc, 0)
        self.assertEqual(typed_json(report), typed_json(load_fixture('comparison-v1-release.json')))

    def test_both_temporal_modes_apply_common_decimal_minimum(self):
        for mode in ('before-after', 'over-time'):
            for minimum, expected in [('40.0', 'NO_WARNINGS'), ('40.00000000000001', 'WARN')]:
                with self.subTest(mode=mode, minimum=minimum):
                    rc, report = self.compare(mode, 'primary', '--threshold-policy', 'common',
                                              '--min-disk-percent', minimum)
                    self.assertEqual(rc, 0 if expected == 'NO_WARNINGS' else 1)
                    self.assertEqual(report['status'], expected)
                    self.assertIs(type(report['comparison_schema_version']), int)
                    self.assertEqual(report['comparison_schema_version'], 1)
                    self.assertEqual(report['policy']['threshold_policy'], 'common')
                    disk = report['checks'][2]
                    threshold = float(minimum)
                    applied = disk['applied_thresholds']['right']['min_free_percent']
                    self.assertIs(type(applied), float)
                    self.assertEqual(applied, threshold)
                    self.assertEqual([check['check'] for check in report['checks']], ROSTER)

    def test_comparator_rejects_companion_as_either_input(self):
        legacy = str(self.left)
        companion = str(FIXTURES / 'diagnostics-v1.json')
        for side, inputs in [('left', [companion, legacy]), ('right', [legacy, companion])]:
            with self.subTest(side=side):
                rc, report = run_json(comparator.main, ['--json', '--mode', 'over-time', *inputs])
                self.assertEqual((rc, report['status'], report['checks']), (3, 'INPUT_ERROR', []))
                self.assertEqual([(item['code'], item['side']) for item in report['diagnostics']],
                                 [('UNSUPPORTED_SCHEMA_VERSION', side)])

    def test_transport_accepts_legacy_envelope_and_rejects_companion(self):
        path = Path(__file__).with_name('integration') / 'transport.py'
        spec = spec_from_file_location('diagnostics_baseline_transport', path)
        transport = module_from_spec(spec)
        spec.loader.exec_module(transport)
        legacy = load_fixture('snapshot-v2-release.json')
        envelope = transport.envelope(legacy, 'primary', '123', '1')
        validated = transport.verify_envelope(envelope, 'primary', '123', '1')
        self.assertEqual([item['check'] for item in validated['checks']], ROSTER)
        self.assertTrue(all(item['detail'] == transport.DETAIL for item in validated['checks']))

        companion = load_fixture('diagnostics-v1.json')
        for rejected in (companion, dict(envelope, snapshot=companion)):
            with self.subTest(keys=tuple(rejected)):
                with self.assertRaisesRegex(ValueError, 'Unexpected JSON fields'):
                    transport.verify_envelope(rejected, 'primary', '123', '1')
