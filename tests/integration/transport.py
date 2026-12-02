"""Validate the exact bytes exchanged by the disposable GitHub runner jobs."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import math
import os
import re
from selectors import DefaultSelector, EVENT_READ
import subprocess
from time import monotonic, sleep
from zipfile import ZipFile

ROLES = {
    'primary': ('primary', 'ubuntu-22.04', 'Capture primary'),
    'backup': ('backup', 'ubuntu-24.04', 'Capture backup'),
}
REGRESSION_JOB = 'Linux integration regressions'
PRODUCER_STEPS = ('Exercise all hosted scenarios', 'Validate evidence and write the transport snapshot',
                  'Upload validated snapshot')
CHECKS = ('cpu', 'memory', 'disk', 'time_sync', 'service')
DETAIL = 'Disposable Linux integration snapshot'
MAX_FILE = 16 * 1024
MAX_ARCHIVE = 2 * MAX_FILE
MAX_METADATA = 512 * 1024
MAX_HEADERS = 16 * 1024
HEADER_END = re.compile(rb'\r?\n\r?\n')
REQUEST_TIMEOUT = 12
FETCH_TIMEOUT = 60
RETRY_DELAYS = (0.25, 0.75)
RE_RUN_ALL = 'Use Re-run all jobs; partial reruns are unsupported.'
FILE_NAME = 'snapshot.json'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def object_keys(value, keys):
    require(type(value) is dict and value.keys() == set(keys), 'Unexpected JSON fields')


def decode(data):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items), 'Repeated JSON key')
        return result

    return json.loads(data, object_pairs_hook=pairs)


def read(path):
    require(path.is_file() and not path.is_symlink(), 'Expected a regular integration file')
    with path.open('rb') as file:
        data = file.read(MAX_FILE + 1)
    require(len(data) <= MAX_FILE, 'Integration file is too large')
    return decode(data)


def timestamp(value):
    require(isinstance(value, str) and re.fullmatch(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)',
        value), 'Expected a UTC timestamp')
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def number(value, lower, upper):
    return type(value) in (int, float) and lower <= value <= upper


def snapshot(report, role, *, transport=False):
    object_keys(report, ('version', 'schema_version', 'timestamp_utc', 'chain_label',
                         'role', 'scope', 'status', 'checks'))
    require(type(report['schema_version']) is int and report['schema_version'] == 2,
            'Invalid snapshot schema')
    require(report['role'] == role and role in ROLES and report['chain_label'] == 'generic'
            and report['scope'] == 'local Linux checks only', 'Unexpected snapshot labels')
    require(isinstance(report['version'], str) and re.fullmatch(
        r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}', report['version']), 'Invalid snapshot version')
    timestamp(report['timestamp_utc'])
    rows = report['checks']
    require(type(rows) is list and len(rows) == len(CHECKS), 'Incomplete snapshot')
    clean = []
    for name, row in zip(CHECKS, rows):
        object_keys(row, ('check', 'status', 'metrics', 'thresholds', 'detail'))
        require(row['check'] == name and isinstance(row['detail'], str)
                and (not transport or row['detail'] == DETAIL), 'Invalid snapshot check')
        clean.append(dict(row, detail=DETAIL))
    cpu, ram, disk, ntp, service = (row['metrics'] for row in rows)
    limits = ({'min_logical_cpus': None}, {'min_total_gib': None},
              {'min_free_gib': None, 'min_free_percent': 0}, {}, {})
    for row, expected in zip(rows, limits):
        require(row['thresholds'] == expected, 'Unexpected snapshot thresholds')
    require(type(rows[2]['thresholds']['min_free_percent']) is float,
            'Expected the checker CLI disk threshold type')
    object_keys(cpu, ('logical_cpus',))
    require(type(cpu['logical_cpus']) is int and 0 < cpu['logical_cpus'] <= 2 ** 31,
            'Invalid logical CPU count')
    object_keys(ram, ('total_gib', 'available_gib'))
    require(number(ram['total_gib'], 0, 2 ** 40) and ram['total_gib'] > 0
            and number(ram['available_gib'], 0, ram['total_gib']), 'Invalid RAM measurements')
    object_keys(disk, ('total_gib', 'free_gib', 'free_percent'))
    require(number(disk['total_gib'], 0, 2 ** 40) and disk['total_gib'] > 0
            and number(disk['free_gib'], 0, disk['total_gib'])
            and number(disk['free_percent'], 0, 100)
            and math.isclose(disk['free_percent'], 100 * disk['free_gib'] / disk['total_gib'],
                             rel_tol=0, abs_tol=1e-6), 'Invalid disk measurements')
    object_keys(ntp, ('ntp_synchronized',))
    require(type(ntp['ntp_synchronized']) is bool, 'Live NTP state is required')
    object_keys(service, ('configured', 'load_state', 'active_state'))
    require(service['configured'] is False and service['load_state'] is None
            and service['active_state'] is None, 'Unexpected service configuration')
    synced = ntp['ntp_synchronized']
    require([row['status'] for row in rows] == ['INFO', 'INFO', 'PASS',
                                                'PASS' if synced else 'WARN', 'SKIP']
            and report['status'] == ('NO_WARNINGS' if synced else 'WARN'),
            'Unexpected snapshot statuses')
    return dict(report, checks=clean)


def envelope(report, role, run_id, attempt):
    job, profile, _ = ROLES[role]
    return {'run_id': run_id, 'run_attempt': attempt, 'job': job,
            'runner_profile': profile, 'snapshot': snapshot(report, role)}


def verify_envelope(data, role, run_id, attempt):
    object_keys(data, ('run_id', 'run_attempt', 'job', 'runner_profile', 'snapshot'))
    job, profile, _ = ROLES[role]
    require((data['run_id'], data['job'], data['runner_profile']) == (run_id, job, profile),
            'Artifact context mismatch')
    if (isinstance(data['run_attempt'], str) and re.fullmatch(r'[1-9][0-9]*', data['run_attempt'])
            and int(data['run_attempt']) < int(attempt)):
        raise ValueError('Artifact context mismatch: snapshot is from a previous attempt. '
                         + RE_RUN_ALL)
    require(data['run_attempt'] == attempt, 'Artifact context mismatch: wrong run attempt')
    return snapshot(data['snapshot'], role, transport=True)


def pair(primary, backup, now):
    require(dict(primary, role='backup') != backup, 'Duplicated snapshot')
    left, right = (timestamp(item['timestamp_utc']) for item in (primary, backup))
    require(all(-timedelta(minutes=5) <= now - item <= timedelta(days=1)
                for item in (left, right)), 'Snapshot outside freshness window')
    require(abs(left - right) <= timedelta(hours=1), 'Snapshot gap is too large')


class TemporaryAPIError(ValueError):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


class MetadataPending(TemporaryAPIError):
    pass


def retry(operation, deadline):
    for delay in (*RETRY_DELAYS, None):
        remaining = deadline - monotonic()
        require(remaining > 0, 'GitHub artifact exchange reached its time limit')
        try:
            return operation(min(REQUEST_TIMEOUT, remaining))
        except TemporaryAPIError as error:
            if delay is None:
                raise
            delay = max(delay, error.retry_after)
            if monotonic() + delay >= deadline:
                raise
            sleep(delay)


def response_headers(raw):
    status_line, *lines = raw.splitlines()
    match = re.fullmatch(rb'HTTP/[0-9.]+ ([0-9]{3})(?: .*)?', status_line)
    require(match is not None, 'Invalid GitHub HTTP response headers')
    status = int(match[1])
    headers = dict((key.lower(), value.strip()) for key, _, value in
                   (line.partition(b':') for line in lines))
    retry_after = headers.get(b'retry-after', b'')
    limited = status == 403 and (retry_after or headers.get(b'x-ratelimit-remaining') == b'0')
    if status in (408, 429, 500, 502, 503, 504) or limited:
        delay = int(retry_after) if retry_after.isdigit() and len(retry_after) <= 10 else 0
        reset = headers.get(b'x-ratelimit-reset', b'')
        if limited and not delay and reset.isdigit() and len(reset) <= 12:
            delay = max(0, int(reset) - datetime.now(timezone.utc).timestamp())
        raise TemporaryAPIError(f'Temporary GitHub HTTP error ({status})', retry_after=delay)
    require(status not in (401, 403), f'GitHub API authorization failed (HTTP {status})')
    require(status == 200, f'GitHub API request failed (HTTP {status})')
    length = headers.get(b'content-length')
    if length is None:
        return None
    require(length.isdigit() and len(length) <= 20, 'Invalid GitHub response length')
    return int(length)


def github(endpoint, *, timeout=REQUEST_TIMEOUT):
    limit = MAX_ARCHIVE if endpoint.endswith('/zip') else MAX_METADATA
    deadline = monotonic() + timeout
    with subprocess.Popen(['gh', 'api', '--include', endpoint], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process, DefaultSelector() as selector:
        selector.register(process.stdout, EVENT_READ)
        header = bytearray()
        body = bytearray()
        reading_header = True
        declared_length = None
        try:
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TemporaryAPIError('GitHub API response timed out')
                available = MAX_HEADERS - len(header) if reading_header else limit - len(body)
                chunk = os.read(process.stdout.fileno(), min(4096, available + 1))
                if not chunk:
                    break
                if reading_header:
                    header.extend(chunk)
                    split = HEADER_END.search(header)
                    if split is None:
                        require(len(header) <= MAX_HEADERS, 'GitHub response headers are too large')
                        continue
                    require(split.end() <= MAX_HEADERS, 'GitHub response headers are too large')
                    declared_length = response_headers(bytes(header[:split.start()]))
                    require(declared_length is None or declared_length <= limit,
                            'GitHub response exceeds the size limit')
                    chunk = header[split.end():]
                    header.clear()
                    reading_header = False
                require(len(body) + len(chunk) <= limit, 'GitHub response exceeds the size limit')
                body.extend(chunk)
            try:
                status = process.wait(timeout=max(0, deadline - monotonic()))
            except subprocess.TimeoutExpired:
                raise TemporaryAPIError('GitHub API command timed out') from None
            if reading_header or status or (declared_length is not None and
                                             declared_length != len(body)):
                raise TemporaryAPIError('GitHub API response was interrupted or unavailable')
            return bytes(body)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def github_list(endpoint, key, timeout):
    listing = decode(github(endpoint, timeout=timeout))
    items = listing[key]
    # The caller requests 100 entries and expects only a few. A partial list
    # cannot prove the absence of unexpected artifacts or duplicate jobs.
    require(type(listing['total_count']) is int and listing['total_count'] <= 100,
            'GitHub metadata exceeds the supported single page')
    if listing['total_count'] != len(items):
        raise MetadataPending('GitHub metadata listing is temporarily incomplete')
    return items


def attempt_job(jobs, name, run_id, attempt):
    matches = [job for job in jobs if job['name'] == name]
    if not matches:
        message = 'Expected prerequisite job is missing from this run attempt.'
        if int(attempt) > 1:
            message += ' ' + RE_RUN_ALL
        raise MetadataPending(message)
    require(len(matches) == 1, 'Expected one prerequisite job in this run attempt')
    job, = matches
    require(type(job['run_id']) is int and job['run_id'] == int(run_id),
            'Prerequisite job belongs to another run')
    observed_attempt = job['run_attempt']
    require(type(observed_attempt) is int, 'Invalid GitHub job attempt')
    if observed_attempt < int(attempt):
        raise ValueError('Prerequisite job is from a previous attempt. ' + RE_RUN_ALL)
    require(observed_attempt == int(attempt), 'Prerequisite job belongs to another attempt')
    if job['conclusion'] is None:
        raise MetadataPending('Prerequisite job completion is not yet visible in GitHub metadata')
    require(job['conclusion'] == 'success', 'Prerequisite job was not successful')
    return job


def producer_windows(jobs, run_id, attempt):
    regressions = attempt_job(jobs, REGRESSION_JOB, run_id, attempt)
    windows = {}
    require(type(regressions['id']) is int and regressions['id'] > 0, 'Invalid regression job ID')
    job_ids = {regressions['id']}
    for role, (_, profile, job_name) in ROLES.items():
        job = attempt_job(jobs, job_name, run_id, attempt)
        require(type(job['id']) is int and job['id'] > 0 and job['id'] not in job_ids,
                'Expected distinct GitHub producer jobs')
        job_ids.add(job['id'])
        step_names = [step['name'] for step in job['steps'] if step['conclusion'] == 'success']
        require(job['labels'] == [profile]
                and all(step_names.count(name) == 1 for name in PRODUCER_STEPS),
                'Producer job, runner label, or upload step differs from expectation')
        windows[role] = timestamp(job['started_at']), timestamp(job['completed_at'])
    return windows


def identify(artifacts, windows, ids, attempt):
    results = {}
    previous_visible = False
    roles_by_name = {'linux-snapshot-' + role: role for role in ROLES}
    require(all(type(item['id']) is int and item['id'] > 0 for item in artifacts),
            'Invalid GitHub artifact ID')
    require(len({item['id'] for item in artifacts}) == len(artifacts), 'Duplicated artifact ID')
    for artifact in artifacts:
        role = roles_by_name.get(artifact['name'])
        require(role is not None, 'Unexpected artifact in workflow run')
        start, end = windows[role]
        created = timestamp(artifact['created_at'])
        if int(attempt) > 1 and created < start:
            require(artifact['id'] not in ids.values(), 'Selected artifact is from a previous attempt. '
                    + RE_RUN_ALL)
            previous_visible = True
            continue
        require(artifact['id'] == ids[role] and role not in results,
                'Unexpected artifact ID or role in workflow run')
        require(artifact['expired'] is False and type(artifact['size_in_bytes']) is int
                and 0 < artifact['size_in_bytes'] <= MAX_ARCHIVE,
                'Unexpected artifact expiration or size')
        require(start <= created <= end, 'Artifact creation is outside the producer job window')
        results[role] = artifact, start, end
    if previous_visible:
        raise MetadataPending('Artifacts from a previous attempt are still listed. ' + RE_RUN_ALL)
    if results.keys() != ids.keys():
        raise MetadataPending('Expected artifacts are not yet visible in the GitHub run listing')
    return results


def unpack(data, artifact):
    require(len(data) <= MAX_ARCHIVE and
            artifact.get('digest') == 'sha256:' + sha256(data).hexdigest(),
            'Artifact archive size or digest mismatch')
    with ZipFile(BytesIO(data)) as archive:
        members = archive.infolist()
        require(len(members) == 1 and members[0].filename == FILE_NAME
                and 0 < members[0].file_size <= MAX_FILE, 'Unexpected archive contents')
        return decode(archive.read(members[0]))


def fetch_pair(repository, run_id, attempt, ids):
    require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)
            and all(re.fullmatch(r'[1-9][0-9]*', value) for value in (run_id, attempt)),
            'Invalid GitHub workflow context')
    base = f'repos/{repository}/actions'
    run = f'{base}/runs/{run_id}'
    require(set(ids) == set(ROLES) and len(set(ids.values())) == 2
            and all(type(value) is int and value > 0 for value in ids.values()),
            'Expected two distinct artifact IDs from the producer jobs. ' + RE_RUN_ALL)
    deadline = monotonic() + FETCH_TIMEOUT
    windows = retry(lambda timeout: producer_windows(
        github_list(f'{run}/attempts/{attempt}/jobs?per_page=100', 'jobs', timeout),
        run_id, attempt), deadline)
    artifacts = retry(lambda timeout: identify(
        github_list(f'{run}/artifacts?per_page=100', 'artifacts', timeout),
        windows, ids, attempt), deadline)
    reports = {}
    for role, (artifact, start, end) in artifacts.items():
        endpoint = f'{base}/artifacts/{artifact["id"]}/zip'
        data = retry(lambda timeout: github(endpoint, timeout=timeout), deadline)
        report = verify_envelope(unpack(data, artifact), role, run_id, attempt)
        at = timestamp(report['timestamp_utc'])
        require(start - timedelta(minutes=5) <= at <= end + timedelta(minutes=5),
                'Snapshot timestamp is outside the producer job window')
        reports[role] = report
    pair(reports['primary'], reports['backup'], datetime.now(timezone.utc))
    return reports
