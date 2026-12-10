"""Constrained, passive collection of one whole block device's sysfs statistics."""

from contextlib import ExitStack
import ctypes
import errno
import os
import re
import stat

from nodance_diagnostics_linux import (
    NativeBinding, SAFE_INTEGER, StatFS, Unavailable, observation, read_bounded,
    source_error, wide,
)


SYSFS_MAGIC = 0x62656572
KERNFS_ROOT_INO = 1
LINK_LIMIT = 1024
LINK_COMPONENTS = 32
METRICS = (
    ('reads_completed', 'operations'),
    ('reads_merged', 'operations'),
    ('sectors_read', '512-byte sectors'),
    ('read_time_ms', 'milliseconds'),
    ('writes_completed', 'operations'),
    ('writes_merged', 'operations'),
    ('sectors_written', '512-byte sectors'),
    ('write_time_ms', 'milliseconds'),
    ('io_in_flight', 'operations'),
    ('io_time_ms', 'milliseconds'),
    ('weighted_io_time_ms', 'milliseconds'),
)
UNITS = dict(METRICS)


def valid_device_name(name):
    return re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}', name) is not None


def target_path(link, name):
    """Recognize the kernel's relative link from /sys/block into /sys/devices."""
    parts = link.split(b'/')
    # The kernel's /sys/block entry establishes whole-device scope; the
    # target's parent is driver-dependent (for example, an NVMe controller).
    if (len(link) >= LINK_LIMIT or not 3 <= len(parts) <= LINK_COMPONENTS
            or parts[:2] != [b'..', b'devices'] or parts[-1] != name
            or any(part in (b'', b'.', b'..') or not re.fullmatch(rb'[!-~]+', part)
                   for part in parts[2:])):
        raise Unavailable('INCONSISTENT_SOURCE')
    return b'/'.join(parts[1:])


class SysfsBinding(NativeBinding):
    def __init__(self):
        super().__init__()
        try:
            self.readlinkat = self.libc.readlinkat
        except AttributeError:
            raise Unavailable('UNSUPPORTED') from None
        self.readlinkat.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t)
        self.readlinkat.restype = ctypes.c_ssize_t

    def verify_filesystem(self, descriptor, budget):
        budget.check_time()
        info = StatFS()
        if self.fstatfs(descriptor, ctypes.byref(info)) == -1 or info.f_type != SYSFS_MAGIC:
            raise Unavailable('UNSUPPORTED')

    def read_link(self, descriptor, budget):
        budget.check_source()
        size = min(LINK_LIMIT, budget.remaining)
        buffer = ctypes.create_string_buffer(size)
        count = self.readlinkat(descriptor, b'', buffer, size)
        if count == -1:
            error = ctypes.get_errno()
            if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                raise Unavailable('UNSUPPORTED')
            raise OSError(error, 'Cannot inspect block class link')
        budget.remaining -= count
        budget.check_time()
        if count == size:
            raise Unavailable('OVERSIZE')
        return buffer[:count]


def descriptor_info(descriptor, budget):
    budget.check_time()
    info = os.fstat(descriptor)
    budget.check_time()
    return info


class SysfsReader:
    def read(self, name, budget):
        if not valid_device_name(name):
            raise Unavailable('UNSUPPORTED')
        budget.check_source()
        binding = SysfsBinding()
        budget.check_source()
        if not hasattr(os, 'O_PATH'):
            raise Unavailable('UNSUPPORTED')
        with ExitStack() as opened:
            directory = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
            try:
                root = os.open('/sys', directory | os.O_NOFOLLOW)
            except OSError as exc:
                if exc.errno in (errno.ENOTDIR, errno.ELOOP):
                    raise Unavailable('UNSUPPORTED') from None
                raise
            opened.callback(os.close, root)
            binding.verify_filesystem(root, budget)
            root_info = descriptor_info(root, budget)
            # Kernfs allocates inode 1 to the root and reserves live IDs in its IDR.
            if not stat.S_ISDIR(root_info.st_mode) or root_info.st_ino != KERNFS_ROOT_INO:
                raise Unavailable('UNSUPPORTED')

            name = name.encode('ascii')
            device, identity = self._target(binding, opened, root, root_info.st_dev, name, budget)
            failure = None
            try:
                data = self._stat(binding, opened, device, root_info.st_dev, budget)
            except (OSError, Unavailable) as exc:
                # An exhausted size or time budget already rules out the observation.
                if isinstance(exc, Unavailable) and exc.reason in ('OVERSIZE', 'TIMEOUT'):
                    raise
                failure = exc

            try:
                _, current = self._target(binding, opened, root, root_info.st_dev, name, budget)
            except (OSError, Unavailable):
                budget.check_time()
                raise Unavailable('INCONSISTENT_SOURCE') from None
            if current != identity:
                raise Unavailable('INCONSISTENT_SOURCE')
            if failure is not None:
                raise failure
            return data

    def _target(self, binding, opened, root, filesystem, name, budget):
        budget.check_source()
        # This is the sole final-component link exception. The kernel never follows it.
        link = binding._openat2(root, b'block/' + name,
                                os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        opened.callback(os.close, link)
        link_info = descriptor_info(link, budget)
        if not stat.S_ISLNK(link_info.st_mode) or link_info.st_dev != filesystem:
            raise Unavailable('INCONSISTENT_SOURCE')
        route = target_path(binding.read_link(link, budget), name)
        budget.check_source()
        try:
            device = binding._openat2(root, route, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENODEV, errno.ENOTDIR):
                raise Unavailable('INCONSISTENT_SOURCE') from None
            raise
        opened.callback(os.close, device)
        info = descriptor_info(device, budget)
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != filesystem:
            raise Unavailable('INCONSISTENT_SOURCE')
        return device, (link_info.st_ino, route, info.st_ino)

    def _stat(self, binding, opened, device, filesystem, budget):
        budget.check_source()
        descriptor = binding._openat2(device, b'stat',
                                      os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        opened.callback(os.close, descriptor)
        binding.verify_filesystem(descriptor, budget)
        info = descriptor_info(descriptor, budget)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != filesystem:
            raise Unavailable('UNSUPPORTED')
        return read_bounded(descriptor, budget, binding.read)


def gauge(token):
    if len(token) > 16:
        raise Unavailable('OVERSIZE')
    if not re.fullmatch(rb'0|[1-9][0-9]*', token) or int(token) > SAFE_INTEGER:
        raise Unavailable('MALFORMED_SOURCE')
    return int(token)


def parse_stat(data):
    if data.count(b'\n') != 1 or not data.endswith(b'\n'):
        raise Unavailable('MALFORMED_SOURCE')
    tokens = re.findall(rb'[^ \t]+', data[:-1])
    if len(tokens) == 4:
        for token in tokens:
            wide(token)
        raise Unavailable('UNSUPPORTED')
    if len(tokens) not in (11, 15) and not 17 <= len(tokens) <= 32:
        raise Unavailable('MALFORMED_SOURCE')
    for token in tokens[len(METRICS):]:
        wide(token)
    return [observation(gauge if i == 8 else wide, token)
            for i, token in enumerate(tokens[:len(METRICS)])]


def collect_block(reader, name, budget, timestamp):
    observed = None
    try:
        budget.check_time()
        attempted_at = timestamp()
        budget.check_time()
        observed = attempted_at
        data = reader.read(name, budget)
        budget.check_time()
        values = parse_stat(data)
        budget.check_time()
    except (OSError, Unavailable) as exc:
        reason = exc.reason if isinstance(exc, Unavailable) else source_error(exc)
        try:
            budget.check_time()
        except Unavailable as timeout:
            reason = timeout.reason
        values = [(None, reason)] * len(METRICS)
    return {
        'id': 'block',
        'scope': 'visible_block_device',
        'observed_at_utc': observed,
        'status': 'COMPLETE' if all(value is not None for value, _ in values) else 'INCOMPLETE',
        'metrics': [{'id': metric, 'value': value, 'reason': reason}
                    for (metric, _), (value, reason) in zip(METRICS, values)],
    }
