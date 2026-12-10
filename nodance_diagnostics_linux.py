"""Fixed-source, passive Linux observations for Diagnostics Report v1."""

import ctypes
import errno
import os
import re
import stat
from typing import Callable, NamedTuple


SOURCE_LIMIT = 64 * 1024
TOTAL_LIMIT = 256 * 1024
DEADLINE_NS = 5_000_000_000
SAFE_INTEGER = 2 ** 53 - 1
WIDE_INTEGER = 2 ** 64 - 1
PROC_SUPER_MAGIC = 0x9FA0
PROC_ROOT_INO = 1  # Linux include/linux/proc_ns.h
# Linux LP64 ABIs supported by the statfs layout and syscall number below.
OPENAT2 = {'x86_64': 437, 'aarch64': 437}
RESOLVE_PROC = 0x08 | 0x01 | 0x04  # BENEATH | NO_XDEV | NO_SYMLINKS


class Unavailable(Exception):
    """A fixed diagnostic reason, safe to include in a report."""

    @property
    def reason(self):
        return self.args[0]


class Budget:
    def __init__(self, clock, started):
        self.clock = clock
        self.deadline = started + DEADLINE_NS
        self.remaining = TOTAL_LIMIT

    def check_time(self):
        if self.clock() >= self.deadline:
            raise Unavailable('TIMEOUT')

    def check_source(self):
        self.check_time()
        if self.remaining == 0:
            raise Unavailable('OVERSIZE')


class OpenHow(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ('flags', 'mode', 'resolve')]


class StatFS(ctypes.Structure):
    _fields_ = [
        ('f_type', ctypes.c_long), ('f_bsize', ctypes.c_long),
        ('f_blocks', ctypes.c_ulong), ('f_bfree', ctypes.c_ulong),
        ('f_bavail', ctypes.c_ulong), ('f_files', ctypes.c_ulong),
        ('f_ffree', ctypes.c_ulong), ('f_fsid', ctypes.c_int * 2),
        ('f_namelen', ctypes.c_long), ('f_frsize', ctypes.c_long),
        ('f_flags', ctypes.c_long), ('f_spare', ctypes.c_long * 4),
    ]


class NativeBinding:
    def __init__(self):
        # Do not guess the layout or syscall number on other Linux ABIs.
        number = OPENAT2.get(os.uname().machine)
        if number is None or ctypes.sizeof(ctypes.c_long) != 8 or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise Unavailable('UNSUPPORTED')
        try:
            libc = self.libc = ctypes.CDLL(None, use_errno=True)
            self.fstatfs = libc.fstatfs
            self.syscall = libc.syscall
            self.read_once = libc.read
        except (AttributeError, OSError):
            raise Unavailable('UNSUPPORTED') from None
        self.fstatfs.argtypes = (ctypes.c_int, ctypes.POINTER(StatFS))
        self.fstatfs.restype = ctypes.c_int
        self.syscall.argtypes = (ctypes.c_long,)
        self.syscall.restype = ctypes.c_long
        self.read_once.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)
        self.read_once.restype = ctypes.c_ssize_t
        self.number = number

    def _openat2(self, root, name, flags):
        how = OpenHow(flags, 0, RESOLVE_PROC)
        descriptor = self.syscall(self.number, ctypes.c_int(root), ctypes.c_char_p(name),
                                  ctypes.byref(how), ctypes.c_size_t(ctypes.sizeof(how)))
        if descriptor == -1:
            error = ctypes.get_errno()
            # A sandbox denial and a path permission denial can share an errno.
            if error in (errno.ENOSYS, errno.EINVAL, errno.E2BIG, errno.ELOOP,
                         errno.EXDEV, errno.EAGAIN, errno.EOPNOTSUPP,
                         errno.EPERM, errno.EACCES):
                raise Unavailable('UNSUPPORTED')
            raise OSError(error, 'Cannot open metric source')
        return descriptor

    def read(self, descriptor, size):
        # libc exposes EINTR directly, without CPython's os.read retry loop.
        buffer = ctypes.create_string_buffer(size)
        count = self.read_once(descriptor, buffer, size)
        if count == -1:
            raise OSError(ctypes.get_errno(), 'Cannot read metric source')
        return buffer[:count]


class ProcfsBinding(NativeBinding):
    def verify_root(self, descriptor, budget):
        info = StatFS()
        if self.fstatfs(descriptor, ctypes.byref(info)) == -1:
            raise Unavailable('UNSUPPORTED')
        if info.f_type != PROC_SUPER_MAGIC:
            raise Unavailable('UNSUPPORTED')
        budget.check_time()
        try:
            identity = os.fstat(descriptor)
        except OSError:
            raise Unavailable('UNSUPPORTED') from None
        # proc_fill_super installs the inode for proc_root as the superblock root.
        if not stat.S_ISDIR(identity.st_mode) or identity.st_ino != PROC_ROOT_INO:
            raise Unavailable('UNSUPPORTED')
        self._verify_marker(descriptor, budget)

    def _verify_marker(self, root, budget):
        budget.check_time()
        # proc_root_init registers "driver" at the procfs superblock root.
        # O_PATH makes this a metadata lookup. NO_SYMLINKS rejects the final link too.
        flags = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
        try:
            marker = self._openat2(root, b'driver', flags)
        except (Unavailable, OSError):
            budget.check_time()
            raise Unavailable('UNSUPPORTED') from None
        try:
            budget.check_time()
        finally:
            os.close(marker)

    def open(self, root, name):
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        return self._openat2(root, name, flags)

def read_bounded(descriptor, budget, read):
    data = bytearray()
    while True:
        budget.check_source()
        size = min(4096, SOURCE_LIMIT - len(data), budget.remaining)
        if size == 0:
            raise Unavailable('OVERSIZE')
        try:
            chunk = read(descriptor, size)
        except InterruptedError:
            budget.check_time()
            raise Unavailable('IO_ERROR') from None
        budget.remaining -= len(chunk)
        budget.check_time()
        if not chunk:
            return bytes(data)
        data.extend(chunk)


class ProcfsReader:
    def __init__(self):
        self.root = None
        self.binding = None
        self.root_error = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.root is not None:
            root = self.root
            self.root = None
            os.close(root)

    def _open_root(self, budget):
        if self.root_error is not None:
            raise Unavailable(self.root_error)
        if self.root is None:
            try:
                self.binding = ProcfsBinding()
                budget.check_time()
                path_flag = getattr(os, 'O_PATH', None)
                if path_flag is None:
                    raise Unavailable('UNSUPPORTED')
                # Pin the root without triggering an unmounted automount point.
                flags = path_flag | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
                root = os.open('/proc', flags)
                try:
                    budget.check_time()
                    self.binding.verify_root(root, budget)
                    budget.check_time()
                except BaseException:
                    os.close(root)
                    raise
                self.root = root
            except Unavailable as exc:
                self.root_error = exc.reason
                raise
            except OSError as exc:
                self.root_error = ('UNSUPPORTED' if exc.errno in (errno.ENOTDIR, errno.ELOOP)
                                   else source_error(exc))
                raise Unavailable(self.root_error) from None

    def read(self, name, budget):
        if name not in PROC_SOURCES:
            raise Unavailable('UNSUPPORTED')
        budget.check_source()
        self._open_root(budget)
        budget.check_source()
        descriptor = self.binding.open(self.root, name)
        try:
            budget.check_time()
            # openat2 confines this descriptor to the already verified procfs mount.
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise Unavailable('UNSUPPORTED')
            return read_bounded(descriptor, budget, self.binding.read)
        finally:
            os.close(descriptor)


def source_error(exc, optional=False):
    if exc.errno in (errno.EACCES, errno.EPERM):
        return 'PERMISSION_DENIED'
    if exc.errno in (errno.ENOENT, errno.ENODEV):
        return 'UNSUPPORTED' if optional else 'MISSING'
    if exc.errno == errno.EOPNOTSUPP:
        return 'UNSUPPORTED'
    return 'IO_ERROR'


def scaled(token, limit, whole_digits):
    if len(token) > whole_digits + 3:
        raise Unavailable('OVERSIZE')
    if not re.fullmatch(rb'(0|[1-9][0-9]*)\.[0-9]{2}', token):
        raise Unavailable('MALFORMED_SOURCE')
    whole, fraction = token.split(b'.')
    value = int(whole) * 100 + int(fraction)
    if value > limit:
        raise Unavailable('MALFORMED_SOURCE')
    return value


def wide(token):
    if len(token) > 20:
        raise Unavailable('OVERSIZE')
    if not re.fullmatch(rb'0|[1-9][0-9]*', token) or int(token) > WIDE_INTEGER:
        raise Unavailable('MALFORMED_SOURCE')
    return token.decode('ascii')


def release(value):
    if not re.fullmatch(r'[A-Za-z0-9._+~-]{1,64}', value):
        raise Unavailable('OVERSIZE' if len(value.encode('utf-8', 'surrogateescape')) > 64
                          else 'MALFORMED_SOURCE')
    return value


def observation(parse, *args):
    try:
        return parse(*args), None
    except Unavailable as exc:
        return None, exc.reason


def parse_hundredths(data, count):
    tokens = data.split(None, count)[:count]
    return [observation(scaled, token, SAFE_INTEGER, 14) for token in tokens] + [
        (None, 'MISSING')] * (count - len(tokens))


def parse_swap_value(payload):
    words = payload.split(None, 2)
    if len(words) != 2 or words[1] != b'kB':
        raise Unavailable('MALFORMED_SOURCE')
    return wide(words[0])


def parse_swap(data):
    fields = {b'SwapTotal': (None, 'MISSING'), b'SwapFree': (None, 'MISSING')}
    seen = set()
    for line in data.splitlines():
        name, sep, payload = line.partition(b':')
        if not sep:
            words = name.split(None, 1)
            name = words[0] if words else b''
        if name not in fields:
            continue
        fields[name] = ((None, 'MALFORMED_SOURCE') if name in seen or not sep
                        else observation(parse_swap_value, payload))
        seen.add(name)
    total, free = fields.values()
    if total[0] is not None and free[0] is not None and int(free[0]) > int(total[0]):
        free = None, 'INCONSISTENT_SOURCE'
    return [total, free]


PSI_KEYS = (b'avg10', b'avg60', b'avg300', b'total')
PSI_SUFFIXES = ('avg10_pct_x100', 'avg60_pct_x100', 'avg300_pct_x100', 'total_us')


def parse_pressure(data, states):
    rows = {}
    for line in data.splitlines():
        fields = line.split()
        if fields and fields[0] in states:
            state = fields[0]
            rows[state] = None if state in rows else fields[1:]

    values = []
    for state in states:
        if state not in rows:
            values.extend([(None, 'MISSING')] * len(PSI_KEYS))
            continue
        if rows[state] is None:
            values.extend([(None, 'MALFORMED_SOURCE')] * len(PSI_KEYS))
            continue
        tokens = {}
        for field in rows[state]:
            key, sep, token = field.partition(b'=')
            if key in PSI_KEYS:
                tokens[key] = None if key in tokens or not sep else token
        for key in PSI_KEYS:
            if key not in tokens:
                values.append((None, 'MISSING'))
            elif tokens[key] is None:
                values.append((None, 'MALFORMED_SOURCE'))
            elif key == b'total':
                values.append(observation(wide, tokens[key]))
            else:
                values.append(observation(scaled, tokens[key], 10_000, 3))
    return values


class Source(NamedTuple):
    name: bytes
    metrics: tuple
    parse: Callable
    optional: bool = False
    fixed_unsupported: tuple = ()


def pressure_ids(resource, states):
    return tuple('psi_{}_{}_{}'.format(resource, state, suffix)
                 for state in states for suffix in PSI_SUFFIXES)


LINUX_SOURCES = (
    Source(b'uptime', ('uptime_cs',), lambda data: parse_hundredths(data, 1)),
    Source(b'uname', ('kernel_release',), lambda value: [observation(release, value)]),
    Source(b'loadavg', ('load_avg_1m_x100', 'load_avg_5m_x100', 'load_avg_15m_x100'),
           lambda data: parse_hundredths(data, 3)),
    Source(b'meminfo', ('swap_total_kib', 'swap_free_kib'), parse_swap),
    Source(b'pressure/cpu', pressure_ids('cpu', ('some',)),
           lambda data: parse_pressure(data, (b'some',)), True, pressure_ids('cpu', ('full',))),
    Source(b'pressure/memory', pressure_ids('memory', ('some', 'full')),
           lambda data: parse_pressure(data, (b'some', b'full')), True),
    Source(b'pressure/io', pressure_ids('io', ('some', 'full')),
           lambda data: parse_pressure(data, (b'some', b'full')), True),
)
PROC_SOURCES = frozenset(source.name for source in LINUX_SOURCES if source.name != b'uname')


def collect_linux(reader, budget, timestamp):
    observed = None
    complete = True
    metrics = []
    for source in LINUX_SOURCES:
        reason = None
        try:
            budget.check_time()
            if observed is None:
                attempted_at = timestamp()
                budget.check_time()
                observed = attempted_at
            data = (os.uname().release if source.name == b'uname'
                    else reader.read(source.name, budget))
            budget.check_time()
            values = source.parse(data)
            budget.check_time()
        except Unavailable as exc:
            reason = exc.reason
        except OSError as exc:
            reason = source_error(exc, optional=source.optional)

        if reason is not None:
            try:
                budget.check_time()
            except Unavailable as exc:
                reason = exc.reason
            values = [(None, reason)] * len(source.metrics)
        if not source.optional and any(value is None for value, _ in values):
            complete = False
        for name, (value, unavailable) in zip(source.metrics, values):
            metrics.append({'id': name, 'value': value, 'reason': unavailable})
        for name in source.fixed_unsupported:
            metrics.append({'id': name, 'value': None, 'reason': 'UNSUPPORTED'})

    return {
        'id': 'linux',
        'scope': 'local_kernel_view',
        'observed_at_utc': observed,
        'status': 'COMPLETE' if complete else 'INCOMPLETE',
        'metrics': metrics,
    }
