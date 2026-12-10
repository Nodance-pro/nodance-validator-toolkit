"""Contract and safety regressions for the standalone Linux diagnostics CLI."""

from contextlib import redirect_stderr, redirect_stdout
import ctypes
import errno
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import nodance_check
import nodance_compare
import nodance_diagnostics as cli
import nodance_diagnostics_linux as linux


NOW = '2026-01-01T00:00:00.000000Z'
SOME = b'some avg10=1.25 avg60=0.00 avg300=3.45 total=18446744073709551615\n'
FULL = b'full avg10=0.00 avg60=0.01 avg300=100.00 total=9007199254740993\n'
SOURCES = {
    b'uptime': b'123.45 100.00\n',
    b'loadavg': b'0.00 1.25 2.50 1/200 456\n',
    b'meminfo': b'MemTotal: 1024 kB\nSwapTotal: 512 kB\nSwapFree: 0 kB\n',
    b'pressure/cpu': SOME + FULL,
    b'pressure/memory': SOME + FULL,
    b'pressure/io': SOME + FULL,
}
PSI_IDS = [
    'psi_{}_{}_{}'.format(resource, state, suffix)
    for resource in ('cpu', 'memory', 'io') for state in ('some', 'full')
    for suffix in ('avg10_pct_x100', 'avg60_pct_x100', 'avg300_pct_x100', 'total_us')
]
MANIFEST = ['uptime_cs', 'kernel_release', 'load_avg_1m_x100', 'load_avg_5m_x100',
            'load_avg_15m_x100', 'swap_total_kib', 'swap_free_kib'] + PSI_IDS


def invoke(args):
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        code = cli.main(args)
    return code, out.getvalue(), err.getvalue()


def metric_map(group):
    return {entry['id']: (entry['value'], entry['reason']) for entry in group['metrics']}


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now


class SyntheticReader:
    def __init__(self, sources=None):
        self.sources = SOURCES if sources is None else sources
        self.calls = []

    def read(self, source, budget):
        self.calls.append(source)
        data = self.sources[source]
        if isinstance(data, OSError):
            raise data
        return data


class CliTests(unittest.TestCase):
    def setUp(self):
        platform_patch = patch.object(cli.sys, 'platform', 'linux')
        platform_patch.start()
        self.addCleanup(platform_patch.stop)

    def test_exact_help_without_collection_even_on_non_linux(self):
        with patch.object(cli.sys, 'platform', 'darwin'), patch.object(cli, 'collect_report') as collect:
            for option in ('--help', '-h'):
                with self.subTest(option=option):
                    code, out, err = invoke([option])
                    self.assertEqual((code, out, err), (0, cli.HELP, ''))
        collect.assert_not_called()

    def test_invalid_args_are_redacted_and_never_collect(self):
        cases = (
            [], ['diagnostics'], ['diag'], ['--version'], ['--v'], ['--h'], ['--group'],
            ['--group', 'block'], ['--group', 'network', '--interface', 'PRIVATE'],
            ['--group', 'PRIVATE'], ['--gro', 'linux'], ['--j', '--group=linux'],
            ['--group=linux', '--group', 'linux'], ['--json', '--json', '--group=linux'],
            ['--json=true', '--group=linux'], ['--', '--group=linux'], ['--group=linux', '--'],
            ['--group', '--'], ['--group=linux', '--device', 'PRIVATE'],
            ['--group=linux', '--device=PRIVATE', '--device=PRIVATE'],
            ['--group=linux', '--interface', 'PRIVATE'],
            ['--group=linux', '--interface=PRIVATE', '--interface=PRIVATE'],
            ['--group=linux', '--role', 'primary'], ['--group=linux', '--text', '--json'],
            ['--group=linux', '--format=json'], ['--group=linux', '--unexpected=PRIVATE'],
            ['--help', '--group=linux'], ['--help', '--help'], ['--json', '-h'],
            ['--group=linux', 'PRIVATE\x1b[31m'],
        )
        with patch.object(cli, 'collect_report') as collect:
            for args in cases:
                with self.subTest(args=args):
                    self.assertEqual(invoke(args), (2, '', cli.USAGE + 'error: invalid diagnostics arguments\n'))
        collect.assert_not_called()

    def test_unsupported_platform_is_usage_error(self):
        with patch.object(cli.sys, 'platform', 'darwin'), patch.object(cli, 'collect_report') as collect:
            self.assertEqual(invoke(['--group=linux']), (2, '', 'error: Linux is required for diagnostics\n'))
        collect.assert_not_called()

    def collect_with_fixtures(self, args, sources=SOURCES):
        reader = SyntheticReader(sources)
        with patch.object(cli, 'timestamp', return_value=NOW), \
                patch.object(cli.time, 'monotonic_ns', return_value=0), \
                patch.object(cli, 'ProcfsReader') as factory, \
                patch.object(linux.os, 'uname', return_value=SimpleNamespace(release='6.8.0-test')):
            factory.return_value.__enter__.return_value = reader
            return invoke(args)

    def test_json_is_ordered_deterministic_typed_and_single_document(self):
        first = self.collect_with_fixtures(['--group', 'linux', '--json'])
        second = self.collect_with_fixtures(['--json', '--group=linux'])
        self.assertEqual(first, second)
        code, stdout, stderr = first
        self.assertEqual((code, stderr), (0, ''))
        self.assertTrue(stdout.endswith('\n'))
        self.assertFalse(stdout.endswith('\n\n'))
        report = json.loads(stdout, object_pairs_hook=self.unique_object)
        self.assertEqual(list(report), ['format', 'diagnostics_schema_version', 'observed_at_utc',
                                        'duration_ms', 'status', 'groups'])
        self.assertEqual(report['format'], 'nodance-diagnostics')
        self.assertEqual(report['diagnostics_schema_version'], 1)
        self.assertEqual((report['observed_at_utc'], report['duration_ms'], report['status']),
                         (NOW, 0, 'COMPLETE'))
        group, = report['groups']
        self.assertEqual(list(group), ['id', 'scope', 'observed_at_utc', 'status', 'metrics'])
        self.assertEqual((group['id'], group['scope'], group['observed_at_utc'], group['status']),
                         ('linux', 'local_kernel_view', NOW, 'COMPLETE'))
        self.assertEqual([metric['id'] for metric in group['metrics']], MANIFEST)
        self.assertTrue(all(list(metric) == ['id', 'value', 'reason'] for metric in group['metrics']))
        metrics = metric_map(group)
        self.assertIs(type(metrics['load_avg_1m_x100'][0]), int)
        self.assertEqual(metrics['load_avg_1m_x100'], (0, None))
        self.assertEqual(metrics['swap_free_kib'], ('0', None))
        self.assertEqual(metrics['psi_cpu_some_total_us'], ('18446744073709551615', None))
        self.assertEqual(metrics['psi_memory_full_total_us'], ('9007199254740993', None))
        for name in PSI_IDS[4:8]:
            self.assertEqual(metrics[name], (None, 'UNSUPPORTED'))

    def unique_object(self, pairs):
        result = dict(pairs)
        self.assertEqual(len(result), len(pairs))
        return result

    def test_text_shares_manifest_order_and_reasons(self):
        code, out, err = self.collect_with_fixtures(['--group=linux'])
        self.assertEqual((code, err), (0, ''))
        self.assertTrue(out.startswith('Nodance passive Linux diagnostics\n'))
        self.assertTrue(out.endswith('Result: COMPLETE\n'))
        self.assertEqual([line.split(':', 1)[0].strip() for line in out.splitlines()
                          if line.startswith('  ')], MANIFEST)
        self.assertIn('  uptime_cs: 12345 centiseconds\n', out)
        self.assertIn('  psi_cpu_full_total_us: unavailable (UNSUPPORTED)\n', out)

    def test_incomplete_json_with_no_raw_source_or_error_text(self):
        sources = dict(SOURCES)
        sources[b'uptime'] = PermissionError(errno.EACCES, 'PRIVATE error', '/PRIVATE/path')
        sources[b'loadavg'] = b'PRIVATE\x1b 1.25\n'
        code, out, err = self.collect_with_fixtures(['--json', '--group=linux'], sources)
        report = json.loads(out)
        self.assertEqual((code, err, report['status']), (2, '', 'INCOMPLETE'))
        self.assertNotIn('PRIVATE', out)
        self.assertNotIn('/proc/', out)
        group, = report['groups']
        metrics = metric_map(group)
        self.assertEqual(metrics['uptime_cs'], (None, 'PERMISSION_DENIED'))
        self.assertEqual(metrics['load_avg_5m_x100'], (125, None))
        self.assertEqual(metrics['load_avg_15m_x100'], (None, 'MISSING'))

    def test_output_limit_is_in_bytes_and_no_partial_write_occurs(self):
        out = StringIO()
        cli.write_output(out, 'é' * (cli.OUTPUT_LIMIT // 2))
        self.assertEqual(len(out.getvalue().encode('utf-8')), cli.OUTPUT_LIMIT)
        with patch.object(cli, 'render_report', return_value='é' * (cli.OUTPUT_LIMIT // 2 + 1)):
            self.assertEqual(self.collect_with_fixtures(['--group=linux', '--json']),
                             (1, '', 'error: diagnostics report could not be produced\n'))

    def test_internal_error_uses_fixed_stderr(self):
        with patch.object(cli, 'collect_report', side_effect=RuntimeError('PRIVATE')):
            self.assertEqual(invoke(['--group=linux']),
                             (1, '', 'error: diagnostics report could not be produced\n'))

    def test_no_legacy_calls_or_subprocess_network_worker_activity(self):
        with patch.object(nodance_check, 'main', side_effect=AssertionError), \
                patch.object(nodance_check, 'cpu_check', side_effect=AssertionError), \
                patch.object(nodance_compare, 'main', side_effect=AssertionError), \
                patch.object(subprocess, 'Popen', side_effect=AssertionError), \
                patch.object(socket, 'socket', side_effect=AssertionError), \
                patch.object(threading.Thread, 'start', side_effect=AssertionError), \
                patch.object(os, 'system', side_effect=AssertionError):
            self.assertEqual(self.collect_with_fixtures(['--group=linux'])[0], 0)

    def test_legacy_early_exit_never_calls_diagnostics(self):
        with patch.object(cli, 'collect_report', side_effect=AssertionError) as collect, \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            with self.assertRaises(SystemExit) as result:
                nodance_check.main(['diagnostics', '--v'])
        self.assertEqual((result.exception.code, out.getvalue(), err.getvalue()),
                         (0, nodance_check.VERSION + '\n', ''))
        collect.assert_not_called()

    def test_existing_consumers_reject_actual_companion_output(self):
        code, output, _ = self.collect_with_fixtures(['--group=linux', '--json'])
        self.assertEqual(code, 0)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'diagnostics.json'
            path.write_text(output, encoding='utf-8')
            with self.assertRaisesRegex(nodance_compare.InputError, 'UNSUPPORTED_SCHEMA_VERSION'):
                nodance_compare.read_snapshot(path)
        spec = spec_from_file_location('diagnostics_test_transport',
                                      Path(__file__).with_name('integration') / 'transport.py')
        transport = module_from_spec(spec)
        spec.loader.exec_module(transport)
        report = json.loads(output)
        with self.assertRaisesRegex(ValueError, 'Unexpected JSON fields'):
            transport.snapshot(report, 'primary')
        envelope = dict(run_id='123', run_attempt='1', job='primary',
                        runner_profile='ubuntu-22.04', snapshot=report)
        with self.assertRaisesRegex(ValueError, 'Unexpected JSON fields'):
            transport.verify_envelope(envelope, 'primary', '123', '1')

    def test_actual_entrypoint_supports_help_and_rejects_reserved_group(self):
        script = str(Path(cli.__file__))
        for args, code, stdout in [(['--help'], 0, cli.HELP), (['--group=network'], 2, '')]:
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, '-B', script, *args], capture_output=True,
                                        text=True, timeout=5)
                self.assertEqual((result.returncode, result.stdout), (code, stdout))
                self.assertEqual(result.stderr, '' if code == 0 else
                                 cli.USAGE + 'error: invalid diagnostics arguments\n')

    def test_running_from_checkout_does_not_create_bytecode_cache(self):
        with TemporaryDirectory() as directory:
            checkout = Path(directory)
            block_module = Path(cli.__file__).with_name('nodance_diagnostics_block.py')
            for path in (cli.__file__, linux.__file__, block_module):
                shutil.copyfile(path, checkout / Path(path).name)
            result = subprocess.run([sys.executable, '-E', str(checkout / 'nodance_diagnostics.py'),
                                     '--help'], capture_output=True, text=True, timeout=5)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, cli.HELP, ''))
            self.assertEqual(sorted(path.name for path in checkout.iterdir()),
                             ['nodance_diagnostics.py', 'nodance_diagnostics_block.py',
                              'nodance_diagnostics_linux.py'])


class ParserTests(unittest.TestCase):
    def test_exact_numeric_boundaries(self):
        for token, max_value, digits, value in (
            (b'0.00', linux.SAFE_INTEGER, 14, 0),
            (b'90071992547409.90', linux.SAFE_INTEGER, 14, linux.SAFE_INTEGER - 1),
            (b'90071992547409.91', linux.SAFE_INTEGER, 14, linux.SAFE_INTEGER),
            (b'99.99', 10_000, 3, 9999), (b'100.00', 10_000, 3, 10_000),
        ):
            with self.subTest(token=token):
                self.assertEqual(linux.scaled(token, max_value, digits), value)
        for token, max_value, digits, reason in (
            (b'90071992547409.92', linux.SAFE_INTEGER, 14, 'MALFORMED_SOURCE'),
            (b'900719925474090.00', linux.SAFE_INTEGER, 14, 'OVERSIZE'),
            (b'100.01', 10_000, 3, 'MALFORMED_SOURCE'),
            (b'1000.00', 10_000, 3, 'OVERSIZE'),
        ):
            with self.subTest(token=token):
                self.assertEqual(linux.observation(linux.scaled, token, max_value, digits), (None, reason))

    def test_invalid_numeric_syntax_and_preconversion_length_checks(self):
        for token in (b'-1.00', b'+1.00', b'01.00', b'1.0', b'1e0', b'NaN', b'inf', b'\xff.00'):
            with self.subTest(token=token):
                self.assertEqual(linux.observation(linux.scaled, token, linux.SAFE_INTEGER, 14),
                                 (None, 'MALFORMED_SOURCE'))
        with patch.object(linux, 'int', create=True, side_effect=AssertionError('converted')):
            self.assertEqual(linux.observation(linux.scaled, b'9' * 1000, linux.SAFE_INTEGER, 14),
                             (None, 'OVERSIZE'))
            self.assertEqual(linux.observation(linux.wide, b'9' * 1000), (None, 'OVERSIZE'))

    def test_wide_strings_preserve_exact_values(self):
        for token in (b'0', b'9007199254740993', b'18446744073709551614', b'18446744073709551615'):
            self.assertEqual(linux.wide(token), token.decode('ascii'))
        for token in (b'00', b'-1', b'1e5', b'18446744073709551616', b'Infinity'):
            self.assertEqual(linux.observation(linux.wide, token), (None, 'MALFORMED_SOURCE'))

    def test_partial_load_and_empty_uptime(self):
        self.assertEqual(linux.parse_hundredths(b'0.00 invalid', 3),
                         [(0, None), (None, 'MALFORMED_SOURCE'), (None, 'MISSING')])
        self.assertEqual(linux.parse_hundredths(b'', 1), [(None, 'MISSING')])

    def test_swap_partial_duplicate_malformed_and_inconsistent_values(self):
        cases = (
            (b'SwapTotal: 0 kB\nSwapFree: 0 kB\n', [('0', None), ('0', None)]),
            (b'SwapFree: 0 kB\n', [(None, 'MISSING'), ('0', None)]),
            (b'SwapTotal: 1 kB\nSwapFree: 2 kB\n', [('1', None), (None, 'INCONSISTENT_SOURCE')]),
            (b'SwapTotal: 2 kB\nSwapTotal: 2 kB\nSwapFree: 1 kB\n',
             [(None, 'MALFORMED_SOURCE'), ('1', None)]),
            (b'SwapTotal 7 kB\nSwapFree: 1 MB\n', [(None, 'MALFORMED_SOURCE')] * 2),
        )
        for data, expected in cases:
            with self.subTest(data=data):
                self.assertEqual(linux.parse_swap(data), expected)

    def test_pressure_rows_and_duplicate_keys_preserve_independent_data(self):
        data = b'some avg10=0.00 avg10=9.00 avg60=4.10 total=0\n' + FULL + FULL
        self.assertEqual(linux.parse_pressure(data, (b'some', b'full')), [
            (None, 'MALFORMED_SOURCE'), (410, None), (None, 'MISSING'), ('0', None),
        ] + [(None, 'MALFORMED_SOURCE')] * 4)

    def test_release_allowlist(self):
        self.assertEqual(linux.release('6.8.0-1+cloud'), '6.8.0-1+cloud')
        self.assertEqual(linux.observation(linux.release, 'x' * 65), (None, 'OVERSIZE'))
        self.assertEqual(linux.observation(linux.release, 'bad\x1brelease'), (None, 'MALFORMED_SOURCE'))


class CollectionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.budget = linux.Budget(self.clock, 0)
        uname = patch.object(linux.os, 'uname', return_value=SimpleNamespace(release='6.8.0-test'))
        self.uname = uname.start()
        self.addCleanup(uname.stop)

    def collect(self, reader):
        return linux.collect_linux(reader, self.budget, lambda: NOW)

    def test_kernel_without_psi_can_still_complete(self):
        sources = dict(SOURCES)
        for path in (b'pressure/cpu', b'pressure/memory', b'pressure/io'):
            sources[path] = FileNotFoundError(errno.ENOENT, 'absent')
        group = self.collect(SyntheticReader(sources))
        self.assertEqual(group['status'], 'COMPLETE')
        metrics = metric_map(group)
        self.assertTrue(all(metrics[name] == (None, 'UNSUPPORTED') for name in PSI_IDS))

    def test_optional_source_failure_keeps_independent_psi(self):
        sources = dict(SOURCES)
        sources[b'pressure/memory'] = PermissionError(errno.EACCES, 'denied')
        sources[b'pressure/io'] = OSError(errno.EOPNOTSUPP, 'disabled')
        group = self.collect(SyntheticReader(sources))
        self.assertEqual(group['status'], 'COMPLETE')
        metrics = metric_map(group)
        self.assertEqual(metrics['psi_memory_some_avg10_pct_x100'], (None, 'PERMISSION_DENIED'))
        self.assertEqual(metrics['psi_io_full_total_us'], (None, 'UNSUPPORTED'))
        self.assertEqual(metrics['psi_cpu_some_avg10_pct_x100'], (125, None))

    def test_missing_required_source_is_incomplete(self):
        sources = dict(SOURCES)
        sources[b'meminfo'] = FileNotFoundError(errno.ENOENT, 'absent')
        group = self.collect(SyntheticReader(sources))
        self.assertEqual(group['status'], 'INCOMPLETE')
        self.assertEqual(metric_map(group)['swap_total_kib'], (None, 'MISSING'))

    def test_deadline_before_first_read_keeps_fixed_cpu_full_reason(self):
        reader = SyntheticReader()
        self.clock.now = linux.DEADLINE_NS
        group = self.collect(reader)
        self.assertEqual(reader.calls, [])
        self.uname.assert_not_called()
        self.assertIsNone(group['observed_at_utc'])
        self.assertEqual(group['status'], 'INCOMPLETE')
        metrics = metric_map(group)
        self.assertEqual(metrics['uptime_cs'], (None, 'TIMEOUT'))
        self.assertEqual(metrics['psi_cpu_full_total_us'], (None, 'UNSUPPORTED'))

    def test_late_result_does_not_replace_accepted_observations(self):
        reader = SyntheticReader()
        read = reader.read

        def late(name, budget):
            result = read(name, budget)
            if name == b'loadavg':
                self.clock.now = linux.DEADLINE_NS
            return result

        reader.read = late
        group = self.collect(reader)
        self.assertEqual(reader.calls, [b'uptime', b'loadavg'])
        metrics = metric_map(group)
        self.assertEqual(metrics['uptime_cs'], (12345, None))
        self.assertEqual(metrics['load_avg_1m_x100'], (None, 'TIMEOUT'))
        self.assertEqual(metrics['psi_cpu_full_total_us'], (None, 'UNSUPPORTED'))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.budget = linux.Budget(self.clock, 0)

    def test_per_source_boundary_requires_eof_within_cap(self):
        read = Mock(side_effect=[b'x' * 4096] * 15 + [b'x' * 4095, b''])
        self.assertEqual(len(linux.read_bounded(17, self.budget, read)), linux.SOURCE_LIMIT - 1)
        self.assertEqual(self.budget.remaining, linux.TOTAL_LIMIT - linux.SOURCE_LIMIT + 1)
        read = Mock(side_effect=lambda fd, size: b'x' * size)
        with self.assertRaisesRegex(linux.Unavailable, '^OVERSIZE$'):
            linux.read_bounded(17, self.budget, read)
        self.assertEqual(read.call_count, linux.SOURCE_LIMIT // 4096)
        self.assertEqual(self.budget.remaining, linux.TOTAL_LIMIT - 2 * linux.SOURCE_LIMIT + 1)

    def test_aggregate_boundary_is_shared_without_lookahead(self):
        self.budget.remaining = 5
        read = Mock(side_effect=[b'abc', b'', b'de'])
        self.assertEqual(linux.read_bounded(17, self.budget, read), b'abc')
        with self.assertRaisesRegex(linux.Unavailable, '^OVERSIZE$'):
            linux.read_bounded(18, self.budget, read)
        self.assertEqual(read.call_args_list, [call(17, 5), call(17, 2), call(18, 2)])
        self.assertEqual(self.budget.remaining, 0)

    def test_late_chunk_is_charged_and_discarded(self):
        def read(descriptor, size):
            self.clock.now = linux.DEADLINE_NS
            return b'late'

        access = Mock(side_effect=read)
        with self.assertRaisesRegex(linux.Unavailable, '^TIMEOUT$'):
            linux.read_bounded(17, self.budget, access)
        access.assert_called_once()
        self.assertEqual(self.budget.remaining, linux.TOTAL_LIMIT - 4)

    def test_partial_bytes_are_charged_on_read_error_without_retry(self):
        read = Mock(side_effect=[b'abc', OSError(errno.EIO, 'error')])
        with self.assertRaises(OSError):
            linux.read_bounded(17, self.budget, read)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.budget.remaining, linux.TOTAL_LIMIT - 3)

    def test_interrupted_read_is_never_retried_and_obeys_deadline(self):
        for at, reason in ((1, 'IO_ERROR'), (linux.DEADLINE_NS, 'TIMEOUT')):
            with self.subTest(reason=reason):
                self.clock.now = 0
                budget = linux.Budget(self.clock, 0)

                def receive(descriptor, size):
                    if read.call_count == 1:
                        return b'abc'
                    self.clock.now = at
                    raise InterruptedError(errno.EINTR, 'private interruption')

                read = Mock(side_effect=receive)
                with self.assertRaisesRegex(linux.Unavailable, '^' + reason + '$'):
                    linux.read_bounded(17, budget, read)
                self.assertEqual(read.call_args_list, [call(17, 4096), call(17, 4096)])
                self.assertEqual(budget.remaining, linux.TOTAL_LIMIT - 3)

    def test_arbitrary_paths_and_exhausted_budget_never_open_root(self):
        with patch.object(linux.os, 'open') as access, linux.ProcfsReader() as reader:
            for name in (b'../uptime', b'/proc/uptime', b'self/environ', b'pressure/irq'):
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    reader.read(name, self.budget)
            self.budget.remaining = 0
            with self.assertRaisesRegex(linux.Unavailable, '^OVERSIZE$'):
                reader.read(b'uptime', self.budget)
        access.assert_not_called()

    def test_closed_descriptors_with_successful_and_failed_reads(self):
        for failure in (False, True):
            with self.subTest(failure=failure), patch.object(linux, 'ProcfsBinding') as binding, \
                    patch.object(linux.os, 'open', return_value=17), patch.object(linux.os, 'close') as close, \
                    patch.object(linux.os, 'fstat', return_value=SimpleNamespace(st_mode=0o100000)):
                binding.return_value.open.return_value = 18
                binding.return_value.read.side_effect = [
                    b'0.00\n', PermissionError(errno.EACCES, 'denied') if failure else b''
                ]
                with linux.ProcfsReader() as reader:
                    if failure:
                        with self.assertRaises(PermissionError):
                            reader.read(b'uptime', self.budget)
                    else:
                        self.assertEqual(reader.read(b'uptime', self.budget), b'0.00\n')
                    binding.return_value.verify_root.assert_called_once_with(17, self.budget)
                    binding.return_value.open.assert_called_once_with(17, b'uptime')
                    close.assert_called_once_with(18)
                self.assertEqual(close.call_args_list, [call(18), call(17)])

    def test_failed_root_verification_closes_root_and_never_retries(self):
        with patch.object(linux, 'ProcfsBinding') as binding, \
                patch.object(linux.os, 'open', return_value=17) as access, \
                patch.object(linux.os, 'close') as close, linux.ProcfsReader() as reader:
            binding.return_value.verify_root.side_effect = linux.Unavailable('UNSUPPORTED')
            for name in (b'uptime', b'loadavg'):
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    reader.read(name, self.budget)
            access.assert_called_once()
            close.assert_called_once_with(17)
            binding.return_value.open.assert_not_called()

    def test_unsupported_abi_fails_closed_before_opening_procfs(self):
        with patch.object(linux.os, 'uname', return_value=SimpleNamespace(machine='unsupported')), \
                patch.object(linux.os, 'open') as access, linux.ProcfsReader() as reader:
            with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                reader.read(b'uptime', self.budget)
        access.assert_not_called()

@unittest.skipUnless(sys.platform == 'linux', 'Linux kernel confinement check')
class NativeReaderTests(unittest.TestCase):
    def setUp(self):
        try:
            self.binding = linux.ProcfsBinding()
        except linux.Unavailable as exc:
            self.skipTest(exc.reason)
        self.budget = linux.Budget(lambda: 0, 0)

    def assert_closed(self, descriptor):
        with self.assertRaises(OSError) as result:
            os.fstat(descriptor)
        self.assertEqual(result.exception.errno, errno.EBADF)

    def test_genuine_procfs_root_is_accepted(self):
        descriptor = os.open('/proc', os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.binding.verify_root(descriptor, self.budget)
        finally:
            os.close(descriptor)

    def test_rejects_live_subtrees_and_other_descriptors_before_lookup(self):
        expected = [b'uptime', b'loadavg', b'meminfo',
                    b'pressure/cpu', b'pressure/memory', b'pressure/io']
        with TemporaryDirectory() as directory:
            other_subtrees = [path for path in ('/proc/driver', '/proc/sys', '/proc/1')
                              if os.path.isdir(path)]
            for path in ['/proc/fs', *other_subtrees, directory, '/proc/uptime']:
                with self.subTest(path=path):
                    descriptor = os.open(path, os.O_PATH | os.O_NOFOLLOW)
                    # Hand a pre-opened descriptor to the production reader as the review did.
                    with patch.object(linux.os, 'open', return_value=descriptor) as root_open, \
                            patch.object(linux.ProcfsBinding, '_verify_marker',
                                         side_effect=AssertionError(
                                             'Marker lookup preceded root metadata checks')) as marker, \
                            patch.object(linux.ProcfsBinding, 'open', side_effect=AssertionError(
                                'Metric lookup attempted with an unverified root')) as lookup, \
                            linux.ProcfsReader() as reader:
                        for name in expected:
                            with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                                reader.read(name, self.budget)
                        self.assert_closed(descriptor)
                    root_open.assert_called_once()
                    marker.assert_not_called()
                    lookup.assert_not_called()

    def test_injected_inode_one_on_process_subtrees_cannot_pass_marker(self):
        process = Path('/proc') / str(os.getpid())
        subtrees = [process, process / 'task', process / 'task' / str(os.getpid())]
        if (process / 'net').is_dir():
            subtrees.append(process / 'net')
        for path in subtrees:
            with self.subTest(path=path):
                descriptor = os.open(path, os.O_PATH | os.O_DIRECTORY)
                mode = os.fstat(descriptor).st_mode
                with patch.object(linux.os, 'open', return_value=descriptor), \
                        patch.object(linux.os, 'fstat', return_value=SimpleNamespace(
                            st_mode=mode, st_ino=1)), \
                        patch.object(linux, 'ProcfsBinding', return_value=self.binding), \
                        patch.object(self.binding, 'syscall', wraps=self.binding.syscall) as native, \
                        patch.object(self.binding, 'open', side_effect=AssertionError(
                            'Metric lookup preceded root marker verification')) as metric, \
                        linux.ProcfsReader() as reader:
                    with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                        reader.read(b'uptime', self.budget)
                native.assert_called_once()
                self.assertEqual(native.call_args[0][2].value, b'driver')
                metric.assert_not_called()
                self.assert_closed(descriptor)

    def test_unavailable_root_metadata_fails_closed(self):
        for operation in ('fstatfs', 'fstat'):
            with self.subTest(operation=operation):
                descriptor = os.open('/proc', os.O_PATH | os.O_DIRECTORY)
                target = self.binding if operation == 'fstatfs' else linux.os
                with patch.object(target, operation, side_effect=[-1] if operation == 'fstatfs'
                                  else OSError(errno.EIO, 'private metadata failure')), \
                        patch.object(linux, 'ProcfsBinding', return_value=self.binding), \
                        patch.object(linux.os, 'open', return_value=descriptor), \
                        patch.object(self.binding, 'open') as lookup, linux.ProcfsReader() as reader:
                    with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                        reader.read(b'uptime', self.budget)
                lookup.assert_not_called()
                self.assert_closed(descriptor)

    def test_unavailable_marker_prevents_all_metric_lookups_and_closes_root(self):
        for error in (errno.ENOENT, errno.ELOOP, errno.EXDEV, errno.ENOSYS,
                      errno.EPERM, errno.EACCES, errno.EINTR, errno.EIO):
            with self.subTest(error=error):
                descriptor = os.open('/proc', os.O_PATH | os.O_DIRECTORY)

                def fail(*args):
                    ctypes.set_errno(error)
                    return -1

                with patch.object(linux.os, 'open', return_value=descriptor), \
                        patch.object(linux, 'ProcfsBinding', return_value=self.binding), \
                        patch.object(self.binding, 'syscall', side_effect=fail) as native, \
                        patch.object(self.binding, 'open') as metric, linux.ProcfsReader() as reader:
                    for name in sorted(linux.PROC_SOURCES):
                        with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                            reader.read(name, self.budget)
                    self.assert_closed(descriptor)
                native.assert_called_once()
                self.assertEqual(native.call_args[0][2].value, b'driver')
                metric.assert_not_called()

    def test_marker_deadline_prevents_metric_lookup_and_closes_descriptors(self):
        for expires_in_marker in (False, True):
            with self.subTest(expires_in_marker=expires_in_marker):
                clock = Clock()
                budget = linux.Budget(clock, 0)
                descriptor = os.open('/proc', os.O_PATH | os.O_DIRECTORY)
                mode = os.fstat(descriptor).st_mode
                opened = []
                original = self.binding._openat2

                def verify_metadata(location):
                    if not expires_in_marker:
                        clock.now = linux.DEADLINE_NS
                    return SimpleNamespace(st_mode=mode, st_ino=1)

                def late_lookup(root, name, flags):
                    fd = original(root, name, flags)
                    opened.append(fd)
                    clock.now = linux.DEADLINE_NS
                    return fd

                with patch.object(linux.os, 'open', return_value=descriptor), \
                        patch.object(linux.os, 'fstat', side_effect=verify_metadata), \
                        patch.object(linux, 'ProcfsBinding', return_value=self.binding), \
                        patch.object(self.binding, '_openat2', side_effect=late_lookup) as lookup, \
                        patch.object(self.binding, 'open') as metric, linux.ProcfsReader() as reader:
                    with self.assertRaisesRegex(linux.Unavailable, '^TIMEOUT$'):
                        reader.read(b'uptime', budget)
                self.assertEqual(lookup.call_count, int(expires_in_marker))
                self.assertEqual(len(opened), int(expires_in_marker))
                metric.assert_not_called()
                self.assertEqual(budget.remaining, linux.TOTAL_LIMIT)
                for fd in [*opened, descriptor]:
                    self.assert_closed(fd)

    def test_native_open_errno_mappings_are_sanitized_and_close_root(self):
        cases = {
            'UNSUPPORTED': (errno.ENOSYS, errno.EINVAL, errno.E2BIG, errno.EPERM, errno.EACCES,
                            errno.EXDEV, errno.ELOOP, errno.EAGAIN, errno.EOPNOTSUPP),
            'MISSING': (errno.ENOENT, errno.ENODEV),
            'IO_ERROR': (errno.EINTR, errno.EIO, errno.ENOTDIR, errno.EMFILE, errno.EBADF),
        }
        open_root = os.open
        native = self.binding.syscall
        for wanted, errors in cases.items():
            for error in errors:
                with self.subTest(error=error):
                    descriptor = open_root('/proc', os.O_PATH | os.O_DIRECTORY)

                    def fail_metric(*args):
                        if args[2].value == b'driver':
                            return native(*args)
                        ctypes.set_errno(error)
                        return -1

                    with patch.object(linux.os, 'open', return_value=descriptor), \
                            patch.object(linux, 'ProcfsBinding', return_value=self.binding), \
                            patch.object(self.binding, 'syscall', side_effect=fail_metric) as lookup:
                        code, out, err = invoke(['--group=linux', '--json'])
                    self.assertEqual((code, err), (2, ''))
                    rows = metric_map(json.loads(out)['groups'][0])
                    self.assertEqual(rows['uptime_cs'], (None, wanted))
                    self.assertEqual(rows['psi_io_some_total_us'], (
                        None, 'UNSUPPORTED' if wanted == 'MISSING' else wanted))
                    self.assertEqual(rows['psi_cpu_full_total_us'], (None, 'UNSUPPORTED'))
                    self.assertEqual(lookup.call_count, 7)
                    self.assert_closed(descriptor)

    def test_native_read_returns_only_owned_bytes_and_exposes_errno(self):
        left, right = os.pipe()
        try:
            os.write(right, b'a\0b')
            os.close(right)
            right = None
            self.assertEqual(self.binding.read(left, 4096), b'a\0b')
            self.assertEqual(self.binding.read(left, 4096), b'')
        finally:
            os.close(left)
            if right is not None:
                os.close(right)
        with self.assertRaises(OSError) as result:
            self.binding.read(-1, 1)
        self.assertEqual(result.exception.errno, errno.EBADF)

    def test_actual_reader_verifies_root_before_only_six_native_lookups(self):
        expected = [b'uptime', b'loadavg', b'meminfo',
                    b'pressure/cpu', b'pressure/memory', b'pressure/io']
        events = []
        opened = []
        root_open = os.open
        verify_root = self.binding.verify_root
        lookup = self.binding.open
        open_at = self.binding._openat2

        def verify(descriptor, budget):
            verify_root(descriptor, budget)
            opened.append(descriptor)
            events.append('verified')

        def native_lookup(descriptor, name, flags):
            fd = open_at(descriptor, name, flags)
            if name == b'driver':
                events.append(name)
                self.assertEqual(flags, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
                markers.append(fd)
            return fd

        markers = []

        def open_metric(descriptor, name):
            self.assertEqual(len(markers), 1)
            self.assert_closed(markers[0])
            events.append(name)
            metric = lookup(descriptor, name)
            opened.append(metric)
            return metric

        with patch.object(linux, 'ProcfsBinding', return_value=self.binding), \
                patch.object(linux.os, 'open', wraps=root_open) as root, \
                patch.object(self.binding, 'verify_root', side_effect=verify), \
                patch.object(self.binding, '_openat2', side_effect=native_lookup), \
                patch.object(self.binding, 'open', side_effect=open_metric), \
                patch.object(subprocess, 'Popen', side_effect=AssertionError), \
                patch.object(socket, 'socket', side_effect=AssertionError), \
                patch.object(threading.Thread, 'start', side_effect=AssertionError), \
                patch.object(os, 'system', side_effect=AssertionError), linux.ProcfsReader() as reader:
            group = linux.collect_linux(reader, self.budget, lambda: NOW)
            self.assertEqual(len(group['metrics']), 31)
            self.assertEqual(events, [b'driver', 'verified', *expected])
            self.assertEqual(root.call_args[0][0], '/proc')
            root.assert_called_once()
            self.assertGreater(len(opened), 1)
            for descriptor in opened[1:]:
                self.assert_closed(descriptor)
        self.assert_closed(opened[0])

    def test_metadata_lookup_rejects_regular_file_and_final_links(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'driver'
            target = root / 'target'
            target.mkdir()
            descriptor = os.open(root, os.O_PATH | os.O_DIRECTORY)
            target_fd = os.open(target, os.O_PATH | os.O_DIRECTORY)
            try:
                marker.mkdir()
                self.binding._verify_marker(descriptor, self.budget)
                marker.rmdir()
                marker.touch()
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    self.binding._verify_marker(descriptor, self.budget)
                marker.unlink()
                for destination in ('target', '/proc/self/fd/' + str(target_fd)):
                    marker.symlink_to(destination, target_is_directory=True)
                    with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                        self.binding._verify_marker(descriptor, self.budget)
                    marker.unlink()
            finally:
                os.close(target_fd)
                os.close(descriptor)

    def test_metadata_resolver_rejects_existing_mount_crossing(self):
        if os.stat('/').st_dev == os.stat('/proc').st_dev:
            self.skipTest('No distinct procfs mount at /proc')
        descriptor = os.open('/', os.O_PATH | os.O_DIRECTORY)
        try:
            # Use an existing mount boundary without creating or changing any mounts.
            with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                self.binding._openat2(descriptor, b'proc', os.O_PATH | os.O_DIRECTORY)
        finally:
            os.close(descriptor)

    def test_kernel_rejects_symlink_traversal_in_disposable_directory(self):
        binding = self.binding
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'regular').write_bytes(b'test')
            (root / 'link').symlink_to('regular')
            (root / 'nested').mkdir()
            (root / 'nested' / 'value').write_bytes(b'test')
            (root / 'alias').symlink_to('nested', target_is_directory=True)
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                (root / 'magic').symlink_to('/proc/self/fd/' + str(descriptor))
                # The native binding is tested on synthetic paths without using
                # the production reader's fixed source mapping or procfs mount.
                try:
                    valid = binding.open(descriptor, b'regular')
                except linux.Unavailable as exc:
                    self.skipTest(exc.reason)
                os.close(valid)
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    binding.open(descriptor, b'link')
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    binding.open(descriptor, b'alias/value')
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    binding.open(descriptor, b'magic/regular')
                with self.assertRaisesRegex(linux.Unavailable, '^UNSUPPORTED$'):
                    binding.open(descriptor, b'../regular')
            finally:
                os.close(descriptor)
