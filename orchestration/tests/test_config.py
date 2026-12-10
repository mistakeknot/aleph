import copy
import json
import os
from pathlib import Path
import pwd
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import orch_config as c
import orch_platform as platform


class ConfigTests(unittest.TestCase):
    def setUp(self):
        host = patch.object(platform, 'host_name', return_value='devbox')
        host.start()
        self.addCleanup(host.stop)
        self.source = (ROOT / 'templates/operator.example.toml').read_bytes()
        self.user = pwd.getpwuid(os.getuid())

    def parse(self, source=None):
        with patch.object(platform, 'account', return_value=self.user):
            return c.normalize(source or self.source)

    def test_examples(self):
        for name in ['templates/operator.example.toml', 'tests/fixtures/alex-full.toml']:
            result = self.parse((ROOT / name).read_bytes())
            self.assertEqual(result['operator']['id'], 'alex')
            self.assertTrue(result['bb']['data_dir'].startswith(self.user.pw_dir))
            self.assertEqual(result['source_sha256'], c.sha((ROOT / name).read_bytes()))

    def test_public_loopback_endpoints(self):
        for name in ['templates/operator.example.toml', 'tests/fixtures/alex-full.toml']:
            with self.subTest(name=name):
                value = self.parse((ROOT / name).read_bytes())
                self.assertEqual(value['bb']['server_url'], 'http://127.0.0.1:47320')
                self.assertEqual(value['services']['project_server']['listen'], '127.0.0.1:47321')
        defaults = json.loads((ROOT / 'defaults.json').read_bytes())
        self.assertEqual(defaults['services']['project_server']['listen'], '127.0.0.1:47321')

    def test_unknown_and_cross_fields(self):
        for old, new in [(b'presence_window_seconds = 1200', b'presence_window_seconds = 1'),
                         (b'reserve = 0.125', b'reserve = 0.20'),
                         (b'floor = 0.60', b'floor = 0.01'),
                         (b'allowed = 1', b'allowed = 9'),
                         (b'host_ceiling = 8', b'host_ceiling = 1'),
                         (b'timezone = "America/New_York"', b'timezone = "Invalid/Zone"'),
                         (b'[roles.vizier]', b'[roles.other]'),
                         (b'via = "vizier"', b'via = "anything"'),
                         (b'per_coordinator_cap = 2', b'per_coordinator_cap = true')]:
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.parse(self.source.replace(old, new))
        with self.assertRaises(ValueError):
            self.parse(self.source + b'\n[privileged]\nenabled = true\n')

    def test_integration_names_belong_to_the_operator(self):
        self.assertEqual(self.parse()['integrations'], {})
        section = b'[integrations]\n'
        for setting, expected in [(b'root = true', {'root': True}), (b'custom = false', {'custom': False})]:
            value = self.parse(self.source.replace(section, section + setting + b'\n'))
            self.assertEqual(value['integrations'], expected)
            c.validate(value, c.schema('operator-normalized-v1.schema.json'))
        with self.assertRaises(ValueError):
            self.parse(self.source.replace(section, section + b'custom = "yes"\n'))

    def test_roles_without_role_words_and_ambiguity(self):
        value = self.parse(self.source.replace(b'Loom | vizier', b'Loom | command'))
        self.assertEqual(c.roles_for_title(value, 'Loom | command'), ['vizier'])
        value['roles']['registrar'] = {'enabled': True, 'title_prefix': 'Loom | command'}
        self.assertEqual(c.roles_for_title(value, 'Loom | command'), ['vizier', 'registrar'])
        self.assertEqual(c.roles_for_title(value, 'ordinary'), [])
        self.assertEqual(c.roles_for_title(value, 'execute task'), ['executor'])

    def test_identity_and_platform(self):
        with patch.object(platform.sys, 'platform', 'unsupported'), self.assertRaises(ValueError):
            platform.backend()
        with patch.object(platform, 'backend', return_value='macos'), patch.object(platform.os, 'getuid', return_value=0):
            with self.assertRaisesRegex(ValueError, 'run as'):
                platform.identity(self.user.pw_name)
        with patch.object(platform.os, 'getuid', return_value=self.user.pw_uid + 50):
            with self.assertRaises(ValueError):
                platform.identity(self.user.pw_name)

    def test_durable_sync(self):
        with patch.object(platform, 'backend', return_value='macos'), patch.object(platform.fcntl, 'fcntl') as full:
            platform.durable_sync(7)
            full.assert_called_once_with(7, getattr(platform.fcntl, 'F_FULLFSYNC', 51))
        with patch.object(platform, 'backend', return_value='linux'), patch.object(platform.os, 'fsync') as sync:
            platform.durable_sync(7)
            sync.assert_called_once_with(7)

    def test_loader_fixtures(self):
        for fixture in json.loads((ROOT / 'tests/fixtures/loader-cases.json').read_text()):
            value = self.parse()
            value.update(fixture['changes'])
            with patch.object(platform, 'account', return_value=self.user):
                if fixture['valid']:
                    self.assertEqual(c.validate_normalized(value, self.source), value)
                else:
                    with self.assertRaises(ValueError):
                        c.validate_normalized(value, self.source)


if __name__ == '__main__':
    unittest.main()
