from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

import orch_config as config
import orch_platform as platform


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        platform.durable_sync(fd)
    finally:
        os.close(fd)


def write(path, content, mode=0o444):
    with path.open('xb') as stream:
        stream.write(content)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        platform.durable_sync(stream.fileno())


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


class Store:
    def __init__(self, root):
        self.root = Path(root).absolute()

    @contextmanager
    def lock(self, exclusive=False):
        if os.getuid() == 0:
            if exclusive:
                raise ValueError('write as the operator before taking the exclusive lock')
            try:
                stream = (self.root / 'orch.lock').open('rb')
            except FileNotFoundError as exc:
                raise ValueError('orch.lock missing; initialize configuration as the operator') from exc
        else:
            stream = None
            if not exclusive:
                try:
                    stream = (self.root / 'orch.lock').open('rb')
                except FileNotFoundError:
                    stream = None
            if stream is None:
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                stream = (self.root / 'orch.lock').open('a+b')
        with stream:
            fcntl.flock(stream, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def setup(self):
        for name in ['generations', 'activations', 'staged']:
            (self.root / name).mkdir(exist_ok=True, mode=0o700)

    def generation(self, generation):
        if not isinstance(generation, str) or not re.fullmatch('[a-f0-9]{64}', generation):
            raise ValueError('invalid generation id')
        path = self.root / 'generations' / generation
        if path.is_symlink():
            raise ValueError('generation cannot be a symlink')
        return path

    def pair(self, generation):
        path = self.generation(generation)
        source = (path / 'operator.source.toml').read_bytes()
        raw = (path / 'operator.json').read_bytes()
        frozen = (path / 'operator.schema.json').read_bytes()
        defaults = (path / 'operator.defaults.json').read_bytes()
        metadata = json.loads((path / 'validation.json').read_bytes())
        expected = {'format': 'aleph-orchestration/generation-v1', 'source_sha256': config.sha(source), 'normalized_sha256': config.sha(raw), 'schema_sha256': config.sha(frozen), 'defaults_sha256': config.sha(defaults)}
        if metadata != expected:
            raise ValueError('generation validation digest mismatch')
        value = config.validate_normalized(json.loads(raw), source, frozen_schema=json.loads(frozen))
        if value['source_sha256'] != generation:
            raise ValueError('generation id mismatch')
        return source, raw, value

    def render(self, path):
        source = Path(path).read_bytes()
        defaults = (config.ROOT / 'defaults.json').read_bytes()
        frozen = (config.ROOT / 'schema/operator-normalized-v1.schema.json').read_bytes()
        value = config.normalize(source, defaults=json.loads(defaults))
        config.validate(value, json.loads(frozen))
        platform.identity(value['operator']['unix_user'], writing=True)
        generation = config.sha(source)
        with self.lock(True):
            self.setup()
            dest = self.generation(generation)
            if dest.exists():
                try:
                    self.pair(generation)
                except (OSError, ValueError, KeyError) as exc:
                    roots = {p.name for p in (self.root / 'staged').iterdir()}
                    if (self.root / 'current').is_symlink():
                        record = self.record()
                        roots.update([record['active'], record['previous']])
                    if generation in roots:
                        raise ValueError('refusing repair of a rooted invalid generation') from exc
                    dest.chmod(0o700)
                    shutil.rmtree(dest)
                    sync_dir(dest.parent)
            if not dest.exists():
                temp = Path(tempfile.mkdtemp(prefix='.render-', dir=self.root / 'generations'))
                write(temp / 'operator.source.toml', source)
                raw = encode(value)
                write(temp / 'operator.json', raw)
                write(temp / 'operator.schema.json', frozen)
                write(temp / 'operator.defaults.json', defaults)
                write(temp / 'validation.json', encode({'format': 'aleph-orchestration/generation-v1', 'source_sha256': config.sha(source), 'normalized_sha256': config.sha(raw), 'schema_sha256': config.sha(frozen), 'defaults_sha256': config.sha(defaults)}))
                temp.chmod(0o555)
                sync_dir(temp)
                os.replace(temp, dest)
                sync_dir(dest.parent)
            marker = self.root / 'staged' / generation
            if not marker.exists():
                write(marker, b'')
                sync_dir(marker.parent)
        return generation

    def record(self):
        target = os.readlink(self.root / 'current')
        if not re.fullmatch(r'activations/[0-9]+\.json', target):
            raise ValueError('invalid activation pointer')
        record = json.loads((self.root / target).read_bytes())
        if set(record) != {'active', 'previous'}:
            raise ValueError('invalid activation record')
        self.generation(record['active'])
        if record['previous'] is not None:
            self.generation(record['previous'])
        return record

    def snapshot(self, hook=lambda step: None):
        with self.lock():
            record = self.record()
            hook('snapshot-record')
            source, raw, value = self.pair(record['active'])
            return {'generation': record['active'], 'source_sha256': value['source_sha256'], 'operator.json': raw.decode(), 'operator.source.toml': source.decode()}

    def apply(self, generation=None, previous=False, reloaders=(), hook=lambda step: None):
        if generation is not None:
            self.generation(generation)
        with self.lock(True):
            self.setup()
            try:
                old = self.record()
            except FileNotFoundError:
                if (self.root / 'current').is_symlink():
                    raise ValueError('broken activation pointer')
                old = {'active': None, 'previous': None}
            if previous:
                generation = old['previous']
                if generation is None:
                    raise ValueError('no previous generation')
            elif generation is None or generation != old['active'] and not (self.root / 'staged' / generation).is_file():
                raise ValueError('generation is not staged')
            _, _, value = self.pair(generation)
            platform.identity(value['operator']['unix_user'], writing=True)
            hook('after-staging')
            records = self.root / 'activations'
            number = max([int(p.stem) for p in records.glob('*.json')] + [0]) + 1
            activation = records / (str(number) + '.json')
            write(activation, encode({'active': generation, 'previous': old['previous'] if generation == old['active'] else old['active']}))
            sync_dir(records)
            hook('after-record')
            temp = self.root / ('.current-' + uuid.uuid4().hex)
            temp.symlink_to(str(activation.relative_to(self.root)))
            os.replace(temp, self.root / 'current')
            sync_dir(self.root)
            hook('after-rename')
            marker = self.root / 'staged' / generation
            if marker.exists():
                marker.unlink()
                sync_dir(marker.parent)
        hook('before-reload')
        failures = []
        for reload in reloaders:
            try:
                reload()
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            raise ValueError('reload pending: ' + '; '.join(failures))
        return generation

    def discard(self, generation):
        self.generation(generation)
        with self.lock(True):
            (self.root / 'staged' / generation).unlink()
            sync_dir(self.root / 'staged')

    def gc(self):
        with self.lock(True):
            self.setup()
            record = self.record()
            roots = {record['active'], record['previous']} | {p.name for p in (self.root / 'staged').iterdir()}
            target = os.readlink(self.root / 'current')
            for path in (self.root / 'activations').glob('*.json'):
                if str(path.relative_to(self.root)) != target:
                    path.unlink()
            for path in (self.root / 'generations').iterdir():
                if path.name not in roots:
                    path.chmod(0o700)
                    shutil.rmtree(path)
            for path in self.root.glob('.current-*'):
                if path.is_symlink():
                    path.unlink()
            sync_dir(self.root)
            sync_dir(self.root / 'generations')
            sync_dir(self.root / 'activations')

    def consumer_status(self, reported):
        current = self.snapshot()['source_sha256']
        return {name: 'current' if digest == current else 'reload pending' for name, digest in reported.items()}

    def check(self, source, reported=None):
        snap = self.snapshot()
        warnings = []
        if config.sha(Path(source).read_bytes()) != snap['source_sha256']:
            warnings.append('TOML differs from the active generation; run `orch apply`')
        if platform.backend() == 'macos':
            warnings.append('CPU pressure field is inert; priority unreadable branch applies')
            if json.loads(snap['operator.json'])['operator']['root_shell_assumed']:
                warnings.append('root_shell_assumed ignored on macOS')
        return {'source_sha256': snap['source_sha256'], 'warnings': warnings, 'consumers': self.consumer_status(reported or {})}
