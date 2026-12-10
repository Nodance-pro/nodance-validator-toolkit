#!/usr/bin/env python3
"""Exercise the standalone diagnostics CLI on a disposable Linux runner."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import subprocess
import sys
from time import monotonic


CLI = Path(__file__).resolve().parents[2] / 'nodance_diagnostics.py'
OUTPUT_LIMIT = 16 * 1024
COMMAND_TIMEOUT = 15
REAP_TIMEOUT = 1
SAFE_INTEGER = 2 ** 53 - 1
WIDE_INTEGER = 2 ** 64 - 1
KERNEL_RELEASE = r'[A-Za-z0-9._+~-]{1,64}'
MISSING_DEVICE = 'nodance-acceptance-absent'
LINUX_REQUIRED = (
    'uptime_cs', 'kernel_release', 'load_avg_1m_x100', 'load_avg_5m_x100',
    'load_avg_15m_x100', 'swap_total_kib', 'swap_free_kib',
)
PSI = tuple('psi_{}_{}_{}'.format(resource, state, suffix)
            for resource in ('cpu', 'memory', 'io') for state in ('some', 'full')
            for suffix in ('avg10_pct_x100', 'avg60_pct_x100', 'avg300_pct_x100', 'total_us'))
BLOCK = (
    'reads_completed', 'reads_merged', 'sectors_read', 'read_time_ms',
    'writes_completed', 'writes_merged', 'sectors_written', 'write_time_ms',
    'io_in_flight', 'io_time_ms', 'weighted_io_time_ms',
)
MANIFESTS = {'linux': LINUX_REQUIRED + PSI, 'block': BLOCK}
SCOPES = {'linux': 'local_kernel_view', 'block': 'visible_block_device'}
UNAVAILABLE_PSI = ('UNSUPPORTED', 'PERMISSION_DENIED')


def require(condition):
    if not condition:
        raise ValueError


def object_pairs(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def utc(value):
    require(re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z', value))
    datetime.fromisoformat(value[:-1] + '+00:00')


def verify_value(metric, value):
    if metric == 'kernel_release':
        require(type(value) is str and re.fullmatch(KERNEL_RELEASE, value))
    elif ((metric in BLOCK and metric != 'io_in_flight')
          or metric.endswith('_kib') or metric.endswith('_total_us')):
        require(type(value) is str and re.fullmatch(r'0|[1-9][0-9]{0,19}', value)
                and int(value) <= WIDE_INTEGER)
    else:
        bound = 10_000 if metric in PSI else SAFE_INTEGER
        require(type(value) is int and 0 <= value <= bound)


def verify_observation(metric, value, reason, absent):
    if absent:
        require(value is None and reason == 'MISSING')
    elif metric.startswith('psi_cpu_full_'):
        require(value is None and reason == 'UNSUPPORTED')
    elif metric in PSI and value is None:
        require(reason in UNAVAILABLE_PSI)
    else:
        require(reason is None)
        verify_value(metric, value)


def text_observation(metric, payload):
    unavailable = re.fullmatch(r'unavailable \(([A-Z_]+)\)', payload)
    if unavailable:
        return None, unavailable[1]
    value, _, unit = payload.partition(' ')
    if metric == 'kernel_release':
        require(not unit and value == payload)
    elif metric.endswith(('_kib', '_total_us')) or (metric in BLOCK and metric != 'io_in_flight'):
        units = {'kib': 'KiB', 'us': 'microseconds', 'ms': 'milliseconds'}
        expected = '512-byte sectors' if metric.startswith('sectors_') else units.get(
            metric.rsplit('_', 1)[-1], 'operations')
        require(unit == expected)
    else:
        units = {'uptime_cs': 'centiseconds', 'io_in_flight': 'operations'}
        expected = units.get(metric, 'hundredths of a percentage point' if metric in PSI
                             else 'hundredths of a task')
        require(unit == expected and re.fullmatch(r'0|[1-9][0-9]{0,15}', value))
        value = int(value)
    return value, None


def device():
    devices = {}
    with os.scandir('/sys/block') as entries:
        for entry in entries:
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}', entry.name) and entry.is_symlink():
                devices[entry.name] = entry.path
    require(devices and MISSING_DEVICE not in devices)
    nvme = sorted(name for name in devices if re.fullmatch(r'nvme[0-9]+(?:c[0-9]+)?n[0-9]+', name))
    selected = nvme[0] if nvme else 'loop0' if 'loop0' in devices else min(devices)
    parts = os.readlink(devices[selected]).split('/')
    require(3 <= len(parts) <= 32 and parts[:2] == ['..', 'devices']
            and parts[-1] == selected and all(p not in ('', '.', '..') for p in parts[2:]))
    layout = 'block-parent' if parts[-2] == 'block' else 'direct-parent'
    return selected, bool(nvme), layout


def run_cli(args, code, selectors):
    deadline = monotonic() + COMMAND_TIMEOUT
    process = subprocess.Popen([sys.executable, '-B', str(CLI), *args], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env={'PATH': os.defpath, 'LC_ALL': 'C'})
    output = bytearray()
    try:
        with process.stdout, process.stderr, DefaultSelector() as selector:
            selector.register(process.stdout, EVENT_READ)
            selector.register(process.stderr, EVENT_READ)
            while selector.get_map():
                ready = selector.select(max(0, deadline - monotonic()))
                require(ready and monotonic() < deadline)
                for key, _ in ready:
                    size = 1 if key.fileobj is process.stderr else min(4096, OUTPUT_LIMIT + 1 - len(output))
                    chunk = os.read(key.fd, size)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        require(key.fileobj is process.stdout)
                        output.extend(chunk)
                        require(len(output) <= OUTPUT_LIMIT)
            require(process.wait(timeout=max(0, deadline - monotonic())) == code
                    and monotonic() < deadline)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=REAP_TIMEOUT)
    require(output and output.endswith(b'\n'))
    text = output.decode('utf-8')
    require(all(selector not in text for selector in selectors))
    return text


def check_report(args, groups, selectors, *, missing=False):
    code, status = (2, 'INCOMPLETE') if missing else (0, 'COMPLETE')
    raw = run_cli([*args, '--json'], code, selectors)
    result = json.loads(raw, object_pairs_hook=object_pairs)
    require(tuple(result) == ('format', 'diagnostics_schema_version', 'observed_at_utc',
                              'duration_ms', 'status', 'groups'))
    require(result['format'] == 'nodance-diagnostics'
            and type(result['diagnostics_schema_version']) is int
            and result['diagnostics_schema_version'] == 1 and result['status'] == status)
    utc(result['observed_at_utc'])
    require(type(result['duration_ms']) is int and 0 <= result['duration_ms'] <= SAFE_INTEGER)
    require(tuple(g['id'] for g in result['groups']) == groups)
    measured = 0
    for group in result['groups']:
        kind = group['id']
        absent = missing and kind == 'block'
        require(tuple(group) == ('id', 'scope', 'observed_at_utc', 'status', 'metrics'))
        require(group['scope'] == SCOPES[kind] and group['status'] == ('INCOMPLETE' if absent else 'COMPLETE'))
        utc(group['observed_at_utc'])
        require(tuple(row['id'] for row in group['metrics']) == MANIFESTS[kind])
        for row in group['metrics']:
            require(tuple(row) == ('id', 'value', 'reason'))
            metric, value, reason = row.values()
            verify_observation(metric, value, reason, absent)
            measured += metric in PSI and value is not None

    rendered = run_cli(args, code, selectors).splitlines()
    require(rendered[0] == 'Nodance passive Linux diagnostics' and rendered[-1] == 'Result: ' + status)
    header = re.fullmatch(r'Observed at (\S+) \((0|[1-9][0-9]{0,15}) ms\)', rendered[1])
    require(header and int(header[2]) <= SAFE_INTEGER)
    utc(header[1])
    lines = iter(rendered[2:-1])
    for kind in groups:
        require(next(lines, None) == '{} ({})'.format(kind, SCOPES[kind]))
        for metric in MANIFESTS[kind]:
            label, _, payload = next(lines, '').partition(': ')
            require(label == '  ' + metric and payload)
            value, reason = text_observation(metric, payload)
            verify_observation(metric, value, reason, missing and kind == 'block')
    require(next(lines, None) is None)
    return measured


def main():
    phase = 'kernel and device discovery'
    try:
        kernel = os.uname()
        require(kernel.machine in ('x86_64', 'aarch64') and re.fullmatch(KERNEL_RELEASE, kernel.release))
        selected, nvme, layout = device()
        selectors = (selected, MISSING_DEVICE)
        linux = ['--group', 'linux']
        block = ['--group', 'block', '--device', selected]
        phase = 'Linux-only reports'
        psi = check_report(linux, ('linux',), selectors)
        phase = 'block-only reports'
        check_report(block, ('block',), selectors)
        phase = 'combined reports'
        check_report(block + linux, ('linux', 'block'), selectors)
        phase = 'missing-device reports'
        check_report(linux + ['--group', 'block', '--device', MISSING_DEVICE],
                     ('linux', 'block'), selectors, missing=True)
    except (ValueError, OSError, TypeError, KeyError, AttributeError, IndexError, subprocess.SubprocessError):
        print('Diagnostics acceptance failed during {}.'.format(phase), file=sys.stderr)
        return 1
    build = re.match(r'^#[0-9]+(?:[.~][0-9]+)*(?:-Ubuntu)?(?= |$)', kernel.version)
    python = '.'.join(map(str, sys.version_info[:3]))
    print('Diagnostics acceptance passed on {} kernel {} (build {}). Python {}. PSI metrics observed: {}/20. '
          'Native NVMe: {}. Block target layout: {}.'.format(
              kernel.machine, kernel.release, build[0] if build else 'unavailable', python,
              psi, 'exercised' if nvme else 'unavailable', layout))
    return 0


if __name__ == '__main__':
    sys.exit(main())
