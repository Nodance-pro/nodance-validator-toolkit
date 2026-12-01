"""Check Git paths and history without logging filenames or finding contents."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

START = b'# BEGIN credential path policy'
END = b'# END credential path policy'
HISTORY_DIFF = ('--full-history', '--root', '--no-renames',
                '--diff-merges=first-parent')
SCAN_FINDING = 23


class ScanError(Exception):
    """An incomplete security check."""


def command(args, directory, environment, *, data=None, allowed=(0,), timeout=45):
    result = subprocess.run(args, cwd=directory, env=environment, input=data,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout, check=False)
    if result.returncode not in allowed:
        raise ScanError
    return result


def path_rules(repo):
    policy = repo / '.gitignore'
    if policy.is_symlink() or not policy.is_file():
        raise ScanError
    lines = policy.read_bytes().splitlines()
    if lines.count(START) != 1 or lines.count(END) != 1:
        raise ScanError
    rules = lines[lines.index(START) + 1:lines.index(END)]
    if not any(line and not line.startswith((b'#', b'!')) for line in rules):
        raise ScanError
    return b'\n'.join(rules) + b'\n'


def has_protected_paths(matcher, environment, paths):
    if not paths:
        return False
    result = command(['git', 'check-ignore', '--no-index', '-z', '--stdin'],
                     matcher, environment, data=paths, allowed=(0, 1))
    return result.returncode == 0


def scan(repo, scanner, scratch):
    # Keep transport settings local and ignore ambient Git and scanner overrides.
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('GIT_', 'GITLEAKS_'))}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_NO_REPLACE_OBJECTS='1', GIT_TERMINAL_PROMPT='0')
    def git(*args):
        return command(['git', *args], repo, environment).stdout

    if git('rev-parse', '--is-shallow-repository').strip() != b'false':
        raise ScanError
    revision = git('rev-parse', '--verify', 'HEAD').strip()
    matcher = scratch / 'path-policy'
    matcher.mkdir()
    command(['git', 'init', '--quiet'], matcher, environment)
    (matcher / '.gitignore').write_bytes(path_rules(repo))
    current = git('ls-files', '--cached', '-z')
    if has_protected_paths(matcher, environment, current):
        return 'Tracked credential or local sensitive artifact paths were found.'

    # A bare object store has no checked-out config, ignore file or attributes.
    history = scratch / 'history.git'
    history.mkdir()
    command(['git', 'init', '--bare', '--quiet'], history, environment)
    command(['git', '-c', 'protocol.file.allow=always', 'fetch', '--no-tags',
             '--no-recurse-submodules', str(repo), revision.decode('ascii')],
            history, environment)
    fetched = command(['git', 'rev-parse', '--verify', 'FETCH_HEAD'],
                      history, environment).stdout.strip()
    if fetched != revision:
        raise ScanError
    paths = command(['git', 'log', *HISTORY_DIFF, '--format=', '--name-only', '-z',
                     'FETCH_HEAD'], history, environment).stdout
    if has_protected_paths(matcher, environment, paths):
        return 'Historical credential or local sensitive artifact paths were found.'

    config = scratch / 'rules.toml'
    config.write_text('[extend]\nuseDefault = true\n', encoding='utf-8')
    ignore = scratch / 'empty.ignore'
    ignore.touch()
    options = ' '.join((*HISTORY_DIFF, '--text', '--no-textconv', '--no-ext-diff', 'FETCH_HEAD'))
    result = command([str(scanner), 'git', '--log-opts=' + options,
                      '--config', str(config), '--gitleaks-ignore-path', str(ignore),
                      '--ignore-gitleaks-allow', '--redact=100', '--no-banner',
                      '--exit-code', str(SCAN_FINDING), str(history)],
                     scratch, environment, allowed=(0, SCAN_FINDING), timeout=90)
    if result.returncode == SCAN_FINDING:
        return 'Gitleaks found potential secrets.'
    return None


def main():
    if len(sys.argv) != 2:
        print('Usage: python3 security/scan.py /path/to/verified/gitleaks')
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix='nodance-security-') as name:
            finding = scan(Path.cwd(), Path(sys.argv[1]).resolve(), Path(name))
    except (OSError, UnicodeError, subprocess.SubprocessError, ScanError):
        print('Security scan could not complete.')
        return 1
    if finding:
        print(finding)
        return 1
    print('Security scan completed without findings.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
