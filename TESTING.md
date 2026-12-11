# Testing and validation

## Linux integration CI (TOOLKIT-17)

The existing CI runs standard-library unit and CLI regression tests on Python
3.8, 3.10 and 3.12. Secret scanning remains a separate workflow.
[Linux integration](.github/workflows/linux-integration.yml) runs a controlled
regression suite, two live producer jobs and a comparison job. The producers
use standard GitHub-hosted Ubuntu 22.04 and 24.04 with the image's Python 3.

Each producer requires systemd as PID 1, D-Bus, a readable NTP flag and
noninteractive sudo. The hosted profile records observations and the capture
step independently checks the exact set and contents of those observations
before producing an upload. For each temporal case it checks the actual
Comparator mode, effective policy, applied thresholds, input metadata, status,
exit code and required diagnostics against the expected case. Missing,
duplicate, skipped, substituted or failed mandatory scenarios block capture.
The evidence file stays on the runner.

| Scenario | Evidence |
| --- | --- |
| Systemd and D-Bus | Hosted queries the system manager over D-Bus and observes `systemctl show` for loaded active, loaded inactive and not-found units. Ubuntu's systemd 249 and 255 distinguish a property reply with `not-found/inactive` from a transport error. Both image builds passed Linux integration after PR #10 merged. |
| Unavailable systemd and NTP | The Codex Cloud `unavailable` profile exercises a genuinely unavailable system bus. The hosted profile separately simulates transport failure by setting a private, unreachable D-Bus address for unprivileged child commands. Portable mode simulates missing commands. |
| NTP yes, no and unknown | Hosted brackets Checker with real `timedatectl` queries and reports the observed state. Controlled regressions exercise all three responses. No test adjusts the clock or NTP configuration. |
| CPU, RAM and Disk | Cross-check against the CPU count from `sysconf`, RAM from `/proc/meminfo` and filesystem data from `statvfs`. Available RAM must fall between readings taken around Checker, with an additional 16 MiB margin for transient allocations and page reclaim. |
| Temporary filesystem | Verify the exact point, tmpfs type and `nodev,nosuid,noexec` flags in `/proc/self/mountinfo`. On the 16 MiB tmpfs, allocate one 64 KiB file and verify the corresponding drop in free blocks and the Checker result. |
| Temporal comparisons | Run actual before/after and over-time snapshots from one runner. Exercise reversed timestamps, a missing disk path, a CPU threshold and a service expectation. Controlled timestamp cases cover stale, future and excessive-gap snapshots with exact diagnostic codes. |
| Primary/backup | Compare snapshots from two distinct producer jobs. Validate IDs, runtime metadata, timestamps, role, chain and contents before Comparator. A complete `WARN` is possible when a producer observes NTP `no`. Incomplete or invalid comparisons fail. |

Sudo is scoped to the uniquely named runtime unit and its mount. A systemd
daemon reload picks up the temporary unit file. Cleanup is registered before
mounting and checks for a mount at that exact point. Cleanup stops the test
unit, removes its file and unmounts the tmpfs. Errors from cleanup fail the
job. Exceptions, command timeouts, SIGINT and SIGTERM unwind registered
cleanup. A kill that bypasses Python cleanup, VM destruction or interruption
during cleanup itself can prevent cleanup from completing. These operations
belong only on disposable hosted machines.

### Artifact provenance and privacy

GitHub gives each standard hosted job its own VM. The Ubuntu 22.04 job
returns the primary artifact ID and Ubuntu 24.04 returns the backup artifact
ID. The comparison job checks the run's exact artifact roster and the
current attempt's producer names, runner labels, successful steps and job
time windows through GitHub's authenticated REST API. It fetches the two
archives by ID and verifies their API digests. Each archive contains one
`snapshot.json` with run, attempt, job and runner profile metadata and a
Checker v2 snapshot. The comparison job checks both the metadata and the
snapshot against the producer context. Hardware values can match on
independent VM instances. A copy with only its role changed is rejected.

This relies on GitHub job isolation, trusted workflow wiring and the GitHub
API. The API does not expose a producer-job relation on each artifact record.
The workflow binds artifact IDs through producer outputs and checks names
and windows independently. These checks do not provide cryptographic
attestation of the VM or of a snapshot emitter inside the job.

Only validated transport files are uploaded, with one day of retention.
Free-text details are replaced with a fixed message. Hostnames, unit names,
paths, arbitrary fields, environment data and credentials are excluded.
The job that fetches archives has read-only Actions permission, and the
diagnostic subprocesses do not receive its GitHub token. Responses are read
incrementally and limited to 16 KiB for headers, 512 KiB for metadata, and
32 KiB for an archive. Only one ZIP member named `snapshot.json` is accepted,
with an unpacked limit of 16 KiB. API errors report a category and, when
available, the HTTP status. Response bodies and command stderr stay out
of the log.

Use **Re-run all jobs** when validating a new attempt. Both producers and the
regression job must belong to that attempt. Partial reruns are unsupported,
including failed-only reruns that reuse an earlier job. Producers replace
their role-named artifacts. If earlier artifacts remain visible while GitHub
updates the listing, the comparison waits briefly for the current IDs. It
rejects previous-attempt snapshots and requires the exact current pair.

For a temporary HTTP or transport error, or while expected job or artifact
metadata becomes visible, the comparison attempts the affected operation
up to three times. It waits 0.25 seconds and then 0.75 seconds, or longer
when instructed by GitHub and the wait fits the overall budget. Requests
have a 12-second limit and the full exchange has a 60-second limit.
Authorization failures and violations of provenance, expected artifact IDs,
archive size, SHA-256 or snapshot integrity fail immediately.

### Reproduce from the repository root

```bash
test -f .github/workflows/linux-integration.yml
test -f tests/integration/linux_checks.py
test -f tests/integration/transport.py
test -f tests/integration/test_hardening.py
python3 -B -m unittest discover -s tests -v
python3 -B -m unittest discover -s tests/integration -v
python3 -B tests/integration/linux_checks.py portable
actionlint
```

On Codex Cloud with an unavailable system bus, also run:

```bash
python3 -B tests/integration/linux_checks.py unavailable
```

The hosted profile and artifact comparison are executed by the workflow
with GitHub job context. The regression suite uses temporary data and mocked
privileged operations and API responses. The hosted systemd, tmpfs and
artifact exchange require an actual run of both GitHub-hosted jobs. No
scenario tests validators, consensus or failover.

To check staged, unstaged and untracked files without changing the index:

```bash
(
  set -euo pipefail
  git diff --cached --check
  git diff --check
  scratch=$(mktemp -d)
  trap 'rm -rf "$scratch"' EXIT
  export GIT_INDEX_FILE="$scratch/index"
  git read-tree HEAD
  git -c core.hooksPath=/dev/null add --intent-to-add -- .
  git diff --check
)
```

## Standalone diagnostics acceptance (TOOLKIT-23)

The two existing producer jobs run a dedicated diagnostics smoke step on
their unmodified Ubuntu 22.04 and 24.04 runner views before systemd and tmpfs
validation. It checks Linux-only, block-only, combined and missing-device
reports in JSON and text, including report shape, metric types, status,
ordering and the output limit. It selects a visible whole device, preferring
an NVMe device when present. It performs no device setup or workload.

The step logs the architecture, kernel release, numeric build identifier when
available, Python version, number of PSI observations, NVMe availability and
a block layout category. The harness limits output capture to 16 KiB plus one
byte for limit detection and rejects stderr. Its command and reap timeouts
guard the harness. Synchronous kernel I/O can still delay a child from exiting.
Device names, paths, raw reports and command errors stay out of the log.
The existing producer artifacts still contain only validated Checker snapshots.

On a disposable native Linux machine, run the same check with
`python3 -B tests/integration/diagnostics_acceptance.py`. A successful run
covers that machine only. Hosted acceptance requires both hosted steps to
pass. Missing live PSI or NVMe leaves that coverage open. Unit regressions
cover descriptor lifecycle, source budgets, deadline and EINTR handling,
and synthetic controller-relative NVMe layouts. Network Diagnostics is
deferred to v0.4.0.

## v0.3.0 release candidate

The dedicated diagnostics steps passed on both x86-64 Ubuntu images in the
delivery and post-merge runs. The delivery rows come from owner-observed
summaries. The post-merge rows come from the downloaded workflow logs.

| Run | Runner | Kernel and build | Python | Live PSI | Native NVMe | Selected layout |
| --- | --- | --- | --- | ---: | --- | --- |
| [Delivery](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/runs/48595042668) | Ubuntu 22.04 | `6.8.0-1073-azure` `#82~22.04.1-Ubuntu` | 3.10.12 | 20/20 | Exercised | Direct parent |
| Delivery | Ubuntu 24.04 | `7.0.0-1020-azure` `#21~24.04.2-Ubuntu` | 3.12.3 | 20/20 | Unavailable | Block parent |
| [Post-merge](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/runs/48652305277) | Ubuntu 22.04 | `6.8.0-1073-azure` `#82~22.04.1-Ubuntu` | 3.10.12 | 20/20 | Unavailable | Block parent |
| Post-merge | Ubuntu 24.04 | `7.0.0-1018-aws` `#19~24.04.1-Ubuntu` | 3.12.3 | 20/20 | Exercised | Direct parent |

The post-merge run at `518a4b0510e39760cac326a5434e2eb71c2e07ff` compared
snapshots from the two independent runners with `NO_WARNINGS` and exit `0`.
Independent verification matched the original ZIPs for artifacts `16457418110`
and `16457739616` to their GitHub SHA-256 digests. Offline replay with the
Comparator from that commit and reference time `2026-12-10T21:32:00Z`
reproduced `NO_WARNINGS`, exit `0`, and empty diagnostics under Comparison
Schema v1. The owner reported no matches in a targeted credential-pattern
audit of the hosted logs. That result covers the patterns checked.

The exact Ubuntu 24.04 Azure source package was reviewed. The Ubuntu 22.04
Azure and Ubuntu 24.04 AWS builds were native-tested and their package
versions identified. The release accepts the lack of exact historical source
review for those two builds. Native Linux AArch64 and controller-relative
NVMe validation remain deferred. Controller-relative NVMe has fixture
coverage. The direct-parent category alone leaves that layout's native
coverage unverified.

The release retains the pinned `actions/upload-artifact` v6.0.0 with an
accepted residual CI risk from `fast-xml-parser` 5.3.3. Review found no
snapshot input path to the XML parser. Azure service-response XML parsing
remains exposed to the affected dependency. Reassess at the next maintenance
cycle and before the next feature release, or sooner if a relevant advisory
or compatible fixed action becomes available.

The release matrix preserves tested execution on Python 3.8, 3.10 and
3.12. Python 3.8 no longer receives upstream security fixes. Passing
automated checks do not replace independent human security review.

## v0.2.0 release candidate

Release acceptance was run from a clean Linux checkout of the post-merge
candidate `fe283b0` using the standard library.

| Python | Automated tests passed |
| --- | ---: |
| 3.8.20 | 82/82 |
| 3.10.22 | 82/82 |
| 3.12.14 | 82/82 |

[Post-merge GitHub Actions](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/runs/46451208781)
passed for that candidate.

- The checker produced text and JSON Schema v2 reports. Controlled
  measurements covered exit codes 0, 1, and 2. On the test host, the
  unavailable NTP check produced a valid JSON report with exit code 2.
- The comparator ran in primary/backup, before/after, and historical modes
  with text and Comparison Schema v1 JSON output. Controlled reports covered
  exit codes 0–3 and explicit systemd expectations.
- A report generated with v0.1.0 was checked against the v0.2.0 output.
  The checker retains the original fields. The comparator rejected the legacy
  input with `UNSUPPORTED_SCHEMA_VERSION`.
- Systemd unit states in the v0.2.0 comparator smoke tests were controlled
  fixtures. This acceptance run did not exercise a live active unit or a
  production validator.

## Historical v0.1.0 validation

### Test environment

* Date: November 26, 2026
* OS: Ubuntu 22.04.5 LTS
* Python: 3.10.12
* Architecture: Linux virtual machine
* CPU: 4 logical CPUs
* RAM: 7.64 GiB

### Automated CI testing

Python version	Result
Python 3.8	PASS
Python 3.10	PASS
Python 3.12	PASS

### Manual infrastructure testing

Test	Result
Basic CLI execution	PASS
CPU inventory	PASS
Memory inventory	PASS
Disk space inspection	PASS
NTP synchronization check	PASS
JSON output	PASS
Configurable warning thresholds	PASS
Warning exit code (1)	PASS
Active systemd service check	Operator confirmed
Nonexistent systemd service handling	Operator confirmed
Invalid filesystem path handling	Operator confirmed

### Security and operational scope

* Local infrastructure diagnostics
* Read-only system checks
* No root privileges required
* No external Python dependencies
* No network requests or telemetry during diagnostics

### Limitations at v0.1.0

Testing was performed on a Linux virtual machine, not a production validator.

Blockchain-specific health checks, backup readiness validation, emergency notifications and automated failover are not implemented in v0.1.0.
