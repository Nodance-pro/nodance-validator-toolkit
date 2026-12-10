#!/usr/bin/env python3
"""Standalone passive Linux diagnostics with a separate report format."""

import sys

if __name__ == '__main__':
    # Running directly from a checkout must not leave a local bytecode cache.
    sys.dont_write_bytecode = True

from datetime import datetime, timezone
import json
import os
import time

from nodance_diagnostics_linux import Budget, ProcfsReader, SAFE_INTEGER, collect_linux
from nodance_diagnostics_block import SysfsReader, UNITS as BLOCK_UNITS, collect_block, valid_device_name


OUTPUT_LIMIT = 16 * 1024
USAGE = ('usage: nodance_diagnostics.py --group linux [--json]\n'
         '       nodance_diagnostics.py [--group linux] --group block --device NAME [--json]\n')
HELP = USAGE + '\nCollect passive Linux diagnostics. Use --json for Diagnostics Report v1.\n'


def parse_args(argv):
    """Validate the entire argument list without echoing user input."""
    groups = set()
    device = None
    json_output = False
    args = iter(argv)
    for arg in args:
        if arg == '--json' and not json_output:
            json_output = True
        elif arg == '--group' or arg.startswith('--group='):
            group = next(args, '') if arg == '--group' else arg.split('=', 1)[1]
            if group not in ('linux', 'block') or group in groups:
                raise ValueError
            groups.add(group)
        elif device is None and (arg == '--device' or arg.startswith('--device=')):
            device = next(args, '') if arg == '--device' else arg.split('=', 1)[1]
            if not valid_device_name(device):
                raise ValueError
        else:
            raise ValueError
    if not groups or ('block' in groups) != (device is not None):
        raise ValueError
    return 'linux' in groups, device, json_output


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def collect_report(include_linux, device):
    started = time.monotonic_ns()
    observed = timestamp()
    budget = Budget(time.monotonic_ns, started)
    groups = []
    if include_linux:
        with ProcfsReader() as reader:
            groups.append(collect_linux(reader, budget, timestamp))
    if device is not None:
        groups.append(collect_block(SysfsReader(), device, budget, timestamp))
    duration = (budget.clock() - started) // 1_000_000
    if not 0 <= duration <= SAFE_INTEGER:
        raise ValueError
    return {
        'format': 'nodance-diagnostics',
        'diagnostics_schema_version': 1,
        'observed_at_utc': observed,
        'duration_ms': duration,
        'status': 'COMPLETE' if all(group['status'] == 'COMPLETE' for group in groups) else 'INCOMPLETE',
        'groups': groups,
    }


def unit(metric):
    if metric in BLOCK_UNITS:
        return BLOCK_UNITS[metric]
    if metric == 'uptime_cs':
        return 'centiseconds'
    if metric.startswith('load_avg_'):
        return 'hundredths of a task'
    if metric.endswith('_kib'):
        return 'KiB'
    if metric.endswith('_pct_x100'):
        return 'hundredths of a percentage point'
    if metric.endswith('_total_us'):
        return 'microseconds'
    return ''


def render_report(report, json_output):
    if json_output:
        return json.dumps(report, indent=2, allow_nan=False) + '\n'

    lines = ['Nodance passive Linux diagnostics', 'Observed at {} ({} ms)'.format(
        report['observed_at_utc'], report['duration_ms'])]
    for group in report['groups']:
        lines.append('{} ({})'.format(group['id'], group['scope']))
        for metric in group['metrics']:
            # Unavailable units are still described by the metric's contract.
            item = metric['id']
            if metric['reason'] is not None:
                lines.append('  {}: unavailable ({})'.format(item, metric['reason']))
            else:
                value = '{} {}'.format(metric['value'], unit(item)).rstrip()
                lines.append('  {}: {}'.format(item, value))
    lines.append('Result: ' + report['status'])
    return '\n'.join(lines) + '\n'


def write_output(stream, text):
    payload = text.encode('utf-8')
    if len(payload) > OUTPUT_LIMIT:
        raise ValueError
    if stream is sys.__stdout__ or stream is sys.__stderr__:
        # Bypass text encoding overrides and leave no failed buffered flush at exit.
        remaining = memoryview(payload)
        while remaining:
            written = os.write(stream.fileno(), remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
    else:
        stream.write(text)
        stream.flush()


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        if args in (['--help'], ['-h']):
            write_output(sys.stdout, HELP)
            return 0
        try:
            include_linux, device, json_output = parse_args(args)
        except ValueError:
            write_output(sys.stderr, USAGE + 'error: invalid diagnostics arguments\n')
            return 2
        if sys.platform != 'linux':
            write_output(sys.stderr, 'error: Linux is required for diagnostics\n')
            return 2
        report = collect_report(include_linux, device)
        write_output(sys.stdout, render_report(report, json_output))
        return 0 if report['status'] == 'COMPLETE' else 2
    except Exception:
        try:
            write_output(sys.stderr, 'error: diagnostics report could not be produced\n')
        except Exception:
            pass
        return 1


if __name__ == '__main__':
    sys.exit(main())
