import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import orch_config as config
import orch_platform as platform
from orch_store import Store


def consumers(path):
    if path is None:
        return []
    return config.read_toml(Path(path).read_bytes()).get('consumers', [])


def reported(entries):
    result = {}
    for entry in entries:
        if entry.get('enabled', True):
            try:
                result[entry['name']] = subprocess.check_output(entry['report'], text=True, timeout=10).strip()
            except (OSError, subprocess.SubprocessError):
                result[entry['name']] = None
    return result


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['render', 'apply', 'snapshot', 'gc', 'discard', 'check'])
    parser.add_argument('generation', nargs='?')
    parser.add_argument('--config', default=os.environ.get('ALEPH_ORCH_CONFIG'))
    parser.add_argument('--previous', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--consumers')
    args = parser.parse_args(argv)
    try:
        platform.backend()
        path = Path(args.config) if args.config else Path(platform.account(__import__('pwd').getpwuid(os.getuid()).pw_name).pw_dir) / '.config/aleph-orchestration/operator.toml'
        if not path.is_absolute():
            raise ValueError('config path must be absolute')
        store = Store(path.parent)
        writing = args.command in ['render', 'apply', 'gc', 'discard']
        if args.command == 'render' or not (path.parent / 'current').is_symlink():
            value = config.normalize(path.read_bytes())
        else:
            with store.lock():
                record = store.record()
                _, _, value = store.pair(record['active'])
        rerun = platform.identity(value['operator']['unix_user'], writing=True, argv=[sys.executable, *sys.argv])
        if rerun is not None:
            return rerun
        entries = consumers(args.consumers)
        if args.command == 'render':
            result = {'generation': store.render(path)}
            if (path.parent / 'current').exists():
                result.update(store.check(path))
            if platform.backend() == 'macos':
                result.setdefault('warnings', []).append('CPU pressure field is inert; root_shell_assumed is ignored')
        elif args.command == 'apply':
            reloaders = [lambda entry=entry: subprocess.run(entry['reload'], check=True, timeout=30) for entry in entries if entry.get('enabled', True)]
            result = {'generation': store.apply(args.generation, previous=args.previous, reloaders=reloaders)}
            result.update(store.check(path, reported(entries)))
        elif args.command == 'snapshot':
            result = store.snapshot()
        elif args.command == 'gc':
            store.gc()
            result = {'status': 'collected'}
        elif args.command == 'discard':
            store.discard(args.generation)
            result = {'status': 'discarded'}
        else:
            config.normalize(path.read_bytes())
            result = store.check(path, reported(entries))
        print(json.dumps(result, sort_keys=True))
        return 1 if 'reload pending' in result.get('consumers', {}).values() else 0
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
