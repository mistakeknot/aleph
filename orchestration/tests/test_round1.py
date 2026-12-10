import errno
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_generations as generations
import orch_config as config
import orch_platform as platform
from orch_store import Store

ROOT = generations.ROOT
HOST_NAME = platform.host_name


class RoundOneTests(unittest.TestCase):
    setUp = generations.GenerationTests.setUp

    def test_frozen_validation_survives_defaults_schema_and_directory_changes(self):
        a, b, *_ = self.ids
        plugin = self.root / 'plugin'
        plugin.mkdir(mode=0o700)
        self.config.write_bytes(self.source.replace(b'resolver_dirs = []', ('resolver_dirs = [' + json.dumps(str(plugin)) + ']').encode()))
        a = self.store.render(self.config)
        self.store.apply(a)
        self.store.apply(b)
        plugin.chmod(0o777)
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory)
            shutil.copytree(ROOT / 'schema', copied / 'schema')
            defaults = json.loads((ROOT / 'defaults.json').read_text())
            defaults['paths']['transcripts_dir'] = '/tmp/changed'
            (copied / 'defaults.json').write_text(json.dumps(defaults))
            schema = copied / 'schema/operator-normalized-v1.schema.json'
            changed = json.loads(schema.read_text())
            changed['required'].append('future_field')
            schema.write_text(json.dumps(changed))
            with patch.object(config, 'ROOT', copied), patch.object(config, 'normalize', side_effect=AssertionError('must not normalize a stored generation')):
                self.assertEqual(self.store.snapshot()['generation'], b)
                self.store.apply(previous=True)
                self.assertEqual(self.store.snapshot()['generation'], a)

    def test_missing_commands_recorded_with_minimal_path(self):
        with patch.dict(os.environ, PATH='/usr/bin:/bin'), patch.object(config.shutil, 'which', return_value=None):
            value = config.normalize(self.config.read_bytes())
        self.assertEqual(value['commands'], dict.fromkeys(['bb', 'gh', 'git', 'bd']))

    def test_host_match_override_and_miss(self):
        source = self.source.replace(('role = "canonical"\nunix_user = "' + self.user.pw_name + '"').encode(), b'role = "canonical"\nunix_user = "alex"').replace(b'"bb.data_dir" = "~/.bb"', b'"bb.data_dir" = "/tmp/devbox-data"')
        account = SimpleNamespace(pw_dir='/tmp/alex', pw_uid=os.getuid(), pw_name='alex')
        for hostname in ['devbox', 'DevBox', 'DEVBOX.local', 'devbox.local.']:
            with self.subTest(hostname=hostname), patch.object(platform.socket, 'gethostname', return_value=hostname), patch.object(platform, 'host_name', HOST_NAME), patch.object(platform, 'account', return_value=account):
                value = config.normalize(source)
                self.assertEqual(value['operator']['unix_user'], 'alex')
                self.assertEqual(value['bb']['data_dir'], '/tmp/devbox-data')
        with patch.object(platform, 'host_name', return_value='missing'):
            with self.assertRaisesRegex(ValueError, 'host'):
                config.normalize(source)

    def test_host_resolved_identity_checked(self):
        source = self.source.replace(('unix_user = "' + self.user.pw_name + '"').encode(), b'unix_user = "blair"').replace(b'role = "canonical"\nunix_user = "blair"', b'role = "canonical"\nunix_user = "alex"')
        self.config.write_bytes(source)
        accounts = {'alex': SimpleNamespace(pw_dir='/tmp/alex', pw_uid=os.getuid(), pw_name='alex'), 'blair': SimpleNamespace(pw_dir='/tmp/blair', pw_uid=os.getuid() + 1, pw_name='blair')}
        with patch.object(platform, 'host_name', return_value='devbox'), patch.object(platform, 'account', side_effect=accounts.__getitem__):
            generation = self.store.render(self.config)
            self.store.apply(generation)
            self.assertEqual(json.loads(self.store.snapshot()['operator.json'])['operator']['unix_user'], 'alex')

    def test_root_read_does_not_create_lock_or_store(self):
        (self.root / 'orch.lock').unlink()
        with patch.object(platform.os, 'getuid', return_value=0):
            with self.assertRaisesRegex(ValueError, 'operator'):
                self.store.snapshot()
            self.assertFalse((self.root / 'orch.lock').exists())
            missing = self.root / 'missing-store'
            with self.assertRaisesRegex(ValueError, 'operator'):
                Store(missing).snapshot()
            self.assertFalse(missing.exists())

    def test_root_read_opens_existing_lock_read_only(self):
        self.store.apply(self.ids[0])
        import fcntl
        original = fcntl.flock
        modes = []
        def flock(fd, operation):
            modes.append(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE)
            return original(fd, operation)
        with patch.object(platform.os, 'getuid', return_value=0), patch.object(fcntl, 'flock', side_effect=flock):
            with self.store.lock():
                self.assertTrue((self.root / 'current').is_symlink())
        self.assertEqual(modes, [os.O_RDONLY, os.O_RDONLY])

    def test_shared_lock_works_on_read_only_store(self):
        self.store.apply(self.ids[0])
        lock = self.root / 'orch.lock'
        self.root.chmod(0o500)
        lock.chmod(0o400)
        self.addCleanup(self.root.chmod, 0o700)
        self.addCleanup(lock.chmod, 0o600)
        with self.assertRaises(OSError):
            lock.open('a+b')
        with self.store.lock():
            self.assertTrue((self.root / 'current').is_symlink())
        self.assertEqual(self.store.snapshot()['generation'], self.ids[0])

    def test_shared_lock_still_creates_missing_lock_and_store(self):
        fresh = Store(self.root / 'fresh-store')
        with fresh.lock():
            pass
        self.assertTrue((self.root / 'fresh-store' / 'orch.lock').exists())

    def test_exclusive_lock_still_needs_write_access(self):
        lock = self.root / 'orch.lock'
        lock.chmod(0o400)
        self.addCleanup(lock.chmod, 0o600)
        with self.assertRaises(OSError):
            with self.store.lock(exclusive=True):
                pass

    def test_shared_reader_waits_behind_exclusive_writer(self):
        import fcntl
        attempting = threading.Event()
        acquired = threading.Event()
        def reader():
            attempting.set()
            with self.store.lock():
                acquired.set()
        with self.store.lock(exclusive=True):
            with (self.root / 'orch.lock').open('rb') as probe:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            self.assertTrue(attempting.wait(5))
            self.assertFalse(acquired.wait(0.4), 'shared reader entered while the exclusive lock was held')
        self.assertTrue(acquired.wait(5), 'shared reader never acquired the lock after release')
        thread.join(5)

    def test_missing_tomllib_reports_required_python_version(self):
        bootstrap = 'import builtins, runpy\noriginal = builtins.__import__\ndef missing(name, *args, **kwargs):\n    if name == "tomllib":\n        raise ModuleNotFoundError("tomllib", name="tomllib")\n    return original(name, *args, **kwargs)\nbuiltins.__import__ = missing\nrunpy.run_path(' + repr(str(ROOT / 'bin/orch')) + ', run_name="__main__")\n'
        cache = self.root / 'bytecode'
        env = dict(os.environ, PYTHONPYCACHEPREFIX=str(cache))
        env.pop('PYTHONDONTWRITEBYTECODE', None)
        result = subprocess.run([sys.executable, '-B', '-c', bootstrap], env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Python 3.11', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertFalse(any(cache.rglob('orch_*.pyc')))

    def test_directory_fullsync_fallback_only_for_directories(self):
        for mode in [stat.S_IFDIR, stat.S_IFREG]:
            with patch.object(platform, 'backend', return_value='macos'), patch.object(platform.fcntl, 'fcntl', side_effect=OSError(errno.EINVAL, 'unsupported')), patch.object(platform.os, 'fstat', return_value=SimpleNamespace(st_mode=mode)), patch.object(platform.os, 'fsync') as sync:
                if mode == stat.S_IFDIR:
                    platform.durable_sync(7)
                    sync.assert_called_once_with(7)
                else:
                    with self.assertRaises(OSError):
                        platform.durable_sync(7)
                    sync.assert_not_called()

    def test_gc_collects_temp_links(self):
        self.store.apply(self.ids[0])
        stale = self.root / '.current-abandoned'
        stale.symlink_to('activations/missing.json')
        self.store.gc()
        self.assertFalse(stale.is_symlink())
        self.assertTrue((self.root / 'current').is_symlink())

    def test_reapply_active_keeps_previous(self):
        a, b, *_ = self.ids
        self.store.apply(a)
        self.store.apply(b)
        self.store.apply(b)
        self.assertEqual(self.store.record(), {'active': b, 'previous': a})
        self.store.apply(previous=True)
        self.assertEqual(self.store.snapshot()['generation'], a)

    def test_derived_card_label(self):
        source = self.source.replace(b'card_label = "needs-alex"\n', b'').replace(b'id = "alex"', b'id = "blair"')
        self.assertEqual(config.normalize(source)['escalation']['card_label'], 'needs-blair')

    def test_render_recovers_half_collected_unrooted_generation(self):
        a = self.ids[0]
        self.store.discard(a)
        path = self.root / 'generations' / a
        path.chmod(0o700)
        (path / 'operator.json').unlink()
        self.config.write_bytes((path / 'operator.source.toml').read_bytes())
        self.assertEqual(self.store.render(self.config), a)
        self.store.apply(a)
        self.assertEqual(self.store.snapshot()['generation'], a)

    def test_render_refuses_repair_of_rooted_generation(self):
        a = self.ids[0]
        self.store.apply(a)
        path = self.root / 'generations' / a
        path.chmod(0o700)
        (path / 'operator.json').unlink()
        self.config.write_bytes((path / 'operator.source.toml').read_bytes())
        with self.assertRaises(ValueError):
            self.store.render(self.config)


if __name__ == '__main__':
    unittest.main()
