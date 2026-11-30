# JSON Report Schema

## Schema version 2

Schema v2 is the checker report format for Nodance Validator Toolkit v0.2.0.

Schema version 2 extends the original infrastructure report with structured metrics and configurable thresholds for machine-readable infrastructure comparison.

## Report fields

| Field | JSON type | Description |
| --- | --- | --- |
| `version` | string | Toolkit version |
| `schema_version` | integer | Report schema version, currently `2` |
| `timestamp_utc` | string | Report generation time in ISO 8601 with a UTC offset of `+00:00` |
| `chain_label` | string | `generic`, `solana` or `monad` |
| `role` | string | `primary`, `backup` or `standalone` |
| `scope` | string | Diagnostic scope |
| `status` | string | Overall report status |
| `checks` | array | Infrastructure check results |

## Check structure

| Field | JSON type | Description |
| --- | --- | --- |
| `check` | string | Check identifier |
| `status` | string | Individual check status |
| `detail` | string | Human-readable description |
| `metrics` | object | Structured measurements |
| `thresholds` | object | Configured minimums |

## Supported metrics

Numeric measurements are finite. One GiB equals 1,073,741,824 bytes. The Linux memory readings labeled `kB` are in KiB and are converted to GiB.

| Check | Metric | JSON type | Unit and valid values |
| --- | --- | --- | --- |
| `cpu` | `logical_cpus` | integer or null | Logical CPUs, at least 1 when known |
| `memory` | `total_gib` | number or null | GiB, greater than 0 when known |
| `memory` | `available_gib` | number or null | GiB, at least 0 and at most the total memory when both values are known |
| `disk` | `total_gib` | number or null | GiB, greater than 0 when known |
| `disk` | `free_gib` | number or null | GiB, from 0 through the total size of the selected filesystem |
| `disk` | `free_percent` | number or null | Percent of total filesystem capacity, from 0 through 100 |
| `time_sync` | `ntp_synchronized` | boolean or null | `true` for synchronized, `false` for unsynchronized |
| `service` | `configured` | boolean | `true` when an optional systemd unit was supplied |
| `service` | `load_state` | string or null | Systemd `LoadState` value, such as `loaded` or `not-found` |
| `service` | `active_state` | string or null | Systemd `ActiveState` value, such as `active` or `inactive` |

A metric is `null` when its value is unavailable, invalid, or skipped. Zero and `false` are measured values.

If one memory measurement is missing or invalid on its own, the other retains its value and the check reports `UNKNOWN`. If available memory exceeds total memory, the check reports `UNKNOWN` and retains the total while setting `available_gib` to `null`.

The three disk metrics describe the same filesystem measurement. If the measurement is unavailable, invalid, or inconsistent, the check reports `UNKNOWN` and all three disk metrics are `null`.

An unconfigured service has status `SKIP`, `configured: false` and two `null` state metrics.

## Configurable thresholds

| Check | Threshold | JSON type | Unit and valid values |
| --- | --- | --- | --- |
| `cpu` | `min_logical_cpus` | number or null | Logical CPUs, finite and at least 0 |
| `memory` | `min_total_gib` | number or null | GiB of total memory, finite and at least 0 |
| `disk` | `min_free_gib` | number or null | GiB of free space, finite and at least 0 |
| `disk` | `min_free_percent` | number | Percent free, finite and from 0 through 100, default 15 |

A `null` threshold means no minimum was configured for that field. Zero is a configured minimum. The time synchronization and service checks have empty `thresholds` objects.

## Check statuses

* INFO: Informational measurement.
* PASS: Configured check passed.
* WARN: A requirement was not satisfied.
* UNKNOWN: Check could not be completed.
* SKIP: Optional check was not configured.

## Overall status and exit codes

| Status | Exit code |
| --- | --- |
| `NO_WARNINGS` | 0 |
| `WARN` | 1 |
| `INCOMPLETE` | 2 |

WARN takes precedence over UNKNOWN when determining the overall report status.

## Compatibility

Existing report fields are retained from v0.1.0.

Consumers should inspect `schema_version` before processing structured
metrics. Reports from v0.1.0 lack the version field and the per-check
`metrics` and `thresholds` objects. Collect new snapshots with the v0.2.0
checker for use with the comparator. The comparator rejects v0.1.0 reports
with `UNSUPPORTED_SCHEMA_VERSION`.

## Validation

See [Testing and validation](TESTING.md) for the v0.2.0 acceptance results
and the historical v0.1.0 validation.

## Privacy and limitations

Reports do not include private keys, SSH credentials, hostnames, configured filesystem paths or systemd unit names.

Infrastructure reports may still contain operational information and should be shared carefully.

Chain labels do not indicate blockchain-specific validation.

This schema does not certify validator readiness or safe failover.

## Snapshot comparison

`nodance_compare.py` compares two saved schema v2 snapshots offline. Its
output uses the separate [Comparison Schema v1](COMPARISON_SCHEMA.md).
