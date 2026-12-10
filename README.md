# Nodance Validator Toolkit

[![CI](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/license-MIT-blue)

Open-source, local-first infrastructure diagnostics for blockchain validator operators.

## Installation

The v0.2.0 checker and offline comparator use the Python standard library.
The checker runs on Linux without root access. The comparator reads saved
reports and does not require Linux or systemd. The test matrix covers Python
3.8, 3.10, and 3.12. Some systemd queries may be unavailable depending on the host.

Once the `v0.2.0` tag is available, clone it and run the scripts directly.
For the release candidate before publication, use `--branch dev/v0.2.0`
instead.

```sh
git clone --branch v0.2.0 --single-branch https://github.com/Nodance-pro/nodance-validator-toolkit.git
cd nodance-validator-toolkit
python3 nodance_check.py --version
python3 nodance_compare.py --help
```

## v0.2.0 — Linux infrastructure checker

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

## v0.2.0 — offline snapshot comparison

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

## Upgrading from v0.1.0

The checker retains its CLI arguments and exit-code rules. JSON Schema v2
adds the top-level `schema_version` field and per-check `metrics` and
`thresholds` objects while retaining the original fields. Consumers should
check the schema version and allow the added fields.

The comparator requires JSON Schema v2. Collect new snapshots with the
v0.2.0 checker before comparing them. An older v0.1.0 report produces
`UNSUPPORTED_SCHEMA_VERSION` and comparator exit code `3`.

## Standalone Linux diagnostics (development)

`nodance_diagnostics.py` emits informational uptime, kernel release, load
averages, swap and pressure stall information (PSI). Run it from a checkout
with Python 3.8, 3.10 or 3.12.

```sh
python3 nodance_diagnostics.py --group linux
python3 nodance_diagnostics.py --group linux --json
python3 nodance_diagnostics.py --group block --device nvme0n1
python3 nodance_diagnostics.py --group linux --group block --device nvme0n1 --json
python3 nodance_diagnostics.py --help
```

Exit 0 means the required observations are complete. Exit 2 means the report
is incomplete or the arguments are invalid. An incomplete report is written
to stdout. A usage error goes to stderr and leaves stdout empty. Optional
PSI readings can be unavailable in an otherwise complete report. Load and
PSI averages use scaled integers, as described in the
[Diagnostics Report v1 contract](DIAGNOSTICS_CONTRACT.md).

The Linux group uses read-only, confined procfs access on supported
x86-64 or AArch64 kernels. It verifies the process-visible procfs root with a
metadata-only lookup of the kernel's `driver` directory before collecting any
procfs metrics. A five-second scheduling deadline rejects late
observations. The reader does not retry an interrupted metric read when Linux
returns `EINTR`. A kernel restart or a blocked call can delay the command beyond
the deadline.

The block group reads one visible whole device's sysfs `stat` record. Select
a kernel device name from `/sys/block`, such as `nvme0n1`. Partitions are
outside the block group's scope. Reports omit the selected name. Counters use decimal
strings, sectors are 512 bytes, and in-flight I/O is an integer gauge. The
kernel can update accounting for already-active I/O while serving the read.
The collector submits no requests to the selected device and changes no
device configuration. An unavailable or replaced device produces an incomplete
block group. Both groups share the byte limits and scheduling deadline.

The network group is reserved for later work. Use the existing Checker for
Snapshot v2 output and the existing Comparator for offline comparison.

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
