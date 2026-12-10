"""Contract, native confinement and lifetime regressions for block diagnostics."""

from contextlib import ExitStack
import ctypes
import errno
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import nodance_diagnostics as cli
import nodance_diagnostics_block as block
from nodance_diagnostics_linux import Budget, DEADLINE_NS, TOTAL_LIMIT, Unavailable
from test_linux_diagnostics import Clock, NOW, SyntheticReader, invoke, metric_map


IDS = ('reads_completed', 'reads_merged', 'sectors_read', 'read_time_ms',
       'writes_completed', 'writes_merged', 'sectors_written', 'write_time_ms',
       'io_in_flight', 'io_time_ms', 'weighted_io_time_ms')
RECORD = b'0 1 2 3 4 5 6 7 8 9 10\n'
NVME_ROUTE = 'devices/pci0000:00/0000:00:04.0/nvme/nvme0/nvme0n1'
ZERO_RECORD = b' '.join([b'0'] * 17) + b'\n'


class BlockContractTests(unittest.TestCase):
    def test_exact_selector_validation_before_collection(self):
        names = ('', '.x', '-x', '_x', 'a' * 64, 'x/y', '/dev/x', 'x/../y',
                 'x y', 'x\t', 'x\n', 'x\x00', 'x:', 'é', 'x\\y', 'x=0')
        invalid = [['--group=block', '--device=' + name] for name in names]
        invalid += [
            ['--group=block'], ['--device=x'], ['--group=linux', '--device=x'],
            ['--group=block', '--device'], ['--group=block', '--dev=x'],
            ['--group=block', '--device=x', '--device=y'],
            ['--group=block', '--group=block', '--device=x'],
            ['--group=block', '--device=x', '--group=network'],
            ['--group=block', '--device=x', '--interface=y'],
            ['--group=block', '--device=x', '--'], ['--group=block', '--device=x', '-h'],
            ['--group=block', '--device=x', '--json', '--json'],
        ]
        with patch.object(cli, 'collect_report') as collect:
            for args in invalid:
                with self.subTest(args=args):
                    self.assertEqual(invoke(args), (2, '', cli.USAGE + 'error: invalid diagnostics arguments\n'))
        collect.assert_not_called()
        for name in ('Z', 'nvme0n1', 'A._-0', 'a' * 63):
            self.assertEqual(cli.parse_args(['--device=' + name, '--json', '--group', 'block']),
                             (False, name, True))

    def test_combined_report_uses_registry_order_and_shared_budget(self):
        budgets = []

        def linux_report(reader, budget, timestamp):
            budgets.append(budget)
            budget.remaining -= 100
            return original(reader, budget, timestamp)

        def read_block(name, budget):
            self.assertEqual(name, 'PRIVATE-device')
            self.assertIs(budget, budgets[0])
            self.assertEqual(budget.remaining, TOTAL_LIMIT - 100)
            return RECORD

        original = cli.collect_linux
        with patch.object(cli, 'ProcfsReader') as proc, \
                patch.object(cli, 'collect_linux', side_effect=linux_report), \
                patch.object(cli, 'SysfsReader') as sysfs, \
                patch.object(cli, 'timestamp', return_value=NOW):
            proc.return_value.__enter__.return_value = SyntheticReader()
            sysfs.return_value.read.side_effect = read_block
            code, out, err = invoke(['--device', 'PRIVATE-device', '--group=block', '--json',
                                     '--group=linux'])
        self.assertEqual((code, err), (0, ''))
        self.assertNotIn('PRIVATE-device', out)
        report = json.loads(out)
        self.assertEqual(report['status'], 'COMPLETE')
        self.assertEqual([g['id'] for g in report['groups']], ['linux', 'block'])
        self.assertEqual([len(g['metrics']) for g in report['groups']], [31, 11])
        self.assertEqual(metric_map(report['groups'][1])['io_in_flight'], (8, None))

    def test_block_only_redaction_and_units_for_complete_and_incomplete(self):
        with patch.object(cli, 'ProcfsReader', side_effect=AssertionError), \
                patch.object(cli, 'SysfsReader') as sysfs:
            sysfs.return_value.read.return_value = RECORD
            code, out, err = invoke(['--group=block', '--device=PRIVATE-device'])
            self.assertEqual((code, err), (0, ''))
            self.assertIn('sectors_read: 2 512-byte sectors', out)
            self.assertIn('io_in_flight: 8 operations', out)
            self.assertIn('read_time_ms: 3 milliseconds', out)
            self.assertNotIn('PRIVATE-device', out)
            sysfs.return_value.read.side_effect = FileNotFoundError(errno.ENOENT, 'PRIVATE raw error')
            code, out, err = invoke(['--group=block', '--device=PRIVATE-device', '--json'])
        self.assertEqual((code, err), (2, ''))
        self.assertNotIn('PRIVATE', out)
        report = json.loads(out)
        self.assertEqual(report['status'], 'INCOMPLETE')
        group, = report['groups']
        self.assertEqual((group['scope'], group['status']), ('visible_block_device', 'INCOMPLETE'))
        self.assertEqual(tuple(metric_map(group)), IDS)
        self.assertEqual(set(metric_map(group).values()), {(None, 'MISSING')})

    def test_complete_combined_report_requires_the_block_group(self):
        with patch.object(cli, 'ProcfsReader') as proc, patch.object(cli, 'SysfsReader') as sysfs:
            proc.return_value.__enter__.return_value = SyntheticReader()
            sysfs.return_value.read.side_effect = Unavailable('UNSUPPORTED')
            code, out, err = invoke(['--group=linux', '--group=block', '--device=x', '--json'])
        self.assertEqual((code, err), (2, ''))
        report = json.loads(out)
        self.assertEqual(report['status'], 'INCOMPLETE')
        self.assertEqual([g['status'] for g in report['groups']], ['COMPLETE', 'INCOMPLETE'])

    def test_combined_deadline_preserves_accepted_linux_and_fixed_psi(self):
        clock = Clock()
        reader = SyntheticReader()
        original = reader.read

        def late_linux(source, budget):
            if source == b'pressure/io':
                clock.now = DEADLINE_NS
            return original(source, budget)

        reader.read = late_linux
        with patch.object(cli, 'ProcfsReader') as proc, patch.object(cli, 'SysfsReader') as sysfs, \
                patch.object(cli.time, 'monotonic_ns', clock):
            proc.return_value.__enter__.return_value = reader
            code, out, err = invoke(['--group=linux', '--group=block', '--device=x', '--json'])
        self.assertEqual((code, err), (2, ''))
        linux_group, group = json.loads(out)['groups']
        self.assertEqual(linux_group['status'], 'COMPLETE')
        self.assertEqual(metric_map(linux_group)['psi_cpu_full_total_us'], (None, 'UNSUPPORTED'))
        self.assertIsNone(group['observed_at_utc'])
        self.assertEqual(set(metric_map(group).values()), {(None, 'TIMEOUT')})
        sysfs.return_value.read.assert_not_called()

    def test_supported_layouts_and_zero_types(self):
        for size in (11, 15, 17, 18, 32):
            with self.subTest(size=size):
                values = block.parse_stat(b' \t' + b'  '.join([b'0'] * size) + b' \n')
                self.assertEqual(len(values), 11)
                for i, (value, reason) in enumerate(values):
                    self.assertIsNone(reason)
                    self.assertIs(type(value), int if i == 8 else str)
                    self.assertEqual(value, 0 if i == 8 else '0')

    def test_truncated_overextended_and_unknown_layouts(self):
        for size in (1, 10, 12, 14, 16, 33):
            with self.subTest(size=size), self.assertRaisesRegex(Unavailable, '^MALFORMED_SOURCE$'):
                block.parse_stat(b' '.join([b'0'] * size) + b'\n')
        with self.assertRaisesRegex(Unavailable, '^UNSUPPORTED$'):
            block.parse_stat(b'1 2 3 4\n')
        with self.assertRaisesRegex(Unavailable, '^MALFORMED_SOURCE$'):
            block.parse_stat(b'1 2 x 4\n')
        for data in (RECORD.rstrip(), RECORD + RECORD, b''):
            with self.assertRaisesRegex(Unavailable, '^MALFORMED_SOURCE$'):
                block.parse_stat(data)

    def test_numeric_bounds_and_independent_fields(self):
        data = (b'18446744073709551615 18446744073709551616 0 00 +4 -5 1e1 1\r '
                b'9007199254740991 999999999999999999999 0\n')
        rows = block.parse_stat(data)
        self.assertEqual(rows, [
            ('18446744073709551615', None), (None, 'MALFORMED_SOURCE'), ('0', None),
            (None, 'MALFORMED_SOURCE'), (None, 'MALFORMED_SOURCE'),
            (None, 'MALFORMED_SOURCE'), (None, 'MALFORMED_SOURCE'),
            (None, 'MALFORMED_SOURCE'), (9007199254740991, None), (None, 'OVERSIZE'), ('0', None),
        ])
        for gauge, reason in ((b'9007199254740992', 'MALFORMED_SOURCE'),
                              (b'10000000000000000', 'OVERSIZE')):
            self.assertEqual(block.parse_stat(RECORD.replace(b' 8 ', b' ' + gauge + b' '))[8],
                             (None, reason))

    def test_suffix_must_be_a_bounded_numeric_extension(self):
        for token, reason in ((b'x', 'MALFORMED_SOURCE'), (b'9' * 21, 'OVERSIZE')):
            with self.assertRaisesRegex(Unavailable, '^' + reason + '$'):
                block.parse_stat(RECORD.rstrip() + b' 0 0 0 ' + token + b'\n')

    def test_lexical_links_stay_below_devices_and_match_exact_leaf(self):
        valid = b'../devices/pci0000:00/0000:00:0f.0/block/sda'
        self.assertEqual(block.target_path(valid, b'sda'), valid[3:])
        self.assertEqual(block.target_path(b'../' + NVME_ROUTE.encode(), b'nvme0n1'),
                         NVME_ROUTE.encode())
        invalid = (
            b'/sys/devices/virtual/block/sda', b'../devices/../block/sda',
            b'../devices/virtual/block/sda/sda1', b'../devices/virtual/block/sdb',
            b'../devices//block/sda', b'../devices/./block/sda', b'../../devices/virtual/block/sda',
            b'../devices/virtual/block/sda\n', b'../devices/' + b'a/' * 29 + b'block/sda',
            b'../devices/' + b'a' * 1024 + b'/block/sda',
        )
        for link in invalid:
            with self.subTest(link=link[:48]), self.assertRaisesRegex(Unavailable, '^INCONSISTENT_SOURCE$'):
                block.target_path(link, b'sda')
        with self.assertRaisesRegex(Unavailable, '^INCONSISTENT_SOURCE$'):
            block.target_path(b'../devices', b'devices')


@unittest.skipUnless(sys.platform == 'linux', 'Linux kernel confinement check')
class NativeBlockTests(unittest.TestCase):
    def setUp(self):
        try:
            self.binding = block.SysfsBinding()
        except Unavailable as exc:
            self.skipTest(exc.reason)
        self.clock = Clock()
        self.budget = Budget(self.clock, 0)
        self.root_open = os.open

    def assert_closed(self, fd):
        with self.assertRaises(OSError) as exc:
            os.fstat(fd)
        self.assertEqual(exc.exception.errno, errno.EBADF)

    def fixture_tree(self, directory, route='devices/virtual/block/test0', record=RECORD):
        root = Path(directory)
        (root / 'block').mkdir()
        device = root / route
        device.mkdir(parents=True)
        (device / 'stat').write_bytes(record)
        (root / 'block' / device.name).symlink_to('../' + route)
        return root, device

    def fixture_reader(self, opened, root):
        descriptor = self.root_open(root, os.O_DIRECTORY | os.O_PATH)
        fstat = os.fstat

        def metadata(fd):
            info = fstat(fd)
            if fd == descriptor:
                return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=1)
            return info

        opened.enter_context(patch.object(os, 'open', return_value=descriptor))
        opened.enter_context(patch.object(os, 'fstat', side_effect=metadata))
        opened.enter_context(patch.object(block, 'SysfsBinding', return_value=self.binding))
        opened.enter_context(patch.object(self.binding, 'verify_filesystem'))
        return descriptor

    def test_real_sysfs_root_and_subtree_are_distinguished(self):
        root = self.root_open('/sys', os.O_PATH | os.O_DIRECTORY)
        try:
            self.binding.verify_filesystem(root, self.budget)
            self.assertEqual(os.fstat(root).st_ino, 1)
        finally:
            os.close(root)
        for directory in ('/sys/devices', '/'):
            descriptor = self.root_open(directory, os.O_PATH | os.O_DIRECTORY)
            with patch.object(os, 'open', return_value=descriptor), \
                    patch.object(block, 'SysfsBinding', return_value=self.binding), \
                    patch.object(self.binding, '_openat2') as lookup:
                with self.assertRaisesRegex(Unavailable, '^UNSUPPORTED$'):
                    block.SysfsReader().read('test0', self.budget)
            lookup.assert_not_called()
            self.assert_closed(descriptor)

    def test_source_confinement_and_descriptor_lifecycle(self):
        with TemporaryDirectory() as directory:
            root, _ = self.fixture_tree(directory)
            calls = []
            native = self.binding._openat2

            def track(anchor, name, flags):
                fd = native(anchor, name, flags)
                calls.append((name, fd))
                return fd

            with ExitStack() as opened:
                descriptor = self.fixture_reader(opened, root)
                opened.enter_context(patch.object(self.binding, '_openat2', side_effect=track))
                opened.enter_context(patch.object(subprocess, 'Popen', side_effect=AssertionError))
                opened.enter_context(patch.object(os, 'system', side_effect=AssertionError))
                opened.enter_context(patch.object(socket, 'socket', side_effect=AssertionError))
                opened.enter_context(patch.object(threading.Thread, 'start', side_effect=AssertionError))
                self.assertEqual(block.SysfsReader().read('test0', self.budget), RECORD)
            route = b'devices/virtual/block/test0'
            self.assertEqual([name for name, _ in calls],
                             [b'block/test0', route, b'stat', b'block/test0', route])
            self.assertEqual(TOTAL_LIMIT - self.budget.remaining,
                             2 * len(b'../devices/virtual/block/test0') + len(RECORD))
            for fd in [descriptor, *(fd for _, fd in calls)]:
                self.assert_closed(fd)

    def test_controller_relative_nvme_zero_counters_in_combined_report(self):
        with TemporaryDirectory() as directory:
            root, _ = self.fixture_tree(directory, NVME_ROUTE, ZERO_RECORD)
            with ExitStack() as opened:
                root_fd = self.fixture_reader(opened, root)
                proc = opened.enter_context(patch.object(cli, 'ProcfsReader'))
                proc.return_value.__enter__.return_value = SyntheticReader()
                calls = opened.enter_context(patch.object(self.binding, '_openat2',
                                                         wraps=self.binding._openat2))
                code, out, err = invoke(['--device=nvme0n1', '--group=block', '--group=linux', '--json'])
            self.assertEqual((code, err), (0, ''))
            self.assertNotIn('nvme0n1', out)
            linux_group, group = json.loads(out)['groups']
            self.assertEqual((linux_group['id'], group['id'], group['status']),
                             ('linux', 'block', 'COMPLETE'))
            self.assertEqual(tuple(metric_map(group)), IDS)
            for name, (value, reason) in metric_map(group).items():
                self.assertIsNone(reason)
                self.assertIs(type(value), int if name == 'io_in_flight' else str)
                self.assertEqual(value, 0 if name == 'io_in_flight' else '0')
            self.assertEqual([call.args[1] for call in calls.call_args_list],
                             [b'block/nvme0n1', NVME_ROUTE.encode(), b'stat',
                              b'block/nvme0n1', NVME_ROUTE.encode()])
            self.assert_closed(root_fd)

    def test_partition_class_entry_does_not_make_it_selectable(self):
        with TemporaryDirectory() as directory:
            root, device = self.fixture_tree(directory, NVME_ROUTE)
            partition = device / 'nvme0n1p1'
            partition.mkdir()
            (partition / 'stat').write_bytes(RECORD)
            partition_class = root / 'class' / 'block'
            partition_class.mkdir(parents=True)
            (partition_class / partition.name).symlink_to('../../' + NVME_ROUTE + '/' + partition.name)
            with ExitStack() as opened:
                root_fd = self.fixture_reader(opened, root)
                calls = opened.enter_context(patch.object(self.binding, '_openat2',
                                                         wraps=self.binding._openat2))
                code, out, err = invoke(['--group=block', '--device=nvme0n1p1', '--json'])
            self.assertEqual((code, err), (2, ''))
            group, = json.loads(out)['groups']
            self.assertEqual(tuple(metric_map(group)), IDS)
            self.assertEqual(set(metric_map(group).values()), {(None, 'MISSING')})
            self.assertEqual([call.args[1] for call in calls.call_args_list], [b'block/nvme0n1p1'])
            self.assert_closed(root_fd)

    def test_confinement_rejects_stat_and_route_symlinks(self):
        for where in ('class', 'target', 'magic', 'stat'):
            with self.subTest(where=where), TemporaryDirectory() as directory:
                root, device = self.fixture_tree(directory)
                if where == 'class':
                    (root / 'block').rename(root / 'other')
                    (root / 'block').symlink_to('other')
                elif where == 'target':
                    device.rename(device.with_name('other'))
                    device.symlink_to('other')
                elif where == 'magic':
                    device.rename(device.with_name('other'))
                    device.symlink_to('/proc/self')
                else:
                    (device / 'stat').rename(device / 'secret')
                    (device / 'stat').symlink_to('secret')
                with ExitStack() as opened:
                    descriptor = self.fixture_reader(opened, root)
                    read = opened.enter_context(patch.object(
                        self.binding, 'read', side_effect=AssertionError('Unsafe source reached read')))
                    with self.assertRaisesRegex(Unavailable, '^UNSUPPORTED$'):
                        block.SysfsReader().read('test0', self.budget)
                read.assert_not_called()
                self.assert_closed(descriptor)

    def test_existing_mount_boundary_is_rejected_by_native_resolver(self):
        if os.stat('/').st_dev == os.stat('/sys').st_dev:
            self.skipTest('No distinct sysfs mount at /sys')
        descriptor = self.root_open('/', os.O_PATH | os.O_DIRECTORY)
        try:
            with self.assertRaisesRegex(Unavailable, '^UNSUPPORTED$'):
                self.binding._openat2(descriptor, b'sys', os.O_PATH | os.O_DIRECTORY)
        finally:
            os.close(descriptor)

    def test_single_lookup_rejects_non_symlink_and_mismatched_target(self):
        for target in (None, '../devices/virtual/block/wrong',
                       '../devices/virtual/block/test0/test0p1', '../../devices/block/test0',
                       '../devices/virtual/../block/test0', '../devices//block/test0',
                       '../devices/virtual/block/test0\n'):
            with self.subTest(target=target), TemporaryDirectory() as directory:
                root, _ = self.fixture_tree(directory)
                link = root / 'block' / 'test0'
                link.unlink()
                if target is None:
                    link.mkdir()
                else:
                    link.symlink_to(target)
                with ExitStack() as opened:
                    fd = self.fixture_reader(opened, root)
                    read = opened.enter_context(patch.object(
                        self.binding, 'read', side_effect=AssertionError('Unverified device reached read')))
                    with self.assertRaisesRegex(Unavailable, '^INCONSISTENT_SOURCE$'):
                        block.SysfsReader().read('test0', self.budget)
                read.assert_not_called()
                self.assert_closed(fd)

    def test_replace_link_or_target_discards_all_results(self):
        for replace in ('link', 'device'):
            with self.subTest(replace=replace), TemporaryDirectory() as directory:
                root, device = self.fixture_tree(directory, NVME_ROUTE)
                link = root / 'block' / device.name
                native_read = self.binding.read

                def swap(fd, size):
                    if replace == 'link' and not (root / 'old-link').is_symlink():
                        link.rename(root / 'old-link')
                        link.symlink_to('../' + NVME_ROUTE)
                    if replace == 'device' and not device.with_name('old').is_dir():
                        device.rename(device.with_name('old'))
                        device.mkdir()
                        (device / 'stat').write_bytes(RECORD)
                    return native_read(fd, size)

                with ExitStack() as opened:
                    fd = self.fixture_reader(opened, root)
                    opened.enter_context(patch.object(self.binding, 'read', side_effect=swap))
                    group = block.collect_block(block.SysfsReader(), device.name, self.budget, lambda: NOW)
                self.assertEqual((group['status'], group['observed_at_utc']), ('INCOMPLETE', NOW))
                self.assertEqual(tuple(metric_map(group)), IDS)
                self.assertEqual(set(metric_map(group).values()), {(None, 'INCONSISTENT_SOURCE')})
                self.assert_closed(fd)

    def test_missing_stat_and_missing_device_remain_missing(self):
        with TemporaryDirectory() as directory:
            root, device = self.fixture_tree(directory)
            (device / 'stat').unlink()
            for name in ('test0', 'missing'):
                with ExitStack() as opened:
                    fd = self.fixture_reader(opened, root)
                    group = block.collect_block(block.SysfsReader(), name, self.budget, lambda: NOW)
                self.assertEqual(set(metric_map(group).values()), {(None, 'MISSING')})
                self.assert_closed(fd)

    def test_partial_link_is_charged_and_rejected_without_retry(self):
        with TemporaryDirectory() as directory:
            root, _ = self.fixture_tree(directory)
            self.budget.remaining = 5
            with ExitStack() as opened:
                fd = self.fixture_reader(opened, root)
                native = opened.enter_context(patch.object(self.binding, 'readlinkat',
                                                            wraps=self.binding.readlinkat))
                read = opened.enter_context(patch.object(self.binding, 'read'))
                with self.assertRaisesRegex(Unavailable, '^OVERSIZE$'):
                    block.SysfsReader().read('test0', self.budget)
            native.assert_called_once()
            read.assert_not_called()
            self.assertEqual(self.budget.remaining, 0)
            self.assert_closed(fd)

    def test_exact_stat_caps_are_charged_without_lookahead(self):
        source_limit = 64 * 1024
        link_size = len(b'../devices/virtual/block/test0')
        for remaining, expected_bytes in ((TOTAL_LIMIT, source_limit), (link_size + 4, 4)):
            with self.subTest(remaining=remaining), TemporaryDirectory() as directory:
                root, device = self.fixture_tree(directory)
                (device / 'stat').write_bytes(b'x' * source_limit)
                self.budget.remaining = remaining
                with ExitStack() as opened:
                    fd = self.fixture_reader(opened, root)
                    read = opened.enter_context(patch.object(self.binding, 'read', wraps=self.binding.read))
                    with self.assertRaisesRegex(Unavailable, '^OVERSIZE$'):
                        block.SysfsReader().read('test0', self.budget)
                self.assertEqual(sum(call.args[1] for call in read.call_args_list), expected_bytes)
                self.assertEqual(self.budget.remaining, remaining - link_size - expected_bytes)
                self.assert_closed(fd)

    def test_late_stat_bytes_are_charged_and_rejected_before_revalidation(self):
        with TemporaryDirectory() as directory:
            root, _ = self.fixture_tree(directory)
            native = self.binding.read

            def late(fd, size):
                data = native(fd, size)
                self.clock.now = DEADLINE_NS
                return data

            calls = []
            at = self.binding._openat2

            def track(anchor, name, flags):
                fd = at(anchor, name, flags)
                calls.append((name, fd))
                return fd

            with ExitStack() as opened:
                root_fd = self.fixture_reader(opened, root)
                read = opened.enter_context(patch.object(self.binding, 'read', side_effect=late))
                opened.enter_context(patch.object(self.binding, '_openat2', side_effect=track))
                group = block.collect_block(block.SysfsReader(), 'test0', self.budget, lambda: NOW)
            read.assert_called_once()
            self.assertEqual([name for name, _ in calls],
                             [b'block/test0', b'devices/virtual/block/test0', b'stat'])
            self.assertEqual(TOTAL_LIMIT - self.budget.remaining,
                             len(b'../devices/virtual/block/test0') + len(RECORD))
            self.assertEqual(set(metric_map(group).values()), {(None, 'TIMEOUT')})
            for fd in [root_fd, *(fd for _, fd in calls)]:
                self.assert_closed(fd)

    def test_readlinkat_native_abi_and_empty_path(self):
        self.assertEqual(self.binding.readlinkat.argtypes,
                         (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t))
        self.assertIs(self.binding.readlinkat.restype, ctypes.c_ssize_t)
        with TemporaryDirectory() as directory:
            root, _ = self.fixture_tree(directory)
            fd = self.root_open(root / 'block' / 'test0', os.O_PATH | os.O_NOFOLLOW)
            try:
                self.assertTrue(stat.S_ISLNK(os.fstat(fd).st_mode))
                self.assertEqual(self.binding.read_link(fd, self.budget),
                                 b'../devices/virtual/block/test0')
            finally:
                os.close(fd)
