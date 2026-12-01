# Security policy

## Supported releases

Security fixes target the latest published release line. The currently
supported release is v0.2.0. Upgrade older installations to the latest
release and regenerate snapshots when required by the report schema.

## Reporting a vulnerability

Use **Report a vulnerability** on the repository's [Security tab](https://github.com/Nodance-pro/nodance-validator-toolkit/security)
if private vulnerability reporting is enabled. If it is unavailable, open a
public issue asking how to report a security concern privately. Keep the
public request generic. Provide reproduction details only after a private
route has been established. Never include a live token, key, credential,
private infrastructure identifier, or unredacted report.

If a credential may have been exposed, revoke or rotate it through its
issuer and review its usage. Removing a file or rewriting Git history
cannot revoke copies of a credential.

## Credential handling

Run development and integration tests in isolated environments with
synthetic, non-functional credentials. Keep production validator keys,
wallet recovery phrases, SSH private keys, and API credentials in
approved stores outside the repository. Keep validator signing material
out of development environments and CI. The checker and comparator work
with local infrastructure measurements and saved snapshots. They have no
need for signing keys, wallet credentials, or remote access.

Environment templates may contain placeholders. Ordinary fixture files and
public `.pub` files are allowed. Keep sensitive local test artifacts in
`tests/.sensitive-artifacts/` or outside the checkout. Review reports before
sharing because they may reveal operational measurements.

## Repository checks

The [secret scanning workflow](.github/workflows/secret-scan.yml) checks
pull requests and pushes with read-only repository permissions. It rejects
protected paths in the current index and every commit reachable from the
checked-out revision, including deleted files. Both path checks use the
marked section of `.gitignore`, including explicit case-insensitive spelling
and exceptions for templates. Git paths are passed with NUL separators.
Disabling rename detection exposes both the old and new paths to the
policy. Empty files are checked by name independently of content scanning.

[The scanner runner](security/scan.py) copies the checked-out history into
a temporary bare Git repository. The Gitleaks version and SHA-256 are pinned
in the workflow. The runner uses a generated config containing the pinned
binary's built-in rules and a temporary empty ignore file. Repository
`.gitleaks.toml`, `.gitleaksignore`, ambient Gitleaks config variables,
baseline reports, and per-line `gitleaks:allow` comments cannot opt files out.
Built-in rule allowlists still apply. The workflow suppresses raw scanner
output and emits no finding artifacts or credential values.

The workflow also runs synthetic security regressions. To run them locally
with the same verified Gitleaks 8.30.1 binary, use

```sh
NODANCE_GITLEAKS=/absolute/path/to/verified/gitleaks \
  python3 -B -m unittest discover -s security/tests -v
```

Git ignore rules limit accidental staging. Git can still track these files
when explicitly forced or when they are already tracked. Detection rules
can miss unusual, encoded, encrypted, or binary credentials. A clean scan
does not establish that historical copies, external artifacts, or other
repositories are clear. Scans cover Git file changes reachable from the
selected revision. Commit messages, unreachable revisions, and the contents
of submodule repositories are outside this check. A finding may be a false
positive. Review it in an isolated environment without pasting the matched
content into issues or logs. The workflow, runner, regression tests, and
marked ignore rules are the trusted policy. A contributor who can modify
that policy can alter the check. Require trusted review of policy changes.
A required status check alone does not protect a repository-controlled
workflow from modification. An externally controlled workflow can provide
an independent check. Fork PRs use the ordinary
`pull_request` event with a read-only token and checkout credential
persistence disabled.
