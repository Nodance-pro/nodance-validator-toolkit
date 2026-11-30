import contextlib
import io
import json
import math
import os
import random
import struct
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from unittest.mock import mock_open, patch

import nodance_check as checker
import nodance_compare as compare


NOW = datetime(2020, 11, 30, 12, tzinfo=timezone.utc)
USAGE = namedtuple('Usage', 'total used free')


def snapshot(role='standalone', at=NOW, chain='solana'):
    return {
        'version': '0.2.0-dev', 'schema_version': 2, 'timestamp_utc': at.isoformat(),
        'chain_label': chain, 'role': role, 'scope': 'local Linux checks only',
        'status': 'NO_WARNINGS', 'checks': [
            {'check': 'cpu', 'status': 'INFO', 'detail': 'private detail',
             'metrics': {'logical_cpus': 8}, 'thresholds': {'min_logical_cpus': None}},
            {'check': 'memory', 'status': 'INFO', 'detail': '',
             'metrics': {'total_gib': 32, 'available_gib': 16},
             'thresholds': {'min_total_gib': None}},
            {'check': 'disk', 'status': 'PASS', 'detail': '',
             'metrics': {'total_gib': 100, 'free_gib': 40, 'free_percent': 40},
             'thresholds': {'min_free_gib': None, 'min_free_percent': 15}},
            {'check': 'time_sync', 'status': 'PASS', 'detail': '',
             'metrics': {'ntp_synchronized': True}, 'thresholds': {}},
            {'check': 'service', 'status': 'SKIP', 'detail': '',
             'metrics': {'configured': False, 'load_state': None, 'active_state': None},
             'thresholds': {}},
        ],
    }


def check_at(report, name):
    return next(check for check in report['checks'] if check['check'] == name)


def codes(result):
    return [item['code'] for item in result['diagnostics']]


def adjacent_positive(value, direction):
    bits, = struct.unpack('>Q', struct.pack('>d', value))
    return struct.unpack('>d', struct.pack('>Q', bits + direction))[0]


def set_disk(report, percent, minimum=15):
    check = check_at(report, 'disk')
    check['metrics'].update(free_gib=percent, free_percent=percent)
    check['thresholds']['min_free_percent'] = minimum
    check['status'] = 'PASS' if percent >= minimum else 'WARN'


def set_service(report, state):
    check = check_at(report, 'service')
    check['metrics'].update(configured=True, load_state='loaded', active_state=state)
    check['status'] = 'PASS' if state == 'active' else 'WARN'


class ValidationTests(unittest.TestCase):
    def assert_invalid(self, data, code):
        with self.assertRaises(compare.InputError) as error:
            compare.validate_snapshot(data)
        self.assertEqual(error.exception.context['code'], code)

    def test_required_fields_versions_and_enums(self):
        for value in (None, True, 2.0, 1, 3, '2'):
            with self.subTest(version=value):
                self.assert_invalid(dict(snapshot(), schema_version=value),
                                    'UNSUPPORTED_SCHEMA_VERSION')
        legacy = snapshot()
        del legacy['schema_version']
        self.assert_invalid(legacy, 'UNSUPPORTED_SCHEMA_VERSION')
        for field in ('version', 'timestamp_utc', 'chain_label', 'role', 'scope', 'status', 'checks'):
            with self.subTest(missing=field):
                data = snapshot()
                del data[field]
                self.assert_invalid(data, 'INVALID_REPORT')
        for field, value, code in (
            ('role', 'replica', 'INVALID_ROLE'), ('chain_label', 'Solana', 'INVALID_CHAIN_LABEL'),
            ('status', 'PASS', 'INVALID_REPORT_STATUS'), ('checks', {}, 'INVALID_REPORT'),
        ):
            with self.subTest(field=field):
                self.assert_invalid(dict(snapshot(), **{field: value}), code)
        self.assert_invalid([], 'INVALID_REPORT')

    def test_timestamps(self):
        zulu = dict(snapshot(), timestamp_utc='2020-11-30T12:00:00Z')
        self.assertEqual(compare.validate_snapshot(zulu)['timestamp'], NOW)
        self.assertEqual(compare.validate_snapshot(snapshot())['timestamp'], NOW)
        for value in ('2020-11-30T12:00:00', '2020-11-30T13:00:00+01:00',
                      '2020-02-30T12:00:00Z', '2020-11-30', '2020-11-30T12:00:00.1234567Z'):
            with self.subTest(timestamp=value):
                self.assert_invalid(dict(snapshot(), timestamp_utc=value), 'INVALID_TIMESTAMP')

    def test_check_structure_duplicates_and_extensions(self):
        for key in ('check', 'status', 'detail', 'metrics', 'thresholds'):
            with self.subTest(check_key=key):
                data = snapshot()
                del data['checks'][0][key]
                self.assert_invalid(data, 'INVALID_CHECK')
        data = snapshot()
        data['checks'][0]['status'] = 'MAYBE'
        self.assert_invalid(data, 'INVALID_CHECK_STATUS')
        data = snapshot()
        data['extra_root'] = 1
        extra = {'check': 'future-check', 'status': 'FUTURE', 'detail': '',
                 'metrics': {'extension': True}, 'thresholds': {}}
        data['checks'].append(extra)
        data['checks'][0]['metrics']['future_metric'] = 'ignored'
        normalized = compare.validate_snapshot(data)
        self.assertEqual(normalized['ignored_checks'], 1)
        self.assertEqual(normalized['checks']['cpu']['metrics'], {'logical_cpus': 8})
        data['checks'].append(extra)
        self.assert_invalid(data, 'DUPLICATE_CHECK')
        data['checks'][-1] = data['checks'][0]
        self.assert_invalid(data, 'DUPLICATE_CHECK')

    def test_invalid_metric_types_ranges_and_thresholds(self):
        for name, key, invalid in (
            ('cpu', 'logical_cpus', (0, -1, True, 1.5, 1.0)),
            ('memory', 'total_gib', (0, -1, float('nan'), float('inf'), '4')),
            ('memory', 'available_gib', (-1, False)),
            ('disk', 'total_gib', (0, -1)),
            ('disk', 'free_gib', (-1,)),
            ('disk', 'free_percent', (-1, 101)),
            ('time_sync', 'ntp_synchronized', (0, 'false')),
            ('service', 'configured', (None, 1)),
            ('service', 'active_state', (True, '')),
        ):
            for value in invalid:
                with self.subTest(check=name, metric=key, value=value):
                    data = snapshot()
                    check_at(data, name)['metrics'][key] = value
                    self.assert_invalid(data, 'INVALID_METRIC')
        for name, key, value in (
            ('disk', 'min_free_percent', 101), ('disk', 'min_free_percent', None),
            ('cpu', 'min_logical_cpus', -1), ('cpu', 'min_logical_cpus', True),
            ('memory', 'min_total_gib', float('inf')),
        ):
            with self.subTest(threshold=key):
                data = snapshot()
                check_at(data, name)['thresholds'][key] = value
                self.assert_invalid(data, 'INVALID_THRESHOLD')

    def test_metric_consistency(self):
        for name, metric, value, code in (
            ('memory', 'available_gib', 33, 'INCONSISTENT_METRICS'),
            ('disk', 'free_gib', 101, 'INCONSISTENT_METRICS'),
            ('disk', 'free_percent', 41, 'INCONSISTENT_DISK_PERCENT'),
            ('service', 'active_state', 'active', 'INCONSISTENT_SERVICE_CONFIGURATION'),
        ):
            with self.subTest(metric=metric):
                data = snapshot()
                check_at(data, name)['metrics'][metric] = value
                self.assert_invalid(data, code)
        for free in (0, 100):
            data = snapshot()
            set_disk(data, free)
            compare.validate_snapshot(data)

    def test_byte_counter_bounds_match_checker_integer_rounding(self):
        rng = random.Random(6803763)
        for base in (16, 2 ** 52, 2 ** 53, 2 ** 54, 2 ** 60, 2 ** 64, 2 ** 127):
            for _ in range(16):
                count = base + rng.randrange(-8, 9)
                gib = count / checker.GIB
                low, high = compare.byte_counter_bounds(gib)
                with self.subTest(count=count):
                    self.assertLessEqual(low, count)
                    self.assertLessEqual(count, high)
                    self.assertEqual((low / checker.GIB, high / checker.GIB), (gib, gib))
                    self.assertLess((low - 1) / checker.GIB, gib)
                    self.assertGreater((high + 1) / checker.GIB, gib)
        self.assertEqual(compare.byte_counter_bounds(0.0), (0, 0))
        self.assertIsNone(compare.byte_counter_bounds(5e-324))

    def test_numeric_policy_matches_exact_decimal_order(self):
        for name, key, metric, values in (
            ('cpu', 'min_logical_cpus', 'logical_cpus', (8, 10 ** 18 + 127)),
            ('memory', 'min_total_gib', 'total_gib', (5e-324, 16.0, sys.float_info.max)),
            ('disk', 'min_free_gib', 'free_gib', (5e-324, 16.0, sys.float_info.max)),
            ('disk', 'min_free_percent', 'free_percent', (5e-324, 15.0, 100.0)),
        ):
            for value in values:
                neighbors = (adjacent_positive(float(value), -1), float(value),
                             adjacent_positive(float(value), 1))
                thresholds = sorted({value, *neighbors})
                outcomes = []
                for threshold in thresholds:
                    if not math.isfinite(threshold) or (metric == 'free_percent' and threshold > 100):
                        continue
                    with self.subTest(metric=metric, value=value, threshold=threshold):
                        limits = dict.fromkeys(compare.MINIMUMS[name])
                        limits[key] = threshold
                        status, _ = compare.numeric_policy(
                            name, {metric: value}, limits, 'right', 'warning')
                        below = Fraction(str(value)) < Fraction(str(threshold))
                        self.assertEqual(status, 'WARN' if below else 'PASS')
                        outcomes.append(int(status == 'WARN'))
                self.assertEqual(outcomes, sorted(outcomes))

    def test_threshold_equivalence_matches_exact_decimal_reference(self):
        rng = random.Random(6803763)
        for name, minimums in compare.MINIMUMS.items():
            for key in minimums:
                values = [0, -0.0, 15, 15.0, 5e-324, 15.000000000000002]
                if key != 'min_free_percent':
                    values.extend([10 ** 23, 1e23, 1.0000000000000001e18,
                                   1000000000000000128, 1000000000000000100])
                pairs = [(first, second) for first in values for second in values]
                rng.shuffle(pairs)
                for first, second in pairs:
                    with self.subTest(check=name, key=key, first=first, second=second):
                        left = compare.canonical_thresholds({key: first})
                        right = compare.canonical_thresholds({key: second})
                        self.assertEqual(left == right, Fraction(str(first)) == Fraction(str(second)))
                self.assertNotEqual(compare.canonical_thresholds({key: None}),
                                    compare.canonical_thresholds({key: 0}))
                self.assertNotEqual(compare.canonical_thresholds({key: None}),
                                    compare.canonical_thresholds({}))

    def test_genuine_disk_percentages_against_adjacent_thresholds(self):
        rng = random.Random(20261130)
        for base in (1, 2 ** 53, 2 ** 54, 2 ** 63, 2 ** 64, 2 ** 127):
            for _ in range(16):
                total = base + rng.randrange(16)
                free = rng.randrange(total + 1)
                percent = 100 * free / total
                metrics = {'total_gib': total / checker.GIB, 'free_gib': free / checker.GIB,
                           'free_percent': percent}
                thresholds = [percent, adjacent_positive(percent, 1)]
                if percent:
                    thresholds.append(adjacent_positive(percent, -1))
                for threshold in thresholds:
                    if threshold > 100:
                        continue
                    with self.subTest(total=total, free=free, threshold=threshold):
                        status, reasons = compare.numeric_policy(
                            'disk', metrics, {'min_free_percent': threshold, 'min_free_gib': None},
                            'right', 'warning')
                        self.assertNotIn('DISK_THRESHOLD_CONFLICT', codes({'diagnostics': reasons}))
                        expected = 'WARN' if Fraction(str(percent)) < Fraction(str(threshold)) else 'PASS'
                        self.assertEqual(status, expected)


class ComparisonTests(unittest.TestCase):
    def compare(self, left, right, mode='before-after', options=()):
        _, policy = compare.parse_args(['--mode', mode, 'a', 'b', *options])
        snapshots = {side: compare.validate_snapshot(data)
                     for side, data in (('left', left), ('right', right))}
        return compare.compare_snapshots(snapshots, policy, NOW)

    def test_modes_and_incompatible_pairs(self):
        left = snapshot(at=NOW - timedelta(seconds=1))
        right = snapshot()
        for mode in ('before-after', 'over-time'):
            result = self.compare(left, right, mode)
            self.assertEqual((result['mode'], result['exit_code']), (mode, 0))
        self.assertEqual(self.compare(snapshot('primary'), snapshot('backup'),
                                      'primary-backup')['exit_code'], 0)
        for first, second, mode, code in (
            (left, dict(right, chain_label='generic'), 'before-after', 'CHAIN_MISMATCH'),
            (left, dict(right, role='backup'), 'over-time', 'TEMPORAL_ROLE_MISMATCH'),
            (right, left, 'over-time', 'TIMESTAMP_ORDER'),
            (right, right, 'before-after', 'TIMESTAMP_ORDER'),
            (snapshot('backup'), snapshot('primary'), 'primary-backup',
             'PRIMARY_BACKUP_ROLE_MISMATCH'),
            (snapshot('primary'), snapshot('primary'), 'primary-backup',
             'PRIMARY_BACKUP_ROLE_MISMATCH'),
        ):
            with self.subTest(code=code):
                with self.assertRaises(compare.InputError) as error:
                    self.compare(first, second, mode)
                self.assertEqual(error.exception.context['code'], code)

    def test_freshness_and_boundaries(self):
        primary = snapshot('primary', NOW - timedelta(days=1))
        backup = snapshot('backup', NOW - timedelta(hours=23))
        self.assertEqual(self.compare(primary, backup, 'primary-backup')['exit_code'], 0)
        older = snapshot('primary', NOW - timedelta(days=1, seconds=1))
        result = self.compare(older, backup, 'primary-backup')
        self.assertEqual((result['status'], result['checks']), ('INCOMPLETE', []))
        self.assertEqual(codes(result), ['SNAPSHOT_TOO_OLD', 'SNAPSHOT_GAP_TOO_LARGE'])
        self.assertEqual(self.compare(
            older, backup, 'primary-backup',
            ('--max-age-seconds', 'off', '--max-gap-seconds', 'off'))['exit_code'], 0)
        earlier = snapshot(at=NOW - timedelta(days=100))
        permitted = snapshot(at=NOW + timedelta(seconds=300))
        self.assertEqual(self.compare(earlier, permitted, 'over-time')['exit_code'], 0)
        future = snapshot(at=NOW + timedelta(seconds=301))
        self.assertEqual(codes(self.compare(earlier, future, 'before-after')),
                         ['SNAPSHOT_IN_FUTURE'])
        self.assertEqual(codes(self.compare(earlier, snapshot(), 'over-time',
                         ('--max-gap-seconds', '0'))), ['SNAPSHOT_GAP_TOO_LARGE'])

    def test_hardware_deltas_and_zero_baseline(self):
        left, right = snapshot('primary'), snapshot('backup')
        check_at(right, 'cpu')['metrics']['logical_cpus'] = 4
        check_at(left, 'memory')['metrics']['available_gib'] = 0
        check_at(right, 'memory')['metrics'].update(total_gib=16, available_gib=8)
        set_disk(right, 25)
        result = self.compare(left, right, 'primary-backup')
        self.assertEqual(result['status'], 'NO_WARNINGS')
        cpu = check_at(result, 'cpu')['metrics']['logical_cpus']
        self.assertEqual((cpu['absolute_delta'], cpu['relative_delta_percent']), (-4, -50))
        memory = check_at(result, 'memory')['metrics']['available_gib']
        self.assertEqual((memory['absolute_delta'], memory['relative_delta_percent'],
                          memory['delta_reason']), (8, None, 'ZERO_BASELINE'))
        disk = check_at(result, 'disk')['metrics']['free_percent']
        self.assertEqual((disk['absolute_delta'], disk['delta_unit'],
                          disk['relative_delta_percent']), (-15, 'percentage_points', None))

    def test_relative_delta_overflow_is_null(self):
        item = compare.metric_difference('memory', 'available_gib', {
            'left': {'available_gib': 1e-300}, 'right': {'available_gib': 1e300},
        })
        self.assertEqual(item['delta_reason'], 'RELATIVE_DELTA_OUT_OF_RANGE')
        self.assertIsNone(item['relative_delta_percent'])
        json.dumps(item, allow_nan=False)

    def test_regression_improvement_and_persistent_warning(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        for before, after, classification, exit_code in (
            (20, 10, 'REGRESSION', 1), (10, 20, 'IMPROVEMENT', 0),
            (10, 10, 'UNCHANGED', 1),
        ):
            with self.subTest(classification=classification):
                set_disk(left, before)
                set_disk(right, after)
                result = self.compare(left, right)
                self.assertEqual(result['exit_code'], exit_code)
                self.assertEqual(check_at(result, 'disk')['classification'], classification)

    def test_different_thresholds_and_common_policy(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        set_disk(left, 20, 15)
        set_disk(right, 20, 25)
        result = self.compare(left, right)
        self.assertEqual(result['exit_code'], 1)
        self.assertIn('REPORTED_THRESHOLDS_DIFFER', codes(result))
        disk = check_at(result, 'disk')
        self.assertEqual(disk['classification'], 'POLICY_DIFFERENCE')
        result = self.compare(left, right, options=(
            '--threshold-policy', 'common', '--min-disk-percent', '20', '--min-ram-gib', '32'))
        disk = check_at(result, 'disk')
        self.assertEqual(disk['source_status'], {'left': 'PASS', 'right': 'WARN'})
        self.assertEqual(disk['policy_status'], {'left': 'PASS', 'right': 'PASS'})
        self.assertEqual(disk['applied_thresholds']['right']['min_free_percent'], 20)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(check_at(result, 'cpu')['policy_status']['right'], 'INFO')

    def test_changed_minimum_with_unchanged_measurement_is_policy_difference(self):
        for name, minimum, measurement in (
            ('cpu', 'min_logical_cpus', 8),
            ('memory', 'min_total_gib', 32),
            ('disk', 'min_free_gib', 40),
            ('disk', 'min_free_percent', 40),
        ):
            with self.subTest(minimum=minimum):
                left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
                for report, threshold, status in ((left, measurement, 'PASS'),
                                                  (right, measurement + 1, 'WARN')):
                    check = check_at(report, name)
                    check['thresholds'][minimum] = threshold
                    check['status'] = status
                result = self.compare(left, right)
                self.assertEqual(result['exit_code'], 1)
                self.assertEqual(check_at(result, name)['classification'], 'POLICY_DIFFERENCE')
                self.assertIn('REPORTED_THRESHOLDS_DIFFER', codes(result))

    def test_equal_minimum_with_changed_measurement_is_regression(self):
        for name, minimum, measurement, first in (
            ('cpu', 'min_logical_cpus', 'logical_cpus', 8),
            ('memory', 'min_total_gib', 'total_gib', 32),
            ('disk', 'min_free_gib', 'free_gib', 40),
            ('disk', 'min_free_percent', 'free_percent', 40),
        ):
            with self.subTest(minimum=minimum):
                left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
                for report, value, threshold, status in ((left, first, first, 'PASS'),
                                                         (right, first - 1, float(first), 'WARN')):
                    check = check_at(report, name)
                    if name == 'disk':
                        set_disk(report, value)
                    else:
                        check['metrics'][measurement] = value
                    check['thresholds'][minimum] = threshold
                    check['status'] = status
                result = self.compare(left, right)
                self.assertEqual(result['exit_code'], 1)
                self.assertEqual(check_at(result, name)['classification'], 'REGRESSION')
                self.assertNotIn('REPORTED_THRESHOLDS_DIFFER', codes(result))

    def test_unconfigured_and_zero_threshold_differ_without_changing_precedence(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        check_at(right, 'cpu')['thresholds']['min_logical_cpus'] = 0
        check_at(right, 'cpu')['status'] = 'PASS'
        result = self.compare(left, right)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(check_at(result, 'cpu')['classification'], 'POLICY_DIFFERENCE')
        self.assertIn('REPORTED_THRESHOLDS_DIFFER', codes(result))
        check_at(left, 'time_sync')['metrics']['ntp_synchronized'] = None
        check_at(left, 'time_sync')['status'] = 'UNKNOWN'
        self.assertEqual(self.compare(left, right)['exit_code'], 2)
        set_disk(right, 10)
        result = self.compare(left, right)
        self.assertEqual(result['exit_code'], 1)
        self.assertIn('NULL_METRIC', codes(result))
        self.assertIn('BELOW_MIN_FREE_PERCENT', codes(result))

    def test_disk_threshold_conflict_under_reported_and_common_policy(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        disk = check_at(right, 'disk')
        free = 150 - 4096 / checker.GIB
        for options in ((), ('--threshold-policy', 'common', '--min-disk-percent', '15')):
            for free_gib, reported in ((free, 15), (150, 100 * (free / 1000)),
                                       (149.99999999999997, 15)):
                with self.subTest(policy=options, free_gib=free_gib, reported=reported):
                    disk['metrics'].update(total_gib=1000, free_gib=free_gib,
                                           free_percent=reported)
                    disk['status'] = 'PASS' if reported >= 15 else 'WARN'
                    result = self.compare(left, right, options=options)
                    self.assertEqual((result['exit_code'], result['status']), (2, 'INCOMPLETE'))
                    self.assertIn('DISK_THRESHOLD_CONFLICT', codes(result))
                    comparison = check_at(result, 'disk')
                    self.assertEqual(comparison['policy_status']['right'], 'UNKNOWN')
                    self.assertEqual(comparison['source_status']['right'], disk['status'])
                    self.assertEqual(comparison['metrics']['free_percent']['right'], reported)

    def test_disk_threshold_conflict_does_not_hide_independent_gib_warning(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        disk = check_at(right, 'disk')
        disk['metrics'].update(total_gib=1000, free_gib=150 - 4096 / checker.GIB,
                               free_percent=15)
        disk['thresholds']['min_free_gib'] = 151
        disk['status'] = 'WARN'
        result = self.compare(left, right)
        self.assertEqual(result['exit_code'], 1)
        self.assertIn('DISK_THRESHOLD_CONFLICT', codes(result))
        self.assertIn('BELOW_MIN_FREE_GIB', codes(result))

    def test_missing_threshold_vs_null_and_configured_zero(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        del check_at(right, 'cpu')['thresholds']['min_logical_cpus']
        result = self.compare(left, right)
        self.assertEqual(result['exit_code'], 2)
        self.assertIn('MISSING_THRESHOLD', codes(result))
        result = self.compare(left, right, options=('--threshold-policy', 'common', '--min-cpu', '0'))
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(check_at(result, 'cpu')['policy_status']['right'], 'PASS')

    def test_partial_unknown_missing_metric_check_and_precedence(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        check_at(left, 'memory')['status'] = 'UNKNOWN'
        check_at(left, 'memory')['metrics']['available_gib'] = None
        del check_at(right, 'cpu')['metrics']['logical_cpus']
        right['checks'].remove(check_at(right, 'time_sync'))
        set_disk(right, 10)
        result = self.compare(left, right)
        self.assertEqual((result['status'], result['exit_code']), ('WARN', 1))
        for code in ('MISSING_CHECK', 'MISSING_METRIC', 'NULL_METRIC', 'BELOW_MIN_FREE_PERCENT'):
            self.assertIn(code, codes(result))
        memory = check_at(result, 'memory')
        self.assertEqual(memory['classification'], 'COVERAGE_CHANGE')
        self.assertEqual(memory['metrics']['total_gib']['absolute_delta'], 0)
        self.assertEqual(memory['metrics']['available_gib']['delta_reason'], 'UNAVAILABLE_LEFT')

    def test_metric_coverage_loss_even_when_threshold_still_passes(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        for report in (left, right):
            memory = check_at(report, 'memory')
            memory['thresholds']['min_total_gib'] = 16
            memory['status'] = 'PASS'
        check_at(right, 'memory')['metrics']['available_gib'] = None
        result = self.compare(left, right)
        memory = check_at(result, 'memory')
        self.assertEqual(memory['policy_status'], {'left': 'PASS', 'right': 'PASS'})
        self.assertEqual(memory['classification'], 'COVERAGE_CHANGE')
        self.assertEqual(result['exit_code'], 2)

    def test_false_ntp_and_contradictory_source_status(self):
        left, right = snapshot('primary'), snapshot('backup')
        check_at(right, 'time_sync')['metrics']['ntp_synchronized'] = False
        result = self.compare(left, right, 'primary-backup')
        self.assertIn('SOURCE_STATUS_MISMATCH', codes(result))
        self.assertIn('NTP_NOT_SYNCHRONIZED', codes(result))
        self.assertEqual(result['exit_code'], 1)
        ntp = check_at(result, 'time_sync')
        self.assertEqual(ntp['source_status']['right'], 'PASS')
        self.assertEqual(ntp['policy_status']['right'], 'WARN')
        self.assertEqual(ntp['classification'], 'REQUIREMENT_DIFFERENCE')
        self.assertTrue(ntp['metrics']['ntp_synchronized']['changed'])
        check_at(right, 'time_sync')['metrics']['ntp_synchronized'] = None
        self.assertEqual(self.compare(left, right, 'primary-backup')['exit_code'], 2)

    def test_source_warn_does_not_override_policy(self):
        left, right = snapshot('primary'), snapshot('backup')
        right['status'] = 'WARN'
        check_at(right, 'disk')['status'] = 'WARN'
        result = self.compare(left, right, 'primary-backup')
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(codes(result), ['SOURCE_STATUS_MISMATCH'])
        self.assertEqual(check_at(result, 'disk')['policy_status']['right'], 'PASS')

    def test_service_expectations_and_optional_service(self):
        primary, backup = snapshot('primary'), snapshot('backup')
        self.assertEqual(self.compare(primary, backup, 'primary-backup')['exit_code'], 0)
        backup['checks'].remove(check_at(backup, 'service'))
        self.assertEqual(self.compare(primary, backup, 'primary-backup')['exit_code'], 0)
        result = self.compare(primary, backup, 'primary-backup',
                              ('--expect-right-service', 'inactive'))
        self.assertEqual(result['exit_code'], 2)
        backup = snapshot('backup')
        set_service(primary, 'active')
        set_service(backup, 'inactive')
        result = self.compare(primary, backup, 'primary-backup',
                              ('--expect-left-service', 'active', '--expect-right-service', 'inactive'))
        self.assertEqual(result['exit_code'], 0)
        service = check_at(result, 'service')
        self.assertEqual(service['source_status']['right'], 'WARN')
        self.assertEqual(service['policy_status']['right'], 'PASS')
        result = self.compare(primary, backup, 'primary-backup',
                              ('--expect-right-service', 'active'))
        self.assertEqual(result['exit_code'], 1)
        self.assertIn('UNEXPECTED_SERVICE_STATE', codes(result))
        check_at(backup, 'service')['metrics']['load_state'] = 'not-found'
        self.assertEqual(self.compare(primary, backup, 'primary-backup',
                         ('--expect-right-service', 'inactive'))['exit_code'], 2)

    def test_deterministic_check_order_and_ignored_extensions(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        first = self.compare(left, right)
        right['checks'].reverse()
        self.assertEqual(self.compare(left, right), first)
        right['checks'].append({
            'check': 'confidential extension name', 'status': 'INFO', 'detail': '',
            'metrics': {}, 'thresholds': {},
        })
        result = self.compare(left, right)
        self.assertIn('UNKNOWN_CHECKS_IGNORED', codes(result))
        self.assertNotIn('confidential extension name', json.dumps(result))


class FileAndCliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.left = self.directory / 'sensitive-left-path.json'
        self.right = self.directory / 'sensitive-right-path.json'
        self.left.write_text(json.dumps(snapshot(at=NOW - timedelta(seconds=1))), encoding='utf-8')
        self.right.write_text(json.dumps(snapshot()), encoding='utf-8')

    def run_main(self, *options, as_json=True):
        out = io.StringIO()
        args = ['--mode', 'before-after', str(self.left), str(self.right), *options]
        if as_json:
            args.append('--json')
        with contextlib.redirect_stdout(out):
            rc = compare.main(args)
        return rc, json.loads(out.getvalue()) if as_json else out.getvalue()

    def test_malformed_inputs_error_output_and_redaction(self):
        for data, expected in (
            (b'', 'MALFORMED_JSON'), (b'{"secret":', 'MALFORMED_JSON'),
            (b'{} []', 'MALFORMED_JSON'), (b'\xff secret', 'INVALID_UTF8'),
            (b'{"secret":1,"secret":2}', 'DUPLICATE_JSON_KEY'),
            (b'{"x":{"secret":1,"secret":2}}', 'DUPLICATE_JSON_KEY'),
            (b'{"x":NaN}', 'INVALID_NUMBER'), (b'{"x":Infinity}', 'INVALID_NUMBER'),
            (b'{"x":-Infinity}', 'INVALID_NUMBER'), (b'{"x":1e999}', 'INVALID_NUMBER'),
            (b'{"x":' + b'9' * 400 + b'}', 'INVALID_NUMBER'),
            (b'[' * 100 + b'0' + b']' * 100, 'JSON_TOO_DEEP'),
            (b'[' * 2000 + b'0' + b']' * 2000, 'JSON_TOO_DEEP'),
        ):
            with self.subTest(data=data[:30]):
                self.right.write_bytes(data)
                rc, result = self.run_main()
                self.assertEqual((rc, result['status'], codes(result)),
                                 (3, 'INPUT_ERROR', [expected]))
                self.assertEqual(result['diagnostics'][0]['side'], 'right')
                self.assertIsNone(result['inputs']['right'])
                self.assertEqual(result['checks'], [])
                for secret in ('secret', 'private detail', str(self.left), str(self.right)):
                    self.assertNotIn(secret, json.dumps(result))

    def test_numeric_tokens_rejected_before_rounding(self):
        for field, original, token, code in (
            ('available_gib', 16, '-1e-400', 'INVALID_NUMBER'),
            ('available_gib', 16, '1e-400', 'INVALID_NUMBER'),
            ('available_gib', 16, '-5e-324', 'INVALID_METRIC'),
            ('min_free_percent', 15, '-1e-400', 'INVALID_NUMBER'),
            ('min_free_percent', 15, '1e-400', 'INVALID_NUMBER'),
            ('min_free_percent', 15, '100.00000000000000000001', 'INVALID_THRESHOLD'),
            ('min_free_percent', 15, '1e+309', 'INVALID_NUMBER'),
            ('min_free_percent', 15, '1.' + '0' * 1023, 'INVALID_NUMBER'),
        ):
            with self.subTest(field=field, token=token[:30]):
                data = json.dumps(snapshot()).replace(
                    '"{}": {}'.format(field, original), '"{}": {}'.format(field, token))
                self.right.write_text(data, encoding='utf-8')
                rc, result = self.run_main()
                self.assertEqual((rc, codes(result)), (3, [code]))

    def test_unsupported_precision_in_all_numeric_json_fields(self):
        fields = (
            ('cpu', 'metrics', 'logical_cpus', '8.00000000000000000001', 'INVALID_METRIC'),
            ('cpu', 'thresholds', 'min_logical_cpus', '8.00000000000000000001', None),
            ('memory', 'metrics', 'total_gib', '32.00000000000000000001', None),
            ('memory', 'metrics', 'available_gib', '16.00000000000000000001', None),
            ('memory', 'thresholds', 'min_total_gib', '16.00000000000000000001', None),
            ('disk', 'metrics', 'total_gib', '100.00000000000000000001', None),
            ('disk', 'metrics', 'free_gib', '15.00000000000000000001', None),
            ('disk', 'metrics', 'free_percent', '15.00000000000000000001', None),
            ('disk', 'thresholds', 'min_free_gib', '15.00000000000000000001', None),
            ('disk', 'thresholds', 'min_free_percent', '15.00000000000000000001', None),
        )
        for name, block, field, number, code in fields:
            with self.subTest(check=name, field=field):
                report = snapshot()
                set_disk(report, 15)
                check_at(report, name)[block][field] = 'numeric placeholder'
                data = json.dumps(report).replace('"numeric placeholder"', number)
                self.right.write_text(data, encoding='utf-8')
                rc, result = self.run_main()
                self.assertEqual((rc, codes(result)),
                                 (3, [code or 'UNSUPPORTED_NUMERIC_PRECISION']))

    def test_cli_rejects_unsupported_precision_for_every_minimum(self):
        for flag in ('--min-cpu', '--min-ram-gib', '--min-disk-gib', '--min-disk-percent'):
            with self.subTest(flag=flag):
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        with self.assertRaises(SystemExit) as error:
                            self.run_main('--threshold-policy', 'common', flag,
                                          '15.00000000000000000001')
                self.assertEqual((error.exception.code, out.getvalue()), (3, ''))
                self.assertIn('unsupported precision', err.getvalue())

    def test_high_precision_rounding_down_and_up_are_rejected(self):
        for token in ('15.00000000000000000001', '14.99999999999999999999', '2.4e-324'):
            with self.subTest(token=token):
                report = snapshot()
                set_disk(report, 15)
                self.right.write_text(json.dumps(report).replace('"min_free_percent": 15',
                                                                '"min_free_percent": ' + token))
                rc, result = self.run_main()
                code = 'INVALID_NUMBER' if token == '2.4e-324' else 'UNSUPPORTED_NUMERIC_PRECISION'
                self.assertEqual((rc, codes(result)), (3, [code]))
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        self.run_main('--threshold-policy', 'common', '--min-disk-percent', token)
                self.assertEqual(error.exception.code, 3)

    def test_exact_large_integer_policy_remains_exact_in_json(self):
        report = snapshot()
        check_at(report, 'cpu')['metrics']['logical_cpus'] = 2 ** 53
        minimum = 2 ** 53 + 1
        check_at(report, 'cpu')['thresholds']['min_logical_cpus'] = minimum
        self.right.write_text(json.dumps(report), encoding='utf-8')
        rc, result = self.run_main()
        self.assertEqual(rc, 1)
        self.assertEqual(check_at(result, 'cpu')['applied_thresholds']['right']['min_logical_cpus'],
                         minimum)
        rc, result = self.run_main('--threshold-policy', 'common', '--min-cpu', str(minimum))
        self.assertEqual(rc, 1)
        self.assertEqual(result['policy']['common_minimums']['min_logical_cpus'], minimum)

    def test_large_cpu_thresholds_use_exact_equality_in_json_and_text(self):
        left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
        measured = 1000000000000000110
        earlier = 1.0000000000000001e18
        later = 1000000000000000128
        self.assertEqual(earlier, later)  # Native equality hides the policy change.
        for path, report, minimum, status in ((self.left, left, earlier, 'PASS'),
                                               (self.right, right, later, 'WARN')):
            cpu = check_at(report, 'cpu')
            cpu['metrics']['logical_cpus'] = measured
            cpu['thresholds']['min_logical_cpus'] = minimum
            cpu['status'] = status
            path.write_text(json.dumps(report), encoding='utf-8')
        rc, result = self.run_main()
        cpu = check_at(result, 'cpu')
        self.assertEqual((rc, cpu['classification']), (1, 'POLICY_DIFFERENCE'))
        self.assertEqual(cpu['policy_status'], {'left': 'PASS', 'right': 'WARN'})
        self.assertIn('REPORTED_THRESHOLDS_DIFFER', codes(result))
        rc, output = self.run_main(as_json=False)
        self.assertEqual(rc, 1)
        self.assertIn('reported thresholds: {"min_logical_cpus": 1.0000000000000001e+18}'
                      ' -> {"min_logical_cpus": 1000000000000000128}', output)
        rc, result = self.run_main('--threshold-policy', 'common', '--min-cpu', str(later))
        self.assertEqual(rc, 1)
        cpu = check_at(result, 'cpu')
        self.assertEqual(cpu['policy_status'], {'left': 'WARN', 'right': 'WARN'})
        self.assertNotEqual(cpu['classification'], 'POLICY_DIFFERENCE')
        self.assertIn('REPORTED_THRESHOLDS_DIFFER', codes(result))

    def test_equivalent_integer_decimal_and_scientific_json_minima(self):
        for first, second in (('15', '15.0'), ('15.0', '1.5e1'),
                              ('100000000000000000000000', '1e23')):
            with self.subTest(first=first, second=second):
                left, right = snapshot(at=NOW - timedelta(seconds=1)), snapshot()
                for path, report, number in ((self.left, left, first),
                                             (self.right, right, second)):
                    cpu = check_at(report, 'cpu')
                    cpu['metrics']['logical_cpus'] = 10 ** 23
                    cpu['thresholds']['min_logical_cpus'] = 'numeric placeholder'
                    cpu['status'] = 'PASS'
                    data = json.dumps(report).replace('"numeric placeholder"', number)
                    path.write_text(data, encoding='utf-8')
                rc, result = self.run_main()
                self.assertEqual((rc, check_at(result, 'cpu')['classification']), (0, 'UNCHANGED'))
                self.assertNotIn('REPORTED_THRESHOLDS_DIFFER', codes(result))
                self.assertNotIn('reported thresholds:', self.run_main(as_json=False)[1])

    def test_representable_numeric_boundaries_remain_valid(self):
        original = json.dumps(snapshot())
        for token, expected in (('0e-999', 0), ('-0.0', 0), ('5e-324', 5e-324),
                                ('1.7976931348623157e308', sys.float_info.max)):
            with self.subTest(token=token):
                self.right.write_text(original.replace(
                    '"total_gib": 32', '"total_gib": 1.7976931348623157e308').replace(
                    '"available_gib": 16', '"available_gib": ' + token), encoding='utf-8')
                rc, result = self.run_main()
                self.assertEqual(rc, 0)
                self.assertEqual(check_at(result, 'memory')['metrics']['available_gib']['right'],
                                 expected)

    def test_size_boundary_and_file_errors(self):
        original = self.right.read_bytes()
        padded = original.ljust(compare.MAX_INPUT_BYTES)
        self.right.write_bytes(padded)
        self.assertEqual(self.run_main()[0], 0)
        self.right.write_bytes(padded + b' ')
        self.assertEqual(codes(self.run_main()[1]), ['INPUT_TOO_LARGE'])
        self.right.unlink()
        self.assertEqual(codes(self.run_main()[1]), ['FILE_READ_ERROR'])
        self.right.mkdir()
        self.assertEqual(codes(self.run_main()[1]), ['NOT_REGULAR_FILE'])

    def test_permission_failure_is_sanitized(self):
        with patch.object(compare.os, 'open', side_effect=PermissionError('sensitive filename')):
            rc, result = self.run_main()
        self.assertEqual((rc, codes(result)), (3, ['FILE_READ_ERROR']))
        self.assertNotIn('sensitive filename', json.dumps(result))

    def test_read_bound_is_enforced_when_size_changes_after_stat(self):
        self.right.write_bytes(b' ' * (compare.MAX_INPUT_BYTES + 1))
        with patch.object(compare.os, 'fstat', return_value=self.left.stat()):
            self.assertEqual(codes(self.run_main()[1]), ['INPUT_TOO_LARGE'])

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'requires POSIX FIFO')
    def test_fifo_does_not_block_actual_cli(self):
        self.right.unlink()
        os.mkfifo(self.right)
        entry = str(Path(compare.__file__).resolve())
        completed = subprocess.run(
            [sys.executable, '-B', entry, '--mode', 'before-after', '--json',
             str(self.left), str(self.right)], capture_output=True, text=True, timeout=5)
        self.assertEqual(completed.returncode, 3)
        self.assertEqual(codes(json.loads(completed.stdout)), ['NOT_REGULAR_FILE'])
        self.assertEqual(completed.stderr, '')

    @unittest.skipUnless(hasattr(os, 'mkfifo') and hasattr(os, 'O_NONBLOCK'),
                         'requires POSIX nonblocking FIFO')
    def test_fifo_replacing_regular_preflight_is_rejected(self):
        self.right.unlink()
        os.mkfifo(self.right)
        original_open = os.open

        def guarded_open(path, flags):
            self.assertTrue(flags & os.O_NONBLOCK)
            return original_open(path, flags)

        with patch.object(compare.os, 'lstat', return_value=self.left.stat()):
            with patch.object(compare.os, 'open', side_effect=guarded_open):
                with self.assertRaises(compare.InputError) as error:
                    compare.read_snapshot(self.right)
        self.assertEqual(error.exception.context['code'], 'NOT_REGULAR_FILE')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux directory open')
    def test_directory_replacing_regular_preflight_closes_descriptor(self):
        original_open = os.open
        opened = []

        def replace_and_open(path, flags):
            self.right.rename(self.directory / 'moved.json')
            self.right.mkdir()
            fd = original_open(path, flags)
            opened.append(fd)
            return fd

        with patch.object(compare.os, 'open', side_effect=replace_and_open):
            with patch.object(compare.os, 'close', wraps=os.close) as close:
                with self.assertRaises(compare.InputError) as error:
                    compare.read_snapshot(self.right)
                close.assert_called_once_with(opened[0])
        self.assertEqual(error.exception.context['code'], 'NOT_REGULAR_FILE')
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_file_object_creation_failure_closes_descriptor(self):
        with patch.object(compare.os, 'fdopen', side_effect=OSError('factory failed')) as factory:
            with patch.object(compare.os, 'close', wraps=os.close) as close:
                with self.assertRaises(compare.InputError) as error:
                    compare.read_snapshot(self.right)
                fd = factory.call_args[0][0]
                factory.assert_called_once_with(fd, 'rb', closefd=False)
                close.assert_called_once_with(fd)
        self.assertEqual(error.exception.context['code'], 'FILE_READ_ERROR')
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_invalid_cli_arguments(self):
        for options in (
            ['--mode', 'invalid', 'a', 'b'], ['--mode', 'over-time', 'a'],
            ['--threshold-policy', 'common'], ['--min-cpu', '2'],
            ['--threshold-policy', 'common', '--min-disk-percent', '101'],
            ['--threshold-policy', 'common', '--min-ram-gib', 'NaN'],
            ['--max-age-seconds', '-1'],
        ):
            with self.subTest(options=options):
                args = (options if options[0] == '--mode' else
                        ['--mode', 'over-time', 'a', 'b', *options])
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(SystemExit) as error:
                        compare.main(args)
                self.assertEqual(error.exception.code, 3)
                self.assertIn('error:', err.getvalue())

    def test_invalid_cli_number_tokens(self):
        fixed = ['--mode', 'before-after', 'a', 'b', '--json',
                 '--threshold-policy', 'common']
        for option, token in (('--min-disk-percent', '-1e-400'),
                              ('--min-disk-percent', '1e-400'),
                              ('--min-disk-percent', '100.00000000000000000001'),
                              ('--min-ram-gib', '-5e-324'),
                              ('--min-disk-gib', '1e309'),
                              ('--min-cpu', 'Infinity'), ('--min-cpu', 'NaN'),
                              ('--min-cpu', '1.' + '0' * 1023)):
            with self.subTest(option=option, token=token[:30]):
                with contextlib.redirect_stderr(io.StringIO()):
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        with self.assertRaises(SystemExit) as error:
                            compare.main([*fixed, '{}={}'.format(option, token)])
                self.assertEqual((error.exception.code, output.getvalue()), (3, ''))

    def test_cli_number_boundaries(self):
        for option, token, key, expected in (
            ('--min-disk-percent', '0e-999', 'min_free_percent', 0),
            ('--min-disk-percent', '100', 'min_free_percent', 100),
            ('--min-cpu', '5e-324', 'min_logical_cpus', 5e-324),
            ('--min-ram-gib', '1.7976931348623157e308', 'min_total_gib', sys.float_info.max),
        ):
            with self.subTest(token=token):
                _, policy = compare.parse_args(['--mode', 'over-time', 'a', 'b',
                                                '--threshold-policy', 'common', option, token])
                self.assertEqual(policy['common_minimums'][key], expected)

    def test_cli_argument_errors_escape_terminal_and_multiline_text(self):
        marker = '--unknown\x1b[31m\r\nFORGED\x9b\u202e\u2028'
        for options in ((), ('--json',)):
            with self.subTest(options=options):
                args = ['--mode', 'before-after', 'a', 'b', *options, marker]
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        with self.assertRaises(SystemExit) as error:
                            compare.main(args)
                self.assertEqual((error.exception.code, out.getvalue()), (3, ''))
                self.assertNotIn('\nFORGED', err.getvalue())
                for control in ('\x1b', '\r', '\x9b', '\u202e', '\u2028'):
                    self.assertNotIn(control, err.getvalue())
                self.assertIn(r'\x1b[31m\r\nFORGED\x9b\u202e\u2028', err.getvalue())

    def test_text_and_json_success_contract(self):
        rc, result = self.run_main()
        self.assertEqual(rc, 0)
        self.assertEqual(set(result), {
            'comparison_schema_version', 'mode', 'status', 'exit_code',
            'inputs', 'policy', 'checks', 'diagnostics',
        })
        self.assertEqual(result['comparison_schema_version'], 1)
        self.assertEqual(result['status'], 'NO_WARNINGS')
        self.assertEqual(result['inputs']['left']['schema_version'], 2)
        rc, output = self.run_main(as_json=False)
        self.assertEqual(rc, 0)
        self.assertIn('disk: source PASS -> PASS, policy PASS -> PASS', output)
        self.assertIn('Result: NO_WARNINGS (exit 0)', output)
        self.assertIn('cannot establish node identity', output)

    def test_pair_incompatibility_is_input_error_without_side(self):
        self.right.write_text(json.dumps(snapshot(chain='monad')), encoding='utf-8')
        rc, result = self.run_main()
        self.assertEqual((rc, codes(result)), (3, ['CHAIN_MISMATCH']))
        self.assertIsNone(result['diagnostics'][0]['side'])

    def checker_json(self, at, usage, minimum_percent, minimum_gib, role='standalone'):
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(patch.object(checker.platform, 'system', return_value='Linux'))
            stack.enter_context(patch.object(checker.os, 'cpu_count', return_value=8))
            stack.enter_context(patch('builtins.open', mock_open(read_data=(
                'MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n'
            ))))
            stack.enter_context(patch.object(checker.shutil, 'disk_usage', return_value=usage))
            stack.enter_context(patch.object(checker, 'command', return_value=(0, 'yes')))
            stack.enter_context(patch.object(checker, 'datetime')).now.return_value = at
            rc = checker.main(['--json', '--role', role, '--chain', 'solana',
                               '--min-cpu', '8', '--min-ram-gib', '16',
                               '--min-disk-percent', str(minimum_percent),
                               '--min-disk-gib', str(minimum_gib)])
        return rc, out.getvalue()

    def test_actual_checker_json_preserves_precision_and_threshold_boundaries(self):
        cases = (
            (7, 1, 100 / 7, 1 / checker.GIB, 0),
            (7, 1, 14.285715, 1 / checker.GIB, 1),
            (7, 1, 100 / 7, 2 / checker.GIB, 1),
            (7, 0, 0, 0, 0),
            (7, 7, 100, 7 / checker.GIB, 0),
            (100, 15, 15 - 2 ** -49, 0, 0),
            (100, 15, 15, 0, 0),
            (100, 15, 15 + 2 ** -49, 0, 1),
            (2 ** 63 - 1, 2 ** 62 + 19, 50, 0, 0),
        )
        for total, free, percent, minimum_gib, expected in cases:
            with self.subTest(free=free, minimum=percent, minimum_gib=minimum_gib):
                usage = USAGE(total, total - free, free)
                old_rc, left = self.checker_json(NOW - timedelta(seconds=1), usage, percent,
                                                 minimum_gib)
                new_rc, right = self.checker_json(NOW, usage, percent, minimum_gib)
                self.assertEqual((old_rc, new_rc), (expected, expected))
                self.left.write_text(left, encoding='utf-8')
                self.right.write_text(right, encoding='utf-8')
                rc, result = self.run_main()
                self.assertEqual(rc, expected)
                self.assertNotIn('SOURCE_STATUS_MISMATCH', codes(result))
                disk = check_at(result, 'disk')
                actual = check_at(json.loads(right), 'disk')
                self.assertEqual(disk['metrics']['free_percent']['right'],
                                 actual['metrics']['free_percent'])
                self.assertEqual(disk['source_status'], disk['policy_status'])

    def test_checker_rounding_at_large_disk_boundary(self):
        total, free = 9007199254740995, 1351079888211150
        percent = 100 * free / total
        recalculated = float(100 * Fraction(free / checker.GIB) / Fraction(total / checker.GIB))
        self.assertLess(recalculated, percent)
        usage = USAGE(total, total - free, free)
        for path, at in ((self.left, NOW - timedelta(seconds=1)), (self.right, NOW)):
            rc, data = self.checker_json(at, usage, percent, 0)
            self.assertEqual(rc, 0)
            path.write_text(data, encoding='utf-8')
        for options in ((), ('--threshold-policy', 'common', '--min-disk-percent', str(percent))):
            with self.subTest(policy=options):
                rc, result = self.run_main(*options)
                self.assertEqual(rc, 0)
                self.assertNotIn('DISK_THRESHOLD_CONFLICT', codes(result))
                self.assertEqual(check_at(result, 'disk')['metrics']['free_percent']['right'],
                                 percent)

    def test_large_disk_claim_outside_exact_byte_bounds(self):
        total_bytes, free_bytes = 2 ** 54, 2 ** 51
        total, free = total_bytes / checker.GIB, free_bytes / checker.GIB
        claimed, threshold = 12.500000000000007, 12.500000000000002
        # Brute force a small independent range only in the test. Values farther
        # away cannot map to either center, since rounding is monotonic.
        for center in (total_bytes, free_bytes):
            self.assertLess((center - 8) / checker.GIB, center / checker.GIB)
            self.assertGreater((center + 8) / checker.GIB, center / checker.GIB)
        counts = range(-8, 9)
        possible = {100 * f / t for i in counts for j in counts
                    for t, f in ((total_bytes + i, free_bytes + j),)
                    if t / checker.GIB == total and f / checker.GIB == free}
        self.assertEqual(possible, {12.499999999999998, 12.5})
        self.assertLess(max(possible), threshold)
        self.assertNotIn(claimed, possible)
        report = snapshot()
        disk = check_at(report, 'disk')
        disk['metrics'].update(total_gib=total, free_gib=free, free_percent=claimed)
        disk['thresholds']['min_free_percent'] = threshold
        self.right.write_text(json.dumps(report), encoding='utf-8')
        for options in ((), ('--threshold-policy', 'common', '--min-disk-percent', str(threshold))):
            with self.subTest(policy=options):
                rc, result = self.run_main(*options)
                self.assertEqual((rc, result['status']), (2, 'INCOMPLETE'))
                self.assertIn('DISK_THRESHOLD_CONFLICT', codes(result))
                self.assertEqual(check_at(result, 'disk')['policy_status']['right'], 'UNKNOWN')
                self.assertEqual(check_at(result, 'disk')['metrics']['free_percent']['right'],
                                 claimed)
        disk['thresholds']['min_free_gib'] = free + 1
        self.right.write_text(json.dumps(report), encoding='utf-8')
        rc, result = self.run_main()
        self.assertEqual((rc, result['status']), (1, 'WARN'))
        self.assertIn('DISK_THRESHOLD_CONFLICT', codes(result))
        self.assertIn('BELOW_MIN_FREE_GIB', codes(result))

    def test_checker_to_comparator_primary_backup_cli(self):
        usage = USAGE(10 * checker.GIB, 5 * checker.GIB, 5 * checker.GIB)
        for target, role in ((self.left, 'primary'), (self.right, 'backup')):
            rc, report = self.checker_json(NOW, usage, 50, 5, role)
            self.assertEqual(rc, 0)
            target.write_text(report, encoding='utf-8')
        entry = str(Path(compare.__file__).resolve())
        completed = subprocess.run(
            [sys.executable, '-B', entry, '--mode', 'primary-backup', '--json',
             '--max-age-seconds', 'off', str(self.left), str(self.right)],
            capture_output=True, text=True, timeout=5)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)['diagnostics'], [])


if __name__ == '__main__':
    unittest.main()
