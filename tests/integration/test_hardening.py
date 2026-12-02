"""Controlled reproductions of TOOLKIT-17A findings. No sudo or GitHub needed."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from time import monotonic
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import linux_checks as checks
import transport


def fixture(role='primary', *, synced=True, cpu=4, at=None):
    rows = (
        ('INFO', {'logical_cpus': cpu}, {'min_logical_cpus': None}),
        ('INFO', {'total_gib': 16.0, 'available_gib': 10.0}, {'min_total_gib': None}),
        ('PASS', {'total_gib': 0.015625, 'free_gib': 0.0078125, 'free_percent': 50.0},
         {'min_free_gib': None, 'min_free_percent': 0.0}),
        ('PASS' if synced else 'WARN' if synced is False else 'UNKNOWN',
         {'ntp_synchronized': synced}, {}),
        ('SKIP', {'configured': False, 'load_state': None, 'active_state': None}, {}),
    )
    status = {True: 'NO_WARNINGS', False: 'WARN', None: 'INCOMPLETE'}[synced]
    return {
        'version': '0.2.0', 'schema_version': 2, 'chain_label': 'generic', 'role': role,
        'scope': 'local Linux checks only', 'status': status,
        'timestamp_utc': (at or datetime.now(timezone.utc)).isoformat(),
        'checks': [dict(check=name, status=state, metrics=metrics, thresholds=thresholds,
                        detail='Controlled regression fixture')
                   for name, (state, metrics, thresholds) in zip(transport.CHECKS, rows)],
    }


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def archive_bytes(entries):
    data = BytesIO()
    with ZipFile(data, 'w') as archive:
        for name, value in entries.items():
            archive.writestr(name, json.dumps(value))
    return data.getvalue()


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.ids = {'primary': 11, 'backup': 22}
        self.artifacts = []
        self.jobs = []
        self.archives = {}
        for role, artifact_id in self.ids.items():
            _, profile, job_name = transport.ROLES[role]
            captured_at = self.now - timedelta(seconds=artifact_id)
            stamp = captured_at.isoformat()
            payload = transport.envelope(fixture(role, at=captured_at), role, '37', '2')
            archive = archive_bytes({transport.FILE_NAME: payload})
            self.archives[artifact_id] = archive
            self.artifacts.append({'id': artifact_id, 'name': 'linux-snapshot-' + role,
                                   'created_at': stamp, 'expired': False,
                                   'size_in_bytes': len(archive),
                                   'digest': 'sha256:' + sha256(archive).hexdigest()})
            self.jobs.append({'id': artifact_id + 100, 'name': job_name, 'labels': [profile],
                              'run_id': 37, 'run_attempt': 2, 'conclusion': 'success',
                              'started_at': (captured_at - timedelta(seconds=1)).isoformat(),
                              'completed_at': self.now.isoformat(),
                              'steps': [{'name': name, 'conclusion': 'success'}
                                        for name in transport.PRODUCER_STEPS]})
        self.jobs.append({'id': 233, 'name': transport.REGRESSION_JOB,
                          'run_id': 37, 'run_attempt': 2, 'conclusion': 'success'})

    def test_boolean_api_artifact_size_is_not_an_integer(self):
        windows = transport.producer_windows(self.jobs, '37', '2')
        artifacts = deepcopy(self.artifacts)
        artifacts[0]['size_in_bytes'] = True
        with self.assertRaisesRegex(ValueError, 'size'):
            transport.identify(artifacts, windows, self.ids, '2')

    def test_exact_rest_endpoints_and_same_hardware(self):
        base = 'repos/example/test/actions'
        endpoints = {
            f'{base}/runs/37/artifacts?per_page=100':
                json.dumps({'total_count': 2, 'artifacts': self.artifacts}).encode(),
            f'{base}/runs/37/attempts/2/jobs?per_page=100':
                json.dumps({'total_count': len(self.jobs), 'jobs': self.jobs}).encode(),
            **{f'{base}/artifacts/{key}/zip': data for key, data in self.archives.items()},
        }
        with patch.object(transport, 'github', side_effect=lambda endpoint, **_: endpoints[endpoint]) as call:
            pair = transport.fetch_pair('example/test', '37', '2', self.ids)
        self.assertEqual(set(pair), {'primary', 'backup'})
        self.assertCountEqual([event.args[0] for event in call.call_args_list], endpoints)
        with tempfile.TemporaryDirectory() as name:
            checks.compare_pair(pair, Path(name))

    def test_missing_extra_and_duplicate_artifact_ids(self):
        for roster, ids in ((self.artifacts[:1], self.ids),
                            (self.artifacts + [self.artifacts[0]], self.ids),
                            (self.artifacts, {'primary': 11, 'backup': 11}),
                            (self.artifacts, dict(primary=22, backup=11))):
            with self.subTest(roster=len(roster), ids=ids), self.assertRaises(ValueError):
                windows = transport.producer_windows(self.jobs, '37', '2')
                transport.identify(roster, windows, ids, '2')

    def test_wrong_job_profile_attempt_or_upload_window(self):
        for key, replacement in (('name', 'another job'), ('labels', ['self-hosted']),
                                 ('steps', []), ('conclusion', 'skipped')):
            jobs = deepcopy(self.jobs)
            jobs[0][key] = replacement
            with self.subTest(key=key), self.assertRaises(ValueError):
                transport.producer_windows(jobs, '37', '2')
        jobs = deepcopy(self.jobs)
        jobs[0]['id'] = jobs[1]['id']
        with self.assertRaisesRegex(ValueError, 'distinct'):
            transport.producer_windows(jobs, '37', '2')
        artifacts = deepcopy(self.artifacts)
        artifacts[0]['created_at'] = (self.now - timedelta(days=1)).isoformat()
        windows = transport.producer_windows(self.jobs, '37', '2')
        with self.assertRaisesRegex(ValueError, 'previous attempt'):
            transport.identify(artifacts, windows, self.ids, '2')
        payload = transport.envelope(fixture(), 'primary', '37', '2')
        for change in ({'run_id': '36'}, {'run_attempt': '1'}, {'job': 'backup'},
                       {'runner_profile': 'ubuntu-24.04'}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'context'):
                transport.verify_envelope(dict(payload, **change), 'primary', '37', '2')

    def fetch(self, jobs=None, rosters=None, archives=None):
        endpoints = []

        def github(endpoint, **_):
            endpoints.append(endpoint)
            if '/attempts/' in endpoint:
                payload = self.jobs if jobs is None else jobs
                return json.dumps({'total_count': len(payload), 'jobs': payload}).encode()
            if endpoint.endswith('artifacts?per_page=100'):
                payload = self.artifacts if rosters is None else next(rosters)
                return json.dumps({'total_count': len(payload), 'artifacts': payload}).encode()
            artifact_id = int(endpoint.split('/')[-2])
            return (self.archives if archives is None else archives)[artifact_id]

        self.endpoints = endpoints
        with patch.object(transport, 'github', side_effect=github), patch.object(transport, 'sleep'):
            return transport.fetch_pair('example/test', '37', '2', self.ids)

    def test_full_rerun_waits_for_previous_artifacts_to_be_replaced(self):
        old = deepcopy(self.artifacts)
        for artifact in old:
            artifact['id'] += 1000
            artifact['created_at'] = (self.now - timedelta(days=1)).isoformat()
        pair = self.fetch(rosters=iter([old, self.artifacts[:1], self.artifacts]))
        self.assertEqual(set(pair), {'primary', 'backup'})
        self.assertEqual(sum(endpoint.endswith('artifacts?per_page=100')
                             for endpoint in self.endpoints), 3)
        self.assertEqual(sum(endpoint.endswith('/zip') for endpoint in self.endpoints), 2)

    def test_failed_only_rerun_has_explicit_guidance(self):
        for jobs in (self.jobs[1:], self.jobs[:2]):
            with self.subTest(jobs=len(jobs)), self.assertRaisesRegex(ValueError, 'Re-run all jobs'):
                self.fetch(jobs=jobs)
            self.assertEqual(len(self.endpoints), 3)
            self.assertTrue(all('attempts/2' in endpoint for endpoint in self.endpoints))
        old = deepcopy(self.jobs)
        old[0]['run_attempt'] = 1
        with self.assertRaisesRegex(ValueError, 'previous attempt.*Re-run all jobs'):
            self.fetch(jobs=old)
        self.assertEqual(len(self.endpoints), 1)

    def test_missing_artifact_eventually_fails_after_three_reads(self):
        with self.assertRaisesRegex(ValueError, 'not yet visible'):
            self.fetch(rosters=iter([self.artifacts[:1]] * 3))
        self.assertEqual(len(self.endpoints), 4)

    def test_unexpected_id_is_permanent_provenance_failure(self):
        extra = dict(self.artifacts[0], id=999)
        with self.assertRaisesRegex(ValueError, 'Unexpected artifact ID'):
            self.fetch(rosters=iter([[extra, *self.artifacts]]))
        self.assertEqual(len(self.endpoints), 2)

    def test_incomplete_listing_retries_but_truncated_page_is_permanent(self):
        for count, attempts, message in ((2, 3, 'temporarily incomplete'),
                                         (101, 1, 'single page')):
            with self.subTest(count=count), patch.object(
                    transport, 'github', return_value=json.dumps({
                        'total_count': count, 'artifacts': self.artifacts[:1]
                    }).encode()) as request, patch.object(transport, 'sleep'):
                with self.assertRaisesRegex(ValueError, message):
                    transport.retry(lambda timeout: transport.github_list(
                        'repos/example/test/actions/runs/37/artifacts?per_page=100',
                        'artifacts', timeout), monotonic() + 10)
                self.assertEqual(request.call_count, attempts)

    def test_digest_failure_is_not_retried(self):
        with self.assertRaisesRegex(ValueError, 'digest'):
            self.fetch(archives={11: b'invalid', 22: self.archives[22]})
        self.assertEqual(sum(endpoint.endswith('/zip') for endpoint in self.endpoints), 1)

    def test_missing_corrupt_extra_and_duplicate_archive_contents(self):
        artifact = self.artifacts[0]
        data = self.archives[artifact['id']]
        with self.assertRaisesRegex(ValueError, 'digest'):
            transport.unpack(data + b'corrupt', artifact)
        for entries in ({}, {'unexpected.json': {}},
                        {transport.FILE_NAME: {}, 'duplicate.json': {}}):
            data = archive_bytes(entries)
            with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, 'contents'):
                transport.unpack(data, dict(artifact, digest='sha256:' + sha256(data).hexdigest()))
        with self.assertRaisesRegex(ValueError, 'Repeated'):
            transport.decode(b'{"role":"primary","role":"backup"}')

    def test_role_relabel_and_freshness(self):
        primary = transport.snapshot(fixture(at=self.now), 'primary')
        with self.assertRaisesRegex(ValueError, 'Duplicated'):
            transport.pair(primary, dict(primary, role='backup'), self.now)
        for delta in (timedelta(days=-2), timedelta(minutes=10), timedelta(hours=-2)):
            backup = transport.snapshot(fixture('backup', at=self.now + delta), 'backup')
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                transport.pair(primary, backup, self.now)

    def test_labels_and_incomplete_snapshot_rejected(self):
        for report in (fixture('backup', synced=None), fixture('primary'),
                       dict(fixture('backup'), chain_label='solana')):
            with self.subTest(report=report['status']), self.assertRaises(ValueError):
                transport.snapshot(report, 'backup')
        for left_ntp in (True, False):
            with tempfile.TemporaryDirectory() as name, self.assertRaisesRegex(
                    AssertionError, 'Incomplete'):
                checks.compare_pair({'primary': fixture(synced=left_ntp),
                                     'backup': fixture('backup', synced=None)}, Path(name))

    def test_transport_fields_canary_and_detail(self):
        report = fixture()
        with self.assertRaisesRegex(ValueError, 'fields'):
            transport.envelope(dict(report, audit_canary='AUDIT_CANARY'), 'primary', '37', '2')
        with self.assertRaisesRegex(ValueError, 'fields'):
            nested = deepcopy(report)
            nested['checks'][0]['metrics']['audit_canary'] = 'AUDIT_CANARY'
            transport.envelope(nested, 'primary', '37', '2')
        report['checks'][0]['detail'] = 'AUDIT_CANARY'
        envelope = transport.envelope(report, 'primary', '37', '2')
        data = archive_bytes({transport.FILE_NAME: envelope})
        artifact = {'digest': 'sha256:' + sha256(data).hexdigest()}
        actual = transport.unpack(data, artifact)
        self.assertNotIn('AUDIT_CANARY', json.dumps(actual))
        transport.verify_envelope(actual, 'primary', '37', '2')
        actual['snapshot']['checks'][0]['detail'] = 'AUDIT_CANARY'
        with self.assertRaisesRegex(ValueError, 'check'):
            transport.verify_envelope(actual, 'primary', '37', '2')

    def test_transport_types_and_nested_values(self):
        for row, key, value in ((0, 'logical_cpus', True), (1, 'available_gib', 42.0),
                                (2, 'free_percent', float('nan')), (3, 'ntp_synchronized', 1),
                                (4, 'configured', 0)):
            report = fixture()
            report['checks'][row]['metrics'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                transport.snapshot(report, 'primary')


class DownloadTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.command = Path(scratch.name) / 'gh'
        env = patch.dict(os.environ, {'PATH': scratch.name + os.pathsep + os.environ['PATH']})
        env.start()
        self.addCleanup(env.stop)
        self.endpoint = 'repos/example/test/actions/artifacts/123/zip'

    def fake_response(self, code, body_size, *, length=None, pause=0, status=0):
        header = f'HTTP/2.0 {code} Test\n'
        header += 'Content-Type: application/octet-stream\r\n'
        if length is not None:
            header += f'Content-Length: {length}\r\n'
        prefix = (
            'import os, sys, time\n'
            'assert sys.argv[1:3] == ["api", "--include"]\n'
            'sys.stderr.write("AUDIT_STDERR_CANARY\\n")\n'
            f'os.write(1, {(header + chr(13) + chr(10)).encode()!r})\n'
        )
        self.command.write_text(
            '#!' + sys.executable + '\n' + prefix
            + f'os.write(1, b"x" * {body_size})\ntime.sleep({pause})\nsys.exit({status})\n'
        )
        self.command.chmod(0o700)

    def test_normal_and_exact_limit(self):
        for size in (3, transport.MAX_ARCHIVE):
            with self.subTest(size=size):
                self.fake_response(200, size, length=size)
                self.assertEqual(transport.github(self.endpoint), b'x' * size)

    def test_over_limit_stops_and_reaps_writer(self):
        self.fake_response(200, transport.MAX_ARCHIVE + 8192, pause=30)
        real_popen = subprocess.Popen
        children = []

        def launch(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child

        with patch.object(transport.subprocess, 'Popen', side_effect=launch):
            with self.assertRaisesRegex(ValueError, 'size limit'):
                transport.github(self.endpoint, timeout=2)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.fake_response(200, 0, length=transport.MAX_ARCHIVE + 1, pause=30)
        with self.assertRaisesRegex(ValueError, 'size limit'):
            transport.github(self.endpoint, timeout=2)

    def test_metadata_limit(self):
        self.fake_response(200, transport.MAX_METADATA + 1)
        with self.assertRaisesRegex(ValueError, 'size limit'):
            transport.github('repos/example/test/actions/runs/37/artifacts')

    def test_hanging_body_is_terminated(self):
        self.fake_response(200, 1, pause=30)
        with self.assertRaisesRegex(transport.TemporaryAPIError, 'timed out'):
            transport.github(self.endpoint, timeout=0.25)

    def test_interrupted_or_truncated_body(self):
        for declared, code in ((20, 1), (20, 0), (3, 1)):
            with self.subTest(declared=declared, code=code):
                self.fake_response(200, 3, length=declared, status=code)
                with self.assertRaisesRegex(transport.TemporaryAPIError, 'interrupted') as error:
                    transport.github(self.endpoint)
                self.assertNotIn('AUDIT_STDERR_CANARY', str(error.exception))

    def test_temporary_http_status_is_capped_and_authorization_is_permanent(self):
        for code, error_type, attempts in ((503, transport.TemporaryAPIError, 3),
                                           (401, ValueError, 1), (403, ValueError, 1),
                                           (404, ValueError, 1)):
            with self.subTest(status=code):
                self.fake_response(code, 1)
                with patch.object(transport, 'sleep') as sleep_mock:
                    with self.assertRaisesRegex(error_type, f'HTTP.*{code}'):
                        transport.retry(lambda timeout: transport.github(self.endpoint, timeout=timeout),
                                        monotonic() + 10)
                    self.assertEqual(sleep_mock.call_count, attempts - 1)

    def test_rate_limit_hint_is_safe_and_only_rate_limited_403_is_temporary(self):
        headers = b'HTTP/2.0 403 Forbidden\nRetry-After: 6\r\nX-Test: AUDIT_HEADER_CANARY'
        with self.assertRaises(transport.TemporaryAPIError) as error:
            transport.response_headers(headers)
        self.assertEqual(error.exception.retry_after, 6)
        self.assertNotIn('AUDIT_HEADER_CANARY', str(error.exception))

    def test_temporary_error_recovers_and_global_deadline_stops_delays(self):
        temporary = transport.TemporaryAPIError('transient')
        with patch.object(transport, 'sleep') as sleep_mock:
            request = Mock(side_effect=[temporary, b'ok'])
            self.assertEqual(transport.retry(request, monotonic() + 10), b'ok')
            self.assertEqual(request.call_count, 2)
            sleep_mock.assert_called_once()
            sleep_mock.reset_mock()
            request = Mock(side_effect=transport.TemporaryAPIError('rate limited', retry_after=60))
            with self.assertRaisesRegex(transport.TemporaryAPIError, 'rate limited'):
                transport.retry(request, monotonic() + 2)
            request.assert_called_once()
            sleep_mock.assert_not_called()


class HostedTests(unittest.TestCase):
    def test_noop_hosted_mutation_and_missing_evidence_block_upload(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            evidence = directory / 'hosted.json'
            upload = directory / 'upload'
            with patch.object(sys, 'argv', ['linux_checks.py', 'hosted', 'primary', str(evidence)]), \
                 patch.object(checks, 'context', return_value=('37', '2')), \
                 patch.object(checks, 'hosted', return_value=None), \
                 patch.object(signal, 'signal'), self.assertRaisesRegex(AssertionError, 'evidence'):
                checks.main()
            self.assertFalse(evidence.exists())
            with self.assertRaises(ValueError):
                checks.capture('primary', evidence, upload)
            self.assertFalse(upload.exists())

    def test_report_with_no_results_duplicate_or_missing(self):
        names = ('systemd', 'tmpfs', 'active', 'inactive', 'not-found', 'unavailable',
                 'metrics-empty', 'metrics-filled', 'ntp', 'temporal', 'freshness', 'cleanup')
        rows = [{'scenario': name, 'observation': {'status': 'PASS'}} for name in names]
        for events in ([], rows[:-1], [*rows, rows[0]], rows):
            with self.subTest(count=len(events)), self.assertRaises((AssertionError, KeyError)):
                checks.verify_evidence(events)

    def test_not_found_cannot_be_a_failed_bus_call(self):
        states = {'LoadState': 'not-found', 'ActiveState': 'inactive'}
        metrics = {'configured': True, 'load_state': 'not-found', 'active_state': 'inactive'}
        entry = {'reference': {'exit_code': 0, 'states': states},
                 'check': {'status': 'UNKNOWN', 'metrics': metrics}}
        checks.check_service(entry, 'not-found', 'inactive', 'UNKNOWN')
        entry['reference'] = {'exit_code': 1, 'states': {}}
        entry['check']['metrics'] = dict(metrics, load_state=None, active_state=None)
        with self.assertRaisesRegex(AssertionError, 'protocol'):
            checks.check_service(entry, 'not-found', 'inactive', 'UNKNOWN')

    def test_deterministic_ntp_checker_and_oracle(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            command = directory / 'timedatectl'
            env = dict(os.environ, PATH=str(directory))
            for stdout, rc, state, status in (('yes', 0, True, 'PASS'), ('no', 0, False, 'WARN'),
                                               ('', 1, None, 'UNKNOWN')):
                with self.subTest(state=state):
                    command.write_text(f'#!/bin/sh\nprintf "%s\\n" "{stdout}"\nexit {rc}\n')
                    command.chmod(0o700)
                    _, report = checks.snapshot(directory, 'ntp', env=env)
                    row = report['time_sync']
                    reading = stdout if rc == 0 else None
                    checks.check_ntp([reading, reading, row['metrics']['ntp_synchronized'],
                                      row['status']])
                    self.assertIs(row['metrics']['ntp_synchronized'], state)
                    self.assertEqual(row['status'], status)
                    if state is not True:
                        with self.assertRaises(AssertionError):
                            checks.check_ntp([reading, reading, True, 'PASS'])

    def test_mountinfo_requires_exact_type_and_flags(self):
        actual = '24 18 0:20 / /tmp/escaped\\040name rw,nosuid,nodev,noexec - tmpfs tmpfs rw'
        with patch.object(Path, 'read_text', return_value=actual):
            checks.verify_mount(checks.mount_at(Path('/tmp/escaped name')))
            self.assertIsNone(checks.mount_at(Path('/tmp/other')))
        for mount in (None, {'type': 'ext4', 'flags': list(checks.MOUNT_FLAGS)},
                      {'type': 'tmpfs', 'flags': ['nodev', 'nosuid']}):
            with self.subTest(mount=mount), self.assertRaises(AssertionError):
                checks.verify_mount(mount)

    def test_mount_failure_and_interruption_cleanup(self):
        commands = []
        mounted = None
        info = {'type': 'tmpfs', 'flags': sorted(checks.MOUNT_FLAGS)}
        read_text = Path.read_text

        def read_pid1(path, *args, **kwargs):
            return 'systemd\n' if path == Path('/proc/1/comm') else read_text(path, *args, **kwargs)

        def fake_privileged(*args):
            nonlocal mounted
            commands.append(args[0])
            if args[0] == 'mount':
                if isinstance(fault, subprocess.CalledProcessError):
                    raise fault
                mounted = info
                if isinstance(fault, BaseException):
                    raise fault
                signal.raise_signal(fault)
            elif args[0] == 'umount':
                mounted = None

        for signum, handler in ((signal.SIGINT, signal.default_int_handler),
                                (signal.SIGTERM, checks.terminate)):
            self.addCleanup(signal.signal, signum, signal.signal(signum, handler))
        for fault, exception in (
                (subprocess.CalledProcessError(32, 'mount'), subprocess.CalledProcessError),
                (subprocess.TimeoutExpired('mount', 30), subprocess.TimeoutExpired),
                (signal.SIGINT, KeyboardInterrupt), (signal.SIGTERM, SystemExit)):
            commands.clear()
            with self.subTest(fault=type(fault)), tempfile.TemporaryDirectory() as name, \
                 patch.object(Path, 'read_text', read_pid1), \
                 patch.object(checks, 'mount_at', side_effect=lambda _: mounted), \
                 patch.object(checks, 'run', return_value=subprocess.CompletedProcess([], 0, '')), \
                 patch.object(checks, 'privileged', side_effect=fake_privileged), \
                 patch.object(checks, 'live_snapshot') as measure, self.assertRaises(exception):
                checks.hosted(Path(name))
            measure.assert_not_called()
            self.assertIsNone(mounted)
            self.assertEqual(commands, ['mount'] if exception is subprocess.CalledProcessError
                             else ['mount', 'umount'])

    def test_complete_hosted_observations_and_capture(self):
        # Model only the privileged host boundary. The real evidence verifier,
        # capture serializer and Comparator CLI run on those observations.
        read_text = Path.read_text
        mounted = None
        actions = []
        memory = [[16 * checks.GIB, 10 * checks.GIB]] * 2

        def read_pid1(path, *args, **kwargs):
            return 'systemd\n' if path == Path('/proc/1/comm') else read_text(path, *args, **kwargs)

        def fake_privileged(*args):
            nonlocal mounted
            actions.append(args[:2] if args[0] == 'systemctl' else args[0])
            if args[0] == 'mount':
                mounted = {'type': 'tmpfs', 'flags': sorted(checks.MOUNT_FLAGS)}
            if args[0] == 'umount':
                mounted = None

        def fake_statvfs(path):
            used = checks.PAYLOAD if (Path(path) / 'blocks').exists() else 0
            return SimpleNamespace(f_blocks=16 * checks.MIB // 4096,
                                   f_bavail=(16 * checks.MIB - used) // 4096, f_frsize=4096)

        def snapshot_for(directory, name, *options, role='standalone'):
            synced = fault != 'unsynced'
            report = fixture(role, synced=synced)
            disk, _, service = report['checks'][2:]
            metrics = service['metrics']
            if name in ('active', 'inactive', 'missing-unit'):
                active = name == 'active'
                missing = name == 'missing-unit'
                metrics.update(configured=True, load_state='not-found' if missing else 'loaded',
                               active_state='active' if active else 'inactive')
                service['status'] = 'PASS' if active else 'UNKNOWN' if missing else 'WARN'
                report['status'] = 'NO_WARNINGS' if active else 'INCOMPLETE' if missing else 'WARN'
            if '--disk-path' in options and name != 'missing-disk':
                stats = fake_statvfs(options[options.index('--disk-path') + 1])
                disk['metrics'].update(free_gib=stats.f_bavail * stats.f_frsize / checks.GIB,
                                       free_percent=100 * stats.f_bavail / stats.f_blocks)
            elif name == 'missing-disk':
                disk.update(status='UNKNOWN', metrics=dict.fromkeys(disk['metrics']))
                report['status'] = 'INCOMPLETE'
            else:
                disk['metrics'].update(free_gib=0.015625, free_percent=100.0)
            if not synced:
                report['status'] = 'WARN'
            if role == 'primary':
                disk['detail'] = 'AUDIT_CANARY'
            if fault == 'constant-active' and name == 'inactive':
                service.update(status='PASS', metrics=dict(metrics, active_state='active'))
                report['status'] = 'NO_WARNINGS'
            if fault == 'constant-unknown' and name == 'active':
                service.update(status='UNKNOWN',
                               metrics=dict(metrics, load_state=None, active_state=None))
                report['status'] = 'INCOMPLETE'
            if fault == 'disk-always-free' and name == 'inactive':
                disk['metrics'].update(free_gib=0.015625, free_percent=100.0)
            if fault == 'observation-error' and name == 'active':
                raise RuntimeError('interrupted observation')
            if fault == 'extra-field' and role == 'primary':
                report['audit_canary'] = 'AUDIT_CANARY'
            return (write_json(directory / (name + '.json'), report),
                    {row['check']: row for row in report['checks']},
                    ['yes', 'yes', True, 'PASS'] if synced else ['no', 'no', False, 'WARN'],
                    memory)

        def run(*args, **options):
            if args[0] == 'busctl':
                return subprocess.CompletedProcess(args, int('env' in options), 's "255"')
            if args[0] == 'systemctl':
                missing = not args[-1].startswith('nodance-integration-')
                stopped = ('systemctl', 'stop') in actions
                load = 'not-found' if missing else 'loaded'
                active = 'inactive' if missing or stopped else 'active'
                return subprocess.CompletedProcess(args, 0, f'LoadState={load}\nActiveState={active}')
            return real_run(*args, **options)

        absent = {'references': [1, 1],
                  'service': {'status': 'UNKNOWN', 'metrics': {
                      'configured': True, 'load_state': None, 'active_state': None}},
                  'ntp': {'status': 'UNKNOWN', 'metrics': {'ntp_synchronized': None}}}
        real_run = checks.run
        real_compare = checks.compare

        def compare(mode, *args, **options):
            if fault == 'over-time-as-before-after' and mode == 'over-time' and not options:
                mode = 'before-after'
            if fault == 'before-after-as-over-time' and mode == 'before-after' and not options:
                mode = 'over-time'
            return real_compare(mode, *args, **options)

        evidence_failures = {
            'over-time-as-before-after': 'wrong Comparator mode',
            'before-after-as-over-time': 'wrong Comparator mode',
            'wrong-policy': 'wrong Comparator policy',
            'duplicate-result': 'wrong Comparator policy',
            'wrong-snapshots': 'wrong snapshots',
            'wrong-thresholds': 'wrong applied thresholds',
        }
        for fault in (None, 'unsynced', 'constant-active', 'constant-unknown', 'disk-always-free',
                      'observation-error', 'extra-field', *evidence_failures):
            actions.clear()
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as name, \
                 patch.object(Path, 'read_text', read_pid1), \
                 patch.object(checks, 'mount_at', side_effect=lambda _: mounted), \
                 patch.object(checks, 'privileged', side_effect=fake_privileged), \
                 patch.object(checks, 'live_snapshot', side_effect=snapshot_for), \
                 patch.object(checks, 'run', side_effect=run), \
                 patch.object(checks, 'compare', side_effect=compare), \
                 patch.object(checks, 'unavailable', return_value=absent), \
                 patch.object(os, 'statvfs', side_effect=fake_statvfs), \
                 patch.object(os, 'sysconf', return_value=4), \
                 patch.object(checks, 'context', return_value=('37', '2')):
                directory = Path(name)
                upload = directory / 'upload'
                if fault == 'observation-error':
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        checks.hosted(directory)
                elif fault == 'disk-always-free':
                    with self.assertRaisesRegex(AssertionError, 'statvfs'):
                        checks.hosted(directory)
                elif fault == 'constant-active':
                    with self.assertRaisesRegex(AssertionError, 'before-after'):
                        checks.hosted(directory)
                    self.assertFalse(upload.exists())
                else:
                    evidence = checks.hosted(directory)
                    results = next(row['observation']['results'] for row in evidence
                                   if row['scenario'] == 'temporal')
                    if fault == 'wrong-policy':
                        results['over-time']['policy']['threshold_policy'] = 'common'
                    elif fault == 'duplicate-result':
                        results['common-threshold'] = deepcopy(results['service-expectation'])
                    elif fault == 'wrong-snapshots':
                        results['missing-disk']['inputs'] = results['before-after']['inputs']
                    elif fault == 'wrong-thresholds':
                        results['common-threshold']['applied_thresholds']['cpu']['left'] = {
                            'min_logical_cpus': 0
                        }
                    path = write_json(directory / 'evidence.json', {
                        'role': 'primary', 'run_id': '37', 'run_attempt': '2', 'scenarios': evidence
                    })
                    if fault not in (None, 'unsynced'):
                        if fault in evidence_failures:
                            with self.assertRaisesRegex(AssertionError, evidence_failures[fault]):
                                checks.capture('primary', path, upload)
                        else:
                            with self.assertRaises((AssertionError, ValueError)):
                                checks.capture('primary', path, upload)
                        self.assertFalse((upload / transport.FILE_NAME).exists())
                    else:
                        checks.capture('primary', path, upload)
                        self.assertEqual(list(upload.iterdir()), [upload / transport.FILE_NAME])
                        self.assertNotIn('AUDIT_CANARY', (upload / transport.FILE_NAME).read_text())
                        for index, value in enumerate((False, '0', None, {'value': 0})):
                            with self.subTest(ntp=fault, threshold=value):
                                invalid = directory / f'invalid-{index}'
                                limit = results['over-time']['applied_thresholds']['disk']['left']
                                limit['min_free_percent'] = value
                                document = transport.read(path)
                                next(row['observation']['results'] for row in document['scenarios']
                                     if row['scenario'] == 'temporal')['over-time'] = results['over-time']
                                write_json(path, document)
                                with self.assertRaisesRegex(AssertionError, 'wrong applied thresholds'):
                                    checks.capture('primary', path, invalid)
                                self.assertFalse((invalid / transport.FILE_NAME).exists())
                self.assertIsNone(mounted)
                self.assertEqual(actions[-4:], [('systemctl', 'stop'), 'rm',
                                               ('systemctl', 'daemon-reload'), 'umount'])

    def test_comparator_applied_threshold_json_types(self):
        real_cli = checks.cli
        cases = ((0, False, False), (1, True, False), (0, '0', False),
                 (0, None, False), (0, {'value': 0}, False),
                 (0, 0.0, True), (1.0, 1, True), (0.25, 0.25, True))
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            now = datetime.now(timezone.utc)
            for original, replacement, valid in cases:
                with self.subTest(original=original, replacement=replacement):
                    left, right = [
                        write_json(directory / (side + '.json'), fixture(
                            'standalone', at=now + timedelta(seconds=index)))
                        for index, side in enumerate(('left', 'right'))
                    ]
                    for path in (left, right):
                        report = transport.read(path)
                        report['checks'][2]['thresholds']['min_free_percent'] = original
                        write_json(path, report)

                    def cli(*args, **kwargs):
                        code, report = real_cli(*args, **kwargs)
                        report['checks'][2]['applied_thresholds']['left']['min_free_percent'] = replacement
                        return code, report

                    with patch.object(checks, 'cli', side_effect=cli):
                        if valid:
                            checks.compare('over-time', left, right, 0)
                        else:
                            with self.assertRaisesRegex(AssertionError, 'Incorrect applied thresholds'):
                                checks.compare('over-time', left, right, 0)

    def test_cleanup_error_reported(self):
        with patch.object(checks, 'mount_at', return_value={'type': 'tmpfs'}), \
             patch.object(checks, 'privileged', side_effect=RuntimeError('test failure')), \
             self.assertRaisesRegex(RuntimeError, 'Tmpfs cleanup failed'):
            checks.unmount(Path('/synthetic-mount'))

    def test_memory_and_disk_mutation_oracles(self):
        report = fixture()
        sample = {'checks': report['checks'][:3], 'logical_cpus': 4,
                  'memory_bytes': [[16 * checks.GIB, 10 * checks.GIB]] * 2,
                  'filesystem_bytes': [16 * checks.MIB, 8 * checks.MIB]}
        checks.check_metric_evidence(sample, stable_disk=True)
        for row, mutation, message in (
                (1, {'available_gib': 16.0}, 'MemAvailable'),
                (2, {'free_gib': 0.015625, 'free_percent': 100.0}, 'statvfs')):
            broken = deepcopy(sample)
            broken['checks'][row]['metrics'].update(mutation)
            with self.subTest(row=row), self.assertRaisesRegex(AssertionError, message):
                checks.check_metric_evidence(broken, stable_disk=True)


class RuntimeMutationTests(unittest.TestCase):
    def test_checker_and_comparator_cli_mutations(self):
        checker = 'nodance_check.py'
        comparator = 'nodance_compare.py'
        cases = (
            (checker, 'count = os.cpu_count()', 'count = os.cpu_count() * 2'),
            (checker, 'kib / 1048576', 'kib / 1000000'),
            (checker, 'GIB = 1024 ** 3', 'GIB = 1000 ** 3'),
            (checker, 'shutil.disk_usage(path)', "shutil.disk_usage('/')"),
            (checker, "    return (\n        1 if report['status']",
             "    return 0\n    return (\n        1 if report['status']"),
            (checker, "'available_gib': available", "'available_gib': total"),
            (checker, "    if rc != 0 or out not in", "    rc, out = 0, 'yes'\n    if rc != 0 or out not in"),
            (comparator, "    return result['exit_code']", '    return 0'),
            (comparator, "'policy': policy, 'checks': checks",
             "'policy': dict(policy, threshold_policy='reported'), 'checks': checks"),
            (comparator, "'applied_thresholds': applied", "'applied_thresholds': reported"),
            (comparator, "        if policy['max_age_seconds'] is not None and age > policy['max_age_seconds']:",
             "        if False:"),
            (comparator, "        if age < -policy['future_tolerance_seconds']:",
             "        if False:"),
            (comparator, "    if policy['max_gap_seconds'] is not None and abs(gap) > policy['max_gap_seconds']:",
             "    if False:"),
        )
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            script = Path('tests/integration/linux_checks.py')
            for path in (Path(checker), Path(comparator), script, script.with_name('transport.py')):
                (directory / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(checks.ROOT / path, directory / path)
            binary = directory / 'bin'
            binary.mkdir()
            command = binary / 'timedatectl'
            command.write_text('#!/bin/sh\nprintf "no\\n"\n')
            command.chmod(0o700)
            env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ['PATH'])

            def portable():
                return subprocess.run([sys.executable, '-B', str(directory / script), 'portable'],
                                      text=True, capture_output=True, timeout=30, env=env)

            baseline = portable()
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            for relative, old, new in cases:
                file = directory / relative
                original = file.read_text()
                self.assertIn(old, original)
                with self.subTest(file=relative, mutation=old):
                    try:
                        file.write_text(original.replace(old, new, 1))
                        process = portable()
                        self.assertNotEqual(process.returncode, 0, process.stdout)
                        self.assertIn('AssertionError', process.stderr)
                    finally:
                        file.write_text(original)

    def test_checker_source_mutations_on_controlled_host_inputs(self):
        checker = Path('nodance_check.py')
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            source = (checks.ROOT / checker).read_text()
            program = directory / checker
            for command, output in (
                    ('systemctl', 'LoadState=loaded\nActiveState=inactive'),
                    ('timedatectl', 'yes')):
                shim = directory / command
                shim.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\n")
                shim.chmod(0o700)
            # Replace only the filesystem boundary so the real Checker CLI sees
            # 64 KiB used on a model 16 MiB filesystem. No mount privileges used.
            (directory / 'sitecustomize.py').write_text(
                'import shutil\n'
                'from collections import namedtuple\n'
                'usage = namedtuple("Usage", "total used free")\n'
                'shutil.disk_usage = lambda path: usage(16777216, 65536, 16711680)\n')
            env = dict(os.environ, PATH=str(directory), PYTHONPATH=str(directory))

            def checker_report(role):
                program_command = [
                    sys.executable, '-B', str(program), '--json', '--role', role,
                    '--min-disk-percent', '0',
                ]
                if role == 'standalone':
                    program_command.extend(('--service', 'nodance-test.service'))
                result = subprocess.run(program_command, env=env, text=True, capture_output=True,
                                        timeout=10)
                self.assertIn(result.returncode, (0, 1, 2), result.stderr)
                return json.loads(result.stdout)

            program.write_text(source)
            before = checks.meminfo()
            control = checker_report('standalone')
            after = checks.meminfo()
            inactive = {'exit_code': 0, 'states': {'LoadState': 'loaded', 'ActiveState': 'inactive'}}
            checks.check_service({'reference': inactive, 'check': control['checks'][4]},
                                 'loaded', 'inactive', 'WARN')
            for mutation in (
                "    if service is not None:\n"
                "        metrics.update(load_state='loaded', active_state='active')\n"
                "        return result('service', 'PASS', 'test fixture', metrics)\n\n",
                "    if service is not None:\n"
                "        return result('service', 'UNKNOWN', 'test fixture', metrics)\n\n",
            ):
                old = '    if service is None:'
                self.assertIn(old, source)
                program.write_text(source.replace(old, mutation + old, 1))
                report = checker_report('standalone')
                with self.assertRaises(AssertionError):
                    checks.check_service({'reference': inactive, 'check': report['checks'][4]},
                                         'loaded', 'inactive', 'WARN')

            sample = {'checks': control['checks'][:3],
                      'logical_cpus': os.sysconf('SC_NPROCESSORS_ONLN'),
                      'memory_bytes': [before, after], 'filesystem_bytes': [16777216, 16711680]}
            checks.check_metric_evidence(sample, stable_disk=True)
            old = '        total = d.total / GIB'
            self.assertIn(old, source)
            program.write_text(source.replace(old, '        d = d._replace(free=d.total)\n' + old, 1))
            before = checks.meminfo()
            mutated = checker_report('standalone')
            after = checks.meminfo()
            with self.assertRaisesRegex(AssertionError, 'statvfs'):
                checks.check_metric_evidence(
                    dict(sample, checks=mutated['checks'][:3], memory_bytes=[before, after]),
                    stable_disk=True)

            old = "        'version': VERSION,\n        'schema_version':"
            self.assertIn(old, source)
            program.write_text(source.replace(old, "        'audit_canary': 'AUDIT_CANARY',\n" + old, 1))
            with self.assertRaisesRegex(ValueError, 'fields'):
                transport.envelope(checker_report('primary'), 'primary', '37', '2')
