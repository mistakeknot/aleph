import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlparse


class Leak(ValueError):
    pass


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Rules(list):
    pass


def read_instance(raw):
    import orch_config
    value = orch_config.read_toml(raw)
    schema = orch_config.schema('operator-v1.schema.json')['properties']
    service = schema['services']['properties']['project_server']
    schema['services'] = {'type': 'object', 'additionalProperties': service}
    schema['state'] = {'type': 'object', 'required': ['root'], 'additionalProperties': {'type': 'string'}}
    if 'waits' not in value:
        names = {'type': 'array', 'items': {'type': 'string'}}
        schema['integrations']['properties'] = dict.fromkeys(('waits_resolvers', 'waits_resolver_dirs'), names)
    paths = schema['hosts']['items']['properties']['paths']
    paths.update(properties={}, additionalProperties={'type': ['string', 'array'], 'items': {'type': 'string'}})
    required = ['operator', 'bb', 'home', 'roles', 'approvals', 'rulings', 'executors',
                'tracker', 'github', 'state', 'paths', 'services']
    orch_config.validate(orch_config.with_defaults(value), {'type': 'object', 'properties': schema, 'required': required})
    if 'services' in value and not value['services']:
        raise ValueError('empty services')
    return value


def patterns(path, instance=None):
    raw = Path(path).read_bytes()
    rules = Rules()
    rules.bead_prefix = None
    for line in raw.decode().splitlines():
        if not line or line.startswith('#'):
            continue
        parts = line.split('\t')
        if len(parts) != 4 or parts[1] not in ['text', 'path']:
            raise ValueError('invalid private pattern row')
        rules.append((parts[0], parts[1], re.compile(parts[2])))
    rules.explicit_count = len(rules)
    rules.extend([('thread-id', 'text', re.compile(r'\bthr_[a-z0-9]{8,}\b')), ('card-key', 'text', re.compile(r'\b[A-Z]{2,8}-[0-9]+\b(?!\.[0-9])'))])
    extra = b''
    if instance:
        extra = Path(instance).read_bytes()
        value = read_instance(extra)
        rules.bead_prefix = value.get('tracker', {}).get('prefix')
        ruling_prefix = value.get('rulings', {}).get('id_prefix')
        if ruling_prefix:
            rules.append(('instance-ruling-id', 'text', re.compile(r'\b' + re.escape(ruling_prefix) + r'\d+\b', re.IGNORECASE)))
        literals = [value['operator']['id'], value['operator']['unix_user'], value['operator']['display_name']]
        literals += [x['name'] for x in value.get('hosts', [])]
        literals += [x['unix_user'] for x in value.get('hosts', []) if x.get('unix_user')]
        for host in value.get('hosts', []):
            for override in host.get('paths', {}).values():
                literals.extend(override if isinstance(override, list) else [override])
        literals += value.get('github', {}).get('audit_owners', [])
        executors = value.get('executors', {})
        priority = executors.get('priority', {})
        coordinators = priority.get('coordinators', [])
        literals += coordinators
        literals += [prefix.rstrip().removesuffix('|').rstrip() for prefix in coordinators]
        literals += [prefix.rstrip().removesuffix('|').rstrip() for prefix in priority.get('top_rung_overrides', {})]
        literals += [x['title_prefix'] for x in executors.get('reservations', [])]
        literals += [value['roles'][x]['title_prefix'] for x in ['vizier', 'registrar']]
        literals += [value['home']['project_name'], value['home']['task_prefix']]
        literals += [entry['domain'] for entry in value.get('stewards', [])]
        ports = [urlparse(value['bb']['server_url']).port]
        ports.extend(service['listen'].rsplit(':', 1)[-1] for service in value.get('services', {}).values() if 'listen' in service)
        literals += [str(port) for port in ports if port is not None and str(port).isdecimal()]
        for section in ['bb', 'approvals', 'rulings', 'state', 'paths']:
            for val in value.get(section, {}).values():
                if isinstance(val, str) and val.startswith('/'):
                    literals.append(val)
        for index, literal in enumerate(literals):
            if literal:
                rules.append(('instance-' + str(index), 'text', re.compile(r'(?<![\w])' + re.escape(literal) + r'(?![\w])')))
    rules.digest = sha(raw + b'\x00' + extra)
    return rules


def scan_message(raw, rules, location):
    scan_bytes(raw, rules[:rules.explicit_count], location)
    if rules.bead_prefix:
        text = raw.decode('utf-8', errors='replace')
        pattern = r'\b' + re.escape(rules.bead_prefix) + r'-[a-z0-9]+(?:\.[0-9]+)*(?![\w.-])'
        raw = re.sub(pattern, lambda match: ' ' * len(match[0]), text).encode()
    scan_bytes(raw, rules[rules.explicit_count:], location)


def scan_bytes(raw, rules, location, scope='text'):
    text = raw.decode('utf-8', errors='replace')
    for rule, applies, pattern in rules:
        if applies == scope:
            match = pattern.search(text)
            if match:
                line = text.count('\n', 0, match.start()) + 1
                raise Leak(rule + ' at ' + location + ':' + str(line))


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], stderr=subprocess.PIPE)


def entries(raw):
    result = []
    seen = set()
    for line in raw.decode().splitlines():
        if not line or line.startswith('#'):
            continue
        row = line.split('\t')
        if len(row) != 3 or not row[2] or row[1] not in ['ready', 'pending'] or row[0] in seen:
            raise ValueError('manifest entry needs path, state and owner')
        if Path(row[0]).is_absolute() or '..' in Path(row[0]).parts:
            raise ValueError('unsafe manifest path')
        seen.add(row[0])
        result.append(row)
    return result


def scan_manifest(root, manifest, rules):
    result = {'ready': [], 'pending': []}
    for path, state, owner in entries(Path(manifest).read_bytes()):
        result[state].append(path)
        if state == 'ready':
            scan_bytes(path.encode(), rules, path, 'path')
            scan_bytes((Path(root) / path).read_bytes(), rules, path)
    return result


def resolve_range(root, outgoing):
    if outgoing.count('..') != 1 or '...' in outgoing:
        raise ValueError('requires base..head')
    base, head = outgoing.split('..')
    return tuple(git(root, 'rev-parse', '--verify', ref + '^{commit}').decode().strip() for ref in [base, head])


def scan_range(root, outgoing, rules):
    base, head = resolve_range(root, outgoing)
    git(root, 'merge-base', '--is-ancestor', base, head)
    commits = git(root, 'rev-list', '--reverse', base + '..' + head).decode().splitlines()
    for commit in commits:
        scan_message(git(root, 'show', '-s', '--format=%B', commit), rules, commit + ':message')
        names = git(root, 'diff-tree', '--root', '-m', '--no-commit-id', '--name-only', '-r', '-z', '--diff-filter=ACMRT', commit).decode().split('\x00')
        try:
            manifest = entries(git(root, 'show', commit + ':export.manifest'))
        except subprocess.CalledProcessError:
            manifest = None
        if manifest is not None:
            names = [path for path, state, owner in manifest if state == 'ready']
        for name in sorted(set(names) - {''}):
            scan_bytes(name.encode(), rules, commit + ':path', 'path')
            scan_bytes(git(root, 'show', commit + ':' + name), rules, commit + ':' + name)
    return {'mode': 'range', 'base': base, 'head': head, 'commits': commits, 'patterns_sha256': rules.digest, 'private': True, 'status': 'clean'}


def verify_receipt(receipt, base, head, rules):
    if any(receipt.get(k) != v for k, v in {'mode': 'range', 'base': base, 'head': head, 'patterns_sha256': rules.digest, 'private': True, 'status': 'clean'}.items()):
        raise ValueError('missing or mismatched private range receipt')


def verify_text_receipt(receipt, raw, rules):
    expected = {'mode': 'text', 'text_sha256': sha(raw), 'patterns_sha256': rules.digest, 'private': True, 'status': 'clean'}
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError('missing or mismatched private text receipt')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--patterns', required=True)
    parser.add_argument('--instance')
    parser.add_argument('--root', default='.')
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--range')
    modes.add_argument('--text')
    modes.add_argument('--manifest')
    parser.add_argument('--receipt', required=True)
    parser.add_argument('--require-receipt')
    args = parser.parse_args()
    try:
        rules = patterns(args.patterns, args.instance)
    except (ValueError, OSError, OverflowError, RecursionError, re.error):
        print('pack-leak-scan: unusable patterns or instance', file=sys.stderr)
        return 2
    try:
        if args.range:
            base, head = resolve_range(args.root, args.range)
            if args.require_receipt:
                verify_receipt(json.loads(Path(args.require_receipt).read_bytes()), base, head, rules)
            result = scan_range(args.root, args.range, rules)
        elif args.text:
            raw = Path(args.text).read_bytes()
            if args.require_receipt:
                verify_text_receipt(json.loads(Path(args.require_receipt).read_bytes()), raw, rules)
            scan_message(raw, rules, 'text')
            result = {'mode': 'text', 'text_sha256': sha(raw), 'patterns_sha256': rules.digest, 'private': True, 'status': 'clean'}
        else:
            result = scan_manifest(args.root, args.manifest, rules)
            result.update(mode='manifest', patterns_sha256=rules.digest, private=True, status='clean')
        path = Path(args.receipt)
        with path.open('w', encoding='utf-8') as stream:
            import os
            os.fchmod(stream.fileno(), 0o600)
            json.dump(result, stream, sort_keys=True)
            stream.write('\n')
        print('clean; receipt written')
        return 0
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(str(exc) if not isinstance(exc, subprocess.CalledProcessError) else 'git scan failed', file=sys.stderr)
        return 1
