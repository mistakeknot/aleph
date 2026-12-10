import concurrent.futures
import json
import multiprocessing as mp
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
from orch_store import Store


class GenerationTests(unittest.TestCase):
    def setUp(self):
        host = patch.object(platform, 'host_name', return_value='devbox')
        host.start()
        self.addCleanup(host.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = (ROOT / 'templates/operator.example.toml').read_bytes()
        self.user = pwd.getpwuid(os.getuid())
        self.source = self.source.replace(b'unix_user = "alex"', ('unix_user = "' + self.user.pw_name + '"').encode())
        self.config = self.root / 'operator.toml'
        self.config.write_bytes(self.source)
        self.store = Store(self.root)
        self.ids = []
        for name in ['First', 'Second', 'Third', 'Fourth']:
            self.config.write_bytes(self.source.replace(b'display_name = "Alex"', ('display_name = "' + name + '"').encode()))
            self.ids.append(self.store.render(self.config))

    def test_edit_render_frozen_and_rollback(self):
        a, b, *_ = self.ids
        self.store.apply(a)
        self.config.write_bytes(self.source)
        self.store.render(self.config)
        self.assertEqual(self.store.snapshot()['generation'], a)
        self.store.apply(b)
        self.assertEqual(self.store.snapshot()['operator.source.toml'], (self.root / 'generations' / b / 'operator.source.toml').read_text())
        self.store.apply(previous=True)
        self.assertEqual(self.store.snapshot()['generation'], a)
        self.assertIn('TOML differs', self.store.check(self.config)['warnings'][0])

    def test_gc_roots_render_gc_apply_discard(self):
        a, b, z, other = self.ids
        self.store.apply(z)
        self.store.apply(a)
        self.store.gc()
        self.assertTrue((self.root / os.readlink(self.root / 'current')).exists())
        self.store.apply(b)
        self.store.discard(other)
        self.store.gc()
        self.assertFalse((self.root / 'generations' / z).exists())
        self.assertTrue((self.root / 'generations' / a).exists())
        self.assertTrue((self.root / 'generations' / b).exists())
        self.assertFalse((self.root / 'generations' / other).exists())

    def test_reload_releases_lock_and_checks_current(self):
        a, b, z, *_ = self.ids
        self.store.apply(z)
        ctx = mp.get_context('fork')
        queue = ctx.Queue()
        def activate():
            reported = {}
            def reload():
                reported['fake'] = self.store.snapshot()['source_sha256']
            self.store.apply(a, reloaders=[reload])
            queue.put(reported)
        process = ctx.Process(target=activate)
        process.start()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join(5)
            self.fail('reload timed out acquiring the shared lock')
        self.assertEqual(process.exitcode, 0)
        reported = queue.get(timeout=2)
        self.assertEqual(self.store.consumer_status(reported), {'fake': 'current'})
        self.store.apply(b)
        self.assertEqual(self.store.consumer_status(reported), {'fake': 'reload pending'})

    def test_interrupt_points(self):
        for point in ['after-staging', 'after-record', 'after-rename', 'before-reload']:
            with self.subTest(point=point):
                a, b, z, *_ = self.ids
                for generation in [z, a, b]:
                    self.config.write_bytes((self.root / 'generations' / generation / 'operator.source.toml').read_bytes())
                    self.store.render(self.config)
                self.store.apply(z)
                self.store.apply(a)
                ctx = mp.get_context('fork')
                reached = ctx.Event()
                resume = ctx.Event()
                def interrupt(step):
                    if step == point:
                        reached.set()
                        resume.wait(10)
                process = ctx.Process(target=lambda: self.store.apply(b, hook=interrupt))
                process.start()
                self.assertTrue(reached.wait(5))
                process.kill()
                process.join(5)
                self.assertNotEqual(process.exitcode, 0)
                expected = b if point in ['after-rename', 'before-reload'] else a
                self.assertEqual(self.store.snapshot()['generation'], expected)
                if expected == b:
                    self.assertEqual(self.store.consumer_status({'fake': a})['fake'], 'reload pending')
                self.store.apply(previous=True)
                self.assertEqual(self.store.snapshot()['generation'], a if expected == b else z)

    def test_first_activation_rollback_refuses(self):
        self.store.apply(self.ids[0])
        with self.assertRaises(ValueError):
            self.store.apply(previous=True)

    def test_concurrent_reads(self):
        self.store.apply(self.ids[0])
        def reader():
            for _ in range(20):
                s = self.store.snapshot()
                self.assertEqual(c.sha(s['operator.source.toml'].encode()), s['generation'])
                self.assertEqual(json.loads(s['operator.json'])['source_sha256'], s['generation'])
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(reader) for _ in range(3)]
            for generation in self.ids[1:]:
                self.store.apply(generation)
                self.store.apply(previous=True)
            for result in futures:
                result.result(timeout=10)

    def paused_case(self, mode):
        a, b, z, *_ = self.ids
        self.store.apply(a)
        if mode == 'gc':
            self.store.apply(b)
            self.store.apply(z)
        ctx = mp.get_context('fork')
        ready, started, finished = [ctx.Event() for _ in range(3)]
        fifo = self.root / 'snapshot-resume'
        os.mkfifo(fifo)
        queue = ctx.Queue()
        def pause(step):
            if step == 'snapshot-record':
                ready.set()
                with fifo.open('rb', buffering=0) as stream:
                    if stream.read(1) != b'1':
                        raise ValueError('resume')
        def read():
            queue.put(self.store.snapshot(hook=pause))
        def write():
            started.set()
            if mode == 'gc':
                self.store.gc()
            else:
                self.store.apply(b)
            finished.set()
        reader = ctx.Process(target=read)
        writer = ctx.Process(target=write)
        reader.start()
        self.assertTrue(ready.wait(5))
        writer.start()
        self.assertTrue(started.wait(5))
        try:
            self.assertFalse(finished.wait(.15))
        finally:
            with fifo.open('wb', buffering=0) as stream:
                stream.write(b'1')
        result = queue.get(timeout=5)
        reader.join(5)
        writer.join(5)
        self.assertEqual((reader.exitcode, writer.exitcode), (0, 0))
        self.assertEqual(result['generation'], z if mode == 'gc' else a)
        self.assertEqual(c.sha(result['operator.source.toml'].encode()), result['generation'])
        if mode == 'gc':
            self.assertFalse((self.root / 'generations' / a).exists())
            for generation in [b, z]:
                self.assertTrue((self.root / 'generations' / generation / 'operator.json').exists())
        else:
            self.store.apply(z)
            self.store.gc()
            record = self.store.record()
            self.assertEqual((record['active'], record['previous']), (z, b))

    def test_snapshot_versus_apply(self):
        self.paused_case('apply')

    def test_snapshot_versus_gc(self):
        self.paused_case('gc')

    def test_paused_reader_blocks_activations_and_gc(self):
        a, b, z, *_ = self.ids
        self.store.apply(a)
        obsolete = self.ids[3]
        self.store.discard(obsolete)
        ctx = mp.get_context('fork')
        ready, applying, collecting, applied, collected = [ctx.Event() for _ in range(5)]
        fifo = self.root / 'reader-resume'
        os.mkfifo(fifo)
        queue = ctx.Queue()
        def pause(step):
            if step == 'snapshot-record':
                ready.set()
                with fifo.open('rb', buffering=0) as stream:
                    stream.read(1)
        def read():
            queue.put(self.store.snapshot(hook=pause))
        def activate():
            applying.set()
            self.store.apply(b)
            self.store.apply(z)
            applied.set()
        def collect():
            collecting.set()
            self.store.gc()
            collected.set()
        reader = ctx.Process(target=read)
        writer = ctx.Process(target=activate)
        collector = ctx.Process(target=collect)
        reader.start()
        self.assertTrue(ready.wait(5))
        writer.start()
        collector.start()
        self.assertTrue(applying.wait(5))
        self.assertTrue(collecting.wait(5))
        try:
            self.assertFalse(applied.wait(.15))
            self.assertFalse(collected.wait(.15))
        finally:
            with fifo.open('wb', buffering=0) as stream:
                stream.write(b'1')
        snap = queue.get(timeout=5)
        self.assertEqual(snap['generation'], a)
        self.assertEqual(c.sha(snap['operator.source.toml'].encode()), a)
        for process in [reader, writer, collector]:
            process.join(5)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(self.store.record(), {'active': z, 'previous': b})
        for generation in [z, b]:
            self.assertTrue((self.root / 'generations' / generation).exists())
        self.assertFalse((self.root / 'generations' / obsolete).exists())

    def test_invalid_pair_and_platform(self):
        self.store.apply(self.ids[0])
        path = self.root / 'generations' / self.ids[0] / 'operator.json'
        path.chmod(0o600)
        value = json.loads(path.read_text())
        value['platform'] = 'macos' if platform.backend() == 'linux' else 'linux'
        path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):
            self.store.snapshot()

    def test_fake_consumer_reload_access_contract(self):
        class Consumer:
            def __init__(inner):
                inner.loaded = None
                inner.delivery_count = 0
                inner.reads = []

            def reload(inner, fail=False):
                if fail:
                    raise ValueError('fake failed reload')
                snap = self.store.snapshot()
                inner.loaded = json.loads(snap['operator.json'])

            def access(inner, kind, path=None):
                current = self.store.snapshot()['source_sha256']
                if current != inner.loaded['source_sha256']:
                    raise ValueError('config reload pending')
                if kind == 'adoption':
                    return inner.loaded['roles']['vizier']['title_prefix']
                roots = inner.loaded['paths']['report_roots'] if kind == 'report' else inner.loaded['services']['project_server']['project_roots']
                if path not in roots:
                    raise ValueError('root excluded')
                inner.reads.append(path)
                return path

            def deliver(inner):
                inner.delivery_count += 1

        old = self.source.replace(b'report_roots = []', b'report_roots = ["/tmp/old-reports"]')
        self.config.write_bytes(old)
        first = self.store.render(self.config)
        self.store.apply(first)
        reporter, serve = Consumer(), Consumer()
        reporter.reload()
        serve.reload()
        old_project = serve.loaded['services']['project_server']['project_roots'][0]
        new = old.replace(b'Loom | vizier', b'Loom | command').replace(b'project_roots = ["~/projects"]', b'project_roots = ["/tmp/new-projects"]').replace(b'/tmp/old-reports', b'/tmp/new-reports')
        self.config.write_bytes(new)
        second = self.store.render(self.config)
        with self.assertRaisesRegex(ValueError, 'reload pending'):
            self.store.apply(second, reloaders=[lambda: reporter.reload(fail=True)])
        for consumer, kind, path in [(reporter, 'adoption', None), (serve, 'project', old_project), (reporter, 'report', '/tmp/old-reports')]:
            with self.assertRaisesRegex(ValueError, 'reload pending'):
                consumer.access(kind, path)
        reporter.deliver()
        self.assertEqual(reporter.delivery_count, 1)
        self.assertEqual(reporter.reads, [])
        reporter.reload()
        self.assertEqual(reporter.access('adoption'), 'Loom | command')
        with self.assertRaisesRegex(ValueError, 'reload pending'):
            serve.access('project', '/tmp/new-projects')
        serve.reload()
        self.assertEqual(serve.access('project', '/tmp/new-projects'), '/tmp/new-projects')
        with self.assertRaisesRegex(ValueError, 'root excluded'):
            serve.access('project', old_project)
        with self.assertRaisesRegex(ValueError, 'root excluded'):
            reporter.access('report', '/tmp/old-reports')


if __name__ == '__main__':
    unittest.main()
