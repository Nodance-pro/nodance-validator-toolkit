# Nodance Validator Toolkit

[![CI](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/license-MIT-blue)

Open-source, local-first infrastructure diagnostics for blockchain validator operators.

## Installation

The Checker, offline Comparator, and standalone Diagnostics CLI use the
Python standard library. The Checker and Diagnostics CLI run locally on
Linux without root access. The Comparator reads saved reports and can run
without Linux or systemd. Some Checker queries require an available systemd
system bus. Python 3.8, 3.10, and 3.12 are tested. Use a supported version
such as Python 3.12 in production. Python 3.8 has reached upstream end of life.

Run the scripts directly from a checkout. For a published release, clone
the corresponding version tag. This example uses the previous `v0.2.0`
release to show how to install from a tag.

```sh
git clone --branch v0.2.0 --single-branch https://github.com/Nodance-pro/nodance-validator-toolkit.git
cd nodance-validator-toolkit
python3 nodance_check.py --version
python3 nodance_compare.py --help
```

The examples below use the v0.3.0 source checkout. The standalone
Diagnostics CLI is new in v0.3.0.

## Linux infrastructure checker

The checker inventories logical CPUs and memory, checks free space on a
selected filesystem, queries local time synchronization, and optionally
inspects one systemd unit.

```sh
python3 nodance_check.py
python3 nodance_check.py --chain solana --role backup --disk-path / --json
python3 nodance_check.py --chain monad --role primary
```

`--chain` and `--role` are labels only. The offline comparator can compare saved snapshots. Blockchain-specific checks and emergency notifications are outside the current toolkit. This release does not certify readiness or authorize failover.

### Configurable checks

Use `--disk-path` to select the actual ledger/state filesystem. The default warning threshold is 15% free space (a configurable heuristic, not a blockchain requirement). Use `--min-cpu`, `--min-ram-gib`, `--min-disk-gib`, and `--min-disk-percent` to specify your own thresholds. CPU and RAM are informational unless minimum values are provided. Use `--service UNIT` to check your actual systemd unit. An active unit is not proof of consensus participation.

### Output and exit codes

`--json` emits a structured local report using [JSON Schema v2](JSON_SCHEMA.md).
Individual checks use `PASS`, `INFO`, `SKIP`, `WARN`, and `UNKNOWN`.
`NO_WARNINGS` means that the executed checks produced no warnings or unknown
results. `WARN` takes precedence over `INCOMPLETE`. Inspect individual results.

- 0: no warnings or unknown results
- 1: at least one warning
- 2: incomplete check or invalid CLI usage

When the checker runs, codes `1` and `2` can still accompany a valid JSON
report on stdout. Invalid CLI usage also returns `2` and reports the error
on stderr without a JSON report.

### Security and privacy

Read-only checks. No outbound requests, telemetry, remote login, credential collection, key file access, automatic remediation or failover. No hostname, service name, or selected filesystem path is printed. Reports still reveal operational metadata; review before sharing. No secrets should be included in issue reports. This tool has not undergone an independent security audit.

## Offline snapshot comparison

Pass two local [JSON schema v2](JSON_SCHEMA.md) reports to the comparator.
Use `primary-backup` for different validator roles, `before-after` for a
maintenance or configuration change, or `over-time` for historical snapshots.
All modes require the same chain label. The temporal modes also require the
same role and a strictly later timestamp on the right.

Run these collection commands on the corresponding Linux hosts. Replace
`validator.service` with the actual unit on each host. Bring the two JSON
files together before comparing them locally. Use the collection filesystem
that matters to your installation, for example by supplying `--disk-path`.

```sh
python3 nodance_check.py --chain solana --role primary --service validator.service --json > primary.json
python3 nodance_check.py --chain solana --role backup --service validator.service --json > backup.json
```

For temporal comparisons, collect with the same role and chain label at two
different times and save the reports under the corresponding names below.

```sh
python3 nodance_compare.py --mode primary-backup primary.json backup.json
python3 nodance_compare.py --mode before-after before.json after.json --json
python3 nodance_compare.py --mode over-time january.json march.json
python3 nodance_compare.py --mode primary-backup primary.json backup.json \
  --threshold-policy common --min-ram-gib 16 --min-disk-percent 15 \
  --expect-left-service active --expect-right-service inactive
```

The default policy uses each report's configured thresholds and flags
differences in policy separately from changes in measurements. Common
thresholds apply the same minimums to the two snapshots. Hardware differences
alone are informational. Systemd expectations are optional and can be set
independently on each side.

Numeric minimums are compared at the precision supplied. If an input value
cannot be preserved in the JSON result, the comparator reports an input
error. For disk percentages, it uses the possible source byte counts to
check whether the reported outcome is supported near a threshold. An
unresolved outcome produces `DISK_THRESHOLD_CONFLICT`. Inspect individual
diagnostics when the aggregate check status remains unchanged.

The primary/backup mode defaults to snapshots at most 24 hours old and
at most one hour apart. Historical modes leave age and gap unrestricted by
default. All modes allow five minutes of clock skew into the future. See
`--max-age-seconds`, `--max-gap-seconds` and `--future-tolerance-seconds`
for overrides. This policy is for general infrastructure comparison.

The comparator runs offline with the Python standard library. Its exit codes
are 0 for no warnings, 1 for warnings, 2 for incomplete comparisons and 3 for
input errors. See [Comparison Schema v1](COMPARISON_SCHEMA.md) for the output
contract. Confirm the origin of the reports and which disk and systemd unit
were measured. The comparison does not establish consensus health, node
identity, signing safety or failover readiness.

## Upgrading from v0.2.0

Checker arguments, thresholds and exit codes are unchanged. Existing
Snapshot Schema v2 files remain compatible with the Comparator, which still
emits Comparison Schema v1. The Checker reports `0.3.0` in `--version` and
the JSON `version` field. Standalone Diagnostics Report v1 has its own schema
and is outside the Comparator's input contract.

The Comparator requires Snapshot Schema v2. Recollect older v0.1.0 reports
with the current Checker before comparing them. A v0.1.0 report produces
`UNSUPPORTED_SCHEMA_VERSION` and comparator exit code `3`.

## Standalone diagnostics

The Linux group defines 31 observations covering uptime, kernel release,
load averages, swap and Linux pressure stall information (PSI). The block
group defines 11 observations for one visible whole device. Select either
group or both. Text is the default output and `--json` emits a
[Diagnostics Report v1](DIAGNOSTICS_CONTRACT.md). Replace `nvme0n1` in the
examples with the kernel name of a visible whole device from `/sys/block`.

```sh
python3 nodance_diagnostics.py --group linux
python3 nodance_diagnostics.py --group linux --json
python3 nodance_diagnostics.py --group block --device nvme0n1
python3 nodance_diagnostics.py --group linux --group block --device nvme0n1 --json
python3 nodance_diagnostics.py --help
```

Exit `0` means all required observations for the selected groups are
complete. Optional readings can be unavailable in a complete report.
Exit `2` means an incomplete report on stdout or invalid usage reported on
stderr with empty stdout. Exit `1` indicates an internal or output error.
Load and PSI averages use scaled integers.

The native readers use confined descriptors and require compatible kernel
support for `openat2`. The Linux group verifies the process-visible procfs
root, including a metadata-only lookup of the kernel's `driver` directory,
before reading metrics. The groups share up to 64 KiB per source, 256 KiB
of source bytes in total, a 16 KiB output limit and a five-second scheduling
and result-acceptance deadline. The reader does not retry when Linux returns
`EINTR`. Synchronous kernel operations can delay exit beyond the deadline.

The block group reads one visible whole device's sysfs `stat` record. Select
a kernel device name from `/sys/block`, such as `nvme0n1`. Partitions are
outside the block group's scope. Reports omit the selected name. Counters
use decimal strings, sectors are 512 bytes, and in-flight I/O is an integer
gauge. Serving the read can update kernel accounting for already-active I/O.
The collector submits no device I/O and changes no device configuration.
An unavailable device or a detected replacement produces an incomplete block
group. A kernel name alone cannot establish physical device continuity.

Native acceptance covers the tested x86-64 runner and disposable Linux
environments in [Testing and validation](TESTING.md). AArch64 and the
controller-relative NVMe layout have no native acceptance evidence.
Diagnostics reports can reveal the kernel release, uptime, system load and
device activity. Store reports locally with restricted access. Review and
redact a separate copy before sharing. The CLI has no automatic upload.

Network Diagnostics is deferred to v0.4.0. The v0.3.0 toolkit provides local,
chain-agnostic infrastructure observations. It has no SMART or NVMe health
commands, active probes, SSH or remote execution, background agents, or
automatic remediation.

## Future roadmap proposals

- Solana and Monad chain-specific adapters, validated against upstream documentation and actual nodes.
- Independent heartbeat observer and opt-in emergency notification channels.
- Documented incident response and integration tests on real validator infrastructure.

## Development

```sh
python3 -m unittest discover -s tests -v
```

Feedback from validator operators is welcome. Please report your Linux distribution, tool version, expected behavior and sanitized output. Do not submit passwords, private keys or sensitive node configuration.

License: MIT (see LICENSE).
