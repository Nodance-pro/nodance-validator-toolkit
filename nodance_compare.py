"""Compare two local Nodance infrastructure snapshots offline."""

import argparse
import json
import math
import os
import re
import stat
import struct
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction

COMPARISON_SCHEMA_VERSION = 1
MAX_INPUT_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_NUMBER_LENGTH = 1024
# Exact binary64 rounding midpoints. The ties round to zero and infinity.
FLOAT_ZERO_MIDPOINT = Decimal('{}e-1075'.format(5 ** 1075))
FLOAT_INFINITY_MIDPOINT = Decimal(2 ** 1024 - 2 ** 970)
DISK_PERCENT_TOLERANCE = 1e-6
BYTES_PER_GIB = 2 ** 30
TIMESTAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
                       r'(?:\.[0-9]{1,6})?(?:Z|\+00:00)')
MODES = ('primary-backup', 'before-after', 'over-time')
SIDES = ('left', 'right')
CHAINS = ('generic', 'solana', 'monad')
ROLES = ('primary', 'backup', 'standalone')
SOURCE_STATUSES = ('INFO', 'PASS', 'WARN', 'UNKNOWN', 'SKIP')
EXIT_CODES = {'NO_WARNINGS': 0, 'WARN': 1, 'INCOMPLETE': 2, 'INPUT_ERROR': 3}
METRICS = {
    'cpu': ('logical_cpus',),
    'memory': ('total_gib', 'available_gib'),
    'disk': ('total_gib', 'free_gib', 'free_percent'),
    'time_sync': ('ntp_synchronized',),
    'service': ('configured', 'load_state', 'active_state'),
}
MINIMUMS = {
    'cpu': {'min_logical_cpus': 'logical_cpus'},
    'memory': {'min_total_gib': 'total_gib'},
    'disk': {'min_free_gib': 'free_gib', 'min_free_percent': 'free_percent'},
}
CLI_MINIMUMS = {
    'min_logical_cpus': '--min-cpu',
    'min_total_gib': '--min-ram-gib',
    'min_free_gib': '--min-disk-gib',
    'min_free_percent': '--min-disk-percent',
}
SYSTEMD_WARN_STATES = ('inactive', 'failed', 'activating', 'deactivating',
                       'reloading', 'maintenance')
LIMITATION = ('Infrastructure measurements only. These results cannot establish node '
              'identity, consensus health, signing safety or failover readiness.')


def diagnostic(code, severity, side=None, check=None, metric=None, **facts):
    return {'code': code, 'severity': severity, 'side': side,
            'check': check, 'metric': metric, **facts}


class InputError(ValueError):
    def __init__(self, code, **context):
        super().__init__(code)
        self.context = diagnostic(code, 'error', **context)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InputError('DUPLICATE_JSON_KEY')
        obj[key] = value
    return obj


def decimal_number(token):
    if len(token) > MAX_NUMBER_LENGTH:
        raise InputError('INVALID_NUMBER')
    try:
        value = Decimal(token)
    except InvalidOperation:
        raise InputError('INVALID_NUMBER') from None
    if not value.is_finite() or (not value.is_zero() and not (
            FLOAT_ZERO_MIDPOINT < value.copy_abs() < FLOAT_INFINITY_MIDPOINT)):
        raise InputError('INVALID_NUMBER')
    return value


def bounded_int(token):
    # Bound conversion work consistently across supported Python versions.
    if len(token.lstrip('-')) > 309:
        raise InputError('INVALID_NUMBER')
    return int(token)


def reject_constant(_token):
    raise InputError('INVALID_NUMBER')


def check_depth(value, depth=0):
    if depth > MAX_JSON_DEPTH:
        raise InputError('JSON_TOO_DEEP')
    if isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            check_depth(child, depth + 1)


def read_snapshot(path):
    """Read one bounded regular file and validate its v2 report."""
    try:
        # Reject special files before opening and use a nonblocking open on POSIX
        # in case the entry is replaced between lstat() and open().
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise InputError('NOT_REGULAR_FILE')
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0)
        flags |= getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise InputError('NOT_REGULAR_FILE')
            if info.st_size > MAX_INPUT_BYTES:
                raise InputError('INPUT_TOO_LARGE')
            # Keep ownership even if construction of the file object fails.
            with os.fdopen(fd, 'rb', closefd=False) as source:
                data = source.read(MAX_INPUT_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        raise InputError('FILE_READ_ERROR') from None

    if len(data) > MAX_INPUT_BYTES:
        raise InputError('INPUT_TOO_LARGE')
    try:
        report = json.loads(data.decode('utf-8'), object_pairs_hook=unique_object,
                            parse_float=decimal_number, parse_int=bounded_int,
                            parse_constant=reject_constant)
        check_depth(report)
    except UnicodeDecodeError:
        raise InputError('INVALID_UTF8') from None
    except json.JSONDecodeError:
        raise InputError('MALFORMED_JSON') from None
    except RecursionError:
        raise InputError('JSON_TOO_DEEP') from None
    return validate_snapshot(report)


def in_range(value, minimum=0, maximum=math.inf):
    if isinstance(value, Decimal):
        return value.is_finite() and minimum <= value <= maximum
    if type(value) not in (int, float):
        return False
    try:
        return minimum <= value <= maximum and math.isfinite(value)
    except OverflowError:
        return False


def valid_metric(metric, value):
    if metric == 'configured':
        return type(value) is bool
    if value is None:
        return True
    if metric == 'ntp_synchronized':
        return type(value) is bool
    if metric in ('load_state', 'active_state'):
        return isinstance(value, str) and bool(value)
    if metric == 'logical_cpus':
        return type(value) is int and in_range(value, 1)
    if metric == 'total_gib':
        return in_range(value) and value > 0
    return in_range(value, maximum=100 if metric == 'free_percent' else math.inf)


def exact_number(value):
    # str(float) is the same shortest round-tripping decimal used by JSON.
    return Decimal(str(value)) if isinstance(value, float) else Decimal(value)


def canonical_thresholds(limits):
    return {key: exact_number(value) if value is not None else None
            for key, value in limits.items()}


def json_number(value, **context):
    if not isinstance(value, Decimal):
        return value
    rounded = float(value)
    if exact_number(rounded) == value:
        return rounded
    if value == value.to_integral_value():
        return int(value)
    raise InputError('UNSUPPORTED_NUMERIC_PRECISION', **context)


def rounding_interval(value):
    """Return the exact binary64 rounding cell and whether its ties round here."""
    bits = struct.unpack('>Q', struct.pack('>d', value))[0]
    center = Fraction(value)
    previous = struct.unpack('>d', struct.pack('>Q', bits - 1))[0]
    following = struct.unpack('>d', struct.pack('>Q', bits + 1))[0]
    lower = (Fraction(previous) + center) / 2
    upper = ((center + Fraction(following)) / 2 if math.isfinite(following)
             else Fraction(FLOAT_INFINITY_MIDPOINT))
    return lower, upper, bits % 2 == 0


def first_integer(bound, closed):
    first = math.ceil(bound)
    return first + (not closed and first == bound)


def byte_counter_bounds(gib):
    """Recover the integer byte counts that can round to the published GiB."""
    if gib == 0:
        return 0, 0
    value = float(gib)
    if exact_number(value) != exact_number(gib):
        return None
    lower, upper, closed = rounding_interval(value)
    minimum = first_integer(lower * BYTES_PER_GIB, closed)
    upper *= BYTES_PER_GIB
    maximum = math.floor(upper)
    maximum -= not closed and maximum == upper
    return (minimum, maximum) if minimum <= maximum else None


def disk_percent_witness(total_bounds, free_bounds, reported):
    """Prove consistency with actual byte counts, using a fixed number of trials."""
    low, high = total_bounds
    free_low, free_high = free_bounds
    bound, _, closed = (rounding_interval(float(reported)) if reported else
                        (Fraction(0), Fraction(0), True))
    for total in (low, high, (low + high) // 2):
        free = max(free_low, first_integer(bound * total / 100, closed))
        if free <= min(total, free_high) and 100 * free / total == reported:
            return True
    return False


def validate_check_fields(name, check):
    metrics = {key: check['metrics'][key] for key in METRICS[name]
               if key in check['metrics']}
    limits = {key: check['thresholds'][key] for key in MINIMUMS.get(name, {})
              if key in check['thresholds']}
    for key, value in metrics.items():
        if not valid_metric(key, value):
            raise InputError('INVALID_METRIC', check=name, metric=key)
    for key, value in limits.items():
        if value is None and key != 'min_free_percent':
            continue
        maximum = 100 if key == 'min_free_percent' else math.inf
        if not in_range(value, maximum=maximum):
            raise InputError('INVALID_THRESHOLD', check=name, metric=MINIMUMS[name][key],
                             threshold_field=key)

    # Check decimal ranges against the source values. Round only after validation.
    total = metrics.get('total_gib')
    available = metrics.get('available_gib' if name == 'memory' else 'free_gib')
    if total is not None and available is not None:
        if exact_number(available) > exact_number(total):
            raise InputError('INCONSISTENT_METRICS', check=name)
    metrics = {key: json_number(value, check=name, metric=key)
               for key, value in metrics.items()}
    limits = {key: json_number(value, check=name, metric=MINIMUMS[name][key], threshold_field=key)
              for key, value in limits.items()}
    if name == 'disk' and all(metrics.get(key) is not None for key in METRICS[name]):
        implied = float(100 * Fraction(metrics['free_gib']) / Fraction(metrics['total_gib']))
        if not math.isclose(metrics['free_percent'], implied,
                            rel_tol=0, abs_tol=DISK_PERCENT_TOLERANCE):
            raise InputError('INCONSISTENT_DISK_PERCENT', check=name, metric='free_percent')

    configured = metrics.get('configured')
    if name == 'service' and configured is not None:
        if (configured and check['status'] == 'SKIP') or (
                not configured and (check['status'] != 'SKIP' or
                                    metrics.get('load_state') is not None or
                                    metrics.get('active_state') is not None)):
            raise InputError('INCONSISTENT_SERVICE_CONFIGURATION', check=name)
    return {'status': check['status'], 'metrics': metrics, 'thresholds': limits}


def validate_snapshot(report):
    if not isinstance(report, dict):
        raise InputError('INVALID_REPORT')
    if type(report.get('schema_version')) is not int or report['schema_version'] != 2:
        raise InputError('UNSUPPORTED_SCHEMA_VERSION')
    string_fields = ('version', 'timestamp_utc', 'chain_label', 'role', 'scope', 'status')
    if (any(not isinstance(report.get(key), str) for key in string_fields) or
            not isinstance(report.get('checks'), list)):
        raise InputError('INVALID_REPORT')
    if report['chain_label'] not in CHAINS:
        raise InputError('INVALID_CHAIN_LABEL')
    if report['role'] not in ROLES:
        raise InputError('INVALID_ROLE')
    if report['status'] not in ('NO_WARNINGS', 'WARN', 'INCOMPLETE'):
        raise InputError('INVALID_REPORT_STATUS')
    timestamp = report['timestamp_utc']
    if not TIMESTAMP.fullmatch(timestamp):
        raise InputError('INVALID_TIMESTAMP')
    try:
        timestamp = datetime.fromisoformat(
            timestamp[:-1] + '+00:00' if timestamp.endswith('Z') else timestamp)
    except ValueError:
        raise InputError('INVALID_TIMESTAMP') from None

    seen = set()
    checks = {}
    ignored = 0
    for check in report['checks']:
        if (not isinstance(check, dict) or
                any(not isinstance(check.get(key), str) for key in ('check', 'status', 'detail')) or
                any(not isinstance(check.get(key), dict) for key in ('metrics', 'thresholds'))):
            raise InputError('INVALID_CHECK')
        name = check['check']
        if not name:
            raise InputError('INVALID_CHECK')
        if name in seen:
            raise InputError('DUPLICATE_CHECK', check=name if name in METRICS else None)
        seen.add(name)
        if name not in METRICS:
            ignored += 1
            continue
        if check['status'] not in SOURCE_STATUSES:
            raise InputError('INVALID_CHECK_STATUS', check=name)
        checks[name] = validate_check_fields(name, check)

    return {
        'timestamp': timestamp,
        'metadata': {'schema_version': 2, 'timestamp_utc': timestamp.isoformat(),
                     'role': report['role'], 'chain_label': report['chain_label'],
                     'status': report['status']},
        'checks': checks,
        'ignored_checks': ignored,
    }


def freshness_diagnostics(snapshots, policy, now):
    left, right = (snapshots[side] for side in SIDES)
    if left['metadata']['chain_label'] != right['metadata']['chain_label']:
        raise InputError('CHAIN_MISMATCH')
    roles = tuple(snapshots[side]['metadata']['role'] for side in SIDES)
    gap = (right['timestamp'] - left['timestamp']).total_seconds()
    if policy['mode'] == 'primary-backup':
        if roles != ('primary', 'backup'):
            raise InputError('PRIMARY_BACKUP_ROLE_MISMATCH')
    else:
        if roles[0] != roles[1]:
            raise InputError('TEMPORAL_ROLE_MISMATCH')
        if gap <= 0:
            raise InputError('TIMESTAMP_ORDER')

    diagnostics = []
    for side in SIDES:
        age = (now - snapshots[side]['timestamp']).total_seconds()
        if age < -policy['future_tolerance_seconds']:
            diagnostics.append(diagnostic('SNAPSHOT_IN_FUTURE', 'incomplete', side,
                                          age_seconds=age))
        if policy['max_age_seconds'] is not None and age > policy['max_age_seconds']:
            diagnostics.append(diagnostic('SNAPSHOT_TOO_OLD', 'incomplete', side,
                                          age_seconds=age))
    if policy['max_gap_seconds'] is not None and abs(gap) > policy['max_gap_seconds']:
        diagnostics.append(diagnostic('SNAPSHOT_GAP_TOO_LARGE', 'incomplete',
                                      gap_seconds=abs(gap)))
    return diagnostics


def disk_threshold_conflict(metrics, threshold):
    total = metrics.get('total_gib')
    free = metrics.get('free_gib')
    if total is None or free is None:
        return False
    reported = metrics['free_percent']
    threshold = exact_number(threshold)
    reported_below = exact_number(reported) < threshold
    totals, frees = byte_counter_bounds(total), byte_counter_bounds(free)
    if totals is None or frees is None:
        # Non-checker volumes can still be compared as exact published decimals.
        implied = 100 * Fraction(exact_number(free)) / Fraction(exact_number(total))
        return reported_below != (implied < Fraction(threshold))

    total_low = max(totals[0], frees[0], 1)
    total_high = totals[1]
    if total_low > total_high:
        return True
    minimum = exact_number(100 * frees[0] / total_high)
    maximum = exact_number(100 * min(frees[1], total_low) / total_low)
    if (minimum < threshold) == (maximum < threshold):
        return reported_below != (minimum < threshold)
    # The interval spans the minimum. Require a concrete checker-compatible
    # observation before trusting either threshold outcome.
    return not disk_percent_witness((total_low, total_high), frees, reported)


def numeric_policy(name, metrics, limits, side, severity, *, check_disk_conflicts=True):
    diagnostics = []
    applicable = False
    for key, metric in MINIMUMS[name].items():
        if key not in limits:
            diagnostics.append(diagnostic('MISSING_THRESHOLD', 'incomplete',
                                          side, name, metric, threshold_field=key))
            continue
        threshold = limits[key]
        if threshold is None:
            continue
        applicable = True
        value = metrics.get(metric)
        if value is None:
            diagnostics.append(diagnostic('REQUIREMENT_UNEVALUABLE', 'incomplete',
                                          side, name, metric, threshold=threshold))
        elif (key == 'min_free_percent' and check_disk_conflicts and
              disk_threshold_conflict(metrics, threshold)):
            diagnostics.append(diagnostic('DISK_THRESHOLD_CONFLICT', 'incomplete',
                                          side, name, metric, threshold=threshold))
        elif exact_number(value) < exact_number(threshold):
            diagnostics.append(diagnostic('BELOW_' + key.upper(), severity,
                                          side, name, metric, threshold=threshold))

    if any(item['code'].startswith('BELOW_') for item in diagnostics):
        status = 'WARN'
    elif diagnostics:
        status = 'UNKNOWN'
    else:
        status = 'PASS' if applicable else 'INFO'
    return status, diagnostics


def source_status_for(name, metrics, limits, side):
    if name in MINIMUMS:
        if any(metrics.get(key) is None for key in METRICS[name]):
            return 'UNKNOWN'
        if any(key not in limits for key in MINIMUMS[name]):
            return None
        status, _ = numeric_policy(name, metrics, limits, side, 'info',
                                   check_disk_conflicts=False)
        return status
    if name == 'time_sync':
        synchronized = metrics.get('ntp_synchronized')
        return 'UNKNOWN' if synchronized is None else 'PASS' if synchronized else 'WARN'
    configured = metrics.get('configured')
    if configured is None:
        return None
    if not configured:
        return 'SKIP'
    if metrics.get('load_state') != 'loaded':
        return 'UNKNOWN'
    state = metrics.get('active_state')
    if state == 'active':
        return 'PASS'
    return 'WARN' if state in SYSTEMD_WARN_STATES else 'UNKNOWN'


def evaluate_side(name, check, side, policy, limits):
    expected = policy['expected_service'][side]
    required = name != 'service' or expected is not None
    if check is None:
        if required:
            return 'UNKNOWN', [diagnostic('MISSING_CHECK', 'incomplete', side, name)]
        return 'SKIP', []

    severity = 'warning' if policy['mode'] == 'primary-backup' or side == 'right' else 'info'
    metrics = check['metrics']
    source_status = check['status']
    source_expected = source_status_for(name, metrics, check['thresholds'], side)
    diagnostics = []
    if source_expected is not None and source_status != source_expected:
        diagnostics.append(diagnostic('SOURCE_STATUS_MISMATCH', 'info', side, name,
                                      observed=source_status, expected=source_expected))
    if name != 'service':
        for key in METRICS[name]:
            if metrics.get(key) is None:
                code = 'MISSING_METRIC' if key not in metrics else 'NULL_METRIC'
                diagnostics.append(diagnostic(code, 'incomplete', side, name, key))
        if source_status in ('UNKNOWN', 'SKIP'):
            diagnostics.append(diagnostic('SOURCE_CHECK_UNAVAILABLE', 'incomplete', side, name))

    if name in MINIMUMS:
        status, reasons = numeric_policy(name, metrics, limits, side, severity)
        diagnostics.extend(reasons)
        if status == 'INFO' and any(metrics.get(key) is None for key in METRICS[name]):
            status = 'UNKNOWN'
        return status, diagnostics
    if name == 'time_sync':
        if source_expected == 'WARN':
            diagnostics.append(diagnostic('NTP_NOT_SYNCHRONIZED', severity, side, name,
                                          'ntp_synchronized'))
        return source_expected, diagnostics

    if expected is None:
        return ('SKIP' if metrics.get('configured') is False else 'INFO'), diagnostics
    if (metrics.get('configured') is not True or metrics.get('load_state') != 'loaded' or
            metrics.get('active_state') is None):
        diagnostics.append(diagnostic('SERVICE_UNAVAILABLE', 'incomplete', side, name))
        return 'UNKNOWN', diagnostics
    if metrics['active_state'] != expected:
        diagnostics.append(diagnostic('UNEXPECTED_SERVICE_STATE', severity, side, name,
                                      'active_state', expected=expected))
        return 'WARN', diagnostics
    return 'PASS', diagnostics


def metric_difference(name, key, values):
    left, right = (values[side].get(key) for side in SIDES)
    item = {'left': left, 'right': right}
    if name in ('time_sync', 'service'):
        item['changed'] = left != right if left is not None and right is not None else None
        return item

    item.update(absolute_delta=None, relative_delta_percent=None, delta_reason=None)
    item['delta_unit'] = ('count' if key == 'logical_cpus' else
                          'percentage_points' if key == 'free_percent' else 'GiB')
    if left is None or right is None:
        item['delta_reason'] = ('UNAVAILABLE_BOTH' if left is None and right is None else
                                'UNAVAILABLE_LEFT' if left is None else 'UNAVAILABLE_RIGHT')
        return item

    delta = right - left
    item['absolute_delta'] = delta
    if key != 'free_percent':
        if left == 0:
            item['delta_reason'] = 'ZERO_BASELINE'
        else:
            relative = delta / left * 100
            if math.isfinite(relative):
                item['relative_delta_percent'] = relative
            else:
                item['delta_reason'] = 'RELATIVE_DELTA_OUT_OF_RANGE'
    return item


def classify(mode, source, status, comparable, coverage_changed):
    left, right = (status[side] for side in SIDES)
    source_left, source_right = (source[side] for side in SIDES)
    unavailable = (None, 'UNKNOWN', 'SKIP')
    if (coverage_changed or (source_left in unavailable) != (source_right in unavailable) or
            (left in unavailable) != (right in unavailable)):
        return 'COVERAGE_CHANGE'
    if not comparable:
        return 'POLICY_DIFFERENCE'
    if left == right and source_left == source_right:
        return 'UNCHANGED'
    if left != right and {left, right} == {'PASS', 'WARN'}:
        if mode == 'primary-backup':
            return 'REQUIREMENT_DIFFERENCE'
        return 'REGRESSION' if right == 'WARN' else 'IMPROVEMENT'
    return 'STATUS_CHANGE'


def compare_check(name, snapshots, policy):
    source, status, values, reported, applied = {}, {}, {}, {}, {}
    diagnostics = []
    for side in SIDES:
        check = snapshots[side]['checks'].get(name)
        source[side] = check['status'] if check else None
        values[side] = check['metrics'] if check else {}
        reported[side] = check['thresholds'] if check else {}
        if name in MINIMUMS and policy['threshold_policy'] == 'common':
            applied[side] = {key: policy['common_minimums'].get(key)
                             for key in MINIMUMS[name]}
        else:
            applied[side] = reported[side]
        status[side], reasons = evaluate_side(name, check, side, policy, applied[side])
        diagnostics.extend(reasons)

    if canonical_thresholds(reported['left']) != canonical_thresholds(reported['right']):
        diagnostics.append(diagnostic('REPORTED_THRESHOLDS_DIFFER', 'info', check=name))
    comparable = canonical_thresholds(applied['left']) == canonical_thresholds(applied['right'])
    if name == 'service':
        comparable = policy['expected_service']['left'] == policy['expected_service']['right']
    coverage_changed = any((values['left'].get(key) is None) !=
                           (values['right'].get(key) is None) for key in METRICS[name])
    result = {
        'check': name, 'source_status': source, 'policy_status': status,
        'classification': classify(policy['mode'], source, status, comparable, coverage_changed),
        'reported_thresholds': reported, 'applied_thresholds': applied,
        'metrics': {key: metric_difference(name, key, values) for key in METRICS[name]},
    }
    return result, diagnostics


def make_result(policy, snapshots, checks, diagnostics):
    severities = {item['severity'] for item in diagnostics}
    if 'error' in severities:
        status = 'INPUT_ERROR'
    elif 'warning' in severities:
        status = 'WARN'
    elif 'incomplete' in severities:
        status = 'INCOMPLETE'
    else:
        status = 'NO_WARNINGS'
    return {
        'comparison_schema_version': COMPARISON_SCHEMA_VERSION,
        'mode': policy['mode'], 'status': status, 'exit_code': EXIT_CODES[status],
        'inputs': {side: snapshots[side]['metadata'] if side in snapshots else None
                   for side in SIDES},
        'policy': policy, 'checks': checks, 'diagnostics': diagnostics,
    }


def compare_snapshots(snapshots, policy, now):
    diagnostics = freshness_diagnostics(snapshots, policy, now)
    if diagnostics:
        return make_result(policy, snapshots, [], diagnostics)
    for side in SIDES:
        ignored = snapshots[side]['ignored_checks']
        if ignored:
            diagnostics.append(diagnostic('UNKNOWN_CHECKS_IGNORED', 'info', side,
                                          count=ignored))
    checks = []
    for name in METRICS:
        check, reasons = compare_check(name, snapshots, policy)
        checks.append(check)
        diagnostics.extend(reasons)
    return make_result(policy, snapshots, checks, diagnostics)


def escape_cli_text(text):
    return ''.join(character if character.isprintable() else ascii(character)[1:-1]
                   for character in text)


class CompareParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_CODES['INPUT_ERROR'], '{}: error: {}\n'.format(
            self.prog, escape_cli_text(message)))


def seconds(text):
    if not re.fullmatch(r'[0-9]{1,15}', text):
        raise argparse.ArgumentTypeError('expected a nonnegative integer in seconds')
    return int(text)


def seconds_or_off(text):
    return None if text == 'off' else seconds(text)


def minimum_value(text, maximum=math.inf):
    try:
        value = decimal_number(text)
    except InputError:
        raise argparse.ArgumentTypeError('expected a finite representable number') from None
    if not in_range(value, maximum=maximum):
        raise argparse.ArgumentTypeError('expected a number in the allowed range')
    try:
        return json_number(value)
    except InputError:
        raise argparse.ArgumentTypeError('unsupported precision for a JSON number') from None


def percent_minimum_value(text):
    return minimum_value(text, maximum=100)


def parse_args(argv):
    parser = CompareParser(prog=escape_cli_text(os.path.basename(sys.argv[0])),
                           description=__doc__, allow_abbrev=False)
    parser.add_argument('--mode', required=True, choices=MODES)
    parser.add_argument('left', metavar='LEFT.json')
    parser.add_argument('right', metavar='RIGHT.json')
    parser.add_argument('--json', action='store_true', help='emit Comparison Schema v1 JSON')
    parser.add_argument('--max-age-seconds', type=seconds_or_off, default=argparse.SUPPRESS,
                        help='maximum age of each snapshot, or off')
    parser.add_argument('--max-gap-seconds', type=seconds_or_off, default=argparse.SUPPRESS,
                        help='maximum gap between snapshots, or off')
    parser.add_argument('--future-tolerance-seconds', type=seconds, default=300)
    parser.add_argument('--threshold-policy', choices=('reported', 'common'), default='reported')
    for key, option in CLI_MINIMUMS.items():
        parser.add_argument(option, dest=key, type=(
            percent_minimum_value if key == 'min_free_percent' else minimum_value))
    parser.add_argument('--expect-left-service', choices=('active', 'inactive'))
    parser.add_argument('--expect-right-service', choices=('active', 'inactive'))
    args = parser.parse_args(argv)
    minimums = {key: getattr(args, key) for key in CLI_MINIMUMS if getattr(args, key) is not None}
    if (args.threshold_policy == 'common') != bool(minimums):
        parser.error('common policy requires at least one minimum; reported policy accepts none')
    backup = args.mode == 'primary-backup'
    policy = {
        'mode': args.mode, 'threshold_policy': args.threshold_policy,
        'max_age_seconds': getattr(args, 'max_age_seconds', 86400 if backup else None),
        'max_gap_seconds': getattr(args, 'max_gap_seconds', 3600 if backup else None),
        'future_tolerance_seconds': args.future_tolerance_seconds,
        'common_minimums': minimums,
        'expected_service': {'left': args.expect_left_service, 'right': args.expect_right_service},
    }
    return args, policy


def display(value):
    if isinstance(value, float):
        return format(value, '.10g')
    return 'unavailable' if value is None else json.dumps(value)


def print_text(result):
    print('Nodance Snapshot Comparison | {}'.format(result['mode']))
    for side, meta in result['inputs'].items():
        if meta is not None:
            print('{}: {} / {} at {} ({})'.format(side.capitalize(), meta['chain_label'],
                                                  meta['role'], meta['timestamp_utc'],
                                                  meta['status']))
    policy = result['policy']
    print('Threshold policy: {}'.format(policy['threshold_policy']))
    if policy['common_minimums']:
        print('Common minimums: {}'.format(json.dumps(policy['common_minimums'])))
    for side, expected in policy['expected_service'].items():
        if expected is not None:
            print('Expected service on {}: {}'.format(side, expected))
    age = policy['max_age_seconds']
    gap = policy['max_gap_seconds']
    print('Freshness limits (seconds): age {}, gap {}, future {}'.format(
        age if age is not None else 'off', gap if gap is not None else 'off',
        policy['future_tolerance_seconds']))
    for check in result['checks']:
        source = check['source_status']
        policy_status = check['policy_status']
        print('{}: source {} -> {}, policy {} -> {} ({})'.format(
            check['check'], source['left'] or 'missing', source['right'] or 'missing',
            policy_status['left'], policy_status['right'], check['classification'].lower()))
        for key, metric in check['metrics'].items():
            line = '  {}: {} -> {}'.format(key, display(metric['left']), display(metric['right']))
            if metric.get('absolute_delta') is not None:
                line += ' (delta {} {}'.format(display(metric['absolute_delta']),
                                              metric['delta_unit'].replace('_', ' '))
                if metric['relative_delta_percent'] is not None:
                    line += ', {}% relative'.format(display(metric['relative_delta_percent']))
                line += ')'
            elif metric.get('changed') is True:
                line += ' (changed)'
            print(line)
        limits = check['reported_thresholds']
        if canonical_thresholds(limits['left']) != canonical_thresholds(limits['right']):
            print('  reported thresholds: {} -> {}'.format(
                json.dumps(limits['left']), json.dumps(limits['right'])))
    for item in result['diagnostics']:
        location = '/'.join(item[key] for key in ('side', 'check', 'metric') if item[key] is not None)
        context = ' ({})'.format(location) if location else ''
        facts = ', '.join('{} {}'.format(label, display(item[key]))
                          for key, label in (('threshold', 'minimum'), ('expected', 'expected'),
                                             ('age_seconds', 'age (s)'), ('gap_seconds', 'gap (s)'))
                          if key in item)
        print('{}{}: {}{}'.format(item['severity'].capitalize(), context,
                                  item['code'].lower().replace('_', ' '),
                                  ' [{}]'.format(facts) if facts else ''))
    print('Result: {} (exit {})'.format(result['status'], result['exit_code']))
    print(LIMITATION)


def main(argv=None):
    args, policy = parse_args(argv)
    snapshots = {}
    side = None
    try:
        for side in SIDES:
            snapshots[side] = read_snapshot(getattr(args, side))
        side = None
        result = compare_snapshots(snapshots, policy, datetime.now(timezone.utc))
    except InputError as error:
        item = error.context.copy()
        if item['side'] is None:
            item['side'] = side
        result = make_result(policy, snapshots, [], [item])
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        print_text(result)
    return result['exit_code']


if __name__ == '__main__':
    sys.exit(main())
