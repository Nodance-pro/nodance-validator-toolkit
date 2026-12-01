"""Regression cases for the CI policy, using disposable Git repositories."""

import json
import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
RUNNER = PROJECT / 'security' / 'scan.py'
CLEAN = b'Security scan completed without findings.\n'
CURRENT = b'Tracked credential or local sensitive artifact paths were found.\n'
HISTORICAL = b'Historical credential or local sensitive artifact paths were found.\n'
CONTENT = b'Gitleaks found potential secrets.\n'
ERROR = b'Security scan could not complete.\n'


class SecurityScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scanner = os.environ.get('NODANCE_GITLEAKS')
        if not scanner:
            raise RuntimeError('Set NODANCE_GITLEAKS to the verified Gitleaks 8.30.1 binary')
        cls.scanner = Path(scanner).resolve()
        result = subprocess.run([str(cls.scanner), 'version'], capture_output=True,
                                timeout=10, check=False)
        if result.returncode or result.stdout.strip() != b'8.30.1':
            raise RuntimeError('Security regressions require Gitleaks 8.30.1')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / 'fixture'
        self.repo.mkdir()
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.startswith(('GIT_', 'GITLEAKS_'))}
        self.environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        self.git('init', '--quiet')
        self.git('config', 'user.name', 'Synthetic fixture')
        self.git('config', 'user.email', 'synthetic@example.invalid')
        shutil.copyfile(PROJECT / '.gitignore', self.repo / '.gitignore')
        self.write('README.md', 'Public URL https://github.com/Nodance-pro/nodance-validator-toolkit\n')
        self.commit('Fixture baseline')

    def run_process(self, args, *, repo=None, environment=None):
        return subprocess.run(args, cwd=repo or self.repo,
                              env=environment or self.environment,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=45, check=False)

    def git(self, *args):
        process = self.run_process(['git', *args])
        if process.returncode:
            self.fail('Git fixture setup failed')
        return process.stdout.strip()

    def write(self, name, data=''):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding='utf-8')

    def commit(self, label):
        self.git('add', '-f', '--', '.')
        self.git('commit', '--quiet', '-m', label)

    def scan(self, message, *, repo=None, scanner=None, environment=None):
        result = self.run_process([sys.executable, '-B', str(RUNNER),
                                   str(scanner or self.scanner)],
                                  repo=repo, environment=environment)
        self.assertEqual(result.returncode, 0 if message == CLEAN else 1)
        # A failing redaction regression must not print the untrusted output.
        self.assertTrue(result.stdout == message, 'Expected a fixed security status message')
        self.assertTrue(result.stderr == b'', 'The runner must suppress diagnostic details')

    def write_token(self, path, *, inline_allow=False):
        rng = random.Random(1602)
        token = 'gh' + 'p_' + ''.join(
            rng.choice(string.ascii_letters + string.digits) for _ in range(36))
        self.write(path, 'GITHUB_TOKEN=' + token +
                   (' # gitleaks:allow\n' if inline_allow else '\n'))

    def test_allowed_nested_templates_public_key_and_fixtures(self):
        for name, value in (
            ('sample/.ENV.Example', 'API_KEY=replace-me\n'),
            ('sample/.env.SAMPLE', 'API_KEY=placeholder\n'),
            ('sample/.env.template', 'EXAMPLE_TOKEN=placeholder\n'),
            ('fixtures/public/ID_ED25519.pub', 'Public key test fixture.\n'),
            ('fixtures/wallet-schema.json', '{}\n'),
            ('docs/validator-keypair.md', 'Public documentation.\n'),
            ('nested/tests/.sensitive-artifacts/example.txt', 'Outside the root rule.\n'),
        ):
            self.write(name, value)
        self.commit('Allowed paths')
        self.scan(CLEAN)

    def test_current_protected_paths_ignore_case_and_accept_nul_framing(self):
        for path in ('nested/.ENV', 'nested/ID_ED25519', 'nested/.CoDeX/aUtH.JsOn',
                     'nested/.AwS/CREDENTIALS', '\n new\tline/.ENV.Production',
                     'TeStS/.SeNsItIvE-ArTiFaCtS/empty', '-leading/Wallet.JSON'):
            with self.subTest(path=path):
                self.write(path)
                self.git('check-ignore', '--no-index', '--', path)
                self.git('add', '-f', '--', path)
                self.scan(CURRENT)
                self.git('rm', '-f', '--', path)

    def test_deleted_empty_sensitive_path_is_found_in_history(self):
        path = '\n nested\tpath/.EnV.Production'
        self.write(path)
        self.commit('Introduce empty sensitive path')
        self.git('rm', '--', path)
        self.commit('Delete empty sensitive path')
        self.scan(HISTORICAL)

    def test_rename_only_then_delete_is_found_in_history(self):
        self.write('harmless.txt', 'Neutral fixture.\n')
        self.commit('Add harmless file')
        self.git('mv', 'harmless.txt', '.env.production')
        self.commit('Rename into sensitive path')
        self.git('rm', '--', '.env.production')
        self.commit('Delete sensitive path')
        self.scan(HISTORICAL)

    def test_move_out_of_protected_path_remains_visible_in_history(self):
        self.write('nested/vote-account-keypair.json')
        self.commit('Add empty protected path')
        self.git('mv', 'nested/vote-account-keypair.json', 'safe-example.json')
        self.commit('Move out of protected path')
        self.scan(HISTORICAL)

    def test_gitleaksignore_config_and_inline_comment_cannot_suppress_token(self):
        self.write_token('nested/token.txt', inline_allow=True)
        self.commit('Add synthetic content')
        report = self.root / 'findings.json'
        result = self.run_process([
            str(self.scanner), 'git', '--ignore-gitleaks-allow', '--redact=100',
            '--no-banner', '--exit-code', '23', '--report-format', 'json',
            '--report-path', str(report), str(self.repo)])
        self.assertEqual(result.returncode, 23)
        findings = json.loads(report.read_text(encoding='utf-8'))
        fingerprints = [item['Fingerprint'] for item in findings if item['RuleID'] == 'github-pat']
        self.assertEqual(len(fingerprints), 1)
        self.git('rm', '--', 'nested/token.txt')
        self.write('.gitleaksignore', fingerprints[0] + '\n')
        self.write('.gitleaks.toml', '[allowlist]\npaths = [".*"]\n')
        self.commit('Delete synthetic content and add attempted suppressions')
        environment = dict(self.environment, GITLEAKS_CONFIG=str(self.repo / '.gitleaks.toml'),
                           GITLEAKS_CONFIG_TOML='[allowlist]\npaths = [".*"]\n')
        self.scan(CONTENT, environment=environment)

    def test_template_still_gets_content_scanning(self):
        self.write_token('example/.ENV.Example')
        self.commit('Add synthetic token in allowed template')
        self.scan(CONTENT)

    def test_path_only_rename_exposes_previously_ignored_content(self):
        # The default config skips SVG. Moving the same bytes to a text path
        # must expose the added content even though Git could infer a rename.
        self.write_token('media.svg')
        self.commit('Add synthetic fixture with ignored extension')
        self.scan(CLEAN)
        self.git('mv', 'media.svg', 'content.txt')
        self.commit('Rename into content-scanned path')
        self.scan(CONTENT)

    def test_git_attributes_cannot_disable_text_patch_scanning(self):
        self.write('.gitattributes', 'fixture.txt -diff\n')
        self.write_token('fixture.txt')
        self.commit('Add synthetic content marked binary')
        self.scan(CONTENT)

    def test_second_parent_history_is_scanned(self):
        clean = self.git('rev-parse', 'HEAD').decode('ascii')
        tree = self.git('rev-parse', 'HEAD^{tree}').decode('ascii')
        self.write_token('side.txt')
        self.commit('Side commit with synthetic content')
        side = self.git('rev-parse', 'HEAD').decode('ascii')
        merged = self.git('commit-tree', tree, '-p', clean, '-p', side,
                          '-m', 'Synthetic merge with clean tree').decode('ascii')
        self.git('switch', '--quiet', '--detach', merged)
        self.scan(CONTENT)

    def test_merge_only_sensitive_path_is_scanned_after_deletion(self):
        first = self.git('rev-parse', 'HEAD').decode('ascii')
        self.write('safe.txt', 'Second benign revision.\n')
        self.commit('Side revision')
        second = self.git('rev-parse', 'HEAD').decode('ascii')
        path = 'merge-only/.env'
        self.write(path)
        self.git('add', '-f', '--', path)
        tree = self.git('write-tree').decode('ascii')
        merged = self.git('commit-tree', tree, '-p', first, '-p', second,
                          '-m', 'Synthetic merge introduces an empty path').decode('ascii')
        self.git('switch', '--quiet', '--detach', merged)
        self.git('rm', '--', path)
        self.commit('Delete merge-only protected path')
        self.scan(HISTORICAL)

    def test_invalid_policy_and_missing_scanner_fail_closed(self):
        self.scan(ERROR, scanner=self.root / 'missing-scanner')
        self.write('.gitignore', '# BEGIN credential path policy\n# END credential path policy\n')
        self.scan(ERROR)

    def test_scanner_nonfinding_failure_is_redacted_and_fails_closed(self):
        scanner = self.root / 'failing-scanner'
        scanner.write_text('#!/bin/sh\necho untrusted-stdout\necho untrusted-stderr >&2\nexit 7\n')
        scanner.chmod(0o700)
        self.scan(ERROR, scanner=scanner)

    def test_shallow_history_fails_closed(self):
        self.write('safe.txt', 'Second benign revision.\n')
        self.commit('Benign second revision')
        clone = self.root / 'shallow'
        result = self.run_process(['git', 'clone', '--quiet', '--depth=1',
                                   self.repo.as_uri(), str(clone)])
        self.assertEqual(result.returncode, 0)
        self.scan(ERROR, repo=clone)


if __name__ == '__main__':
    unittest.main()
