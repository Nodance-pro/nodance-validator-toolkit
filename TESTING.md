# Testing and validation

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
