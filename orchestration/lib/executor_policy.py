import os
from pathlib import Path
import pwd
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

import orch_config as config  # noqa: E402
from orch_store import Store  # noqa: E402
import orch_platform as platform  # noqa: E402

WEEK_MIN = 10080
FIVE_HOUR_MIN = 300
PRESSURE_FILE = '/proc/pressure/cpu'
COORDINATOR_MARKER = 'coordinator'
SEAT_MARKER = 'seat'
POOL_MODES = ('auto', 'required', 'off')


class WeeklyRules:
    """executors.weekly_rules: reserved accounts on reserved weekdays, and a share of each weekly window kept
    until a weekly deadline, both in the configured timezone."""

    def __init__(self, rules):
        self.timezone = ZoneInfo(rules['timezone'])
        self.reserved_accounts = tuple(rules['reserved_accounts'])
        self.reserved_weekdays = frozenset(rules['reserved_weekdays'])
        self.keep_share = float(rules['keep_share'])
        self.keep_until_weekday = rules['keep_until_weekday']
        self.keep_until_hour = rules['keep_until_hour']
        suspended = rules.get('keep_suspended_until')
        self.keep_suspended_until_ms = config.timestamp_ms(suspended, 'weekly_rules.keep_suspended_until') \
            if suspended is not None else None


class WipCap:
    """executors.wip: the in-progress bead cap per coordinator, with an optional trial lapse."""

    def __init__(self, wip):
        self.cap = wip['cap']
        self.trial_s = wip['trial_days'] * 86400 if 'trial_days' in wip else None
        self.actor_prefixes = tuple(wip['actor_prefixes'])


class Policy:
    def __init__(self, executors, hub_dir):
        config.validate_wip_tracker(executors, hub_dir)
        self.hub_dir = hub_dir
        provider = executors['provider']
        priority = executors['priority']
        self.per_coordinator_cap = executors['per_coordinator_cap']
        self.host_ceiling = executors['host_ceiling']
        self.unknown_data_max = executors['unknown_data_max']
        neon = executors.get('neon', {})
        self.neon_enabled = neon.get('enabled') is True
        self.neon_order = neon.get('order', config.NEON_DEFAULT_ORDER)
        self.neon_expires_at = neon.get('expires_at')
        self.neon_expiry_ms = config.timestamp_ms(neon['expires_at'], 'neon.expires_at') if 'expires_at' in neon else None
        self.neon_route_id = neon.get('route_id')
        rules = executors.get('weekly_rules')
        self.weekly_rules = WeeklyRules(rules) if rules is not None else None
        wip = executors.get('wip')
        self.wip = WipCap(wip) if wip is not None and wip['enabled'] else None
        self.use_account_pool = executors['use_account_pool']
        self.low_headroom_switch = provider['low_headroom_switch']
        self.reserve = provider['reserve']
        self.pace_penalty = provider['pace_penalty']
        self.stale_ms = provider['stale_seconds'] * 1000
        self.ladder = tuple((r['floor'], r['allowed'], r['floor_inclusive']) for r in executors['ladder'])
        self.priority_prefixes = tuple(priority['coordinators'])
        self.top_rung = priority['top_rung']
        self.priority_host_ceiling = priority['host_ceiling']
        self.cpu_pressure_max = priority['cpu_pressure_max']
        self.top_rung_overrides = dict(priority['top_rung_overrides'])
        boost = executors.get('codex_boost')
        self.codex_boost = bool(boost and boost['enabled'])
        self.boost_cap = boost['per_coordinator_cap'] if boost else None
        self.boost_cap_overrides = dict(sorted(boost.get('cap_overrides', {}).items(), key=lambda kv: -len(kv[0]))) if boost else {}
        self.boost_host_ceiling = boost['host_ceiling'] if boost else None
        self.boost_priority_host_ceiling = boost['priority_host_ceiling'] if boost else None
        self.reserved_prefixes = tuple(r['title_prefix'] for r in executors['reservations'])
        self.exempt_counts = {r['title_prefix']: r.get('exempt_executors', 1) for r in executors['reservations']}

    def neon_expired(self, now):
        return self.neon_expiry_ms is not None and now >= self.neon_expiry_ms

    def rung(self, headroom):
        for index, (floor, allowed, inclusive) in enumerate(self.ladder):
            if headroom > floor or (inclusive and headroom == floor):
                return index, allowed
        return None, 0

    def is_priority(self, title):
        t = title or ''
        return bool(self.priority_prefixes) and t.startswith(self.priority_prefixes) \
            and COORDINATOR_MARKER in t.lower()

    def top_rung_for(self, title):
        for prefix, n in self.top_rung_overrides.items():
            if (title or '').startswith(prefix):
                return n
        return self.top_rung

    def boost_cap_for(self, title):
        """The Codex boost cap for one ordinary coordinator: its cap_overrides entry, else the boost cap."""
        for prefix, n in self.boost_cap_overrides.items():
            if (title or '').startswith(prefix):
                return n
        return self.boost_cap

    def reservation(self, title):
        for prefix in self.reserved_prefixes:
            if (title or '').startswith(prefix):
                return prefix
        return None

    def is_reserved(self, title):
        return self.reservation(title) is not None

    def exempt_executors(self, title):
        prefix = self.reservation(title)
        return 0 if prefix is None else self.exempt_counts[prefix]

    def reservation_label(self, title):
        prefix = self.reservation(title)
        if prefix is None:
            return None
        return prefix.rstrip(' |').strip().lower() or 'reserved'


def state_home():
    root = os.environ.get('XDG_STATE_HOME', '')
    return root if os.path.isabs(root) else os.path.expanduser('~/.local/state')


def config_path():
    configured = os.environ.get('ALEPH_ORCH_CONFIG')
    if configured:
        path = Path(configured)
    else:
        path = Path(pwd.getpwuid(os.getuid()).pw_dir) / '.config/aleph-orchestration/operator.toml'
    if not path.is_absolute():
        raise ValueError('config path must be absolute')
    return path


def load(path=None):
    """Load the executor policy of the active generation, only while that generation is current.

    Refuses (ValueError or OSError) when the configured file is missing or differs from the active
    generation's source. A file that is not valid TOML never matches the digest of one that was
    applied, so an edited, corrupted, replaced or deleted file never leaves an older, more
    permissive generation authorizing spawns."""
    path = Path(path) if path else config_path()
    platform.backend()
    store = Store(path.parent)
    with store.lock():
        source = path.read_bytes()
        record = store.record()
        _, _, value = store.pair(record['active'])
    if value['source_sha256'] != config.sha(source):
        raise ValueError('%s differs from the active generation; run `orch apply`' % path)
    return Policy(value['executors'], value['tracker']['hub_dir'])
