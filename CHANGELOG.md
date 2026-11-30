# Changelog

## 0.2.0-dev — unreleased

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
