import copy
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
import re
import shutil
from pathlib import Path
try:
    import tomllib
except ModuleNotFoundError as exc:
    if exc.name != 'tomllib':
        raise
    raise SystemExit('orchestration requires Python 3.11 or later (tomllib).') from None
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import orch_platform as platform

ROOT = Path(__file__).resolve().parents[1]
NEON_DEFAULT_ORDER = 'last-resort'
RFC3339 = re.compile(
    r'([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2})'
    r'(?:\.([0-9]+))?([Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])'
)


def timestamp_ms(value, field):
    error = 'config.executors.%s: expected a parseable RFC 3339 timestamp' % field
    match = RFC3339.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(error)
    whole, fraction, offset = match.groups()
    try:
        timestamp = datetime.fromisoformat(whole + offset.upper())
    except ValueError as exc:
        raise ValueError(error) from exc
    since_epoch = timestamp - datetime(1970, 1, 1, tzinfo=timezone.utc)
    fraction = (fraction or '').ljust(3, '0')
    return (since_epoch.days * 86400 + since_epoch.seconds) * 1000 + int(fraction[:3]) + bool(fraction[3:].rstrip('0'))


def sha(value):
    return hashlib.sha256(value).hexdigest()


def read_toml(source):
    return tomllib.loads(source.decode())


def validate(value, spec, location='config'):
    if isinstance(spec.get('type'), list):
        for kind in spec['type']:
            try:
                validate(value, dict(spec, type=kind), location)
                return
            except ValueError:
                pass
        raise ValueError(location + ': wrong type')
    types = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float), 'boolean': bool, 'null': type(None)}
    kind = spec.get('type')
    if kind and (not isinstance(value, types[kind]) or kind in ('integer', 'number') and isinstance(value, bool)):
        raise ValueError(location + ': wrong type')
    if 'enum' in spec and value not in spec['enum']:
        raise ValueError(location + ': invalid choice')
    if kind == 'object':
        props = spec.get('properties', {})
        if set(spec.get('required', [])) - value.keys():
            raise ValueError(location + ': missing fields')
        for key, item in value.items():
            rule = props.get(key, spec.get('additionalProperties', False))
            if rule is False:
                raise ValueError(location + '.' + key + ': unknown key')
            if isinstance(rule, dict):
                validate(item, rule, location + '.' + key)
    if kind == 'array':
        if len(value) < spec.get('minItems', 0):
            raise ValueError(location + ': empty array')
        for item in value:
            validate(item, spec['items'], location)
    if kind == 'string' and 'pattern' in spec and not re.search(spec['pattern'], value):
        raise ValueError(location + ': invalid format')
    if kind in ('integer', 'number'):
        if not math.isfinite(value) or value < spec.get('minimum', float('-inf')) or value > spec.get('maximum', float('inf')):
            raise ValueError(location + ': outside bounds')


def merge(defaults, value):
    result = copy.deepcopy(defaults)
    for key, item in value.items():
        if isinstance(result.get(key), dict) and isinstance(item, dict):
            result[key] = merge(result[key], item)
        else:
            result[key] = copy.deepcopy(item)
    return result


def with_defaults(value, defaults=None):
    return merge(json.loads((ROOT / 'defaults.json').read_bytes()) if defaults is None else defaults, value)


def schema(name):
    return json.loads((ROOT / 'schema' / name).read_text())


def validate_wip_tracker(executors, hub_dir):
    if executors.get('wip', {}).get('enabled') and not hub_dir:
        raise ValueError('config.tracker.hub_dir: required when WIP is enabled')


def semantics(value):
    try:
        ZoneInfo(value['operator']['timezone'])
    except ZoneInfoNotFoundError as exc:
        raise ValueError('unknown timezone') from exc
    roles = value['roles']
    for role, field in [('vizier', 'title_prefix'), ('registrar', 'title_prefix'), ('coordinator', 'title_regex'), ('steward', 'title_format')]:
        if '|' not in roles[role][field]:
            raise ValueError('title must contain separator')
    try:
        re.compile(roles['coordinator']['title_regex'])
    except re.error as exc:
        raise ValueError('invalid coordinator regex') from exc
    try:
        roles['steward']['title_format'].format(home='Example', domain='sample', bead='ax-12')
    except (KeyError, ValueError) as exc:
        raise ValueError('invalid steward title format') from exc
    e = value['executors']
    validate_wip_tracker(e, value['tracker']['hub_dir'])
    neon = e.get('neon', {})
    if 'expires_at' in neon:
        timestamp_ms(neon['expires_at'], 'neon.expires_at')
    if neon.get('enabled') and 'route_id' not in neon:
        raise ValueError('config.executors.neon.route_id: required when neon is enabled')
    rules = e.get('weekly_rules')
    if rules:
        try:
            ZoneInfo(rules['timezone'])
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError('config.executors.weekly_rules.timezone: unknown timezone') from exc
        if 'keep_suspended_until' in rules:
            timestamp_ms(rules['keep_suspended_until'], 'weekly_rules.keep_suspended_until')
    ladder = e['ladder']
    if not ladder or any(a['floor'] <= b['floor'] or a['allowed'] < b['allowed'] for a, b in zip(ladder, ladder[1:])):
        raise ValueError('ladder must descend')
    if e['provider']['reserve'] != ladder[-1]['floor']:
        raise ValueError('reserve must equal last floor')
    if e['priority']['host_ceiling'] < e['host_ceiling']:
        raise ValueError('priority ceiling below ordinary ceiling')
    boost = e.get('codex_boost')
    if boost and (boost['per_coordinator_cap'] < e['per_coordinator_cap'] or boost['host_ceiling'] < e['host_ceiling']
                  or boost['priority_host_ceiling'] < max(boost['host_ceiling'], e['priority']['host_ceiling'])):
        raise ValueError('codex boost below the ordinary limits')
    if boost and not all(boost.get('cap_overrides', {})):
        raise ValueError('codex boost cap override needs a non-empty title prefix')
    if boost and any(n < boost['per_coordinator_cap'] or n > boost['host_ceiling'] for n in boost.get('cap_overrides', {}).values()):
        raise ValueError('codex boost cap override outside the boost cap and host ceiling')
    if len({s['domain'] for s in value['stewards']}) != len(value['stewards']):
        raise ValueError('duplicate steward domain')
    for address in [urlparse(value['bb']['server_url']).hostname, value['services']['project_server']['listen'].rsplit(':', 1)[0].strip('[]')]:
        try:
            if not ipaddress.ip_address(address).is_loopback:
                raise ValueError('service must be loopback')
        except (TypeError, ValueError) as exc:
            raise ValueError('service must be loopback') from exc


PATH_KEYS = {'data_dir', 'document', 'ledger', 'routing_overlay', 'hub_dir', 'extra_patterns_file', 'resolver_dirs', 'local_overlay_dir', 'project_roots', 'root', 'waits_watch_dir', 'handoff_preview_dir', 'vizier_dir', 'receipts_dir', 'transcripts_dir', 'report_roots', 'update_dir', 'brief'}


def expand_paths(value, user):
    for key, item in value.items():
        if key in PATH_KEYS:
            value[key] = [platform.expand(v, user) for v in item] if isinstance(item, list) else platform.expand(item, user)
        elif isinstance(item, dict) and key not in ('cap_overrides', 'integrations'):
            expand_paths(item, user)
        elif isinstance(item, list):
            for sub in item:
                if isinstance(sub, dict):
                    expand_paths(sub, user)


def normalize(source, commands=None, defaults=None):
    value = with_defaults(read_toml(source), defaults)
    validate(value, schema('operator-v1.schema.json'))
    running_host = platform.host_name()
    matches = [host for host in value['hosts'] if platform.host_key(host['name']) == running_host]
    if len(matches) != 1:
        raise ValueError('running host requires exactly one matching hosts entry')
    host = matches[0]
    value['operator']['unix_user'] = host.get('unix_user', value['operator']['unix_user'])
    for field, override in host.get('paths', {}).items():
        parts = field.split('.')
        target = value
        for section in parts[:-1]:
            target = target[section]
        target[parts[-1]] = override
    if not value['escalation']['card_label']:
        value['escalation']['card_label'] = 'needs-' + value['operator']['id']
    if 'neon' in value['executors']:
        value['executors']['neon'].setdefault('order', NEON_DEFAULT_ORDER)
    semantics(value)
    user = value['operator']['unix_user']
    expand_paths(value, user)
    state = value['state']
    for key in ['waits_watch_dir', 'handoff_preview_dir', 'vizier_dir', 'receipts_dir']:
        if not state[key]:
            state[key] = str(Path(state['root']) / key.removesuffix('_dir').replace('_', '-'))
    for directory in value['waits']['resolver_dirs']:
        stat = Path(directory).stat()
        if stat.st_uid != platform.account(user).pw_uid or stat.st_mode & 0o022 or not Path(directory).is_dir():
            raise ValueError('unsafe resolver directory')
    value.update(platform=platform.backend(), source_sha256=sha(source))
    if commands is None:
        commands = {}
        for name in ['bb', 'gh', 'git', 'bd']:
            command = value['bb']['cli'] if name == 'bb' else name
            resolved = shutil.which(command)
            commands[name] = str(Path(resolved).absolute()) if resolved else None
    if set(commands) != {'bb', 'gh', 'git', 'bd'} or any(p is not None and not Path(p).is_absolute() for p in commands.values()):
        raise ValueError('invalid resolved commands')
    value['commands'] = commands
    if commands['bb'] is not None:
        value['bb']['cli'] = commands['bb']
    return value


def validate_normalized(value, source, frozen_schema=None):
    validate(value, schema('operator-normalized-v1.schema.json') if frozen_schema is None else frozen_schema)
    if value['platform'] != platform.backend():
        raise ValueError('config platform mismatch')
    if value['source_sha256'] != sha(source):
        raise ValueError('source hash mismatch')
    platform.identity(value['operator']['unix_user'])
    return value


def roles_for_title(value, title):
    roles = value['roles']
    found = []
    for role in ['vizier', 'registrar']:
        if roles[role].get('enabled', True) and title.startswith(roles[role]['title_prefix']):
            found.append(role)
    if re.search(roles['coordinator']['title_regex'], title):
        found.append('coordinator')
    pattern = re.escape(roles['steward']['title_format'])
    for field in ['home', 'domain', 'bead']:
        pattern = pattern.replace(re.escape('{' + field + '}'), '.+')
    if re.fullmatch(pattern, title):
        found.append('steward')
    if 'execute task' in title.lower():
        found.append('executor')
    return found
