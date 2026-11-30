# Changelog

## 0.2.0-dev — unreleased

- Add offline primary/backup, before/after and historical comparison of JSON schema v2 reports.
- Report per-check status transitions, numeric differences, threshold-policy results and freshness diagnostics with Comparison Schema v1.
- Test the comparator against generated checker reports, including exact disk threshold boundaries, on Python 3.8, 3.10 and 3.12.
- Reject out-of-range or unrepresentable numeric input before rounding and report contradictory disk threshold outcomes.
- Use the same exact decimal values to evaluate minima and detect policy changes, and use integer byte bounds to resolve disk percentage thresholds.
- Ensure the comparator closes input descriptors on failure and escapes control characters in argument errors.

- Treat undecodable system command output as unavailable and continue generating the report.
- Preserve each valid memory measurement when the other is missing or invalid. Partial memory checks still report `UNKNOWN`.
- Mark contradictory memory and disk measurements as `UNKNOWN` and report invalid values as `null`.
- Cover command failures, timeouts, decoding errors and partial memory readings with unit tests that use mocked host measurements.
- Run standard-library `unittest` in GitHub Actions on Python 3.8, 3.10 and 3.12.
- Document JSON schema v2 metric and threshold types, units, ranges and null values.

## 0.1.0 — initial candidate

- Local Linux CPU, memory, disk, time synchronization and optional systemd checks.
- Generic, Solana and Monad report labels; standalone, primary and backup role labels.
- Human-readable and JSON output with explicit unknown states.
- Unit tests and GitHub Actions test workflow.
