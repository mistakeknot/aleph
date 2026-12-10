import contextlib
import datetime
import importlib.machinery
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(ROOT / 'tests'))
sys.dont_write_bytecode = True
import executor_policy
import orch_platform
from orch_store import Store
import synthetic as S

FIXTURE = (ROOT / 'tests' / 'fixtures' / 'alex-full.toml').read_text()
WEEK_MS = 7 * 24 * 3600 * 1000
FIVE_H_MS = 5 * 3600 * 1000
DAY_MS = 86400 * 1000
(F1, A1, _), (F2, A2, _), (F3, A3, _) = S.LADDER
HC = S.HOST_CEILING
PHC = S.PRIORITY_HOST_CEILING
TOP = S.PRIORITY_TOP_RUNG
BC = S.BOOST_CAP
BHC = S.BOOST_HOST_CEILING
BPHC = S.BOOST_PRIORITY_HOST_CEILING
TABLE_ANCHOR = '[seats]\n'
AT_LIMIT = '%.2f' % S.CPU_PRESSURE_MAX
OVER_LIMIT = '%.2f' % (S.CPU_PRESSURE_MAX + 0.01)

FAKE_BB = '''#!/usr/bin/env python3
import json, os, sys, time
d = os.environ["FAKE_BB_DIR"]
argv = sys.argv[1:]
with open(os.path.join(d, "calls.log"), "a") as log:
    log.write(json.dumps(argv) + "\\n")
for rule in json.load(open(os.path.join(d, "rules.json"))):
    if rule["argv"] == argv:
        time.sleep(rule.get("sleep", 0))
        sys.stdout.write(rule.get("stdout", ""))
        sys.stderr.write(rule.get("stderr", ""))
        sys.exit(rule.get("rc", 0))
sys.stderr.write("no rule for %r\\n" % argv)
sys.exit(97)
'''

ABSENT = {'ok': False, 'error': {'code': 'unknown_command'}}


def load_tool(name):
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_'), str(BIN / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


EH = load_tool('executor-headroom')
WD = load_tool('executor-watchdog')


def now_ms():
    return int(time.time() * 1000)


def account(provider='claude', ident='acct0001-aaaa', five=None, seven=None, seven_elapsed=0.5,
            enabled=True, status='ready', held=None, restriction=None, age_ms=60000):
    n = now_ms()
    a = {'id': ident, 'provider': provider, 'enabled': enabled, 'status': status,
         'heldUntil': held, 'usageRestriction': restriction, 'observedAt': n - age_ms}
    if five is not None:
        a['fiveHourUtilization'] = five
        a['fiveHourResetAt'] = n + FIVE_H_MS // 2
    if seven is not None:
        a['sevenDayUtilization'] = seven
        a['sevenDayResetAt'] = n + int(WEEK_MS * (1.0 - seven_elapsed))
    return a


def thread(ident, title, parent=None, status='active'):
    return {'id': ident, 'title': title, 'status': status, 'parentThreadId': parent}


def rule(argv, stdout='', rc=0, stderr='', sleep=0):
    return {'argv': argv + ['--json'], 'stdout': stdout, 'rc': rc, 'stderr': stderr, 'sleep': sleep}


class ToolCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bbdir = self.root / 'bb'
        self.bbdir.mkdir()
        fake = self.bbdir / 'bb'
        fake.write_text(FAKE_BB)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        (self.bbdir / 'calls.log').write_text('')
        self.pressure = self.root / 'pressure'
        self.set_pressure(1.0)
        env = {'BB': str(fake), 'FAKE_BB_DIR': str(self.bbdir), 'HOME': str(self.root),
               'EXECUTOR_HEADROOM_STATE': str(self.root / 'hstate'),
               'EXECUTOR_HEADROOM_GOVERNOR': str(self.root / 'governor-absent.json'),
               'EXECUTOR_HEADROOM_NEON_QUOTA_LOG': str(self.root / 'neon-quota-absent.jsonl'),
               'EXECUTOR_HEADROOM_PRESSURE': str(self.pressure),
               'EXECUTOR_WATCHDOG_DIR': str(self.root / 'wstate'),
               'EXECUTOR_HEADROOM_WEEKLY_RULES': 'off',
               'EXECUTOR_HEADROOM_PACE_AWARE': 'codex',
               'PYTHONDONTWRITEBYTECODE': '1'}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        pace = patch.object(EH, 'PACE_AWARE_PROVIDERS', ('codex',))
        pace.start()
        self.addCleanup(pace.stop)
        self.addCleanup(patcher.stop)
        os.environ.pop('XDG_STATE_HOME', None)
        os.environ.pop('BB_THREAD_ID', None)
        os.environ.pop('EXECUTOR_HEADROOM_BD_DIR', None)
        os.environ.pop('EXECUTOR_HEADROOM_FORECAST', None)
        self.use()

    def instance_text(self, edits=()):
        text = FIXTURE
        user = pwd.getpwuid(os.getuid()).pw_name
        for old, new in (('name = "devbox"', 'name = "%s"' % orch_platform.host_name()),
                         ('unix_user = "alex"', 'unix_user = "%s"' % user)):
            self.assertGreaterEqual(text.count(old), 1)
            text = text.replace(old, new)
        for old, new in edits:
            self.assertEqual(text.count(old), 1, old)
            text = text.replace(old, new)
        return text

    def use(self, edits=()):
        directory = self.root / ('cfg%d' % len(list(self.root.glob('cfg*'))))
        directory.mkdir()
        path = directory / 'operator.toml'
        path.write_text(self.instance_text(edits))
        store = Store(directory)
        store.apply(store.render(path))
        self.config = path
        os.environ['ALEPH_ORCH_CONFIG'] = str(path)
        self.policy = executor_policy.load(path)
        return self.policy

    def set_pressure(self, avg10):
        self.pressure.write_text('some avg10=%s avg60=1.00 avg300=1.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n' % avg10)

    def rules(self, rules):
        (self.bbdir / 'rules.json').write_text(json.dumps(rules))

    def calls(self):
        return [json.loads(x) for x in (self.bbdir / 'calls.log').read_text().splitlines()]

    def pool(self, accounts, accepting=True, threads=(), status_rc=0, list_rc=0, list_sleep=0, status_sleep=0,
             status_out=None):
        status = {} if accepting is None else {'accepting': accepting}
        self.rules([
            rule(['pool', 'status'], status_out if status_out is not None else json.dumps(status),
                 rc=status_rc, stderr='status failed\n' if status_rc else '', sleep=status_sleep),
            rule(['pool', 'account', 'list'], json.dumps({'accounts': accounts}), rc=list_rc,
                 stderr='list failed\n' if list_rc else '', sleep=list_sleep),
            rule(['thread', 'list'], json.dumps(list(threads))),
        ])

    def absent_pool(self, threads=()):
        self.rules([
            rule(['pool', 'status'], json.dumps(ABSENT), rc=1, stderr='unknown command\n'),
            rule(['pool', 'account', 'list'], json.dumps(ABSENT), rc=1, stderr='unknown command\n'),
            rule(['thread', 'list'], json.dumps(list(threads))),
        ])

    def decide(self, provider='claude', coordinator='c1'):
        return EH.decide(provider, coordinator, now_ms(), self.policy)

    def fleet(self, title='Zed coordinator', own=0, others=0, other_title='Other coordinator', extra=()):
        out = [thread('c1', title), thread('c2', other_title)]
        out += [thread('own%d' % i, 'Executor own %d' % i, 'c1') for i in range(own)]
        out += [thread('oth%d' % i, 'Executor other %d' % i, 'c2') for i in range(others)]
        out += list(extra)
        return out


class LadderTests(ToolCase):
    def test_default_ladder_boundaries_and_inclusivity(self):
        up = lambda x: math.nextafter(x, 2.0)
        down = lambda x: math.nextafter(x, -1.0)
        cases = [(1.0, A1), (up(F1), A1), (F1, A2), (down(F1), A2), ((F1 + F2) / 2, A2),
                 (up(F2), A2), (F2, A2), (down(F2), A3), ((F2 + F3) / 2, A3),
                 (up(F3), A3), (F3, 0), (down(F3), 0), (F3 / 2, 0), (0.0, 0)]
        for headroom, expected in cases:
            with self.subTest(headroom=headroom):
                self.assertEqual(self.policy.rung(headroom)[1], expected)
                self.assertEqual(EH.ladder(headroom, self.policy), expected)

    def test_rung_index_is_none_below_the_last_floor(self):
        self.assertEqual(self.policy.rung(1.0)[0], 0)
        self.assertEqual(self.policy.rung((F1 + F2) / 2)[0], 1)
        self.assertEqual(self.policy.rung((F2 + F3) / 2)[0], 2)
        self.assertIsNone(self.policy.rung(F3)[0])

    def flipped(self, *indexes):
        return [(S.rung_text(i), S.rung_text(i, not S.LADDER[i][2])) for i in indexes]

    def test_flipped_inclusivity_moves_each_boundary(self):
        policy = self.use(self.flipped(0, 1, 2))
        for headroom, expected in [(F1, A1), (math.nextafter(F1, -1.0), A2), (F2, A3),
                                   (math.nextafter(F2, 2.0), A2), (F3, A3),
                                   (math.nextafter(F3, -1.0), 0)]:
            with self.subTest(headroom=headroom):
                self.assertEqual(policy.rung(headroom)[1], expected)

    def test_ladder_values_come_from_the_config(self):
        floor = (1.0 + F1) / 2
        policy = self.use([('floor = %r\nallowed = %d' % (F1, A1), 'floor = %r\nallowed = %d' % (floor, A1 + 1))])
        self.assertEqual(policy.rung((1.0 + floor) / 2)[1], A1 + 1)
        self.assertEqual(policy.rung(floor)[1], A2)
        self.assertEqual(policy.rung(F1)[1], A2)

    def test_pool_places_exact_binary_headrooms_on_the_boundaries(self):
        now = now_ms()
        for utilization, expected, top in [(0.0, A1, True), (1.0 - (1.0 + F1) / 2, A1, True), (1.0 - F1, A2, False),
                                           (1.0 - F2, A2, False), (1.0 - (F2 + F3) / 2, A3, False),
                                           (1.0 - F3, 0, False)]:
            with self.subTest(utilization=utilization):
                self.pool([account(five=utilization)])
                allowed, headroom, detail, is_top = EH.pool_allowed('claude', now, self.policy)
                self.assertEqual((allowed, is_top), (expected, top))
        self.pool([account(five=0.9)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[0], 0)
        self.pool([account(five=1.0)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[0], 0)

    def test_pool_boundary_follows_flipped_inclusivity(self):
        self.use(self.flipped(0))
        self.pool([account(five=1.0 - F1)])
        allowed, _, _, top = EH.pool_allowed('claude', now_ms(), self.policy)
        self.assertEqual((allowed, top), (A1, True))

    def test_best_account_wins_and_weekly_pace_penalty_applies(self):
        now = now_ms()
        self.pool([account(ident='aaaa0001', five=0.9), account(ident='bbbb0002', five=0.2)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[1], 0.8)
        self.pool([account(seven=0.5, seven_elapsed=0.25)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[1], round(0.5 - S.PACE_PENALTY, 3))
        self.pool([account(seven=0.5, seven_elapsed=0.75)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[1], 0.5)

    def test_pace_penalty_comes_from_the_config(self):
        self.use([('pace_penalty = %r' % S.PACE_PENALTY, 'pace_penalty = 0.05')])
        self.pool([account(seven=0.5, seven_elapsed=0.25)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[1], 0.45)

    def test_stale_seconds_come_from_the_config(self):
        fresh, stale = (S.STALE_SECONDS - 500) * 1000, (S.STALE_SECONDS + 400) * 1000
        self.pool([account(five=0.1, age_ms=fresh)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], A1)
        self.pool([account(five=0.1, age_ms=stale)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], 0)
        anchor = 'stale_seconds = %d' % S.STALE_SECONDS
        self.use([(anchor, 'stale_seconds = %d' % (2 * S.STALE_SECONDS))])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], A1)
        self.use([(anchor, 'stale_seconds = %d' % (S.STALE_SECONDS - 900))])
        self.pool([account(five=0.1, age_ms=fresh)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], 0)


class PoolStateTests(ToolCase):
    MODES = ('auto', 'required')

    def mode(self, mode):
        if mode != 'auto':
            self.use([('use_account_pool = "auto"', 'use_account_pool = "%s"' % mode)])

    def test_row1_off_reads_no_pool_and_applies_only_the_cap(self):
        self.use([('use_account_pool = "auto"', 'use_account_pool = "off"')])
        for accepting in (False, True):
            self.pool([], accepting=accepting, threads=self.fleet())
            d = self.decide()
            self.assertEqual((d['allowed'], d['spawn'], d['headroom']), (2, True, None))
            self.assertIn('not consulted', d['reason'])
        self.assertTrue(all(c[0] != 'pool' for c in self.calls()))

    def test_row1_off_still_honors_cap_and_host_ceiling(self):
        self.use([('use_account_pool = "auto"', 'use_account_pool = "off"')])
        self.pool([], threads=self.fleet(own=2))
        self.assertFalse(self.decide()['spawn'])
        self.pool([], threads=self.fleet(own=1, others=HC - 1))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling %d reached' % HC, d['reason'])

    def test_row2_required_with_an_absent_pool_allows_zero(self):
        self.mode('required')
        self.absent_pool(self.fleet())
        d = self.decide()
        self.assertEqual((d['allowed'], d['spawn']), (0, False))
        self.assertIn('required but absent', d['reason'])

    def test_row3_not_accepting_allows_zero_in_both_modes(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                self.mode(mode)
                self.pool([account(five=0.1)], accepting=False, threads=self.fleet())
                d = self.decide()
                self.assertEqual((d['allowed'], d['spawn']), (0, False))
                self.assertEqual(d['reason'], 'pool not accepting')

    def test_row3_not_accepting_beats_a_failed_account_read(self):
        for mode in self.MODES:
            for kind in ('rc', 'timeout'):
                with self.subTest(mode=mode, kind=kind):
                    self.mode(mode)
                    if kind == 'rc':
                        self.pool([], accepting=False, threads=self.fleet(), list_rc=1)
                    else:
                        self.pool([], accepting=False, threads=self.fleet(), list_sleep=5)
                    with patch.object(EH, 'BB_TIMEOUT_S', 1):
                        d = self.decide()
                    self.assertEqual((d['allowed'], d['spawn']), (0, False))
                    self.assertEqual(d['reason'], 'pool not accepting')

    def test_row4_read_failures_allow_unknown_data_max_in_both_modes(self):
        for mode in self.MODES:
            for kind in ('status-rc', 'status-malformed', 'status-timeout', 'list-rc', 'list-timeout',
                         'list-malformed', 'status-no-json-error'):
                with self.subTest(mode=mode, kind=kind):
                    self.mode(mode)
                    threads = self.fleet()
                    good = [account(five=0.1)]
                    if kind == 'status-rc':
                        self.pool(good, threads=threads, status_rc=2)
                    elif kind == 'status-malformed':
                        self.pool(good, threads=threads, status_out='not json')
                    elif kind == 'status-timeout':
                        self.pool(good, threads=threads, status_sleep=5)
                    elif kind == 'list-rc':
                        self.pool(good, threads=threads, list_rc=2)
                    elif kind == 'list-timeout':
                        self.pool(good, threads=threads, list_sleep=5)
                    elif kind == 'list-malformed':
                        self.pool('nope', threads=threads)
                    else:
                        self.pool(good, accepting=None, threads=threads, status_rc=1, status_out='')
                    with patch.object(EH, 'BB_TIMEOUT_S', 1):
                        d = self.decide()
                    self.assertEqual((d['allowed'], d['spawn']), (1, True))
                    self.assertTrue(d['reason'].startswith('unknown: pool read failed'), d['reason'])

    def test_row4_failed_account_read_with_acceptance_unreported_is_unknown(self):
        self.pool([], accepting=None, threads=self.fleet(), list_rc=1)
        d = self.decide()
        self.assertEqual(d['allowed'], 1)
        self.assertTrue(d['reason'].startswith('unknown: pool read failed'))

    def test_row4_unknown_data_max_comes_from_the_config(self):
        self.pool([account(five=0.1)], threads=self.fleet(), status_rc=2)
        self.assertEqual(self.decide()['allowed'], 1)
        self.use([('unknown_data_max = 1', 'unknown_data_max = 0')])
        self.assertEqual(self.decide()['allowed'], 0)

    def test_row5_auto_with_an_absent_pool_allows_unknown_data_max(self):
        self.absent_pool(self.fleet())
        d = self.decide()
        self.assertEqual((d['allowed'], d['spawn'], d['headroom']), (1, True, None))
        self.assertTrue(d['reason'].startswith('unknown: no account pool'), d['reason'])
        self.use([('unknown_data_max = 1', 'unknown_data_max = 0')])
        self.assertEqual(self.decide()['allowed'], 0)

    def test_absent_pool_needs_the_unknown_command_code(self):
        self.mode('required')
        self.rules([rule(['pool', 'status'], json.dumps({'ok': False, 'error': {'code': 'internal'}}), rc=1),
                    rule(['thread', 'list'], json.dumps(self.fleet()))])
        d = self.decide()
        self.assertEqual(d['allowed'], 1)
        self.assertTrue(d['reason'].startswith('unknown: pool read failed'))

    def test_row6_no_enabled_usable_account_allows_zero_in_both_modes(self):
        n = now_ms()
        unusable = {
            'none': [],
            'disabled': [account(five=0.1, enabled=False)],
            'other provider': [account(provider='codex', five=0.1)],
            'stale': [account(five=0.1, age_ms=7200 * 1000)],
            'held': [account(five=0.1, held=n + 3600 * 1000)],
            'restricted': [account(five=0.1, restriction='limit')],
            'not ready': [account(five=0.1, status='needs_login')],
        }
        for mode in self.MODES:
            for name, accounts in unusable.items():
                with self.subTest(mode=mode, accounts=name):
                    self.mode(mode)
                    self.pool(accounts, threads=self.fleet())
                    d = self.decide()
                    self.assertEqual((d['allowed'], d['spawn']), (0, False))
                    self.assertTrue(d['reason'].startswith('no usable claude account'), d['reason'])

    def test_row7_usable_accounts_without_utilization_allow_unknown_data_max(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                self.mode(mode)
                self.pool([account()], threads=self.fleet())
                d = self.decide()
                self.assertEqual((d['allowed'], d['spawn'], d['headroom']), (1, True, None))
                self.assertTrue(d['reason'].startswith('unknown: no utilization reported'), d['reason'])

    def test_row8_acceptance_not_reported_caps_the_ladder_at_unknown_data_max(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                self.mode(mode)
                self.pool([account(five=0.1)], accepting=None, threads=self.fleet())
                d = self.decide()
                self.assertEqual((d['allowed'], d['headroom']), (1, 0.9))
                self.assertIn('acceptance not reported', d['reason'])

    def test_row8_takes_the_smaller_of_ladder_and_unknown_data_max(self):
        self.use([('unknown_data_max = 1', 'unknown_data_max = 0')])
        self.pool([account(five=0.1)], accepting=None, threads=self.fleet())
        self.assertEqual(self.decide()['allowed'], 0)
        self.use()
        self.pool([account(five=0.8)], accepting=None, threads=self.fleet())
        self.assertEqual(self.decide()['allowed'], 1)

    def test_row8_acceptance_not_reported_with_a_zero_ladder_allows_zero(self):
        self.pool([account(five=0.95)], accepting=None, threads=self.fleet())
        d = self.decide()
        self.assertEqual((d['allowed'], d['spawn']), (0, False))

    def test_row8_does_not_confer_the_priority_top_rung(self):
        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        self.pool([account(five=0.1)], accepting=None, threads=self.fleet(title='Prio | coordinator'))
        self.assertEqual(self.decide()['allowed'], 1)
        self.assertEqual(policy.top_rung_for('Prio | coordinator'), TOP)

    def test_row9_accepting_uses_the_ladder(self):
        for mode in self.MODES:
            for five, expected in [(0.1, 2), (0.6, 2), (0.8, 1), (0.95, 0)]:
                with self.subTest(mode=mode, five=five):
                    self.mode(mode)
                    self.pool([account(five=five)], accepting=True, threads=self.fleet())
                    d = self.decide()
                    self.assertEqual(d['allowed'], expected)
                    self.assertEqual(d['spawn'], expected > 0)

    def test_pool_state_is_per_provider(self):
        self.pool([account(provider='claude', five=0.95), account(provider='codex', ident='cccc0001', five=0.1)],
                  threads=self.fleet())
        self.assertEqual(self.decide('claude')['allowed'], 0)
        self.assertEqual(self.decide('codex')['allowed'], 2)

    def test_use_account_pool_is_read_from_the_config_in_every_mode(self):
        self.assertEqual(self.policy.use_account_pool, 'auto')
        for mode in ('required', 'off'):
            self.use([('use_account_pool = "auto"', 'use_account_pool = "%s"' % mode)])
            self.assertEqual(self.policy.use_account_pool, mode)


class DecideTests(ToolCase):
    def top_pool(self, threads):
        self.pool([account(five=0.1)], threads=threads)

    def test_cap_limits_the_ladder_and_the_running_count_gates_the_spawn(self):
        self.top_pool(self.fleet(own=1))
        d = self.decide()
        self.assertEqual((d['allowed'], d['running'], d['spawn']), (2, 1, True))
        self.top_pool(self.fleet(own=2))
        d = self.decide()
        self.assertEqual((d['allowed'], d['running'], d['spawn']), (2, 2, False))

    def test_cap_comes_from_the_config(self):
        self.use([('per_coordinator_cap = 2', 'per_coordinator_cap = 1')])
        self.top_pool(self.fleet(own=1))
        d = self.decide()
        self.assertEqual((d['allowed'], d['spawn']), (1, False))

    def test_children_of_other_providers_count_against_the_cap(self):
        self.top_pool(self.fleet(own=2))
        self.assertFalse(self.decide('codex')['spawn'])

    def test_only_active_non_seat_children_of_coordinators_count(self):
        extra = [thread('s1', 'Review seat', 'c1'), thread('d1', 'Done executor', 'c1', status='idle'),
                 thread('p1', 'Planner', 'c3'), thread('c3', 'Planning thread')]
        self.top_pool(self.fleet(own=1, extra=extra))
        d = self.decide()
        self.assertEqual((d['running'], d['host_running']), (1, 1))

    def test_host_ceiling_refuses_and_comes_from_the_config(self):
        self.top_pool(self.fleet(others=HC))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling %d reached' % HC, d['reason'])
        self.top_pool(self.fleet(others=HC - 1))
        self.assertTrue(self.decide()['spawn'])
        self.use([('host_ceiling = %d' % HC, 'host_ceiling = 3')])
        self.top_pool(self.fleet(others=3))
        self.assertIn('host ceiling 3 reached', self.decide()['reason'])

    def prio(self, extra=()):
        edits = [('coordinators = []', 'coordinators = ["Prio |", "Shop |"]')]
        return self.use(edits + list(extra))

    def test_no_priority_prefixes_means_no_priority_coordinator(self):
        self.assertFalse(self.policy.is_priority('Shop | coordinator'))
        self.top_pool(self.fleet(title='Shop | coordinator'))
        self.assertEqual(self.decide()['allowed'], 2)

    def test_priority_needs_the_prefix_and_a_coordinator_title(self):
        policy = self.prio()
        self.assertTrue(policy.is_priority('Prio | Coordinator'))
        self.assertFalse(policy.is_priority('Prio | planner'))
        self.assertFalse(policy.is_priority('Other | coordinator'))
        self.assertFalse(policy.is_priority('Priority | coordinator'))
        self.assertFalse(policy.is_priority(None))

    def test_priority_top_rung_replaces_the_cap_only_on_the_first_rung(self):
        self.prio()
        self.top_pool(self.fleet(title='Prio | coordinator'))
        self.assertEqual(self.decide()['allowed'], TOP)
        self.pool([account(five=0.6)], threads=self.fleet(title='Prio | coordinator'))
        self.assertEqual(self.decide()['allowed'], 2)
        self.pool([account(five=0.95)], threads=self.fleet(title='Prio | coordinator'))
        self.assertEqual(self.decide()['allowed'], 0)

    def test_non_priority_coordinator_keeps_the_cap(self):
        self.prio()
        self.top_pool(self.fleet(title='Plain coordinator'))
        self.assertEqual(self.decide()['allowed'], 2)

    def test_top_rung_override_applies_to_its_prefix(self):
        policy = self.prio()
        prefix, override = S.TOP_RUNG_OVERRIDE
        self.assertEqual(policy.top_rung_for(prefix + ' coordinator'), override)
        self.assertEqual(policy.top_rung_for('Prio | coordinator'), TOP)
        self.top_pool(self.fleet(title=prefix + ' coordinator'))
        self.assertEqual(self.decide()['allowed'], override)

    def test_top_rung_and_overrides_come_from_the_config(self):
        prefix, override = S.TOP_RUNG_OVERRIDE
        self.prio([('top_rung = %d' % TOP, 'top_rung = %d' % (TOP + 1)),
                   ('"%s" = %d' % (prefix, override), '"%s" = %d' % (prefix, override + 1))])
        self.top_pool(self.fleet(title='Prio | coordinator'))
        self.assertEqual(self.decide()['allowed'], TOP + 1)
        self.top_pool(self.fleet(title=prefix + ' coordinator'))
        self.assertEqual(self.decide()['allowed'], override + 1)

    def test_priority_host_ceiling_is_higher_and_comes_from_the_config(self):
        self.prio()
        self.top_pool(self.fleet(title='Prio | coordinator', others=HC))
        self.assertTrue(self.decide()['spawn'])
        self.top_pool(self.fleet(title='Prio | coordinator', others=PHC))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling %d reached' % PHC, d['reason'])
        self.prio([('host_ceiling = %d' % PHC, 'host_ceiling = %d' % (HC + 1))])
        self.top_pool(self.fleet(title='Prio | coordinator', others=HC + 1))
        self.assertIn('host ceiling %d reached' % (HC + 1), self.decide()['reason'])
        self.top_pool(self.fleet(title='Plain coordinator', others=HC))
        self.assertIn('host ceiling %d reached' % HC, self.decide()['reason'])

    def test_cpu_pressure_above_the_limit_refuses_a_priority_spawn(self):
        self.prio()
        self.top_pool(self.fleet(title='Prio | coordinator'))
        for value, expected in [(AT_LIMIT, True), (OVER_LIMIT, False), ('0.00', True), ('99.00', False)]:
            with self.subTest(pressure=value):
                self.set_pressure(value)
                d = self.decide()
                self.assertEqual(d['spawn'], expected)
                self.assertEqual('cpu pressure' in d['reason'], not expected)

    def test_cpu_pressure_limit_comes_from_the_config(self):
        self.prio([('cpu_pressure_max = %r' % S.CPU_PRESSURE_MAX, 'cpu_pressure_max = 10.0')])
        self.top_pool(self.fleet(title='Prio | coordinator'))
        self.set_pressure('20.00')
        self.assertFalse(self.decide()['spawn'])
        self.set_pressure('10.00')
        self.assertTrue(self.decide()['spawn'])

    def test_pressure_does_not_refuse_a_non_priority_spawn(self):
        self.prio()
        self.set_pressure('99.00')
        self.top_pool(self.fleet(title='Plain coordinator'))
        self.assertTrue(self.decide()['spawn'])

    def test_unreadable_pressure_limits_a_priority_coordinator_to_one(self):
        self.prio()
        for content in (None, 'some avg10=nan avg60=1 total=1\n', 'some avg10=150 avg60=1 total=1\n', 'garbage\n'):
            with self.subTest(content=content):
                if content is None:
                    self.pressure.unlink()
                else:
                    self.pressure.write_text(content)
                self.top_pool(self.fleet(title='Prio | coordinator', own=0))
                d = self.decide()
                self.assertEqual((d['allowed'], d['spawn']), (1, True))
                self.assertIn('cpu pressure unreadable', d['reason'])
                self.top_pool(self.fleet(title='Prio | coordinator', own=1))
                self.assertFalse(self.decide()['spawn'])
        self.set_pressure('1.00')

    BOOST = ('[executors.priority]\n', '[executors.codex_boost]\nenabled = true\nper_coordinator_cap = %d\n'
             'host_ceiling = %d\npriority_host_ceiling = %d\n\n[executors.priority]\n' % (BC, BHC, BPHC))

    def codex_top(self, threads):
        self.pool([account(provider='codex', five=0.1)], threads=threads)

    def boost(self, extra=()):
        return self.prio([self.BOOST] + list(extra))

    def test_codex_boost_raises_cap_and_ceiling_for_codex_picks_only(self):
        self.boost()
        self.codex_top(self.fleet(title='Plain coordinator', own=BC - 1, others=BHC - BC - 1))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (BC, True))
        self.assertIn('codex boost', d['reason'])
        self.codex_top(self.fleet(title='Plain coordinator', own=BC))
        self.assertFalse(self.decide('codex')['spawn'])
        self.codex_top(self.fleet(title='Plain coordinator', own=2, others=BHC - 2))
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling %d reached' % BHC, d['reason'])

    def test_codex_boost_leaves_claude_limits_unchanged(self):
        self.boost()
        self.top_pool(self.fleet(title='Plain coordinator', own=2))
        d = self.decide('claude')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))
        self.top_pool(self.fleet(title='Plain coordinator', own=0, others=HC))
        self.assertIn('host ceiling %d reached' % HC, self.decide('claude')['reason'])

    def overrides(self, body):
        anchor = 'priority_host_ceiling = %d\n' % BPHC
        return self.boost([(anchor, anchor + '\n[executors.codex_boost.cap_overrides]\n' + body)])

    OVERRIDE = '"sample |" = %d\n' % S.BOOST_CAP_OVERRIDE

    def test_codex_boost_cap_override_applies_to_one_coordinator_only(self):
        self.overrides(self.OVERRIDE)
        over = S.BOOST_CAP_OVERRIDE
        self.codex_top(self.fleet(title='sample | coordinator', own=over - 1, others=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (over, True))
        self.codex_top(self.fleet(title='sample | coordinator', own=over))
        self.assertFalse(self.decide('codex')['spawn'])
        self.codex_top(self.fleet(title='Plain coordinator', own=BC))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (BC, False))

    def test_codex_boost_cap_override_keeps_the_other_limits(self):
        self.overrides(self.OVERRIDE)
        self.codex_top(self.fleet(title='sample | coordinator', own=3, others=BHC - 3))
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling %d reached' % BHC, d['reason'])
        self.codex_top(self.fleet(title='sample | coordinator', own=2))
        self.set_pressure(OVER_LIMIT)
        self.assertIn('cpu pressure', self.decide('codex')['reason'])
        self.set_pressure('1.00')
        self.top_pool(self.fleet(title='sample | coordinator', own=2))
        self.assertEqual((self.decide('claude')['allowed'], self.decide('claude')['spawn']), (2, False))
        self.pool([account(provider='codex', five=0.6)], threads=self.fleet(title='sample | coordinator', own=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))

    def test_codex_boost_cap_override_outside_the_boost_limits_is_refused(self):
        for bad in (BC - 1, BHC + 1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.overrides('"sample |" = %d\n' % bad)

    def test_codex_boost_cap_override_empty_prefix_is_refused(self):
        with self.assertRaises(ValueError):
            self.overrides('"" = %d\n' % S.BOOST_CAP_OVERRIDE)

    def test_codex_boost_cap_override_root_key_is_not_a_path(self):
        self.overrides('"root" = %d\n' % S.BOOST_CAP_OVERRIDE)
        self.codex_top(self.fleet(title='root coordinator', own=S.BOOST_CAP_OVERRIDE - 1))
        self.assertEqual(self.decide('codex')['allowed'], S.BOOST_CAP_OVERRIDE)

    def test_codex_boost_cap_override_most_specific_prefix_wins(self):
        broad, narrow = '"sample |" = %d\n' % (BC + 1), '"sample | coordinator" = %d\n' % S.BOOST_CAP_OVERRIDE
        for body in (broad + narrow, narrow + broad):
            self.overrides(body)
            self.codex_top(self.fleet(title='sample | coordinator', own=S.BOOST_CAP_OVERRIDE - 1))
            self.assertEqual(self.decide('codex')['allowed'], S.BOOST_CAP_OVERRIDE)
            self.codex_top(self.fleet(title='sample | other', own=BC))
            self.assertEqual(self.decide('codex')['allowed'], BC + 1)

    def test_codex_boost_needs_the_top_rung(self):
        self.boost()
        self.pool([account(provider='codex', five=0.6)], threads=self.fleet(title='Plain coordinator', own=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))
        self.assertNotIn('codex boost', d['reason'])

    def test_codex_boost_off_switch_and_absent_section_change_nothing(self):
        for make in (lambda: self.boost([('enabled = true', 'enabled = false')]), self.prio):
            policy = make()
            self.assertFalse(policy.codex_boost)
            self.codex_top(self.fleet(title='Plain coordinator', own=2))
            self.assertFalse(self.decide('codex')['spawn'])

    def test_codex_boost_applies_the_pressure_refusal_to_ordinary_coordinators(self):
        self.boost()
        self.codex_top(self.fleet(title='Plain coordinator', own=2))
        self.set_pressure(OVER_LIMIT)
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('cpu pressure', d['reason'])
        self.set_pressure(AT_LIMIT)
        self.assertTrue(self.decide('codex')['spawn'])
        self.pressure.unlink()
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('not applied', d['reason'])
        self.set_pressure('1.00')

    def test_codex_boost_priority_ceiling_and_top_rung(self):
        self.boost()
        self.codex_top(self.fleet(title='Prio | coordinator', own=TOP - 1, others=BHC))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (TOP, True))
        self.codex_top(self.fleet(title='Prio | coordinator', own=1, others=BPHC - 1))
        self.assertIn('host ceiling %d reached' % BPHC, self.decide('codex')['reason'])
        self.codex_top(self.fleet(title='Prio | coordinator', own=1, others=PHC - 1))
        self.assertTrue(self.decide('claude')['spawn'] is False)

    def test_codex_boost_needs_the_pool_strictly_above_the_floor(self):
        self.boost()
        self.pool([account(provider='codex', five=1.0 - F1)], threads=self.fleet(title='Plain coordinator', own=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))
        self.assertNotIn('codex boost', d['reason'])

    def test_codex_boost_keeps_the_claude_priority_ceiling(self):
        self.boost()
        self.top_pool(self.fleet(title='Prio | coordinator', own=1, others=PHC - 1))
        self.assertIn('host ceiling %d reached' % PHC, self.decide('claude')['reason'])

    def test_codex_boost_priority_refuses_under_cpu_pressure(self):
        self.boost()
        self.codex_top(self.fleet(title='Prio | coordinator', own=1))
        self.set_pressure(OVER_LIMIT)
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('cpu pressure', d['reason'])
        self.set_pressure('1.00')

    def test_a_boost_host_ceiling_below_the_ordinary_limits_is_refused(self):
        with self.assertRaises(ValueError):
            self.boost([('host_ceiling = %d' % BHC, 'host_ceiling = %d' % (HC - 1))])
        with self.assertRaises(ValueError):
            self.boost([('priority_host_ceiling = %d' % BPHC, 'priority_host_ceiling = %d' % (max(BHC, PHC) - 1))])

    def test_a_boost_below_the_ordinary_limits_is_refused(self):
        with self.assertRaises(ValueError):
            self.boost([('per_coordinator_cap = %d' % BC, 'per_coordinator_cap = %d' % (S.PER_COORDINATOR_CAP - 1))])

    def reserved(self):
        return 'Pack | coordinator'

    def test_reservation_exempts_only_the_first_executor_from_the_host_ceiling(self):
        self.top_pool(self.fleet(title=self.reserved(), others=HC))
        d = self.decide()
        self.assertTrue(d['spawn'])
        self.assertIn('pack slot exempt from host ceiling', d['reason'])
        self.top_pool(self.fleet(title=self.reserved(), own=1, others=HC))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling %d reached' % HC, d['reason'])

    def test_reservation_applies_only_to_its_prefix(self):
        self.top_pool(self.fleet(title='Plain coordinator', others=HC))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertNotIn('exempt', d['reason'])
        self.assertIsNone(self.policy.reservation('Packaging coordinator'))
        self.assertEqual(self.policy.reservation('Pack | coordinator'), 'Pack |')

    def test_reservation_leaves_the_cap_and_the_ladder_unchanged(self):
        self.pool([account(five=0.95)], threads=self.fleet(title=self.reserved(), others=HC))
        self.assertFalse(self.decide()['spawn'])
        self.top_pool(self.fleet(title=self.reserved(), own=2))
        self.assertFalse(self.decide()['spawn'])

    def test_reservations_come_from_the_config(self):
        self.use([('title_prefix = "Pack |"', 'title_prefix = "Core |"')])
        self.top_pool(self.fleet(title='Core | coordinator', others=HC))
        d = self.decide()
        self.assertTrue(d['spawn'])
        self.assertIn('core slot exempt', d['reason'])
        self.top_pool(self.fleet(title='Pack | coordinator', others=HC))
        self.assertFalse(self.decide()['spawn'])

    def test_exempt_executors_extends_the_exemption_to_a_second_executor(self):
        self.use([('first_executor_exempt_from_host_ceiling = true\n',
                   'first_executor_exempt_from_host_ceiling = true\nexempt_executors = 2\n')])
        self.top_pool(self.fleet(title=self.reserved(), own=1, others=HC))
        d = self.decide()
        self.assertTrue(d['spawn'])
        self.assertIn('pack slot exempt from host ceiling', d['reason'])
        self.top_pool(self.fleet(title=self.reserved(), own=2, others=HC))
        self.assertFalse(self.decide()['spawn'])
        self.assertEqual(self.policy.exempt_executors('Pack | coordinator'), 2)
        self.assertEqual(self.policy.exempt_executors('Plain coordinator'), 0)

    def test_thread_list_failure_refuses_and_caps_at_one(self):
        self.rules([rule(['pool', 'status'], json.dumps({'accepting': True})),
                    rule(['pool', 'account', 'list'], json.dumps({'accounts': [account(five=0.1)]})),
                    rule(['thread', 'list'], '', rc=1, stderr='boom\n')])
        d = self.decide()
        self.assertEqual((d['spawn'], d['allowed'], d['running']), (False, 1, None))
        self.assertIn('running count unavailable', d['reason'])


class WeeklyRulesTests(ToolCase):
    def setUp(self):
        super().setUp()
        rules = patch.dict(os.environ, {'EXECUTOR_HEADROOM_WEEKLY_RULES': 'on'})
        rules.start()
        self.addCleanup(rules.stop)

    def rules_policy(self, **changes):
        table = S.toml_table('executors.weekly_rules', dict(S.WEEKLY_RULES, **changes))
        return self.use([(TABLE_ANCHOR, table + '\n' + TABLE_ANCHOR)])

    def at(self, day_offset=0, hour=12, minute=0, tz=None):
        year, month, day, _ = S.RESERVED_DAY_NOON
        moment = datetime.datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(tz or S.WEEKLY_RULES['timezone']))
        return int((moment + datetime.timedelta(days=day_offset)).timestamp() * 1000)

    def usable(self, ident, now, provider='claude'):
        acct = dict(account(provider=provider, ident=ident, five=0.2), observedAt=now - 60000)
        return EH.usability(acct, now, self.policy)

    def weekly(self, reset=None, seven=0.0):
        acct = account(five=0.1)
        acct['sevenDayUtilization'] = seven
        if reset is not None:
            acct['sevenDayResetAt'] = reset
        return acct

    def test_an_absent_table_turns_the_rules_off(self):
        self.assertIsNone(self.policy.weekly_rules)
        self.assertIsNone(EH.weekly_rules(self.policy))
        reserved = S.WEEKLY_RULES['reserved_accounts'][0] + '-0000'
        self.assertIsNone(self.usable(reserved, self.at()))
        self.assertEqual(EH.weekly_keep(self.weekly(), self.at(), self.policy), 0.0)

    def test_reserved_prefixes_are_skipped_only_on_reserved_days(self):
        self.rules_policy()
        for prefix in S.WEEKLY_RULES['reserved_accounts']:
            ident = prefix + '-0000'
            with self.subTest(prefix=prefix):
                self.assertEqual(self.usable(ident, self.at()), 'reserved-day')
                self.assertEqual(self.usable(ident, self.at(1)), 'reserved-day')
                self.assertIsNone(self.usable(ident, self.at(-1)))
                self.assertIsNone(self.usable(ident, self.at(2)))
                self.assertIsNone(self.usable(ident, self.at(), provider='codex'))
        self.assertIsNone(self.usable('other-0000', self.at()))

    def test_reserved_days_follow_the_configured_timezone(self):
        early = self.at(hour=0, minute=30)
        ident = S.WEEKLY_RULES['reserved_accounts'][0] + '-0000'
        self.rules_policy()
        self.assertEqual(self.usable(ident, early), 'reserved-day')
        self.rules_policy(timezone='UTC')
        self.assertIsNone(self.usable(ident, early))

    def test_the_environment_switch_turns_the_rules_off(self):
        self.rules_policy()
        ident = S.WEEKLY_RULES['reserved_accounts'][0] + '-0000'
        with patch.dict(os.environ, {'EXECUTOR_HEADROOM_WEEKLY_RULES': 'off'}):
            self.assertIsNone(EH.weekly_rules(self.policy))
            self.assertIsNone(self.usable(ident, self.at()))
            self.assertEqual(EH.weekly_keep(self.weekly(), self.at(), self.policy), 0.0)

    def test_an_empty_reserved_list_skips_no_account(self):
        self.rules_policy(reserved_accounts=[])
        self.assertIsNone(self.usable(S.WEEKLY_RULES['reserved_accounts'][0] + '-0000', self.at()))

    def test_the_keep_deadline_is_the_next_configured_weekday_and_hour(self):
        policy = self.rules_policy()
        deadline = self.at(4, hour=S.WEEKLY_RULES['keep_until_hour'])
        self.assertEqual(EH.next_keep_deadline(self.at(), policy.weekly_rules), deadline)
        self.assertEqual(EH.next_keep_deadline(deadline, policy.weekly_rules), deadline + 7 * DAY_MS)
        self.assertEqual(EH.next_keep_deadline(deadline - 1, policy.weekly_rules), deadline)
        self.assertEqual(EH.keep_deadline_text(policy.weekly_rules), S.KEEP_DEADLINE_TEXT)

    def test_the_keep_applies_only_while_the_window_outlasts_the_deadline(self):
        self.rules_policy()
        now = self.at()
        deadline = EH.next_keep_deadline(now, self.policy.weekly_rules)
        share = S.WEEKLY_RULES['keep_share']
        self.assertEqual(EH.weekly_keep(self.weekly(deadline + 3600000), now, self.policy), share)
        self.assertEqual(EH.weekly_keep(self.weekly(deadline - 3600000), now, self.policy), 0.0)

        self.assertEqual(EH.weekly_keep(self.weekly(), now, self.policy), share)
        self.assertEqual(EH.weekly_keep(account(five=0.1), now, self.policy), 0.0)
        self.rules_policy(keep_share=0.0)
        self.assertEqual(EH.weekly_keep(self.weekly(), now, self.policy), 0.0)

    def test_deadline_in_a_repeated_or_skipped_hour(self):
        rules = self.rules_policy(timezone='Antarctica/Troll', keep_until_weekday=6, keep_until_hour=2).weekly_rules
        def utc(day, hour, minute=0):
            return int(datetime.datetime(*day, hour, minute, tzinfo=datetime.timezone.utc).timestamp() * 1000)
        first_fold = utc(S.FOLD_DAY, 0)
        self.assertEqual(EH.next_keep_deadline(first_fold - 1, rules), first_fold)
        for day, now, expected in [(S.FOLD_DAY, (0, 30), 2), (S.FOLD_DAY, (1, 30), 2),
                                   (S.GAP_DAY, (1, 30), 2)]:
            with self.subTest(day=day, now=now):
                self.assertEqual(EH.next_keep_deadline(utc(day, *now), rules), utc(day, expected))

    def test_the_keep_suspension_ends_at_its_timestamp(self):
        now = self.at()
        stamp = lambda ms: datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.rules_policy(keep_suspended_until=stamp(now + DAY_MS))
        self.assertEqual(EH.weekly_keep(self.weekly(), now, self.policy), 0.0)
        self.rules_policy(keep_suspended_until=stamp(now - DAY_MS))
        self.assertEqual(EH.weekly_keep(self.weekly(), now, self.policy), S.WEEKLY_RULES['keep_share'])

    def test_the_pool_subtracts_the_keep_and_reports_it(self):
        self.rules_policy()
        self.pool([self.weekly()])
        allowed, headroom, detail, _ = EH.pool_allowed('claude', now_ms(), self.policy)
        self.assertEqual(headroom, round(0.9 - S.WEEKLY_RULES['keep_share'], 3))
        self.assertEqual(allowed, A1)
        self.assertIn('keeping %d%% of the weekly window until %s'
                      % (S.WEEKLY_RULES['keep_share'] * 100, S.KEEP_DEADLINE_TEXT), detail)
        with patch.dict(os.environ, {'EXECUTOR_HEADROOM_WEEKLY_RULES': 'off'}):
            allowed, headroom, detail, _ = EH.pool_allowed('claude', now_ms(), self.policy)
        self.assertEqual(headroom, 0.9)
        self.assertNotIn('keeping', detail)

    def test_an_unknown_timezone_is_refused(self):
        with self.assertRaises(ValueError):
            self.rules_policy(timezone='Nowhere/Synthetic')


FAKE_BD = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_BD_DIR"]
with open(os.path.join(d, "bd-calls.log"), "a") as log:
    log.write(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:]}) + "\\n")
sys.stdout.write(open(os.path.join(d, "beads.json")).read())
"""


class WipTests(ToolCase):
    COORDINATOR = 'Crate | coordinator'

    def setUp(self):
        super().setUp()
        self.bddir = self.root / 'bd'
        self.bddir.mkdir()
        fake = self.bddir / 'bd'
        fake.write_text(FAKE_BD)
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.beads([])
        self.hub = self.root / 'hub'
        self.hub.mkdir()
        env = patch.dict(os.environ, {'BD': str(fake), 'FAKE_BD_DIR': str(self.bddir)})
        env.start()
        self.addCleanup(env.stop)
        self.rules([rule(['thread', 'list'], json.dumps([thread('c1', self.COORDINATOR)]))])

    def beads(self, assignees):
        rows = [{'id': 'zz-%d' % i, 'title': 'bead %d' % i, 'assignee': who} for i, who in enumerate(assignees)]
        (self.bddir / 'beads.json').write_text(json.dumps(rows))

    def bd_calls(self):
        log = self.bddir / 'bd-calls.log'
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def wip(self, prefixes=S.WIP_ACTOR_PREFIXES, extra='', enabled='true'):
        table = '[executors.wip]\nenabled = %s\ncap = %d\nactor_prefixes = %s\n%s\n' % (
            enabled, S.WIP_CAP, json.dumps(prefixes), extra)
        return self.use([(TABLE_ANCHOR, table + TABLE_ANCHOR),
                         ('hub_dir = "%s"' % S.HUB_DIR, 'hub_dir = "%s"' % self.hub)])

    def gate(self):
        return EH.wip_gate({'spawn': True, 'reason': 'ok'}, 'c1', now_ms(), self.policy)

    def test_an_absent_table_leaves_the_decision_unchanged(self):
        self.assertIsNone(self.policy.wip)
        rec = {'spawn': True, 'reason': 'ok'}
        self.assertEqual(EH.wip_gate(rec, 'c1', now_ms(), self.policy), rec)
        self.assertEqual(self.bd_calls(), [])

    def test_a_disabled_table_turns_the_cap_off(self):
        self.wip(enabled='false')
        self.assertIsNone(self.policy.wip)

    def test_wip_requires_a_tracker_after_host_overrides(self):
        self.wip()
        text = self.config.read_text()
        for invalid in (text.replace(str(self.hub), ''), text.replace('[hosts.paths]', '[hosts.paths]\n"tracker.hub_dir" = ""')):
            self.config.write_text(invalid)
            with self.assertRaisesRegex(ValueError, 'hub_dir'):
                Store(self.config.parent).render(self.config)
        with self.assertRaisesRegex(ValueError, 'hub_dir'):
            executor_policy.Policy(tomllib.loads(text)['executors'], '')

    def test_a_changed_trial_gets_its_own_start_and_lapse(self):
        self.beads(['c1'] * S.WIP_CAP)
        now = now_ms()
        def gate(at):
            return EH.wip_gate({'spawn': True, 'reason': 'ok'}, 'c1', at, self.policy)['wip']['state']
        self.wip(extra='trial_days = %d' % S.WIP_TRIAL_DAYS)
        end = now + (S.WIP_TRIAL_DAYS + 1) * DAY_MS
        self.assertNotEqual(gate(now), 'lapsed')
        self.assertEqual(gate(end), 'lapsed')
        self.wip(extra='trial_days = %d' % (S.WIP_TRIAL_DAYS + 1))
        self.assertNotEqual(gate(end), 'lapsed')
        self.wip(extra='trial_days = %d' % S.WIP_TRIAL_DAYS)
        with patch.dict(os.environ, EXECUTOR_HEADROOM_BD_DIR=str(self.root)):
            self.assertNotEqual(gate(end), 'lapsed')
        self.assertEqual(gate(end), 'lapsed')

    def test_the_cap_refuses_at_the_configured_count(self):
        self.wip()
        self.beads(['c1'] * S.WIP_CAP)
        d = self.gate()
        self.assertFalse(d['spawn'])
        self.assertEqual(d['binding'], 'wip-cap')
        self.assertIn('(cap %d)' % S.WIP_CAP, d['reason'])
        self.assertNotIn(', trial', d['reason'])
        self.assertNotIn('trial_start_known', d['wip'])

    def test_a_new_trial_ignores_unscoped_trial_markers(self):
        self.wip(extra='trial_days = %d' % S.WIP_TRIAL_DAYS)
        self.beads(['c1'] * S.WIP_CAP)
        state = Path(EH.state_root())
        state.mkdir()
        now = now_ms()
        expired = str(now - (S.WIP_TRIAL_DAYS + 1) * DAY_MS)
        (state / 'wip-lapsed').write_text(expired)
        (state / EH.WIP_LAPSED).write_text(expired)
        (state / EH.WIP_STAMP).write_text(expired)
        decision = EH.wip_gate({'spawn': True, 'reason': 'ok'}, 'c1', now, self.policy)
        self.assertEqual(decision.get('binding'), 'wip-cap')
        self.assertTrue(decision['wip']['trial_start_known'])
        scoped = Path(EH.wip_trial_roots(self.policy)[0])
        self.assertEqual(int((scoped / EH.WIP_STAMP).read_text()), now)

    def test_below_the_cap_spawns_and_reports_the_count(self):
        self.wip()
        self.beads(['c1'] * (S.WIP_CAP - 1))
        d = self.gate()
        self.assertTrue(d['spawn'])
        self.assertEqual((d['wip']['state'], d['wip']['count']), ('ok', S.WIP_CAP - 1))

    def test_actor_prefixes_come_from_the_config(self):
        first, second = S.WIP_ACTOR_PREFIXES
        cases = [('%s-crate-coord' % first, True), ('%s-crate-coordinator' % second, True),
                 ('crate-coord', True), ('other-crate-coord', False), ('%s-other-coord' % first, False)]
        self.wip()
        for actor, counted in cases:
            with self.subTest(actor=actor):
                self.beads([actor])
                self.assertEqual(self.gate()['wip']['count'], 1 if counted else 0)
        self.wip(prefixes=[])
        self.beads(['%s-crate-coord' % first])
        self.assertEqual(self.gate()['wip']['count'], 0)
        self.beads(['crate-coord'])
        self.assertEqual(self.gate()['wip']['count'], 1)

    def test_a_trial_lapses_after_the_configured_days(self):
        self.wip(extra='trial_days = %d' % S.WIP_TRIAL_DAYS)
        state = Path(EH.wip_trial_roots(self.policy)[0])
        state.mkdir(parents=True)
        (state / EH.WIP_STAMP).write_text('%d\n' % (now_ms() - (S.WIP_TRIAL_DAYS + 1) * DAY_MS))
        self.beads(['c1'] * S.WIP_CAP)
        d = self.gate()
        self.assertTrue(d['spawn'])
        self.assertEqual(d['wip'], {'state': 'lapsed', 'cap': S.WIP_CAP})
        self.assertTrue((state / EH.WIP_LAPSED).exists())

    def test_a_running_trial_still_caps_and_says_so(self):
        self.wip(extra='trial_days = %d' % S.WIP_TRIAL_DAYS)
        self.beads(['c1'] * S.WIP_CAP)
        d = self.gate()
        self.assertFalse(d['spawn'])
        self.assertIn('(cap %d, trial)' % S.WIP_CAP, d['reason'])
        self.assertTrue(d['wip']['trial_start_known'])

    def test_the_tracker_runs_in_the_configured_hub_unless_overridden(self):
        self.wip()
        self.gate()
        self.assertEqual(len(self.bd_calls()), 1)
        self.assertEqual(os.path.realpath(self.bd_calls()[0]['cwd']), os.path.realpath(self.hub))
        self.assertEqual(self.bd_calls()[0]['argv'][:2], ['--actor', 'executor-headroom'])
        other = self.root / 'elsewhere'
        other.mkdir()
        with patch.dict(os.environ, {'EXECUTOR_HEADROOM_BD_DIR': str(other)}):
            self.gate()
        self.assertEqual(os.path.realpath(self.bd_calls()[1]['cwd']), os.path.realpath(other))

    def test_a_zero_cap_is_refused(self):
        with self.assertRaises(ValueError):
            self.use([(TABLE_ANCHOR, '[executors.wip]\nenabled = true\ncap = 0\nactor_prefixes = []\n\n' + TABLE_ANCHOR)])


class NeonTests(ToolCase):
    NEON = ('[executors.provider]\n',
            '[executors.neon]\nenabled = true\nroute_id = "%s"\n\n[executors.provider]\n' % S.NEON_ROUTE_ID)

    def test_an_unconfigured_route_is_refused(self):
        self.assertIsNone(self.policy.neon_route_id)
        allowed, _, detail, _ = EH.pool_allowed('neon', now_ms(), self.policy)
        self.assertEqual(allowed, 0)
        self.assertIn('not configured (executors.neon.route_id)', detail)

    def test_the_route_must_be_listed_by_bb(self):
        self.use([self.NEON])
        self.assertEqual(self.policy.neon_route_id, S.NEON_ROUTE_ID)
        self.rules([rule(['provider', 'list'], json.dumps([{'id': 'some-other-route'}]))])
        allowed, _, detail, _ = EH.pool_allowed('neon', now_ms(), self.policy)
        self.assertEqual((allowed, detail), (0, 'confined Neon route unavailable'))
        self.rules([rule(['provider', 'list'], json.dumps([{'id': S.NEON_ROUTE_ID}]))])
        with patch.object(EH, 'neon_usage_status', return_value=None):
            allowed, _, detail, _ = EH.pool_allowed('neon', now_ms(), self.policy)
        self.assertEqual(allowed, 1)
        self.assertIn('unknown: agy', detail)

    def test_enabling_neon_without_a_route_is_refused(self):
        with self.assertRaises(ValueError):
            self.use([('[executors.provider]\n', '[executors.neon]\nenabled = true\n\n[executors.provider]\n')])


class SyntheticFixtureTests(unittest.TestCase):
    def test_the_fixture_matches_the_shared_synthetic_values(self):
        value = tomllib.loads(FIXTURE)
        e = value['executors']
        self.assertEqual((e['per_coordinator_cap'], e['host_ceiling']), (S.PER_COORDINATOR_CAP, S.HOST_CEILING))
        p = e['provider']
        self.assertEqual((p['low_headroom_switch'], p['reserve'], p['pace_penalty'], p['stale_seconds']),
                         (S.LOW_HEADROOM_SWITCH, S.RESERVE, S.PACE_PENALTY, S.STALE_SECONDS))
        self.assertEqual(tuple((r['floor'], r['allowed'], r['floor_inclusive']) for r in e['ladder']), S.LADDER)
        q = e['priority']
        self.assertEqual((q['top_rung'], q['host_ceiling'], q['cpu_pressure_max']),
                         (S.PRIORITY_TOP_RUNG, S.PRIORITY_HOST_CEILING, S.CPU_PRESSURE_MAX))
        self.assertEqual(q['top_rung_overrides'], dict([S.TOP_RUNG_OVERRIDE]))
        self.assertEqual(value['tracker']['hub_dir'], S.HUB_DIR)
        for absent in ('weekly_rules', 'wip', 'neon', 'codex_boost'):
            self.assertNotIn(absent, e)


class DenyScanTests(unittest.TestCase):
    TOOL = ROOT / 'tools' / 'deny-scan'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.patterns = self.root / 'patterns.tsv'
        self.patterns.write_text('synthetic-word\ttext\tzebra-[0-9]+\tsynthetic\n')
        self.git('init', '-q')
        self.commit('notes.txt', 'plain text\n', 'Add plain notes')

    def git(self, *args):
        return subprocess.run(['git', '-c', 'user.name=Synthetic', '-c', 'user.email=synthetic@example.invalid',
                               '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', '-C', str(self.repo)]
                              + list(args), capture_output=True, text=True, check=True).stdout.strip()

    def commit(self, name, text, message):
        (self.repo / name).write_text(text)
        self.git('add', name)
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def scan(self, *extra, patterns=None):
        return subprocess.run([sys.executable, '-B', str(self.TOOL), '--patterns', str(patterns or self.patterns),
                               '--root', str(self.repo)] + list(extra), capture_output=True, text=True, timeout=60)

    def test_a_clean_tree_exits_zero(self):
        r = self.scan()
        self.assertEqual((r.returncode, r.stdout), (0, ''))
        self.assertIn('clean', r.stderr)

    def test_both_scanners_validate_the_instance_after_defaults(self):
        template = ROOT / 'templates/operator.example.toml'
        instance = self.root / 'instance.toml'
        scanners = [
            [self.TOOL, '--root', self.repo],
            [ROOT / 'bin/pack-leak-scan', '--text', self.repo / 'notes.txt', '--receipt', self.root / 'receipt.json'],
        ]
        for source, expected in [(None, 0), ('', 2), ('[', 2),
                                 (template.read_text().replace('reserve = 0.125', 'reserve = { bad = 1 }'), 2)]:
            if source is not None:
                instance.write_text(source)
            for command in scanners:
                with self.subTest(tool=command[0].name, expected=expected, source_length=len(source or '')):
                    result = subprocess.run([sys.executable, '-B', *command, '--patterns', self.patterns,
                                             '--instance', template if source is None else instance],
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_a_hit_names_the_rule_and_location_but_not_the_text(self):
        (self.repo / 'notes.txt').write_text('plain text\nzebra-42 here\n')
        r = self.scan()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, 'synthetic-word file-1:2\n')
        self.assertNotIn('zebra', r.stdout + r.stderr)

    def test_an_untracked_file_is_scanned(self):
        (self.repo / 'draft.txt').write_text('zebra-7\n')
        self.assertEqual(self.scan().stdout, 'synthetic-word file-1:1\n')

    def test_a_marker_with_a_reason_exempts_only_its_line(self):
        marker = 'hygiene:%s(synthetic-word) fixture text' % 'allow'
        (self.repo / 'notes.txt').write_text('zebra-1 %s\nzebra-2\n' % marker)
        self.assertEqual(self.scan().stdout, 'synthetic-word file-1:2\n')
        bare = 'hygiene:%s(synthetic-word)' % 'allow'
        (self.repo / 'notes.txt').write_text('zebra-1 %s\n' % bare)
        self.assertEqual(self.scan().returncode, 1)

    def test_the_range_reports_commit_contents_and_messages(self):
        base = self.git('rev-parse', 'HEAD')
        head = self.commit('later.txt', 'zebra-9\n', 'Mention zebra-3')
        r = self.scan('--range', '%s..%s' % (base, head))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.splitlines(), ['synthetic-word %s:message:1' % head,
                                                 'synthetic-word %s:file-1:1' % head])
        self.assertEqual(self.scan('--range', '%s..%s' % (head, head)).returncode, 0)

    def test_range_skips_gitlinks_and_still_scans_blobs(self):
        base = self.git('rev-parse', 'HEAD')
        self.git('update-index', '--add', '--cacheinfo', '160000,' + base + ',dependency')
        self.git('commit', '-qm', 'Add dependency')
        self.assertEqual(self.scan('--range', base + '..HEAD').returncode, 0)
        self.commit('notes.txt', 'zebra-9', 'Update notes')
        result = self.scan('--range', base + '..HEAD')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('synthetic-word ', result.stdout)

    def test_a_bad_pattern_row_exits_two(self):
        bad = self.root / 'bad.tsv'
        bad.write_text('only\ttwo\n')
        r = self.scan(patterns=bad)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, '')

    def test_path_and_content_reports_redact_the_path_in_both_modes(self):
        with self.patterns.open('a') as stream:
            stream.write('file-rule\tpath\tzebra-[0-9]+\tsynthetic\n')
        base = self.git('rev-parse', 'HEAD')
        self.commit('zebra-17.txt', 'zebra-42\n', 'Add sample')
        for args in [(), ('--range', base + '..HEAD')]:
            r = self.scan(*args)
            self.assertEqual(r.returncode, 1)
            self.assertEqual({line.split()[0] for line in r.stdout.splitlines()}, {'file-rule', 'synthetic-word'})
            self.assertNotIn('zebra', r.stdout + r.stderr)

    def test_instance_cannot_hide_an_explicit_message_rule(self):
        base = self.git('rev-parse', 'HEAD')
        prefix = tomllib.loads(FIXTURE)['tracker']['prefix']
        self.patterns.write_text('example-id\ttext\t' + prefix + '-abc\\.2\tsynthetic\n')
        self.commit('notes.txt', 'safe', 'Mention ' + prefix + '-abc.2')
        r = self.scan('--instance', str(ROOT / 'tests/fixtures/alex-full.toml'), '--range', base + '..HEAD')
        self.assertEqual(r.returncode, 1)
        self.assertIn('example-id ', r.stdout)

    def test_symlinks_scan_target_bytes_and_never_the_referent(self):
        with self.patterns.open('a') as stream:
            stream.write('target-rule\tpath\tzebra-88\tsynthetic\n')
        base = self.git('rev-parse', 'HEAD')
        (self.root / 'external').write_text('zebra-11')
        (self.repo / 'valid').symlink_to('../external')
        (self.repo / 'dangling').symlink_to('zebra-93')
        (self.root / 'zebra-88').touch()
        (self.repo / 'existing').symlink_to('../zebra-88')
        self.git('add', 'valid', 'dangling', 'existing')
        self.git('commit', '-qm', 'Add sample links')
        for args in [(), ('--range', base + '..HEAD')]:
            r = self.scan(*args)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(len(r.stdout.splitlines()), 3)
            self.assertIn('target-rule ', r.stdout)
            self.assertNotIn('zebra', r.stdout + r.stderr)

    def test_unusable_instance_returns_a_bounded_error(self):
        instance = self.root / 'instance.toml'
        bad = 'zebra-42' * 100
        for source in ['', '[tracker]\nprefix = []', FIXTURE.replace('audit_owners = []', 'audit_owners = "' + bad + '"'),
                       FIXTURE.replace('title_prefix = "Pack |"', 'title_prefix = []'),
                       FIXTURE.replace('[integrations]', '[integrations]\nunknown = 77')]:
            instance.write_text(source)
            r = self.scan('--instance', str(instance))
            self.assertEqual((r.returncode, r.stdout), (2, ''))
            self.assertNotIn('Traceback', r.stderr)
            self.assertNotIn('zebra', r.stderr)
            self.assertLess(len(r.stderr), 100)


class PickTests(ToolCase):
    def pick(self):
        return EH.pick('c1', now_ms(), self.policy)

    def both(self, claude_five, codex_five, threads=None):
        self.pool([account(five=claude_five), account(provider='codex', ident='cccc0001', five=codex_five)],
                  threads=self.fleet() if threads is None else threads)

    def test_codex_first_when_it_allows_and_is_not_low(self):
        self.both(0.2, 0.2)
        r = self.pick()
        self.assertEqual(r['provider'], 'codex')
        self.assertEqual(r['reason'], 'codex allows')

    def test_claude_when_codex_headroom_is_below_the_switch(self):
        self.both(0.2, 1.0 - S.LOW_HEADROOM_SWITCH + 0.0625)
        r = self.pick()
        self.assertEqual(r['provider'], 'claude')
        self.assertIn('below %d%%' % (S.LOW_HEADROOM_SWITCH * 100), r['reason'])

    def test_switch_boundary_and_config(self):
        self.both(0.2, 1.0 - S.LOW_HEADROOM_SWITCH)
        self.assertEqual(self.pick()['provider'], 'codex')
        self.both(0.2, 1.001 - S.LOW_HEADROOM_SWITCH)
        self.assertEqual(self.pick()['provider'], 'claude')
        self.use([('low_headroom_switch = %r' % S.LOW_HEADROOM_SWITCH, 'low_headroom_switch = 0.50')])
        self.both(0.2, 0.6)
        r = self.pick()
        self.assertEqual(r['provider'], 'claude')
        self.assertIn('below 50%', r['reason'])

    def test_none_when_codex_is_low_and_claude_refuses(self):
        self.both(0.95, 1.0 - S.LOW_HEADROOM_SWITCH + 0.0625)
        self.assertEqual(self.pick()['provider'], 'none')

    def test_claude_when_codex_refuses(self):
        self.both(0.2, 0.95)
        r = self.pick()
        self.assertEqual(r['provider'], 'claude')
        self.assertIn('codex refuses', r['reason'])

    def test_codex_when_claude_refuses_for_the_cap(self):
        self.both(0.2, 0.2, threads=self.fleet(own=2))
        self.assertEqual(self.pick()['provider'], 'none')
        self.both(0.95, 0.2)
        self.assertEqual(self.pick()['provider'], 'codex')


class PolicyLoadTests(ToolCase):
    def run_tool(self, name, args, **env):
        environment = dict(os.environ, **env)
        return subprocess.run([sys.executable, '-B', str(BIN / name)] + args, capture_output=True, text=True,
                              env=environment, timeout=60)

    def test_headroom_refuses_without_a_configuration(self):
        missing = self.root / 'none' / 'operator.toml'
        self.pool([account(five=0.1)], threads=self.fleet())
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1'], ALEPH_ORCH_CONFIG=str(missing))
        self.assertEqual(r.returncode, 1)
        self.assertIn('operator configuration unavailable', r.stderr)
        self.assertEqual(r.stdout, '')
        self.assertFalse((self.root / 'hstate').exists())

    def test_headroom_refuses_an_unapplied_generation(self):
        directory = self.root / 'unapplied'
        directory.mkdir()
        (directory / 'operator.toml').write_text(self.instance_text())
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1'],
                          ALEPH_ORCH_CONFIG=str(directory / 'operator.toml'))
        self.assertEqual(r.returncode, 1)
        self.assertIn('operator configuration unavailable', r.stderr)

    def test_headroom_cli_reads_the_configured_values(self):
        self.pool([account(five=0.1)], threads=self.fleet(own=1))
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'])
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual((d['allowed'], d['running'], d['spawn']), (2, 1, True))
        self.use([('per_coordinator_cap = 2', 'per_coordinator_cap = 1')])
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)['allowed'], 1)
        logged = [json.loads(x) for x in (self.root / 'hstate' / 'decisions.jsonl').read_text().splitlines()]
        self.assertEqual(len(logged), 2)

    def log_decision(self, explicit=None, storage=None, block_default=True):
        if block_default:
            (self.root / '.local').write_text('not a directory')
        env = {'HOME': str(self.root)}
        if explicit is not None:
            env['EXECUTOR_HEADROOM_STATE'] = str(explicit)
        if storage is not None:
            env['BB_THREAD_STORAGE'] = str(storage)  # hygiene:allow(bb-data-path) environment variable name only, no machine path
        with patch.dict(os.environ, env):
            if explicit is None:
                os.environ.pop('EXECUTOR_HEADROOM_STATE', None)
            if storage is None:
                os.environ.pop('BB_THREAD_STORAGE', None)  # hygiene:allow(bb-data-path) environment variable name only, no machine path
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                ok = EH.log_decision({'spawn': True}, 123)
        return ok, err.getvalue()

    def test_unwritable_default_log_falls_back_to_thread_storage(self):
        storage = self.root / 'thread'
        storage.mkdir()
        ok, err = self.log_decision(storage=storage)
        self.assertTrue(ok)
        target = storage / 'executor-headroom'
        self.assertIn(str(target), err)
        self.assertEqual(json.loads((target / 'decisions.jsonl').read_text()), {'spawn': True, 'at': 123})

    def test_default_log_is_used_when_writable_and_the_fallback_stays_unused(self):
        storage = self.root / 'thread'
        storage.mkdir()
        ok, err = self.log_decision(storage=storage, block_default=False)
        self.assertTrue(ok)
        self.assertEqual(err, '')
        self.assertTrue((self.root / '.local/state/executor-headroom/decisions.jsonl').is_file())
        self.assertFalse((storage / 'executor-headroom').exists())

    def test_xdg_state_selects_the_log_governor_forecast_and_trial_root(self):
        state = self.root / 'xdg'
        with patch.dict(os.environ, XDG_STATE_HOME=str(state)):
            os.environ.pop('EXECUTOR_HEADROOM_STATE')
            self.assertEqual(Path(EH.state_root()), state / 'executor-headroom')
            self.assertEqual(Path(EH.wip_stamp_roots()[0]), Path(EH.state_root()))
            self.assertTrue(EH.log_decision({'spawn': False}, now_ms()))
            root = Path(EH.state_root())
            self.assertTrue((root / 'decisions.jsonl').exists())
            now = now_ms()
            os.environ.pop('EXECUTOR_HEADROOM_GOVERNOR')
            (root / 'governor.json').write_text(json.dumps({'updated_at': now / 1000, 'allowed_max': 1}))
            self.assertEqual(EH.governor_cap('claude', now)[0], 1)
            (root / 'forecast.json').write_text('{"windows":[{"sample":true}]}')
            self.assertEqual(EH._forecast_read(), [{'sample': True}])
            os.environ.pop('EXECUTOR_HEADROOM_NEON_QUOTA_LOG')
            log = state / 'neon/quota.jsonl'
            log.parent.mkdir()
            log.write_text(json.dumps({'time': now, 'outcome': 'failed', 'refusal_class': 'rate_limited'}) + '\n')
            self.assertEqual(EH.neon_quota_status(now)['state'], 'cooling-down')

    def test_explicit_state_directory_never_falls_back(self):
        storage = self.root / 'thread'
        storage.mkdir()
        blocked = self.root / 'blocked'
        blocked.write_text('not a directory')
        ok, err = self.log_decision(explicit=blocked / 'state', storage=storage)
        self.assertFalse(ok)
        self.assertFalse((storage / 'executor-headroom').exists())

    def test_no_thread_storage_stays_fail_closed(self):
        ok, err = self.log_decision()
        self.assertFalse(ok)
        self.assertIn('log write failed', err)

    def test_relative_thread_storage_is_not_a_fallback(self):
        ok, err = self.log_decision(storage='relative/dir')
        self.assertFalse(ok)
        self.assertFalse(Path('relative/dir/executor-headroom').exists())

    def test_unwritable_fallback_stays_fail_closed(self):
        storage = self.root / 'thread'
        storage.write_text('not a directory')
        ok, err = self.log_decision(storage=storage)
        self.assertFalse(ok)
        self.assertIn('fallback log write failed', err)

    def test_headroom_cli_uses_the_fallback_and_still_spawns(self):
        storage = self.root / 'thread'
        storage.mkdir()
        (self.root / '.local').write_text('not a directory')
        self.pool([account(five=0.1)], threads=self.fleet())
        with patch.dict(os.environ):
            os.environ.pop('EXECUTOR_HEADROOM_STATE')
            r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'],
                              BB_THREAD_STORAGE=str(storage))  # hygiene:allow(bb-data-path) environment variable name only, no machine path
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)['spawn'])
        self.assertIn(str(storage / 'executor-headroom'), r.stderr)
        self.assertTrue((storage / 'executor-headroom' / 'decisions.jsonl').is_file())

    def test_headroom_cli_without_any_writable_log_refuses_the_spawn(self):
        (self.root / '.local').write_text('not a directory')
        self.pool([account(five=0.1)], threads=self.fleet())
        with patch.dict(os.environ):
            os.environ.pop('EXECUTOR_HEADROOM_STATE')
            os.environ.pop('BB_THREAD_STORAGE', None)  # hygiene:allow(bb-data-path) environment variable name only, no machine path
            r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'])
        self.assertEqual(r.returncode, 1)
        self.assertFalse(json.loads(r.stdout)['spawn'])
        self.assertIn('decision log unwritable', json.loads(r.stdout)['reason'])

    def without_executors(self):
        kept, skip = [], False
        for line in self.instance_text().splitlines():
            if line.startswith('['):
                skip = line.startswith(('[executors', '[[executors'))
            if not skip:
                kept.append(line)
        text = '\n'.join(kept) + '\n'
        self.assertNotIn('executors', text)
        directory = self.root / 'nodefaults'
        directory.mkdir()
        path = directory / 'operator.toml'
        path.write_text(text)
        store = Store(directory)
        store.apply(store.render(path))
        return path

    def test_headroom_cli_uses_neutral_defaults_when_the_config_omits_executors(self):
        path = self.without_executors()
        env = {'ALEPH_ORCH_CONFIG': str(path)}
        self.pool([account(five=0.1)], threads=self.fleet())
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'], **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual((d['allowed'], d['running'], d['spawn']), (1, 0, True))
        self.pool([account(five=0.1)], threads=self.fleet(own=1))
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'], **env)
        self.assertEqual(r.returncode, 1)
        d = json.loads(r.stdout)
        self.assertEqual((d['allowed'], d['running'], d['spawn']), (1, 1, False))
        self.pool([account()], threads=self.fleet())
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'], **env)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stdout)['allowed'], 0)
        self.pool([account(five=0.1)], threads=self.fleet(title='Shop | coordinator'))
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1', '--json'], **env)
        self.assertEqual(json.loads(r.stdout)['allowed'], 1)
        r = self.run_tool('executor-headroom', ['pick', '--coordinator', 'c1', '--json'], **env)
        self.assertEqual(json.loads(r.stdout)['provider'], 'claude')

    def test_watchdog_cli_has_no_priority_coordinators_by_default(self):
        threads = [thread('c1', 'Prio | coordinator'), thread('e1', 'Executor a', 'c1')]
        self.rules([rule(['thread', 'list'], json.dumps(threads))])
        env = {'ALEPH_ORCH_CONFIG': str(self.without_executors())}
        r = self.run_tool('executor-watchdog', ['--json', '--no-write'], **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual((d['scope'], d['examined'], d['flagged']), ('priority', 0, 0))

    def stale_cases(self):
        self.pool([account(five=0.1)], threads=self.fleet())

    def assert_refused(self, **env):
        self.stale_cases()
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1'], **env)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn('operator configuration unavailable', r.stderr)
        self.assertEqual(r.stdout, '')
        self.assertFalse((self.root / 'hstate').exists())
        self.rules([rule(['thread', 'list'], '[]')])
        r = self.run_tool('executor-watchdog', ['--json', '--no-write'], **env)
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn('operator configuration unavailable', r.stderr)

    def test_a_deleted_config_file_is_refused_even_with_an_active_generation(self):
        self.stale_cases()
        r = self.run_tool('executor-headroom', ['claude', '--coordinator', 'c1'])
        self.assertEqual(r.returncode, 0, r.stderr)
        shutil.rmtree(self.root / 'hstate')
        self.config.unlink()
        with self.assertRaises(OSError):
            executor_policy.load(self.config)
        self.assert_refused()

    def test_a_malformed_config_file_is_refused_even_with_an_active_generation(self):
        self.config.write_text('[executors\nper_coordinator_cap = ')
        with self.assertRaises(ValueError):
            executor_policy.load(self.config)
        self.assert_refused()

    def test_a_changed_but_unapplied_config_is_refused(self):
        self.config.write_text(self.config.read_text().replace('per_coordinator_cap = 2', 'per_coordinator_cap = 1'))
        with self.assertRaisesRegex(ValueError, 'differs from the active generation'):
            executor_policy.load(self.config)
        self.assert_refused()

    def test_applying_the_changed_config_makes_it_current_again(self):
        self.config.write_text(self.config.read_text().replace('per_coordinator_cap = 2', 'per_coordinator_cap = 1'))
        store = Store(self.config.parent)
        store.apply(store.render(self.config))
        self.assertEqual(executor_policy.load(self.config).per_coordinator_cap, 1)

    def test_a_nonexistent_path_in_a_directory_with_an_active_generation_is_refused(self):
        other = self.config.parent / 'nonexistent.toml'
        with self.assertRaises(OSError):
            executor_policy.load(other)
        self.assert_refused(ALEPH_ORCH_CONFIG=str(other))

    def test_a_replaced_config_file_is_refused(self):
        self.config.write_text(self.instance_text([('host_ceiling = %d' % HC, 'host_ceiling = 0')]))
        with self.assertRaises(ValueError):
            executor_policy.load(self.config)
        self.assert_refused()

    def test_watchdog_refuses_without_a_configuration(self):
        missing = self.root / 'none' / 'operator.toml'
        self.rules([rule(['thread', 'list'], '[]')])
        r = self.run_tool('executor-watchdog', ['--json', '--no-write'], ALEPH_ORCH_CONFIG=str(missing))
        self.assertEqual(r.returncode, 3)
        self.assertIn('operator configuration unavailable', r.stderr)

    def test_watchdog_runs_with_a_configuration(self):
        self.rules([rule(['thread', 'list'], '[]')])
        r = self.run_tool('executor-watchdog', ['--json', '--no-write'])
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_tools_carry_no_private_priority_table(self):
        for name in ('executor-headroom', 'executor-watchdog'):
            text = (BIN / name).read_text()
            self.assertNotIn('PRIORITY_PREFIXES', text)
            self.assertNotIn('LADDER =', text)
            self.assertNotIn('MAX_PER_COORDINATOR', text)
            self.assertNotIn('HOST_CEILING =', text)

    def test_the_watchdog_roster_follows_the_configured_priority_list(self):
        threads = [thread('c1', 'Prio | coordinator'), thread('c2', 'Plain coordinator'),
                   thread('e1', 'Executor a', 'c1'), thread('e2', 'Executor b', 'c2'),
                   thread('x1', 'Not a child')]
        none = self.policy
        self.assertEqual(WD.roster(threads, False, none), [])
        self.assertEqual([t['id'] for t, _ in WD.roster(threads, True, none)], ['e1', 'e2'])
        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        self.assertEqual([t['id'] for t, _ in WD.roster(threads, False, policy)], ['e1'])
        self.assertEqual([t['id'] for t, _ in WD.roster(threads, True, policy)], ['e1', 'e2'])

    def test_the_watchdog_roster_skips_archived_threads_and_non_coordinator_parents(self):
        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [thread('c1', 'Prio | coordinator'), dict(thread('e1', 'Executor', 'c1'), archivedAt=1),
                   thread('p1', 'Prio | planner'), thread('e2', 'Executor', 'p1')]
        self.assertEqual(WD.roster(threads, True, policy), [])


if __name__ == '__main__':
    unittest.main()
