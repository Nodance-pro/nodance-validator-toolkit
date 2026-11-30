# Comparison Schema v1

`nodance_compare.py --json` emits one UTF-8 JSON object with
`comparison_schema_version: 1`. The two input files use [snapshot schema
v2](JSON_SCHEMA.md). The checker and comparator have separate schemas and
exit-code contracts.

## Inputs and validation

The comparator reads two regular local UTF-8 files, each at most 1 MiB. It
rejects symlinks in the final path component, directories, devices and pipes.
On POSIX it also opens files nonblocking and checks the opened descriptor
before constructing a file object. Reports with invalid JSON, repeated keys,
excessive nesting (over 64 levels), oversized integers (over 309 decimal
digits), or non-finite numbers are rejected. Decimal tokens in JSON and
numeric CLI minimums are limited to 1024 characters.

The comparator checks ranges on the original decimal values. It accepts
integer values within its finite numeric range and decimal values whose
shortest binary64 JSON representation has the same decimal value. An
integral decimal that cannot round-trip as a float is emitted as an exact
JSON integer. A nonzero token that would round to zero or a token that would
round to infinity is rejected. A fractional value that would change on a
JSON round trip is rejected with `UNSUPPORTED_NUMERIC_PRECISION` for known
JSON fields, or with a CLI usage error for a command-line minimum. Booleans
are distinct from numbers, and zero remains valid where the field permits it.

CPU, RAM, free GiB and percentage minima are compared using the exact decimal
values published in the input or supplied on the command line. Equality
meets the minimum. Reported and applied thresholds remain JSON numbers
representing those same values. Informational metric deltas use ordinary
floating-point arithmetic for non-integer values. Decimal validation does
not recover precision that the source checker or filesystem did not record.

A report must have integer `schema_version: 2`, string `version`,
`timestamp_utc`, `chain_label`, `role`, `scope` and `status`, and an array
`checks`. Each check must provide a string `check`, `status` and `detail`
and object-valued `metrics` and `thresholds`. The source report and known
check statuses must be values documented in snapshot schema v2. Source
`version` values may differ. Repeated check identifiers are rejected. Unknown
checks are counted and ignored, and unknown fields in known objects are
ignored. Pre-v2 reports and future schema versions are rejected.

Known metrics and thresholds follow the types and ranges in snapshot schema
v2. An absent metric, an explicit `null`, zero and `false` have distinct
meanings. Known core checks with missing or null metrics are incomplete.
Available measurements in a partial check can still participate in numerical
comparisons and threshold evaluation. Contradictory numeric measurements are
input errors. When all disk measurements are supplied, a coarse input
check allows 0.000001 percentage points between the reported percentage
and the ratio of the reported GiB values. This allowance does not decide
whether a percentage minimum is met.

The checker divides each integer byte count by 2³⁰ and independently
computes `100 * free_bytes / total_bytes`. Each division rounds once to
binary64. The comparator reconstructs the possible integer byte ranges
from the binary64 rounding intervals of the two published GiB values,
including ties-to-even. It derives the minimum and maximum possible checker
percentages from those bounds. If the bounds lie on one side of the
configured threshold, the reported outcome must agree. If they straddle
the threshold, the reported percentage must be reproducible from a
concrete pair of admissible byte counts. The comparator checks a fixed
number of candidates using exact arithmetic. If it cannot find a witness,
it treats the outcome as uncertain. For published GiB values with no
checker-compatible byte counts, it uses the exact ratio of the published
decimal volumes to check the threshold outcome.

Disagreement or unresolved uncertainty at the threshold produces
`DISK_THRESHOLD_CONFLICT`. The percentage requirement is unevaluable and
the comparison is incomplete unless another requirement produces a warning.
The reported percentage remains in the output, and an independent GiB
minimum still applies. A genuine snapshot whose original counts cannot
be confirmed with the bounded witness search may also be incomplete near
a threshold.

All pairs require identical supported `chain_label` values. The
`primary-backup` mode requires roles `primary` then `backup`.
`before-after` and `over-time` require equal roles and a strictly later
right timestamp. Timestamps use ISO 8601 with seconds, optional fractional
seconds up to six digits and a suffix of `Z` or `+00:00`. Output timestamps
are normalized to UTC with `+00:00`.

Primary/backup defaults allow each snapshot to be up to 86400 seconds old
and the snapshots to be up to 3600 seconds apart. The temporal modes have
no default maximum age or gap. All modes default to 300 seconds of future
tolerance. Equality at these limits is accepted. These defaults are intended
for general infrastructure comparison. They do not define a policy for
real-time failover decisions.

## Source status and comparison policy

Source statuses are copied from the validated snapshot. Policy statuses are
evaluated from the known measurements and the selected policy. When the
comparator can determine what the checker would have reported and the
source status differs, it emits `SOURCE_STATUS_MISMATCH`. A source `PASS`
cannot override a policy violation. A source `WARN` alone does not cause a
policy violation. A core source `UNKNOWN` or `SKIP` still signals
incompleteness even if a particular threshold can be evaluated. The source
report's overall status appears in input metadata for context.

With `reported`, minima apply on the side that reported them. An explicit
`null` minimum is unconfigured. A missing expected minimum makes reported
policy evaluation incomplete. With `common`, at least one explicit minimum
is required and applies to both sides. Unspecified common minima are
represented as `null` in the applied thresholds. Original thresholds are
retained for context. The comparator uses the same exact decimal values for
threshold equality and minimum evaluation. For example, `15`, `15.0` and
`1.5e1` express the same minimum. Missing thresholds, explicit `null` and
zero remain distinct. Different applied thresholds prevent a temporal
regression or improvement classification for that check, even when both
values map to the same binary float.

NTP evaluates the local synchronization flag. Systemd is informational
unless an expectation is provided for the relevant side. With an expectation,
an unconfigured or unavailable unit makes the check incomplete. A loaded
unit with an available active state that differs from the expectation
produces a policy warning. The source checker considers an inactive unit a
warning. With an explicit `inactive` expectation the comparator can return
a policy `PASS`. An explicit contradiction between `configured` and the
source `SKIP` status, or an unconfigured service with non-null state values,
is an input error.

Primary/backup warnings apply to both sides. In temporal modes, a violation
on the left is historical context with severity `info`. A violation on the
right is a warning. Missing core data on either side signals incompleteness.

## Output object

| Field | Type | Meaning |
| --- | --- | --- |
| `comparison_schema_version` | integer | Always `1` |
| `mode` | string | Requested comparison mode |
| `status` | string | `NO_WARNINGS`, `WARN`, `INCOMPLETE` or `INPUT_ERROR` |
| `exit_code` | integer | Process exit code for this result |
| `inputs` | object | `left` and `right` input metadata, or `null` for a side that could not be loaded and validated |
| `policy` | object | Effective mode, `threshold_policy`, `max_age_seconds`, `max_gap_seconds`, `future_tolerance_seconds`, `common_minimums` and `expected_service` |
| `checks` | array | Results in order `cpu`, `memory`, `disk`, `time_sync`, `service`. Empty if a file, compatibility or freshness failure prevents comparison. |
| `diagnostics` | array | Structured reasons in deterministic order |

Input metadata includes `schema_version`, `timestamp_utc`, `role`,
`chain_label` and the source report's `status`. Comparison diagnostics
contain neither input filenames nor raw report text. Metrics include
operational data and should be handled accordingly.

Each check result contains `check`, `source_status`, `policy_status`,
`classification`, `reported_thresholds`, `applied_thresholds` and
`metrics`. Status and threshold objects have `left` and `right` keys.
A missing source check uses a null source status. Policy statuses use
`PASS`, `WARN`, `UNKNOWN`, `INFO` or `SKIP`.

Classifications are `UNCHANGED`, `STATUS_CHANGE`, `COVERAGE_CHANGE`,
`POLICY_DIFFERENCE`, `REQUIREMENT_DIFFERENCE`, `REGRESSION` and
`IMPROVEMENT`. A change in metric availability or a transition into or out
of missing, unknown or skipped coverage takes precedence over a policy
difference. With equal applied
rules, `PASS → WARN` is a regression and `WARN → PASS` is an improvement in
temporal modes. In primary/backup mode these transitions are requirement
differences. `UNCHANGED` describes statuses, so measurements may still differ.
For example, a disk check can remain `WARN → WARN` when it moves from
violating a free-GiB minimum to violating a free-percent minimum. Consumers
that track individual requirements must inspect diagnostics by side and
code in addition to the aggregate classification.

All metric objects include `left` and `right` values. Numeric metric objects
also include `absolute_delta` (right minus left), `delta_unit` (`count`,
`GiB` or `percentage_points`), `relative_delta_percent` and `delta_reason`.
Relative deltas use the left value as denominator and are omitted as
`null` for `free_percent`. For unavailable operands, a zero denominator,
or an unrepresentable relative difference, the comparator sets a reason
of `UNAVAILABLE_LEFT`, `UNAVAILABLE_RIGHT`, `UNAVAILABLE_BOTH`,
`ZERO_BASELINE` or `RELATIVE_DELTA_OUT_OF_RANGE` as applicable. Boolean and
string metrics have `changed` instead, which is `null` when either
operand is unavailable.

### Diagnostics and exits

Every diagnostic has `code`, `severity`, `side`, `check` and `metric`.
Context fields may be `null`. Selected codes add a threshold, a known
expected state or status, an elapsed time, or a count. Consumers should use
codes rather than the wording of text output.

| Class | Codes |
| --- | --- |
| File and JSON | `FILE_READ_ERROR`, `NOT_REGULAR_FILE`, `INPUT_TOO_LARGE`, `INVALID_UTF8`, `MALFORMED_JSON`, `DUPLICATE_JSON_KEY`, `INVALID_NUMBER`, `JSON_TOO_DEEP` |
| Snapshot and check shape | `UNSUPPORTED_SCHEMA_VERSION`, `INVALID_REPORT`, `INVALID_CHAIN_LABEL`, `INVALID_ROLE`, `INVALID_REPORT_STATUS`, `INVALID_TIMESTAMP`, `INVALID_CHECK`, `INVALID_CHECK_STATUS`, `DUPLICATE_CHECK`, `UNKNOWN_CHECKS_IGNORED` |
| Metric and threshold validation | `INVALID_METRIC`, `INVALID_THRESHOLD`, `UNSUPPORTED_NUMERIC_PRECISION`, `INCONSISTENT_METRICS`, `INCONSISTENT_DISK_PERCENT`, `INCONSISTENT_SERVICE_CONFIGURATION` |
| Pair compatibility and freshness | `CHAIN_MISMATCH`, `PRIMARY_BACKUP_ROLE_MISMATCH`, `TEMPORAL_ROLE_MISMATCH`, `TIMESTAMP_ORDER`, `SNAPSHOT_IN_FUTURE`, `SNAPSHOT_TOO_OLD`, `SNAPSHOT_GAP_TOO_LARGE` |
| Coverage and source context | `MISSING_CHECK`, `MISSING_METRIC`, `NULL_METRIC`, `MISSING_THRESHOLD`, `REQUIREMENT_UNEVALUABLE`, `DISK_THRESHOLD_CONFLICT`, `SOURCE_CHECK_UNAVAILABLE`, `SOURCE_STATUS_MISMATCH`, `REPORTED_THRESHOLDS_DIFFER`, `SERVICE_UNAVAILABLE` |
| Policy violations | `BELOW_MIN_LOGICAL_CPUS`, `BELOW_MIN_TOTAL_GIB`, `BELOW_MIN_FREE_GIB`, `BELOW_MIN_FREE_PERCENT`, `NTP_NOT_SYNCHRONIZED`, `UNEXPECTED_SERVICE_STATE` |

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `NO_WARNINGS` | No applicable warning or incomplete required data |
| 1 | `WARN` | An applicable requirement was violated |
| 2 | `INCOMPLETE` | Freshness limits were exceeded or required evidence is incomplete |
| 3 | `INPUT_ERROR` | Invalid arguments, unreadable input, invalid data or incompatible snapshots |

Input errors take precedence and prevent evaluation. Freshness failures also
prevent evaluation and result in `INCOMPLETE`. In an evaluated pair, warnings
take precedence over incompleteness. Both diagnostics remain visible in that
case. Invalid CLI syntax exits with code 3 and usage on stderr, even with
`--json`. Externally supplied control characters in argument errors are
displayed as escapes.

Snapshot labels and generic infrastructure measurements cannot establish node
identity, blockchain consensus health, signing safety or failover readiness.
