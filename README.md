# Nodance Validator Toolkit

[![CI](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Nodance-pro/nodance-validator-toolkit/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/license-MIT-blue)

Open-source, local-first infrastructure diagnostics for blockchain validator operators.

## v0.1.0 — Linux infrastructure checker

This initial release inventories logical CPUs and memory, checks free space on a selected filesystem, queries system time synchronization and optionally inspects one systemd unit. It runs on Linux with Python 3.8+ and requires no third-party Python packages or root access. Some systemd queries may be unavailable depending on the host.

```sh
python3 nodance_check.py
python3 nodance_check.py --chain solana --role backup --disk-path / --json
python3 nodance_check.py --chain monad --role primary
```

`--chain` and `--role` are labels only. The offline comparator can compare saved snapshots. Blockchain-specific checks and emergency notifications are outside the current toolkit. This release does not certify readiness or authorize failover.

### Configurable checks

Use `--disk-path` to select the actual ledger/state filesystem. The default warning threshold is 15% free space (a configurable heuristic, not a blockchain requirement). Use `--min-cpu`, `--min-ram-gib`, `--min-disk-gib`, and `--min-disk-percent` to specify your own thresholds. CPU and RAM are informational unless minimum values are provided. Use `--service UNIT` to check your actual systemd unit. An active unit is not proof of consensus participation.

### Output and exit codes

`--json` emits a structured local report. Statuses: PASS, INFO, SKIP, WARN, UNKNOWN. Overall NO_WARNINGS means no warning or unknown among executed checks, not a healthy validator certification. WARN takes precedence over INCOMPLETE; inspect individual results.

- 0: no warnings or unknown results
- 1: at least one warning
- 2: incomplete check or invalid CLI usage

### Security and privacy

Read-only checks. No outbound requests, telemetry, remote login, credential collection, key file access, automatic remediation or failover. No hostname, service name, or selected filesystem path is printed. Reports still reveal operational metadata; review before sharing. No secrets should be included in issue reports. This tool has not undergone an independent security audit.

## v0.2.0-dev — offline snapshot comparison

Pass two local [JSON schema v2](JSON_SCHEMA.md) reports to the comparator.
Use `primary-backup` for different validator roles, `before-after` for a
maintenance or configuration change, or `over-time` for historical snapshots.
All modes require the same chain label. The temporal modes also require the
same role and a strictly later timestamp on the right.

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

### Roadmap

- Solana and Monad chain-specific adapters, validated against upstream documentation and actual nodes.
- Independent heartbeat observer and opt-in emergency notification channels.
- Documented incident response and integration tests on real validator infrastructure.

### Development

```sh
python3 -m unittest discover -s tests -v
```

Feedback from validator operators is welcome. Please report your Linux distribution, tool version, expected behavior and sanitized output. Do not submit passwords, private keys or sensitive node configuration.

License: MIT (see LICENSE).
