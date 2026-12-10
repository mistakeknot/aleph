import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
import io
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import orch_cli
import orch_platform
from orch_store import Store


class CliTests(unittest.TestCase):
    def test_cli_identity_read_holds_shared_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'operator.toml'
            user = pwd.getpwuid(os.getuid()).pw_name
            path.write_text((ROOT / 'templates/operator.example.toml').read_text().replace('unix_user = "alex"', 'unix_user = "' + user + '"').replace('name = "devbox"', 'name = "' + orch_platform.host_name() + '"'))
            store = Store(path.parent)
            store.apply(store.render(path))
            original_lock, original_record = Store.lock, Store.record
            held = []
            @contextmanager
            def lock(instance, exclusive=False):
                with original_lock(instance, exclusive):
                    held.append(True)
                    try:
                        yield
                    finally:
                        held.pop()
            def record(instance):
                self.assertTrue(held, 'CLI read without shared lock')
                return original_record(instance)
            with patch.object(Store, 'lock', lock), patch.object(Store, 'record', record), redirect_stdout(io.StringIO()):
                self.assertEqual(orch_cli.main(['snapshot', '--config', str(path)]), 0)

    def test_commands_and_consumers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'operator.toml'
            user = pwd.getpwuid(os.getuid()).pw_name
            path.write_text((ROOT / 'templates/operator.example.toml').read_text().replace('unix_user = "alex"', 'unix_user = "' + user + '"').replace('name = "devbox"', 'name = "' + orch_platform.host_name() + '"'))
            env = dict(os.environ, HOME=directory, ALEPH_ORCH_CONFIG=str(path), PYTHONDONTWRITEBYTECODE='1')
            def run(*args, ok=True):
                result = subprocess.run([sys.executable, '-B', str(ROOT / 'bin/orch'), *args], env=env, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0 if ok else 1, result.stderr + result.stdout)
                return json.loads(result.stdout) if result.stdout else None
            first = run('render')['generation']
            run('apply', first)
            snap = run('snapshot', '--json')
            self.assertEqual(snap['generation'], first)
            report = root / 'reported'
            report.write_text(first)
            registry = root / 'consumers.toml'
            registry.write_text('[[consumers]]\nname = "fake"\nreport = ' + json.dumps([sys.executable, '-c', 'from pathlib import Path; print(Path(' + repr(str(report)) + ').read_text())']) + '\nreload = ' + json.dumps([sys.executable, '-c', 'pass']) + '\n')
            self.assertEqual(run('check', '--consumers', str(registry))['consumers']['fake'], 'current')
            path.write_text(path.read_text().replace('display_name = "Alex"', 'display_name = "Changed"'))
            second = run('render')['generation']
            result = run('apply', second, '--consumers', str(registry), ok=False)
            self.assertEqual(result['consumers']['fake'], 'reload pending')
            run('apply', '--previous')
            run('check')
            run('gc')


if __name__ == '__main__':
    unittest.main()
