
import io
import json
import subprocess
import unittest
from collections import namedtuple
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import mock_open, patch

import nodance_check as n


class CommandTests(unittest.TestCase):

    def test_command_strips_output_and_preserves_exit_code(self):
        args = ['example-command']
        for rc in (0, 1):
            with self.subTest(rc=rc):
                completed = subprocess.CompletedProcess(args, rc, ' output\n')
                with patch('nodance_check.subprocess.run', return_value=completed) as run:
                    self.assertEqual(n.command(args), (rc, 'output'))
                run.assert_called_once_with(
                    args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, timeout=5, check=False)

    def test_command_returns_unavailable_on_execution_failure(self):
        for error in (FileNotFoundError('missing binary'),
                      PermissionError('cannot execute binary')):
            with self.subTest(error=type(error).__name__):
                with patch('nodance_check.subprocess.run', side_effect=error):
                    self.assertEqual(n.command(['example-command']), (None, ''))

    def test_command_returns_unavailable_on_timeout(self):
        args = ['example-command']
        error = subprocess.TimeoutExpired(args, 5, output=b'partial output')
        with patch('nodance_check.subprocess.run', side_effect=error):
            self.assertEqual(n.command(args), (None, ''))

    def test_command_returns_unavailable_on_decoding_error(self):
        error = UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid byte')
        with patch('nodance_check.subprocess.run', side_effect=error):
            self.assertEqual(n.command(['example-command']), (None, ''))


class CheckerTests(unittest.TestCase):

    def test_cpu_inventory(self):
        with patch('nodance_check.os.cpu_count', return_value=8):
            self.assertEqual(n.cpu_check(None)['status'], 'INFO')
            self.assertEqual(n.cpu_check(8)['status'], 'PASS')
            self.assertEqual(n.cpu_check(16)['status'], 'WARN')

    def test_disk_threshold(self):
        usage = namedtuple('Usage', 'total used free')(
            100*n.GIB, 90*n.GIB, 10*n.GIB)

        with patch('nodance_check.shutil.disk_usage', return_value=usage):
            self.assertEqual(n.disk_check('/', None, 15)['status'], 'WARN')
            self.assertEqual(n.disk_check('/', None, 5)['status'], 'PASS')
            self.assertEqual(n.disk_check('/', 20, 5)['status'], 'WARN')

    def test_disk_unavailable(self):
        with patch('nodance_check.shutil.disk_usage', side_effect=OSError):
            self.assertEqual(
                n.disk_check('/', None, 15)['status'], 'UNKNOWN')

    def test_time(self):
        for rc, value, expected in [
            (0, 'yes', 'PASS'),
            (0, 'no', 'WARN'),
            (1, '', 'UNKNOWN')
        ]:
            with patch('nodance_check.command', return_value=(rc, value)):
                self.assertEqual(n.time_check()['status'], expected)

    def test_service(self):
        self.assertEqual(n.service_check(None)['status'], 'SKIP')

        with patch('nodance_check.command', return_value=(
            0, 'LoadState=loaded\nActiveState=active'
        )):
            self.assertEqual(
                n.service_check('example.service')['status'], 'PASS')

        with patch('nodance_check.command', return_value=(
            0, 'LoadState=not-found\nActiveState=inactive'
        )):
            self.assertEqual(
                n.service_check('example.service')['status'], 'UNKNOWN')

    def test_overall(self):
        self.assertEqual(
            n.overall([{'status': 'PASS'}, {'status': 'INFO'}]),
            'NO_WARNINGS')

        self.assertEqual(
            n.overall([{'status': 'UNKNOWN'}]),
            'INCOMPLETE')

        self.assertEqual(
            n.overall([{'status': 'UNKNOWN'}, {'status': 'WARN'}]),
            'WARN')

    def test_cpu_metrics(self):
        with patch('nodance_check.os.cpu_count', return_value=8):
            r = n.cpu_check(4)
            self.assertEqual(r['metrics']['logical_cpus'], 8)
            self.assertEqual(r['thresholds']['min_logical_cpus'], 4)

    def test_cpu_unknown_metrics(self):
        with patch('nodance_check.os.cpu_count', return_value=None):
            r = n.cpu_check(4)
            self.assertEqual(r['status'], 'UNKNOWN')
            self.assertIsNone(r['metrics']['logical_cpus'])
            self.assertEqual(r['thresholds']['min_logical_cpus'], 4)

    def test_memory_metrics(self):
        data = (
            'MemTotal: 16777216 kB\n'
            'MemAvailable: 8388608 kB\n'
        )

        with patch('builtins.open', mock_open(read_data=data)):
            r = n.memory_check(16)
            self.assertEqual(r['status'], 'PASS')
            self.assertEqual(r['metrics']['total_gib'], 16)
            self.assertEqual(r['metrics']['available_gib'], 8)
            self.assertEqual(r['thresholds']['min_total_gib'], 16)

    def test_memory_unavailable(self):
        with patch('builtins.open', side_effect=OSError):
            r = n.memory_check(16)
            self.assertEqual(r['status'], 'UNKNOWN')
            self.assertIsNone(r['metrics']['total_gib'])
            self.assertIsNone(r['metrics']['available_gib'])

    def test_partial_memory_metrics(self):
        for total, available, expected in (
            ('', '8388608 kB', (None, 8)),
            ('16777216 kB', '', (16, None)),
            ('invalid kB', '8388608 kB', (None, 8)),
            ('16777216 kB', 'invalid kB', (16, None)),
            ('0 kB', '8388608 kB', (None, 8)),
            ('-1 kB', '8388608 kB', (None, 8)),
            ('16777216 kB', '-1 kB', (16, None)),
            ('16777216 MB', '8388608 kB', (None, 8)),
            ('16777216 kB', '8388608', (16, None)),
            ('16777216 kB', '9' * 400 + ' kB', (16, None)),
        ):
            with self.subTest(total=total, available=available):
                data = ''
                if total:
                    data += 'MemTotal: ' + total + '\n'
                if available:
                    data += 'MemAvailable: ' + available + '\n'
                with patch('builtins.open', mock_open(read_data=data)):
                    r = n.memory_check(16)
                self.assertEqual(r['status'], 'UNKNOWN')
                self.assertEqual(r['metrics'], dict(zip(
                    ('total_gib', 'available_gib'), expected)))
                self.assertEqual(r['thresholds'], {'min_total_gib': 16})

    def test_memory_available_exceeds_total(self):
        for total_kib in (16777216, 2 ** 53):
            with self.subTest(total_kib=total_kib):
                data = 'MemTotal: {} kB\nMemAvailable: {} kB\n'.format(
                    total_kib, total_kib + 1)
                with patch('builtins.open', mock_open(read_data=data)):
                    r = n.memory_check(1)
                self.assertEqual(r['status'], 'UNKNOWN')
                self.assertEqual(r['metrics'], {
                    'total_gib': total_kib / 1048576, 'available_gib': None,
                })
                self.assertEqual(r['thresholds'], {'min_total_gib': 1})

    def test_memory_available_at_boundaries(self):
        for available in (0, 16):
            with self.subTest(available=available):
                data = 'MemTotal: 16777216 kB\nMemAvailable: {} kB\n'.format(
                    available * 1048576)
                with patch('builtins.open', mock_open(read_data=data)):
                    r = n.memory_check(16)
                self.assertEqual(r['status'], 'PASS')
                self.assertEqual(r['metrics'], {
                    'total_gib': 16, 'available_gib': available,
                })

    def test_memory_threshold_uses_unrounded_total(self):
        data = 'MemTotal: 16777215 kB\nMemAvailable: 0 kB\n'
        with patch('builtins.open', mock_open(read_data=data)):
            r = n.memory_check(16)
        self.assertEqual(r['status'], 'WARN')
        self.assertLess(r['metrics']['total_gib'], 16)
        self.assertEqual(r['metrics']['available_gib'], 0)

    def test_disk_metrics(self):
        usage = namedtuple('Usage', 'total used free')(
            100*n.GIB, 60*n.GIB, 40*n.GIB)

        with patch('nodance_check.shutil.disk_usage', return_value=usage):
            r = n.disk_check('/', 20, 15)
            self.assertEqual(r['status'], 'PASS')
            self.assertEqual(r['metrics']['total_gib'], 100)
            self.assertEqual(r['metrics']['free_gib'], 40)
            self.assertEqual(r['metrics']['free_percent'], 40)
            self.assertEqual(r['thresholds']['min_free_gib'], 20)
            self.assertEqual(r['thresholds']['min_free_percent'], 15)

    def test_disk_unknown_metrics(self):
        with patch('nodance_check.shutil.disk_usage', side_effect=OSError):
            r = n.disk_check('/', None, 15)
            self.assertEqual(r['status'], 'UNKNOWN')
            self.assertIsNone(r['metrics']['total_gib'])
            self.assertIsNone(r['metrics']['free_gib'])
            self.assertIsNone(r['metrics']['free_percent'])

    def test_disk_invalid_metrics(self):
        usage_type = namedtuple('Usage', 'total used free')
        for total, free in (
            (0, 0), (-1, 0), (100, -1), (100, 101),
            (float('nan'), 0), (float('inf'), 0), (100, float('nan')),
        ):
            with self.subTest(total=total, free=free):
                usage = usage_type(total, 0, free)
                with patch('nodance_check.shutil.disk_usage', return_value=usage):
                    r = n.disk_check('/', 0, 0)
                self.assertEqual(r['status'], 'UNKNOWN')
                self.assertEqual(r['metrics'], {
                    'total_gib': None, 'free_gib': None, 'free_percent': None,
                })
                self.assertEqual(r['thresholds'], {
                    'min_free_gib': 0, 'min_free_percent': 0,
                })

    def test_disk_free_space_at_boundaries(self):
        usage_type = namedtuple('Usage', 'total used free')
        for free_percent in (0, 100):
            with self.subTest(free_percent=free_percent):
                usage = usage_type(
                    100 * n.GIB, (100 - free_percent) * n.GIB,
                    free_percent * n.GIB)
                with patch('nodance_check.shutil.disk_usage', return_value=usage):
                    r = n.disk_check('/', free_percent, free_percent)
                self.assertEqual(r['status'], 'PASS')
                self.assertEqual(r['metrics'], {
                    'total_gib': 100, 'free_gib': free_percent,
                    'free_percent': free_percent,
                })

    def test_ntp_metrics(self):
        for rc, value, expected in [
            (0, 'yes', True),
            (0, 'no', False),
            (1, '', None)
        ]:
            with patch('nodance_check.command', return_value=(rc, value)):
                r = n.time_check()
                self.assertIs(
                    r['metrics']['ntp_synchronized'], expected)

    def test_service_metrics(self):
        r = n.service_check(None)
        self.assertFalse(r['metrics']['configured'])
        self.assertIsNone(r['metrics']['active_state'])

        with patch('nodance_check.command', return_value=(
            0, 'LoadState=loaded\nActiveState=active'
        )):
            r = n.service_check('example.service')
            self.assertTrue(r['metrics']['configured'])
            self.assertEqual(r['metrics']['load_state'], 'loaded')
            self.assertEqual(r['metrics']['active_state'], 'active')

class CliTests(unittest.TestCase):

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('nodance_check.platform.system', return_value='Linux'))
        stack.enter_context(patch('nodance_check.os.cpu_count', return_value=8))
        stack.enter_context(patch('builtins.open', mock_open(read_data=(
            'MemTotal: 16777216 kB\nMemAvailable: 8388608 kB\n'
        ))))
        usage = namedtuple('Usage', 'total used free')(
            100 * n.GIB, 60 * n.GIB, 40 * n.GIB)
        stack.enter_context(patch('nodance_check.shutil.disk_usage', return_value=usage))
        self.run_command = stack.enter_context(patch(
            'nodance_check.subprocess.run',
            return_value=subprocess.CompletedProcess(['timedatectl'], 0, 'yes\n')))

    def run_json(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = n.main(['--json', *args])
        return rc, json.loads(output.getvalue())

    def test_json_schema(self):
        rc, report = self.run_json('--chain', 'solana', '--role', 'backup')
        self.assertEqual(rc, 0)
        self.assertEqual(set(report), {
            'version', 'schema_version', 'timestamp_utc', 'chain_label',
            'role', 'scope', 'status', 'checks',
        })
        self.assertEqual(report['schema_version'], 2)
        self.assertEqual(report['version'], n.VERSION)
        self.assertEqual(report['chain_label'], 'solana')
        self.assertEqual(report['role'], 'backup')
        timestamp = datetime.fromisoformat(report['timestamp_utc'])
        self.assertEqual(timestamp.utcoffset(), timedelta(0))
        self.assertEqual([check['check'] for check in report['checks']],
                         ['cpu', 'memory', 'disk', 'time_sync', 'service'])

        for check in report['checks']:
            self.assertEqual(set(check), {
                'check', 'status', 'detail', 'metrics', 'thresholds',
            })
            self.assertIsInstance(check['detail'], str)
            self.assertIsInstance(check['metrics'], dict)
            self.assertIsInstance(check['thresholds'], dict)

        service = report['checks'][-1]
        self.assertEqual(service['status'], 'SKIP')
        self.assertEqual(service['metrics'], {
            'configured': False, 'load_state': None, 'active_state': None,
        })
        self.assertEqual(service['thresholds'], {})

    def test_exit_codes(self):
        rc, report = self.run_json()
        self.assertEqual((rc, report['status']), (0, 'NO_WARNINGS'))

        rc, report = self.run_json('--min-cpu', '9')
        self.assertEqual((rc, report['status']), (1, 'WARN'))

        self.run_command.return_value = subprocess.CompletedProcess(
            ['timedatectl'], 1, '')
        rc, report = self.run_json()
        self.assertEqual((rc, report['status']), (2, 'INCOMPLETE'))

    def test_json_with_undecodable_command_output(self):
        self.run_command.side_effect = UnicodeDecodeError(
            'utf-8', b'\xff', 0, 1, 'invalid byte')
        rc, report = self.run_json('--service', 'example.service')
        self.assertEqual((rc, report['status']), (2, 'INCOMPLETE'))
        time_sync, service = report['checks'][-2:]
        self.assertEqual(time_sync['status'], 'UNKNOWN')
        self.assertIsNone(time_sync['metrics']['ntp_synchronized'])
        self.assertEqual(service['status'], 'UNKNOWN')
        self.assertEqual(service['metrics'], {
            'configured': True, 'load_state': None, 'active_state': None,
        })

    def test_json_with_partial_memory_metrics(self):
        with patch('builtins.open', mock_open(read_data='MemTotal: 16777216 kB\n')):
            rc, report = self.run_json('--min-ram-gib', '16')
        self.assertEqual((rc, report['status']), (2, 'INCOMPLETE'))
        memory = report['checks'][1]
        self.assertEqual(memory['status'], 'UNKNOWN')
        self.assertEqual(memory['metrics'], {'total_gib': 16, 'available_gib': None})
        self.assertEqual(memory['thresholds'], {'min_total_gib': 16})

    def test_json_with_contradictory_measurements(self):
        data = 'MemTotal: 16777216 kB\nMemAvailable: 17825792 kB\n'
        usage = namedtuple('Usage', 'total used free')(100 * n.GIB, 0, 101 * n.GIB)
        with patch('builtins.open', mock_open(read_data=data)):
            with patch('nodance_check.shutil.disk_usage', return_value=usage):
                rc, report = self.run_json('--min-ram-gib', '16')
        self.assertEqual((rc, report['status']), (2, 'INCOMPLETE'))
        memory, disk = report['checks'][1:3]
        self.assertEqual(memory['status'], 'UNKNOWN')
        self.assertEqual(memory['metrics'], {'total_gib': 16, 'available_gib': None})
        self.assertEqual(disk['status'], 'UNKNOWN')
        self.assertEqual(disk['metrics'], {
            'total_gib': None, 'free_gib': None, 'free_percent': None,
        })


if __name__ == '__main__':
    unittest.main()
