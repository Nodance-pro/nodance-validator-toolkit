"""Exercise the public Checker and Comparator CLIs on disposable Linux hosts."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import math
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import transport

ROOT = Path(__file__).resolve().parents[2]
CHECKS = transport.CHECKS
GIB = 2 ** 30
MIB = 2 ** 20
PAYLOAD = 64 * 1024
MOUNT_FLAGS = {'nodev', 'nosuid', 'noexec'}
BUS = ('busctl', '--system', 'get-property', 'org.freedesktop.systemd1',
       '/org/freedesktop/systemd1', 'org.freedesktop.systemd1.Manager', 'Version')
NTP = ('timedatectl', 'show', '--property=NTPSynchronized', '--value')


def run(*args, check=True, env=None):
    return subprocess.run(
        args, check=check, env=env, text=True, capture_output=True, timeout=30
    )


def cli(script, *args, env=None):
    child_env = dict(os.environ if env is None else env)
    for name in ('GH_TOKEN', 'GITHUB_TOKEN'):
        child_env.pop(name, None)
    process = run(sys.executable, '-B', str(ROOT / script), '--json', *args,
                  check=False, env=child_env)
    return process.returncode, json.loads(process.stdout)


def probe_ntp():
    try:
        result = run(*NTP, check=False)
    except FileNotFoundError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def snapshot(directory, name, *options, role='standalone', env=None):
    rc, report = cli('nodance_check.py', '--role', role, '--min-disk-percent', '0',
                     *options, env=env)
    assert type(report['schema_version']) is int and report['schema_version'] == 2
    assert report['role'] == role and report['chain_label'] == 'generic'
    assert report['scope'] == 'local Linux checks only'
    assert isinstance(report['version'], str)
    assert datetime.fromisoformat(report['timestamp_utc']).utcoffset().total_seconds() == 0
    assert tuple(row['check'] for row in report['checks']) == CHECKS
    for row in report['checks']:
        assert set(row) == {'check', 'status', 'detail', 'metrics', 'thresholds'}
        assert isinstance(row['detail'], str) and isinstance(row['thresholds'], dict)
    checks = {row['check']: row for row in report['checks']}
    statuses = {row['status'] for row in checks.values()}
    assert statuses <= {'INFO', 'PASS', 'WARN', 'UNKNOWN', 'SKIP'}
    expected = ((1, 'WARN') if 'WARN' in statuses else
                (2, 'INCOMPLETE') if 'UNKNOWN' in statuses else (0, 'NO_WARNINGS'))
    assert (rc, report['status']) == expected
    path = directory / (name + '.json')
    path.write_text(json.dumps(report), encoding='utf-8')
    return path, checks


def meminfo():
    values = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, _, content = line.partition(':')
        if key in ('MemTotal', 'MemAvailable'):
            value, unit = content.split()
            assert unit == 'kB'
            values[key] = int(value) * 1024
    return [values['MemTotal'], values['MemAvailable']]


def check_ntp(readings, *, live=False):
    before, after, state, status = readings
    assert state is None or type(state) is bool
    observed = {True: 'yes', False: 'no', None: None}[state]
    assert observed in (before, after), 'Checker disagrees with timedatectl'
    assert status == {True: 'PASS', False: 'WARN', None: 'UNKNOWN'}[state]
    if live:
        assert observed in ('yes', 'no'), 'Live NTP state is required'


def live_snapshot(directory, name, *options, role='standalone'):
    before = probe_ntp()
    memory_before = meminfo()
    path, checks = snapshot(directory, name, *options, role=role)
    memory_after = meminfo()
    after = probe_ntp()
    ntp = checks['time_sync']
    readings = [before, after, ntp['metrics']['ntp_synchronized'], ntp['status']]
    check_ntp(readings)
    print(f'Observed NTP {name}: {ntp["status"]}', flush=True)
    return path, checks, readings, [memory_before, memory_after]


def json_equal(actual, expected):
    """Compare JSON values without treating booleans as numbers."""
    if type(expected) in (int, float):
        return type(actual) in (int, float) and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            json_equal(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            json_equal(item, reference) for item, reference in zip(actual, expected)
        )
    return actual == expected


def check_metric_evidence(sample, *, stable_disk):
    cpu, memory, disk = sample['checks']
    assert [row['status'] for row in (cpu, memory, disk)] == ['INFO', 'INFO', 'PASS']
    logical_cpus = cpu['metrics']['logical_cpus']
    assert type(logical_cpus) is int and json_equal(sample['logical_cpus'], logical_cpus)
    assert logical_cpus > 0

    total, available = (memory['metrics'][key] for key in ('total_gib', 'available_gib'))
    (before_total, before_avail), (after_total, after_avail) = sample['memory_bytes']
    assert all(type(value) is int for value in (before_total, before_avail, after_total, after_avail))
    assert json_equal(total, before_total / GIB) and total == after_total / GIB
    assert type(available) in (int, float)
    assert 0 < available <= total
    # Short-lived processes and background work can reclaim or allocate pages in
    # either direction. Bracket the subprocess with two samples plus 16 MiB jitter.
    low, high = sorted((before_avail, after_avail))
    assert low - 16 * MIB <= available * GIB <= high + 16 * MIB, 'MemAvailable mismatch'

    metrics = disk['metrics']
    total_bytes, free_bytes = sample['filesystem_bytes']
    assert type(total_bytes) is int and type(free_bytes) is int
    assert json_equal(metrics['total_gib'], total_bytes / GIB) and total_bytes > 0
    assert all(type(metrics[key]) in (int, float) for key in ('free_gib', 'free_percent'))
    assert 0 <= metrics['free_gib'] <= metrics['total_gib']
    assert math.isclose(metrics['free_percent'], metrics['free_gib'] / metrics['total_gib'] * 100,
                        abs_tol=1e-10)
    if stable_disk:
        assert total_bytes == 16 * MIB
        assert metrics['free_gib'] == free_bytes / GIB, 'statvfs free bytes mismatch'


def check_metrics(checks, path, memory, *, stable_disk=False):
    stats = os.statvfs(path)
    sample = {
        'checks': [checks[name] for name in ('cpu', 'memory', 'disk')],
        'logical_cpus': os.sysconf('SC_NPROCESSORS_ONLN'),
        'memory_bytes': memory,
        'filesystem_bytes': [stats.f_blocks * stats.f_frsize, stats.f_bavail * stats.f_frsize],
    }
    check_metric_evidence(sample, stable_disk=stable_disk)
    return sample


def comparison_policy(mode, *, common_cpu=None, expect_service=False):
    return {
        'mode': mode, 'threshold_policy': 'reported' if common_cpu is None else 'common',
        'common_minimums': {} if common_cpu is None else {'min_logical_cpus': common_cpu},
        'expected_service': dict.fromkeys(('left', 'right'), 'active' if expect_service else None),
        'max_age_seconds': 86400 if mode == 'primary-backup' else None,
        'max_gap_seconds': 3600 if mode == 'primary-backup' else None,
        'future_tolerance_seconds': 300,
    }


def input_metadata(snapshot):
    return {key: snapshot[key] for key in ('schema_version', 'timestamp_utc', 'role',
                                          'chain_label', 'status')}


def compare(mode, left, right, expected, *, diagnostic=None, common_cpu=None,
            expect_service=False, freshness_only=False):
    options = []
    if common_cpu is not None:
        options.extend(('--threshold-policy', 'common', '--min-cpu', str(common_cpu)))
    if expect_service:
        options.extend(('--expect-left-service', 'active', '--expect-right-service', 'active'))
    rc, report = cli('nodance_compare.py', '--mode', mode, str(left), str(right), *options)
    assert set(report) == {'comparison_schema_version', 'mode', 'status', 'exit_code',
                           'inputs', 'policy', 'checks', 'diagnostics'}
    assert type(report['comparison_schema_version']) is int
    assert report['comparison_schema_version'] == 1 and report['mode'] == mode
    policy = comparison_policy(mode, common_cpu=common_cpu, expect_service=expect_service)
    assert json_equal(report['policy'], policy), 'Unexpected effective comparator policy'
    assert type(report['exit_code']) is int and rc == report['exit_code'] == expected, (mode, rc, expected, report['diagnostics'])
    assert report['status'] == ('NO_WARNINGS', 'WARN', 'INCOMPLETE', 'INPUT_ERROR')[rc]
    codes = {item['code'] for item in report['diagnostics']}
    if diagnostic:
        assert diagnostic in codes
    if freshness_only:
        assert codes == {diagnostic}
    if rc == 3 or freshness_only:
        assert report['checks'] == []
    else:
        assert tuple(row['check'] for row in report['checks']) == CHECKS
        for side, path in (('left', left), ('right', right)):
            source = json.loads(path.read_text(encoding='utf-8'))
            assert json_equal(report['inputs'][side], input_metadata(source))
            for output, original in zip(report['checks'], source['checks']):
                assert output['source_status'][side] == original['status']
                reported = original['thresholds']
                applied = reported if common_cpu is None else {
                    key: policy['common_minimums'].get(key) for key in reported
                }
                assert json_equal(output['reported_thresholds'][side], reported)
                assert json_equal(output['applied_thresholds'][side], applied), 'Incorrect applied thresholds'
                for metric, value in original['metrics'].items():
                    assert json_equal(output['metrics'][metric][side], value)
        for index, key, unit in ((0, 'logical_cpus', 'count'), (1, 'total_gib', 'GiB'),
                                 (2, 'free_percent', 'percentage_points')):
            metric = report['checks'][index]['metrics'][key]
            assert metric['delta_unit'] == unit
            if metric['left'] is not None and metric['right'] is not None:
                assert type(metric['absolute_delta']) in (int, float)
                assert math.isclose(metric['absolute_delta'], metric['right'] - metric['left'],
                                    abs_tol=1e-9)
    print(f'Comparator {mode}: {report["status"]} (exit {rc})', flush=True)
    return {'mode': report['mode'], 'policy': report['policy'], 'inputs': report['inputs'],
            'exit_code': rc, 'status': report['status'], 'diagnostics': sorted(codes),
            'applied_thresholds': {row['check']: row['applied_thresholds']
                                   for row in report['checks']}}


def expected_time(left, right, *, both=False):
    states = [json.loads(path.read_text(encoding='utf-8'))['checks'][3]['status']
              for path in (left, right)]
    if 'WARN' in (states if both else states[1:]):
        return 1
    return 2 if 'UNKNOWN' in states else 0


def temporal(directory, before, after):
    results = {mode: compare(mode, before, after, expected_time(before, after))
               for mode in ('before-after', 'over-time')}
    results['timestamp-order'] = compare('over-time', after, before, 3,
                                         diagnostic='TIMESTAMP_ORDER')

    missing, checks, ntp, _ = live_snapshot(directory, 'missing-disk', '--disk-path',
                                           str(directory / 'absent'))
    assert checks['disk']['status'] == 'UNKNOWN'
    assert checks['disk']['metrics'] == dict.fromkeys(('total_gib', 'free_gib', 'free_percent'))
    expected = 1 if checks['time_sync']['status'] == 'WARN' else 2
    results['missing-disk'] = compare('before-after', before, missing, expected,
                                      diagnostic='NULL_METRIC')
    cpu = checks['cpu']['metrics']['logical_cpus']
    results['common-threshold'] = compare('before-after', before, after, 1, common_cpu=cpu + 1,
                                           diagnostic='BELOW_MIN_LOGICAL_CPUS')
    sources = {label: input_metadata(transport.read(path))
               for label, path in (('before', before), ('after', after), ('missing', missing))}
    return {'results': results, 'sources': sources, 'missing_disk': checks['disk'], 'ntp': ntp}


def freshness(directory, source):
    print('CONTROLLED artifact timestamps: stale, future, excessive gap', flush=True)
    report = transport.read(source)
    now = datetime.now(timezone.utc)
    cases = (
        ('SNAPSHOT_TOO_OLD', now - timedelta(days=2), now - timedelta(days=2)),
        ('SNAPSHOT_IN_FUTURE', now, now + timedelta(minutes=10)),
        ('SNAPSHOT_GAP_TOO_LARGE', now, now - timedelta(hours=2)),
    )
    results = {}
    for code, left_time, right_time in cases:
        paths = []
        for role, at in (('primary', left_time), ('backup', right_time)):
            path = directory / (role + '-freshness.json')
            path.write_text(json.dumps(dict(report, role=role, timestamp_utc=at.isoformat())),
                            encoding='utf-8')
            paths.append(path)
        results[code] = compare('primary-backup', *paths, 2, diagnostic=code, freshness_only=True)
    return results


def unavailable(directory, service, *, env=None):
    returncodes = []
    for command in (('systemctl', 'show', '--property=LoadState,ActiveState', '--', service),
                    NTP):
        try:
            rc = run(*command, check=False, env=env).returncode
            assert rc != 0
            returncodes.append(rc)
        except FileNotFoundError:
            assert env is not None
            returncodes.append(None)
    _, checks = snapshot(directory, 'unavailable', '--service', service, env=env)
    assert checks['service']['status'] == checks['time_sync']['status'] == 'UNKNOWN'
    assert checks['service']['metrics'] == {
        'configured': True, 'load_state': None, 'active_state': None
    }
    assert checks['time_sync']['metrics'] == {'ntp_synchronized': None}
    return {'references': returncodes, 'service': checks['service'], 'ntp': checks['time_sync']}


def portable(directory):
    before, checks, _, memory = live_snapshot(directory, 'before')
    check_metrics(checks, directory, memory)
    time.sleep(0.1)
    after, _, _, _ = live_snapshot(directory, 'after')
    temporal(directory, before, after)
    freshness(directory, before)
    unavailable(directory, 'nodance-integration.service', env=dict(os.environ, PATH=str(directory)))
    print('SIMULATED command absence: systemd and NTP UNKNOWN', flush=True)


def privileged(*args):
    try:
        run('sudo', '-n', *args)
    except subprocess.SubprocessError as error:
        raise RuntimeError(f'Privileged operation {args[0]} failed: {error}') from error


def mount_at(path):
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        mount, filesystem = line.split(' - ', 1)
        fields = mount.split()
        name = re.sub(r'\\([0-7]{3})', lambda match: chr(int(match.group(1), 8)), fields[4])
        if name == str(path):
            return {'type': filesystem.split()[0], 'flags': sorted(fields[5].split(','))}
    return None


def verify_mount(mount):
    assert mount and mount['type'] == 'tmpfs' and MOUNT_FLAGS <= set(mount['flags']), (
        'Missing tmpfs or required mount flags'
    )


def unmount(path):
    if mount_at(path) is None:
        return
    try:
        privileged('umount', str(path))
        assert mount_at(path) is None, 'Mount still present'
    except Exception as error:
        raise RuntimeError(f'Tmpfs cleanup failed: {error}') from error


def stop_unit(unit):
    try:
        privileged('systemctl', 'stop', unit)
    except Exception as error:
        raise RuntimeError(f'Test unit cleanup failed: {error}') from error


def remove_unit(path):
    try:
        privileged('rm', '-f', '--', str(path))
        privileged('systemctl', 'daemon-reload')
        assert not path.exists(), 'Temporary unit file still present'
    except Exception as error:
        raise RuntimeError(f'Test unit removal failed: {error}') from error


def show_unit(unit):
    result = run('systemctl', 'show', '--property=LoadState,ActiveState', '--', unit, check=False)
    return {
        'exit_code': result.returncode,
        'states': dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line),
    }


def check_service(entry, load, active, status):
    assert json_equal(entry['reference'], {
        'exit_code': 0, 'states': {'LoadState': load, 'ActiveState': active}
    }), 'Unexpected systemctl show protocol response'
    assert entry['check']['status'] == status
    assert json_equal(entry['check']['metrics'], {
        'configured': True, 'load_state': load, 'active_state': active
    })


def check_comparison(entry, mode, code, diagnostics=(), *, sources=None, common_cpu=None,
                     expect_service=False, no_checks=False):
    assert entry['mode'] == mode, 'Evidence has the wrong Comparator mode'
    assert json_equal(entry['policy'], comparison_policy(
        mode, common_cpu=common_cpu, expect_service=expect_service
    )), 'Evidence has the wrong Comparator policy'
    assert type(entry['exit_code']) is int and entry['exit_code'] == code
    assert entry['status'] == ('NO_WARNINGS', 'WARN', 'INCOMPLETE', 'INPUT_ERROR')[code]
    assert set(diagnostics) <= set(entry['diagnostics'])
    if sources is not None:
        assert json_equal(entry['inputs'], dict(zip(('left', 'right'), sources))), (
            'Evidence uses the wrong snapshots for this scenario'
        )
    thresholds = {}
    if not no_checks:
        expected = (
            {'min_logical_cpus': common_cpu}, {'min_total_gib': None},
            {'min_free_gib': None, 'min_free_percent': 0.0 if common_cpu is None else None},
            {}, {},
        )
        thresholds = {check: dict.fromkeys(('left', 'right'), limits)
                      for check, limits in zip(CHECKS, expected)}
    assert json_equal(entry['applied_thresholds'], thresholds), 'Evidence has the wrong applied thresholds'


def verify_temporal(observation, after_ntp, cpu):
    check_ntp(observation['ntp'], live=True)
    missing_disk = observation['missing_disk']
    assert missing_disk['status'] == 'UNKNOWN'
    assert missing_disk['metrics'] == dict.fromkeys(('total_gib', 'free_gib', 'free_percent'))
    comparisons = observation['results']
    assert comparisons.keys() == {'before-after', 'over-time', 'timestamp-order',
                                  'missing-disk', 'common-threshold', 'service-expectation'}
    sources = observation['sources']
    assert sources.keys() == {'before', 'after', 'missing'}
    before, after, missing = (sources[key] for key in ('before', 'after', 'missing'))
    left, right, missing_at = (transport.timestamp(item['timestamp_utc'])
                               for item in (before, after, missing))
    assert left < right < missing_at, 'Unexpected temporal snapshot order'
    assert all(item['role'] == 'standalone' and item['chain_label'] == 'generic'
               for item in (before, after, missing))
    diagnostics = ('NTP_NOT_SYNCHRONIZED',) if after_ntp == 'WARN' else ()
    for mode in ('before-after', 'over-time'):
        check_comparison(comparisons[mode], mode, int(bool(diagnostics)), diagnostics,
                         sources=(before, after))
    check_comparison(comparisons['timestamp-order'], 'over-time', 3, ('TIMESTAMP_ORDER',),
                     sources=(after, before), no_checks=True)
    missing_ntp = observation['ntp'][3] == 'WARN'
    missing_diagnostics = ('NULL_METRIC', 'NTP_NOT_SYNCHRONIZED') if missing_ntp else ('NULL_METRIC',)
    check_comparison(comparisons['missing-disk'], 'before-after', 1 if missing_ntp else 2,
                     missing_diagnostics, sources=(before, missing))
    check_comparison(comparisons['common-threshold'], 'before-after', 1,
                     ('BELOW_MIN_LOGICAL_CPUS',), sources=(before, after), common_cpu=cpu + 1)
    check_comparison(comparisons['service-expectation'], 'before-after', 1,
                     ('UNEXPECTED_SERVICE_STATE',), sources=(before, after), expect_service=True)


def verify_evidence(entries):
    assert type(entries) is list, 'Missing hosted evidence'
    scenarios = ('systemd', 'tmpfs', 'active', 'inactive', 'not-found', 'unavailable',
                 'metrics-empty', 'metrics-filled', 'ntp', 'temporal', 'freshness', 'cleanup')
    assert all(type(item) is dict and item.keys() == {'scenario', 'observation'}
               for item in entries), 'Malformed hosted evidence'
    by_name = {item['scenario']: item['observation'] for item in entries}
    assert sorted(item['scenario'] for item in entries) == sorted(scenarios), (
        'Missing, unexpected or duplicated hosted scenario'
    )
    bus = by_name['systemd']
    assert bus['pid1'] == 'systemd' and all(
        re.fullmatch(r's "[^"\n]+"', value) for value in (bus['before'], bus['after'])
    )
    verify_mount(by_name['tmpfs'])
    check_service(by_name['active'], 'loaded', 'active', 'PASS')
    check_service(by_name['inactive'], 'loaded', 'inactive', 'WARN')
    check_service(by_name['not-found'], 'not-found', 'inactive', 'UNKNOWN')
    absent = by_name['unavailable']
    assert type(absent['bus_exit_code']) is int and absent['bus_exit_code'] != 0
    assert len(absent['references']) == 2 and all(
        type(rc) is int and rc != 0 for rc in absent['references']
    )
    assert absent['service']['status'] == absent['ntp']['status'] == 'UNKNOWN'
    assert json_equal(absent['service']['metrics'], {
        'configured': True, 'load_state': None, 'active_state': None
    })
    assert absent['ntp']['metrics'] == {'ntp_synchronized': None}
    empty, filled = (by_name[key] for key in ('metrics-empty', 'metrics-filled'))
    check_metric_evidence(empty, stable_disk=True)
    check_metric_evidence(filled, stable_disk=True)
    assert empty['filesystem_bytes'][1] - filled['filesystem_bytes'][1] == PAYLOAD
    ntp = by_name['ntp']
    assert ntp.keys() == {'active', 'inactive', 'not-found'}
    for readings in ntp.values():
        check_ntp(readings, live=True)
    verify_temporal(by_name['temporal'], ntp['inactive'][3], filled['logical_cpus'])
    fresh = by_name['freshness']
    assert fresh.keys() == {'SNAPSHOT_TOO_OLD', 'SNAPSHOT_IN_FUTURE', 'SNAPSHOT_GAP_TOO_LARGE'}
    for code, result in fresh.items():
        check_comparison(result, 'primary-backup', 2, (code,), no_checks=True)
        assert result['diagnostics'] == [code]
    assert json_equal(by_name['cleanup'], {'mount': None, 'unit_file_exists': False})


def hosted(directory):
    evidence = []

    def observe(scenario, observation):
        evidence.append({'scenario': scenario, 'observation': observation})

    pid1 = Path('/proc/1/comm').read_text().strip()
    assert pid1 == 'systemd', 'systemd is required'
    bus_before = run(*BUS).stdout.strip()
    token = uuid4().hex
    unit = f'nodance-integration-{token}.service'
    mount = directory / 'mount'
    mount.mkdir()
    unit_file = directory / unit
    unit_file.write_text('[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n',
                         encoding='ascii')
    installed_unit = Path('/run/systemd/system') / unit
    assert not installed_unit.exists() and mount_at(mount) is None
    with ExitStack() as cleanup:
        cleanup.callback(unmount, mount)
        options = f'size=16M,nodev,nosuid,noexec,mode=0700,uid={os.getuid()},gid={os.getgid()}'
        privileged('mount', '-t', 'tmpfs', '-o', options, 'tmpfs', str(mount))
        mounted = mount_at(mount)
        verify_mount(mounted)
        observe('tmpfs', mounted)
        cleanup.callback(remove_unit, installed_unit)
        privileged('install', '-m', '0644', '--', str(unit_file), str(installed_unit))
        privileged('systemctl', 'daemon-reload')
        cleanup.callback(stop_unit, unit)
        privileged('systemctl', 'start', unit)
        before, checks, active_ntp, memory = live_snapshot(
            directory, 'active', '--service', unit, '--disk-path', str(mount))
        observe('active', {'reference': show_unit(unit), 'check': checks['service']})
        observe('metrics-empty', check_metrics(checks, mount, memory, stable_disk=True))
        (mount / 'blocks').write_bytes(b'x' * PAYLOAD)
        privileged('systemctl', 'stop', unit)
        after, stopped, inactive_ntp, memory = live_snapshot(
            directory, 'inactive', '--service', unit, '--disk-path', str(mount))
        observe('inactive', {'reference': show_unit(unit), 'check': stopped['service']})
        observe('metrics-filled', check_metrics(stopped, mount, memory, stable_disk=True))
        missing = f'{token}.service'
        _, absent, absent_ntp, _ = live_snapshot(directory, 'missing-unit', '--service', missing)
        observe('not-found', {'reference': show_unit(missing), 'check': absent['service']})
        observe('systemd', {'pid1': pid1, 'before': bus_before, 'after': run(*BUS).stdout.strip()})
        observe('ntp', {'active': active_ntp, 'inactive': inactive_ntp, 'not-found': absent_ntp})
        # Test a private, unreachable address in the child process only.
        unavailable_env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS=f'unix:path={directory}/no-bus')
        failed_bus = run(*BUS, check=False, env=unavailable_env).returncode
        observation = unavailable(directory, unit, env=unavailable_env)
        observe('unavailable', dict(observation, bus_exit_code=failed_bus))
        print('SIMULATED transport isolation: unreachable system bus', flush=True)
        results = temporal(directory, before, after)
        results['results']['service-expectation'] = compare(
            'before-after', before, after, 1, diagnostic='UNEXPECTED_SERVICE_STATE',
            expect_service=True)
        observe('temporal', results)
        observe('freshness', freshness(directory, before))
    observe('cleanup', {'mount': mount_at(mount), 'unit_file_exists': installed_unit.exists()})
    return evidence


def terminate(_signum, _frame):
    raise SystemExit(143)


def context(role):
    job, profile, _ = transport.ROLES[role]
    release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines()
                   if '=' in line)
    assert release['ID'].strip('"') == 'ubuntu'
    assert 'ubuntu-' + release['VERSION_ID'].strip('"') == profile
    assert os.environ.get('GITHUB_JOB') == job and os.environ.get('RUNNER_OS') == 'Linux'
    assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted' and os.geteuid() != 0
    run_id, attempt = (os.environ[key] for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'))
    assert all(re.fullmatch(r'[1-9][0-9]*', value) for value in (run_id, attempt))
    return run_id, attempt


def capture(role, evidence, output):
    document = transport.read(evidence)
    transport.object_keys(document, ('role', 'run_id', 'run_attempt', 'scenarios'))
    run_id, attempt = context(role)
    assert (document['role'], document['run_id'], document['run_attempt']) == (
        role, run_id, attempt)
    verify_evidence(document['scenarios'])
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix='nodance-capture-') as name:
        path, checks, ntp, memory = live_snapshot(Path(name), role, role=role)
        check_metrics(checks, '/', memory)
        check_ntp(ntp, live=True)
        payload = transport.envelope(transport.read(path), role, run_id, attempt)
    upload = output / transport.FILE_NAME
    upload.write_text(json.dumps(payload, allow_nan=False), encoding='utf-8')
    transport.verify_envelope(transport.read(upload), role, run_id, attempt)
    print('Validated hosted evidence and exact snapshot file for upload', flush=True)


def compare_pair(reports, directory):
    paths = {}
    for role, report in reports.items():
        assert report['checks'][3]['status'] in ('PASS', 'WARN'), 'Incomplete primary/backup snapshot'
        path = directory / (role + '.json')
        path.write_text(json.dumps(report), encoding='utf-8')
        paths[role] = path
    left, right = paths['primary'], paths['backup']
    expected = expected_time(left, right, both=True)
    assert expected in (0, 1), 'Incomplete primary/backup snapshot'
    compare('primary-backup', left, right, expected)


def main():
    if not __debug__:
        raise SystemExit('Integration checks require Python assertions to be enabled')
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='profile', required=True)
    for profile in ('portable', 'unavailable'):
        sub.add_parser(profile)
    live = sub.add_parser('hosted')
    live.add_argument('role', choices=transport.ROLES)
    live.add_argument('evidence', type=Path)
    collect = sub.add_parser('capture')
    collect.add_argument('role', choices=transport.ROLES)
    collect.add_argument('evidence', type=Path)
    collect.add_argument('upload', type=Path)
    multi = sub.add_parser('multi-host')
    multi.add_argument('primary_id', type=int)
    multi.add_argument('backup_id', type=int)
    args = parser.parse_args()
    if args.profile == 'capture':
        capture(args.role, args.evidence, args.upload)
        return
    signal.signal(signal.SIGTERM, terminate)
    with tempfile.TemporaryDirectory(prefix='nodance-integration-') as name:
        directory = Path(name)
        if args.profile == 'multi-host':
            reports = transport.fetch_pair(
                os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_RUN_ID'],
                os.environ['GITHUB_RUN_ATTEMPT'],
                {'primary': args.primary_id, 'backup': args.backup_id})
            compare_pair(reports, directory)
        elif args.profile == 'unavailable':
            unavailable(directory, 'nodance-integration.service')
            print('Observed unavailable systemd and NTP: UNKNOWN', flush=True)
        elif args.profile == 'hosted':
            run_id, attempt = context(args.role)
            scenarios = hosted(directory)
            verify_evidence(scenarios)
            with args.evidence.open('x', encoding='utf-8') as file:
                json.dump({'role': args.role, 'run_id': run_id, 'run_attempt': attempt,
                           'scenarios': scenarios}, file)
        else:
            portable(directory)


if __name__ == '__main__':
    main()
