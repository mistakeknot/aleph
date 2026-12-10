import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import pack_scan as scan


class LeakTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.patterns = self.root / 'patterns.tsv'
        self.patterns.write_text('operator\ttext\talex@devbox\tsynthetic identity\n')
        self.rules = scan.patterns(self.patterns)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], stderr=subprocess.STDOUT).decode().strip()

    def repo(self):
        self.git('init', '-q')
        self.git('config', 'user.name', 'Alex')
        self.git('config', 'user.email', 'alex@example.invalid')
        (self.root / 'file').write_text('base')
        self.git('add', 'file')
        self.git('commit', '-qm', 'base')
        return self.git('rev-parse', 'HEAD')

    def commit(self, text):
        (self.root / 'file').write_text(text)
        self.git('add', 'file')
        self.git('commit', '-qm', 'change')
        return self.git('rev-parse', 'HEAD')

    def test_g1_intermediate_tree_and_message(self):
        self.rules.bead_prefix = 'alex'
        self.rules.append(('identity', 'text', __import__('re').compile(r'\balex\b')))
        scan.scan_message(b'Work alex-abc.2', self.rules, 'message')
        with self.assertRaises(scan.Leak):
            scan.scan_bytes(b'Work alex-abc.2', self.rules, 'candidate')
        base = self.repo()
        self.commit('alex@devbox')
        head = self.commit('clean')
        with self.assertRaises(scan.Leak):
            scan.scan_range(self.root, base + '..' + head, self.rules)
        clean = self.git('rev-parse', 'HEAD')
        self.git('commit', '--allow-empty', '-qm', 'alex@devbox')
        with self.assertRaises(scan.Leak):
            scan.scan_range(self.root, clean + '..HEAD', self.rules)

    def test_g2_creation_and_edit_exact_text(self):
        scan.scan_bytes(b'Generated with GPT-6.1 Sol', self.rules, 'attribution')
        for text in ['body ' + 'thr_' + 'a' * 10, 'edit ' + 'LM' + '-42']:
            with self.assertRaises(scan.Leak):
                scan.scan_bytes(text.encode(), self.rules, 'PR')
        receipt = {'mode': 'text', 'text_sha256': scan.sha(b'clean'), 'patterns_sha256': self.rules.digest, 'private': True, 'status': 'clean'}
        scan.verify_text_receipt(receipt, b'clean', self.rules)
        with self.assertRaises(ValueError):
            scan.verify_text_receipt(receipt, b'edited', self.rules)

    def test_g4_private_receipt_exact_range(self):
        base = self.repo()
        head = self.commit('clean')
        receipt = scan.scan_range(self.root, base + '..' + head, self.rules)
        scan.verify_receipt(receipt, base, head, self.rules)
        for bad in [{}, dict(receipt, head=base), dict(receipt, private=False), dict(receipt, patterns_sha256='0' * 64)]:
            with self.assertRaises(ValueError):
                scan.verify_receipt(bad, base, head, self.rules)

    def test_g5_retained_then_reintroduced(self):
        self.repo()
        self.commit('alex@devbox')
        base = self.commit('clean')
        clean = self.commit('also clean')
        scan.scan_range(self.root, base + '..' + clean, self.rules)
        bad = self.commit('alex@devbox')
        with self.assertRaises(scan.Leak):
            scan.scan_range(self.root, base + '..' + bad, self.rules)

    def test_manifest_requires_owner_and_exact_coverage(self):
        manifest = self.root / 'export.manifest'
        path = self.root / 'candidate'
        path.write_text('alex@devbox')
        manifest.write_text('candidate\tready\t\n')
        with self.assertRaises(ValueError):
            scan.scan_manifest(self.root, manifest, self.rules)
        manifest.write_text('candidate\tready\tS1\n')
        with self.assertRaises(scan.Leak):
            scan.scan_manifest(self.root, manifest, self.rules)
        manifest.write_text('candidate\tpending\tS3\n')
        self.assertEqual(scan.scan_manifest(self.root, manifest, self.rules)['pending'], ['candidate'])

    def test_instance_denies_ports_home_and_steward_domains(self):
        source = (ROOT / 'tests/fixtures/alex-full.toml').read_text()
        source = source.replace('project_name = "Loom"', 'project_name = "Workshop"').replace('task_prefix = "LM"', 'task_prefix = "AX"').replace('maintenance', 'field-care')
        fixture = __import__('orch_config').read_toml(source.encode())
        source = source.replace(fixture['bb']['server_url'], 'http://127.0.0.1:45671/status').replace(fixture['services']['project_server']['listen'], '127.0.0.1:45672')
        instance = self.root / 'instance.toml'
        instance.write_text(source)
        rules = scan.patterns(self.patterns, instance)
        for literal in ['45671', '45672', 'Workshop', 'AX', 'field-care', 'Shop']:
            with self.subTest(literal=literal), self.assertRaises(scan.Leak):
                scan.scan_bytes(literal.encode(), rules, 'candidate')

    def test_g_rule_for_instance_ruling_prefix_all_digit_lengths(self):
        instance = self.root / 'instance.toml'
        source = (ROOT / 'tests/fixtures/alex-full.toml').read_text().replace('id_prefix = "r"', 'id_prefix = "zx"')
        instance.write_text(source)
        rules = scan.patterns(self.patterns, instance)
        for value in ['zx1', 'ZX12', 'Zx1234', 'zX12345678901234567890']:
            with self.subTest(value=value), self.assertRaises(scan.Leak):
                scan.scan_bytes(('ruling ' + value).encode(), rules, 'synthetic')
        for value in ['azx123', 'zx123b', 'zx']:
            scan.scan_bytes(value.encode(), rules, 'boundary')

    def test_instance_rules_only_deny_supplied_service_ports(self):
        source = (ROOT / 'templates/operator.example.toml').read_text()
        source = source.replace('[services.project_server]', '[services.preview]')
        listen = tomllib.loads(source)['services']['preview']['listen']
        instance = self.root / 'instance.toml'
        instance.write_text(source.replace(listen, '127.0.0.1:45672'))
        rules = scan.patterns(self.patterns, instance)
        scan.scan_bytes(listen.encode(), rules, 'public default')
        with self.assertRaises(scan.Leak):
            scan.scan_bytes(b'45672', rules, 'operator override')


if __name__ == '__main__':
    unittest.main()
