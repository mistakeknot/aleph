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

    def test_watchdog_priority_run_preserves_all_scope_cursors_and_atomic_concurrent_writes(self):
        # ALEPH-3: A priority-only run must not wipe active non-priority thread cursors
        # tracked by --all, and concurrent writers must not race on state.json.tmp or corrupt outputs.
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        events = {
            'e1': [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})],
            'e2': [dict(seq=9, createdAt=1_766_000_000_000, type='message', payload={})],
        }
        wd_dir = os.path.join(self.tmp.name, 'wd-state')

        def fake_bb_json(args, extra=()):
            if args[:2] == ['thread', 'list']:
                return threads
            raise AssertionError(f'unexpected bb_json: {args}')

        def fake_fetch(tid, after_seq):
            return [ev for ev in events.get(tid, []) if ev['seq'] > after_seq]

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            saved_all = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(set(saved_all.keys()), {'e1', 'e2'})
            self.assertEqual(saved_all['e2']['seq'], 9)

            # Priority-only run must keep e2's cursor intact while updating e1.
            events['e1'].append(dict(seq=6, createdAt=1_766_000_060_000, type='message', payload={}))
            WD.run(include_all=False, now=1_766_000_060_000, write=True, policy=policy)
            saved_prio = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(saved_prio['e1']['seq'], 6)
            self.assertIn('e2', saved_prio)
            self.assertEqual(saved_prio['e2']['seq'], 9)

            # Concurrent priority + --all runs must never fail with FileNotFoundError on state.json.tmp
            # or leave invalid JSON in state.json / latest.json.
            def worker(i):
                return WD.run(include_all=(i % 2 == 0), now=1_766_000_120_000 + i, write=True, policy=policy)

            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(worker, range(12)))
            self.assertEqual(len(results), 12)
            with open(os.path.join(wd_dir, 'state.json')) as fh:
                final_state = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                final_latest = json.load(fh)
            self.assertEqual(final_state['e1']['seq'], 6)
            self.assertEqual(final_state['e2']['seq'], 9)
            self.assertIn('examined', final_latest)

    def test_watchdog_stale_priority_scan_never_prunes_newer_all_cursors(self):
        # P2-6: Deterministic barrier test:
        # Older priority scan sees only e1, pauses; newer --all scan sees e1+e2 and saves
        # {"e1": 9, "e2": 9}; older priority resumes and saves -> state.json MUST preserve BOTH!
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        old_threads = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
        ]
        new_threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        finished_threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-stale-prune')
        prio_saw_roster = threading.Event()
        all_saved = threading.Event()
        list_calls = {'n': 0}
        list_lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with list_lock:
                list_calls['n'] += 1
                call_num = list_calls['n']
            if call_num == 1:
                return old_threads
            if call_num == 2:
                return new_threads
            return finished_threads

        def fake_fetch(tid, after_seq):
            if tid == 'e1' and not all_saved.is_set() and not prio_saw_roster.is_set():
                # Older priority scan pauses here until newer --all scan finishes saving.
                prio_saw_roster.set()
                assert all_saved.wait(timeout=5.0), 'timed out waiting for newer --all scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if tid in ('e1', 'e2'):
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            return []

        def run_older_priority():
            try:
                WD.run(include_all=False, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            t_prio = threading.Thread(target=run_older_priority)
            t_prio.start()
            self.assertTrue(prio_saw_roster.wait(timeout=5.0))

            # Newer --all scan runs while older priority scan is paused mid-flight.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            after_all = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in after_all.items()}, {'e1': 9, 'e2': 9})

            # Release older priority scan to finish saving with its stale roster.
            all_saved.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(errors, [])

            after_stale_prio = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in after_stale_prio.items()},
                {'e1': 9, 'e2': 9},
                'older priority scan with stale roster must never prune newer --all cursors',
            )

            # A subsequent fresh --all scan started AFTER e2 finishes MUST still prune e2 cleanly.
            WD.run(include_all=True, now=1_766_000_120_000, write=True, policy=policy)
            after_fresh = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in after_fresh.items()}, {'e1': 9})

    def test_watchdog_retained_cursor_on_read_error_not_deleted_by_stale_scan(self):
        # R3 P2(a): e2 is active in newer --all scan, hits temporary event-log read error,
        # and is retained at seq=9. Older priority scan (with stale roster missing e2) resumes
        # and saves -> state.json MUST preserve BOTH e1:9 and e2:9!
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        stale_prio_threads = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-retained-read-err')
        prio_paused = threading.Event()
        all_done = threading.Event()
        phase = {'step': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                phase['step'] += 1
                step = phase['step']
            if step == 1:
                return both_threads  # seed initial cursors
            if step == 2:
                return stale_prio_threads  # older priority scan misses e2
            return both_threads  # newer --all scan sees both active

        def fake_fetch(tid, after_seq):
            with lock:
                step = phase['step']
            if step == 1:
                if tid == 'e1':
                    return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
                if tid == 'e2':
                    return [dict(seq=9, createdAt=1_766_000_000_000, type='message', payload={})]
            if tid == 'e1' and not prio_paused.is_set():
                # Older priority scan pauses here until newer --all finishes.
                prio_paused.set()
                assert all_done.wait(timeout=5.0), 'timed out waiting for newer --all scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if tid == 'e1':
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            if tid == 'e2':
                raise RuntimeError('temporary event log read error')
            return []

        def run_older_priority():
            try:
                WD.run(include_all=False, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            # Seed state.json with e1:5 and e2:9.
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)
            seeded = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in seeded.items()}, {'e1': 5, 'e2': 9})

            t_prio = threading.Thread(target=run_older_priority)
            t_prio.start()
            self.assertTrue(prio_paused.wait(timeout=5.0))

            # Newer --all scan advances e1 to 9, hits temporary read failure on active e2 (retains e2:9).
            res_all = WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            self.assertEqual(res_all['flagged'], 1)
            self.assertEqual(res_all['threads'][0]['thread'], 'e2')
            self.assertEqual(res_all['threads'][0]['flags'][0]['kind'], 'unreadable')

            # Older priority scan resumes with stale roster missing e2.
            all_done.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(errors, [])

            final_state = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in final_state.items()},
                {'e1': 9, 'e2': 9},
                'older stale scan must never delete a cursor retained on read failure by a newer scan',
            )

    def test_watchdog_stale_scan_never_resurrects_pruned_cursor(self):
        # R3 P2(b): Newer --all scan prunes dead e2; older scan that already fetched e2:5
        # resumes -> e2 MUST stay pruned (not resurrected). A later fresh scan seeing e2
        # re-activated MUST track e2 normally.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-no-resurrect')
        older_paused = threading.Event()
        pruned_done = threading.Event()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                n = calls['list']
            if n in (1, 2):
                return both_active  # seed (1) + older --all scan (2)
            if n == 3:
                return e2_idle  # newer --all scan sees e2 idle and prunes it
            return both_active  # fresh scan after e2 re-activates (4)

        def fake_fetch(tid, after_seq):
            with lock:
                n = calls['list']
            if n == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if n == 2:
                if tid == 'e2':
                    # Older scan finishes reading e2:5, then pauses before writing state.
                    older_paused.set()
                    assert pruned_done.wait(timeout=5.0), 'timed out waiting for newer --all prune'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if n == 3:
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            # Fresh scan after e2 re-activates
            if tid == 'e2':
                return [dict(seq=12, createdAt=1_766_000_120_000, type='message', payload={})]
            return [dict(seq=9, createdAt=1_766_000_120_000, type='message', payload={})]

        def run_older_all():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            # 1. Seed both active cursors at seq=1.
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)

            # 2. Start older --all scan seeing e1+e2 active, pause after fetching e2:5.
            t_old = threading.Thread(target=run_older_all)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            # 3. Newer --all scan sees e2 idle and prunes e2.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            after_prune = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in after_prune.items()}, {'e1': 9})

            # Release older --all scan -> MUST NOT resurrect e2:5!
            pruned_done.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

            after_stale_resume = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in after_stale_resume.items()},
                {'e1': 9},
                'stale scan must never resurrect a cursor pruned by a newer --all scan',
            )

            # 4. Fresh scan started after pruning when e2 genuinely re-activates MUST track e2 again.
            WD.run(include_all=True, now=1_766_000_120_000, write=True, policy=policy)
            after_reactivate = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in after_reactivate.items()}, {'e1': 9, 'e2': 12})

    def test_watchdog_sanitizes_malformed_legacy_gen_values(self):
        # R3 P2(c): Malformed boolean / string / negative / out-of-range _gen values in legacy
        # state.json must be sanitized so dead cursors are pruned and generation never inflates.
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e_live', 'Exec live', 'c1'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-malformed-gen')
        os.makedirs(wd_dir, exist_ok=True)
        base_entry = WD.new_tstate()
        legacy_state = {
            'e_bool': dict(base_entry, seq=4, _gen=True),
            'e_huge': dict(base_entry, seq=4, _gen=999999),
            'e_neg': dict(base_entry, seq=4, _gen=-5),
            'e_str': dict(base_entry, seq=4, _gen='42'),
            'e_live': dict(base_entry, seq=4, _gen=True),
        }
        with open(os.path.join(wd_dir, 'state.json'), 'w') as fh:
            json.dump(legacy_state, fh)
        with open(os.path.join(wd_dir, 'watchdog.gen'), 'w') as fh:
            fh.write('0')

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', return_value=threads), \
             patch.object(WD, 'fetch_events', return_value=[dict(seq=7, createdAt=1_766_000_000_000, type='message', payload={})]):
            WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)

        cleaned = WD.load_state(os.path.join(wd_dir, 'state.json'))
        self.assertEqual(set(cleaned.keys()), {'e_live'})
        self.assertEqual(cleaned['e_live']['seq'], 7)
        self.assertIs(type(cleaned['e_live']['_gen']), int)
        self.assertEqual(cleaned['e_live']['_gen'], 1)
        with open(os.path.join(wd_dir, 'watchdog.meta.json')) as fh:
            meta = json.load(fh)
        self.assertEqual(meta['gen'], 1)

    def test_watchdog_stale_scan_never_overwrites_newer_latest_report(self):
        # R3 P3: Deterministic barrier probe where newer --all writes generated_ms=1766000060000
        # and older priority (generated_ms=1766000000000) resumes -> latest.json and latest.txt
        # MUST keep 1766000060000 (scope=all)!
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-latest-freshness')
        prio_paused = threading.Event()
        all_done = threading.Event()
        errors = []

        def fake_fetch(tid, after_seq):
            if tid == 'e1' and not prio_paused.is_set():
                prio_paused.set()
                assert all_done.wait(timeout=5.0), 'timed out waiting for newer --all scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]

        def run_older_priority():
            try:
                WD.run(include_all=False, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', return_value=threads), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            t_prio = threading.Thread(target=run_older_priority)
            t_prio.start()
            self.assertTrue(prio_paused.wait(timeout=5.0))

            newer = WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            all_done.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(errors, [])

            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                latest_json = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.txt')) as fh:
                latest_txt = fh.read()
            self.assertEqual(latest_json['generated_ms'], 1_766_000_060_000)
            self.assertEqual(latest_json['scope'], 'all')
            self.assertEqual(latest_txt, WD.render(newer))
            self.assertIn('scope=all', latest_txt)

            # A genuinely newer scan (1766000120000) MUST still update latest.json and latest.txt.
            newest = WD.run(include_all=False, now=1_766_000_120_000, write=True, policy=policy)
            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                updated_json = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.txt')) as fh:
                updated_txt = fh.read()
            self.assertEqual(updated_json['generated_ms'], 1_766_000_120_000)
            self.assertEqual(updated_json['scope'], 'priority')
            self.assertEqual(updated_txt, WD.render(newest))

    def test_watchdog_deleted_meta_fails_closed_for_stale_scan_and_recovers(self):
        # R4 P2-2a: If watchdog.meta.json is deleted after a newer --all scan prunes e2
        # (and before an older scan resumes), the older scan MUST fail closed and keep
        # state.json at {"e1": 9} (never resurrecting e2:5), and a subsequent fresh scan
        # must recover cleanly into a new epoch.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-meta-deleted')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        older_paused = threading.Event()
        release_older = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step in (1, 2):
                return both_active
            return e2_idle

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert release_older.wait(timeout=5.0), 'timed out waiting to release older scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if step == 3:
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            return [dict(seq=12, createdAt=1_766_000_120_000, type='message', payload={})]

        def run_older():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)

            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            # Newer --all scan advances e1 to 9 and prunes idle e2.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

            # Delete watchdog.meta.json before the older scan resumes.
            os.unlink(meta_path)
            release_older.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

            after_stale = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in after_stale.items()},
                {'e1': 9},
                'deleting watchdog.meta.json must never let an older scan resurrect pruned e2:5',
            )

            # Subsequent fresh scan recovers cleanly and tracks new progress.
            WD.run(include_all=True, now=1_766_000_120_000, write=True, policy=policy)
            after_fresh = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in after_fresh.items()}, {'e1': 12})
            with open(meta_path) as fh:
                recovered_meta = json.load(fh)
            self.assertEqual(recovered_meta['gen'], 1)

    def test_watchdog_corrupt_meta_fails_closed_for_stale_scan_and_recovers(self):
        # R4 P2-2b: If watchdog.meta.json is truncated to '{' after a newer --all scan prunes e2
        # (and before an older scan resumes), the older scan MUST fail closed leaving state.json
        # at {"e1": 9} (never resurrecting e2:5), and a subsequent fresh scan recovers cleanly.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-meta-corrupt')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        older_paused = threading.Event()
        release_older = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step in (1, 2):
                return both_active
            return e2_idle

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert release_older.wait(timeout=5.0), 'timed out waiting to release older scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if step == 3:
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            return [dict(seq=12, createdAt=1_766_000_120_000, type='message', payload={})]

        def run_older():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)

            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            # Newer --all scan advances e1 to 9 and prunes idle e2.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

            # Truncate watchdog.meta.json to malformed JSON '{' before the older scan resumes.
            with open(meta_path, 'w') as fh:
                fh.write('{')
            release_older.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

            after_stale = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in after_stale.items()},
                {'e1': 9},
                'corrupt watchdog.meta.json must never let an older scan resurrect pruned e2:5',
            )

            # Subsequent fresh scan recovers cleanly and replaces the corrupt metadata file.
            WD.run(include_all=True, now=1_766_000_120_000, write=True, policy=policy)
            after_fresh = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual({k: v['seq'] for k, v in after_fresh.items()}, {'e1': 12})
            with open(meta_path) as fh:
                recovered_meta = json.load(fh)
            self.assertEqual(recovered_meta['gen'], 1)

    def test_watchdog_epoch_reset_before_stale_resume_still_fences_older_scan(self):
        # R4 P2-2c: Even when watchdog.meta.json is deleted AND a fresh scan already recovers
        # to gen=1 (matching the older scan's snapshot_gen=1) before the older scan resumes,
        # epoch_id continuity MUST still reject the stale scan's commit.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-epoch-reset')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        older_paused = threading.Event()
        release_older = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step in (1, 2):
                return both_active
            return e2_idle

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert release_older.wait(timeout=5.0), 'timed out waiting to release older scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if step == 3:
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            return [dict(seq=11, createdAt=1_766_000_120_000, type='message', payload={})]

        def run_older():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)
            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            os.unlink(meta_path)

            # Fresh recovery scan creates a new epoch and commits gen=1 (same gen as older scan!).
            WD.run(include_all=True, now=1_766_000_120_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 11})

            release_older.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

            final_state = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in final_state.items()},
                {'e1': 11},
                'older scan from a prior epoch must never resurrect e2:5 after epoch reset',
            )

    def test_watchdog_stale_scan_never_persists_previously_untracked_omitted_cursor(self):
        # R4 P2-3a: e2 was NEVER in state.json before the older scan ran; older scan sees e2:5
        # and pauses, newer --all scan sees only e1:9 (e2 omitted/idle), older scan resumes ->
        # e2:5 MUST NOT be persisted into state.json!
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        e1_only = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
        ]
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-untracked-omit')
        older_paused = threading.Event()
        newer_done = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step == 2:
                return both_active  # older scan sees previously untracked e2
            return e1_only  # seed (1) and newer --all (3) do not have e2 live

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert newer_done.wait(timeout=5.0), 'timed out waiting for newer --all scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]

        def run_older():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            # 1. Seed state.json with ONLY e1 (e2 has never been tracked).
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 1})

            # 2. Older --all scan sees previously untracked e2:5 and pauses.
            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            # 3. Newer --all scan omits e2 and advances e1 to 9.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

            newer_done.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

            final_state = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in final_state.items()},
                {'e1': 9},
                'older scan must never persist a previously untracked executor omitted by a newer --all scan',
            )

    def test_watchdog_stale_scan_never_resurrects_cursor_after_over_1024_prunes(self):
        # R4 P2-3b: Newer --all scan prunes 1,025 cursors including e2 (exceeding R3's 1,024
        # tombstone cap) before older scan resumes -> e2:5 MUST NOT be resurrected!
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        extra_ids = [f'p{i:04d}' for i in range(1024)]
        seed_threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ] + [dict(thread(pid, f'Exec {pid}', 'c2'), status='active') for pid in extra_ids]
        older_threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e1_only = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-1025-prunes')
        older_paused = threading.Event()
        pruned_done = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step == 1:
                return seed_threads  # 1,026 active cursors (e1 + e2 + 1,024 p-threads)
            if tl.step == 2:
                return older_threads  # older scan sees e1 + e2 active
            return e1_only  # newer --all prunes all 1,025 cursors (e2 + p0000..p1023)

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert pruned_done.wait(timeout=5.0), 'timed out waiting for 1,025-cursor prune'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]

        def run_older():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)
            self.assertEqual(len(WD.load_state(os.path.join(wd_dir, 'state.json'))), 1026)

            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            # Newer --all scan prunes 1,025 cursors including e2.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

            pruned_done.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

            final_state = WD.load_state(os.path.join(wd_dir, 'state.json'))
            self.assertEqual(
                {k: v['seq'] for k, v in final_state.items()},
                {'e1': 9},
                'pruning 1,025 cursors must never evict prune protection and let older scan resurrect e2:5',
            )
            # Metadata stays O(1) without any tombstone table.
            meta_bytes = os.path.getsize(os.path.join(wd_dir, 'watchdog.meta.json'))
            self.assertLess(meta_bytes, 512)

    def test_watchdog_failed_fresh_read_on_reactivated_cursor_never_allows_stale_resurrection(self):
        # R4 P2-3c: After newer --all prunes e2, a fresh scan sees reactivated e2 but FAILS
        # reading e2's event log -> older scan resuming with e2:5 MUST STILL NOT resurrect e2:5!
        # A subsequent fresh scan whose read of e2 SUCCEEDS must track e2 cleanly.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-failed-fresh-read')
        older_paused = threading.Event()
        release_older = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step == 3:
                return e2_idle  # newer --all prunes e2
            return both_active  # seed (1), older (2), fresh-failed-read (4), fresh-ok-read (5)

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert release_older.wait(timeout=5.0), 'timed out waiting to release older scan'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if step == 3:
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            if step == 4:
                if tid == 'e2':
                    raise RuntimeError('transient read failure on reactivated e2')
                return [dict(seq=9, createdAt=1_766_000_090_000, type='message', payload={})]
            if tid == 'e2':
                return [dict(seq=12, createdAt=1_766_000_120_000, type='message', payload={})]
            return [dict(seq=9, createdAt=1_766_000_120_000, type='message', payload={})]

        def run_older():
            try:
                WD.run(include_all=True, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            # 1. Seed e1:1, e2:1.
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)

            # 2. Older --all pauses with e2:5.
            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            # 3. Newer --all prunes e2.
            WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

            # 4. Fresh --all sees reactivated e2, but reading e2 fails (unreadable).
            res_failed = WD.run(include_all=True, now=1_766_000_090_000, write=True, policy=policy)
            self.assertEqual(res_failed['flagged'], 1)
            self.assertEqual(res_failed['threads'][0]['thread'], 'e2')
            self.assertEqual(res_failed['threads'][0]['flags'][0]['kind'], 'unreadable')
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

            # Release older scan -> MUST STILL NOT resurrect stale e2:5!
            release_older.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()},
                {'e1': 9},
                'failed fresh read on reactivated e2 must never let older scan resurrect stale e2:5',
            )

            # 5. Subsequent fresh --all with successful read DOES track e2 cleanly.
            WD.run(include_all=True, now=1_766_000_120_000, write=True, policy=policy)
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()},
                {'e1': 9, 'e2': 12},
            )

    def test_watchdog_meta_save_failure_never_allows_stale_report_rollback(self):
        # R4 P3-1: After an initial scan establishes watchdog.meta.json, a newer --all scan
        # writes latest.{json,txt} at 1766000060000 and then fails inside _save_meta().
        # When an older priority scan (1766000000000) resumes, BOTH latest.json and latest.txt
        # MUST still preserve 1766000060000 (scope=all)!
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-meta-save-fail-report')
        prio_paused = threading.Event()
        newer_failed = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            return threads

        def fake_fetch(tid, after_seq):
            step = tl.step
            if step == 1:
                return [dict(seq=1, createdAt=1_765_999_940_000, type='message', payload={})]
            if step == 2:
                if tid == 'e1':
                    prio_paused.set()
                    assert newer_failed.wait(timeout=5.0), 'timed out waiting for newer --all failure'
                return [dict(seq=5, createdAt=1_766_000_000_000, type='message', payload={})]
            if step == 3:
                return [dict(seq=9, createdAt=1_766_000_060_000, type='message', payload={})]
            return [dict(seq=12, createdAt=1_766_000_120_000, type='message', payload={})]

        def run_older_priority():
            try:
                WD.run(include_all=False, now=1_766_000_000_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            # 1. Seed initial state + watchdog.meta.json with last_report_ms=1765999940000.
            WD.run(include_all=True, now=1_765_999_940_000, write=True, policy=policy)

            # 2. Start older priority scan (1766000000000) and pause before commit.
            t_prio = threading.Thread(target=run_older_priority)
            t_prio.start()
            self.assertTrue(prio_paused.wait(timeout=5.0))

            # 3. Newer --all scan (1766000060000) commits state meta, publishes latest.{json,txt},
            #    then hits _save_meta() failure on the post-report metadata update.
            real_save_meta = WD._save_meta

            def fail_report_meta(d, meta):
                if meta.get('last_report_ms') == 1_766_000_060_000:
                    raise OSError('injected _save_meta failure')
                return real_save_meta(d, meta)

            with patch.object(WD, '_save_meta', side_effect=fail_report_meta):
                with self.assertRaises(OSError):
                    WD.run(include_all=True, now=1_766_000_060_000, write=True, policy=policy)

            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                published_json = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.txt')) as fh:
                published_txt = fh.read()
            self.assertEqual(published_json['generated_ms'], 1_766_000_060_000)
            self.assertEqual(published_json['scope'], 'all')
            self.assertIn('scope=all', published_txt)

            # 4. Release older priority scan -> MUST NOT roll back latest.json or latest.txt!
            newer_failed.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(errors, [])

            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                after_json = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.txt')) as fh:
                after_txt = fh.read()
            self.assertEqual(
                after_json['generated_ms'],
                1_766_000_060_000,
                'older scan must never roll back latest.json after a failed _save_meta()',
            )
            self.assertEqual(after_json['scope'], 'all')
            self.assertEqual(after_txt, published_txt)
            self.assertIn('scope=all', after_txt)

            # 5. A genuinely newer scan (1766000120000) updates both reports cleanly.
            newest = WD.run(include_all=False, now=1_766_000_120_000, write=True, policy=policy)
            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                updated_json = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.txt')) as fh:
                updated_txt = fh.read()
            self.assertEqual(updated_json['generated_ms'], 1_766_000_120_000)
            self.assertEqual(updated_json['scope'], 'priority')
            self.assertEqual(updated_txt, WD.render(newest))

    def test_watchdog_full_scan_merges_and_commits_after_overlapping_priority_commit(self):
        # R5 P2: A full (--all) scan overlapping a priority scan in the same epoch must merge
        # monotonically and commit rather than silently dropping all updates; it must also avoid
        # regressing newer priority cursors, preserve freshly spawned priority cursors, and
        # still prune dead non-priority cursors untouched by priority.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        with_e3_active = both_active + [
            dict(thread('e3', 'Exec prio new', 'c1'), status='active'),
        ]
        only_e1_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
            dict(thread('e3', 'Exec prio new', 'c1'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-r5-full-merge')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        state_path = os.path.join(wd_dir, 'state.json')
        tl = threading.local()
        phase = {'mode': 'seed'}
        full_paused = threading.Event()
        release_full = threading.Event()
        errors = []
        results = {}

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            mode = getattr(tl, 'role', phase['mode'])
            if mode in ('seed', 'phaseA_full', 'phaseA_prio', 'phaseB_full'):
                return both_active
            if mode == 'phaseB_prio':
                return with_e3_active
            return only_e1_active

        def fake_fetch(tid, after_seq):
            role = getattr(tl, 'role', phase['mode'])
            if role == 'seed':
                return [dict(seq=5, createdAt=10_000, type='message', payload={})]
            if role == 'phaseA_full':
                if tid == 'e1':
                    full_paused.set()
                    assert release_full.wait(timeout=5.0), 'timed out waiting for phaseA priority'
                    return [dict(seq=10, createdAt=25_000, type='message', payload={})]
                if tid == 'e2':
                    return [dict(seq=15, createdAt=25_000, type='message', payload={})]
            if role == 'phaseA_prio':
                if tid == 'e1':
                    return [dict(seq=9, createdAt=20_000, type='message', payload={})]
            if role == 'phaseB_full':
                if tid == 'e1':
                    full_paused.set()
                    assert release_full.wait(timeout=5.0), 'timed out waiting for phaseB priority'
                    return [dict(seq=10, createdAt=30_000, type='message', payload={})]
                if tid == 'e2':
                    return [dict(seq=18, createdAt=30_000, type='message', payload={})]
            if role == 'phaseB_prio':
                if tid == 'e1':
                    return [dict(seq=12, createdAt=35_000, type='message', payload={})]
                if tid == 'e3':
                    return [dict(seq=4, createdAt=35_000, type='message', payload={})]
            if role == 'phaseC_full':
                if tid == 'e1':
                    full_paused.set()
                    assert release_full.wait(timeout=5.0), 'timed out waiting for phaseC priority'
                    return [dict(seq=15, createdAt=45_000, type='message', payload={})]
            if role == 'phaseC_prio':
                if tid == 'e1':
                    return [dict(seq=14, createdAt=40_000, type='message', payload={})]
            return []

        def run_full_worker(role_name, now_val):
            try:
                tl.role = role_name
                results[role_name] = WD.run(include_all=True, now=now_val, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            # Seed gen=1, last_all_commit_gen=1: {e1: 5, e2: 5}
            tl.role = 'seed'
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 5, 'e2': 5})

            # Phase A (Codex repro): priority commits {e1: 9} at gen=2; overlapping --all
            # completes with {e1: 10, e2: 15} -> MUST commit {e1: 10, e2: 15}, advance
            # last_all_commit_gen=3, and publish latest.{json,txt}.
            t_full = threading.Thread(target=run_full_worker, args=('phaseA_full', 25_000))
            t_full.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            tl.role = 'phaseA_prio'
            WD.run(include_all=False, now=20_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 9, 'e2': 5})

            release_full.set()
            t_full.join(timeout=5.0)
            self.assertFalse(t_full.is_alive())
            self.assertEqual(errors, [])
            self.assertFalse(results['phaseA_full'].get('write_skipped'))
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(state_path).items()},
                {'e1': 10, 'e2': 15},
                'overlapping --all scan must merge and commit after priority commit',
            )
            with open(meta_path) as fh:
                meta_a = json.load(fh)
            self.assertEqual(meta_a['gen'], 3)
            self.assertEqual(meta_a['last_all_commit_gen'], 3)
            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                latest_a = json.load(fh)
            with open(os.path.join(wd_dir, 'latest.txt')) as fh:
                latest_txt_a = fh.read()
            self.assertEqual(latest_a['generated_ms'], 25_000)
            self.assertEqual(latest_a['scope'], 'all')
            self.assertEqual(latest_txt_a, WD.render(results['phaseA_full']))

            # Phase B: priority is ahead on e1 ({e1: 12, e3: 4}, now=35_000) vs --all
            # ({e1: 10, e2: 18}, now=30_000) -> merges to {e1: 12, e2: 18, e3: 4} without
            # regressing e1, dropping e3, or rolling back latest.json.
            full_paused.clear()
            release_full.clear()
            t_full_b = threading.Thread(target=run_full_worker, args=('phaseB_full', 30_000))
            t_full_b.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            tl.role = 'phaseB_prio'
            WD.run(include_all=False, now=35_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 12, 'e2': 15, 'e3': 4})

            release_full.set()
            t_full_b.join(timeout=5.0)
            self.assertFalse(t_full_b.is_alive())
            self.assertEqual(errors, [])
            self.assertFalse(results['phaseB_full'].get('write_skipped'))
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(state_path).items()},
                {'e1': 12, 'e2': 18, 'e3': 4},
                '--all merge must preserve newer priority progress on e1 and newly spawned e3 while advancing e2',
            )
            with open(meta_path) as fh:
                meta_b = json.load(fh)
            self.assertEqual(meta_b['gen'], 5)
            self.assertEqual(meta_b['last_all_commit_gen'], 5)
            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                latest_b = json.load(fh)
            self.assertEqual(latest_b['generated_ms'], 35_000)
            self.assertEqual(latest_b['scope'], 'priority')

            # Phase C: e2 and e3 go idle; priority commits e1:14, overlapping --all sees only
            # e1:15 -> prunes untouched idle e2 and e3 cleanly and advances last_all_commit_gen.
            full_paused.clear()
            release_full.clear()
            t_full_c = threading.Thread(target=run_full_worker, args=('phaseC_full', 45_000))
            t_full_c.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            tl.role = 'phaseC_prio'
            WD.run(include_all=False, now=40_000, write=True, policy=policy)

            release_full.set()
            t_full_c.join(timeout=5.0)
            self.assertFalse(t_full_c.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(state_path).items()},
                {'e1': 15},
                '--all must still prune dead cursors untouched by an overlapping priority scan',
            )
            with open(meta_path) as fh:
                meta_c = json.load(fh)
            self.assertEqual(meta_c['gen'], 7)
            self.assertEqual(meta_c['last_all_commit_gen'], 7)
            with open(os.path.join(wd_dir, 'latest.json')) as fh:
                latest_c = json.load(fh)
            self.assertEqual(latest_c['generated_ms'], 45_000)
            self.assertEqual(latest_c['scope'], 'all')

    def test_watchdog_full_scan_never_starves_across_12_overlapping_priority_commits(self):
        # R5 P2: Neither 12 consecutive overlapping priority/--all rounds nor 12 priority commits
        # during a single in-flight --all scan may starve --all or stall last_all_commit_gen / e2.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-r5-no-starve')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        state_path = os.path.join(wd_dir, 'state.json')
        tl = threading.local()
        full_paused = threading.Event()
        release_full = threading.Event()
        errors = []
        full_results = {}

        def fake_fetch(tid, after_seq):
            role = tl.role
            if role == 'seed':
                return [dict(seq=5, createdAt=10_000, type='message', payload={})]
            if role == 'round_prio':
                k = tl.k
                return [dict(seq=5 + k * 2 - 1, createdAt=10_000 + k * 1000, type='message', payload={})]
            if role == 'round_full':
                k = tl.k
                if tid == 'e1':
                    full_paused.set()
                    assert release_full.wait(timeout=5.0), f'timed out waiting in round {k}'
                    return [dict(seq=5 + k * 2, createdAt=10_000 + k * 1000 + 500, type='message', payload={})]
                if tid == 'e2':
                    return [dict(seq=5 + k * 10, createdAt=10_000 + k * 1000 + 500, type='message', payload={})]
            if role == 'burst_full':
                if tid == 'e1':
                    full_paused.set()
                    assert release_full.wait(timeout=5.0), 'timed out waiting for 12-priority burst'
                    return [dict(seq=150, createdAt=50_000, type='message', payload={})]
                if tid == 'e2':
                    return [dict(seq=250, createdAt=50_000, type='message', payload={})]
            if role == 'burst_prio':
                k = tl.k
                return [dict(seq=100 + k * 8, createdAt=30_000 + k * 1000, type='message', payload={})]
            return []

        def run_round_full(k):
            try:
                tl.role = 'round_full'
                tl.k = k
                full_results[k] = WD.run(include_all=True, now=10_000 + k * 1000 + 500, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        def run_burst_full():
            try:
                tl.role = 'burst_full'
                full_results['burst'] = WD.run(include_all=True, now=50_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', return_value=both_active), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch):
            tl.role = 'seed'
            WD.run(include_all=True, now=10_000, write=True, policy=policy)

            # Pattern 1: 12 consecutive overlapping priority + --all rounds.
            for k in range(1, 13):
                full_paused.clear()
                release_full.clear()
                t_full = threading.Thread(target=run_round_full, args=(k,))
                t_full.start()
                self.assertTrue(full_paused.wait(timeout=5.0))

                tl.role = 'round_prio'
                tl.k = k
                WD.run(include_all=False, now=10_000 + k * 1000, write=True, policy=policy)

                release_full.set()
                t_full.join(timeout=5.0)
                self.assertFalse(t_full.is_alive())
                self.assertEqual(errors, [])
                self.assertFalse(full_results[k].get('write_skipped'))

                cur_state = WD.load_state(state_path)
                self.assertEqual(cur_state['e1']['seq'], 5 + k * 2)
                self.assertEqual(cur_state['e2']['seq'], 5 + k * 10)
                with open(meta_path) as fh:
                    cur_meta = json.load(fh)
                self.assertEqual(cur_meta['gen'], 1 + k * 2)
                self.assertEqual(cur_meta['last_all_commit_gen'], 1 + k * 2)

            # Pattern 2: 12 priority commits while ONE single --all scan stays in flight.
            full_paused.clear()
            release_full.clear()
            t_burst = threading.Thread(target=run_burst_full)
            t_burst.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            for k in range(1, 13):
                tl.role = 'burst_prio'
                tl.k = k
                WD.run(include_all=False, now=30_000 + k * 1000, write=True, policy=policy)

            release_full.set()
            t_burst.join(timeout=5.0)
            self.assertFalse(t_burst.is_alive())
            self.assertEqual(errors, [])
            self.assertFalse(full_results['burst'].get('write_skipped'))

            final_state = WD.load_state(state_path)
            self.assertEqual(
                {k: v['seq'] for k, v in final_state.items()},
                {'e1': 196, 'e2': 250},
                'single --all scan overlapped by 12 priority commits must merge and advance e2 without regressing e1',
            )
            with open(meta_path) as fh:
                final_meta = json.load(fh)
            self.assertEqual(final_meta['gen'], 38)
            self.assertEqual(final_meta['last_all_commit_gen'], 38)

    def test_watchdog_stale_all_conflict_emits_explicit_indicator(self):
        # R5 P2: When a scan fails closed because a newer --all scan committed since it started,
        # run() must report explicit conflict metadata and emit a stderr diagnostic notice rather
        # than silently claiming an uncontended write.
        import io
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-r5-conflict-indicator')
        older_paused = threading.Event()
        release_older = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []
        older_out = {}

        def fake_bb_json(args, extra=()):
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            return both_active if tl.step in (1, 2) else e2_idle

        def fake_fetch(tid, after_seq):
            if tl.step == 1:
                return [dict(seq=1, createdAt=10_000, type='message', payload={})]
            if tl.step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert release_older.wait(timeout=5.0)
                return [dict(seq=5, createdAt=20_000, type='message', payload={})]
            return [dict(seq=9, createdAt=30_000, type='message', payload={})]

        def run_older():
            try:
                older_out['res'] = WD.run(include_all=True, now=20_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        err_buf = io.StringIO()
        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch), \
             patch('sys.stderr', err_buf):
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
            t_old = threading.Thread(target=run_older)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            WD.run(include_all=True, now=30_000, write=True, policy=policy)
            release_older.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])

        res = older_out['res']
        self.assertTrue(res.get('write_skipped'))
        self.assertEqual(res.get('write_skip_reason'), 'superseded_by_all_scan')
        self.assertIn('superseded_by_all_scan', err_buf.getvalue())
        self.assertIn('write skipped', WD.render(res))
        self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_dir, 'state.json')).items()}, {'e1': 9})

    def test_watchdog_unreadable_or_corrupt_latest_report_blocks_rollback(self):
        # R5 P3-2: Unreadable (chmod 000), truncated, or schema-invalid (non-int/bool generated_ms)
        # latest.json must fail closed and refuse to overwrite latest.json / latest.txt both
        # after a _save_meta() failure AND when latest.json is corrupted independently.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]

        variants = ('chmod_000', 'truncated', 'string_generated_ms', 'bool_generated_ms')
        for variant in variants:
            with self.subTest(variant=variant):
                # (a) Exact Codex repro: 10,000 ms seed, paused 20,000 ms priority, 30,000 ms full
                # with injected _save_meta() failure, then corrupt latest.json before resuming 20,000 ms.
                wd_dir = os.path.join(self.tmp.name, f'wd-r5-bad-latest-race-{variant}')
                latest_json_path = os.path.join(wd_dir, 'latest.json')
                latest_txt_path = os.path.join(wd_dir, 'latest.txt')
                prio_paused = threading.Event()
                release_prio = threading.Event()
                tl = threading.local()
                calls = {'list': 0}
                lock = threading.Lock()
                errors = []
                prio_out = {}

                def fake_bb_json(args, extra=()):
                    with lock:
                        calls['list'] += 1
                        tl.step = calls['list']
                    return threads

                def fake_fetch(tid, after_seq):
                    if tl.step == 1:
                        return [dict(seq=1, createdAt=10_000, type='message', payload={})]
                    if tl.step == 2:
                        if tid == 'e1':
                            prio_paused.set()
                            assert release_prio.wait(timeout=5.0)
                        return [dict(seq=5, createdAt=20_000, type='message', payload={})]
                    return [dict(seq=9, createdAt=30_000, type='message', payload={})]

                def run_prio():
                    try:
                        prio_out['res'] = WD.run(include_all=False, now=20_000, write=True, policy=policy)
                    except BaseException as exc:
                        errors.append(exc)

                try:
                    with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
                         patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
                         patch.object(WD, 'fetch_events', side_effect=fake_fetch):
                        WD.run(include_all=True, now=10_000, write=True, policy=policy)

                        t_prio = threading.Thread(target=run_prio)
                        t_prio.start()
                        self.assertTrue(prio_paused.wait(timeout=5.0))

                        real_save_meta = WD._save_meta

                        def fail_report_meta(d, meta):
                            if meta.get('last_report_ms') == 30_000:
                                raise OSError('injected _save_meta failure')
                            return real_save_meta(d, meta)

                        with patch.object(WD, '_save_meta', side_effect=fail_report_meta):
                            with self.assertRaises(OSError):
                                WD.run(include_all=True, now=30_000, write=True, policy=policy)

                        with open(latest_json_path) as fh:
                            self.assertEqual(json.load(fh)['generated_ms'], 30_000)
                        with open(latest_txt_path) as fh:
                            published_txt = fh.read()
                        self.assertIn('scope=all', published_txt)

                        if variant == 'chmod_000':
                            with open(latest_json_path, 'rb') as fh:
                                expected_raw = fh.read()
                            os.chmod(latest_json_path, 0)
                        elif variant == 'truncated':
                            expected_raw = b'{'
                            with open(latest_json_path, 'wb') as fh:
                                fh.write(expected_raw)
                        elif variant == 'string_generated_ms':
                            expected_raw = json.dumps({'generated_ms': '30000', 'scope': 'all'}).encode()
                            with open(latest_json_path, 'wb') as fh:
                                fh.write(expected_raw)
                        else:
                            expected_raw = json.dumps({'generated_ms': True, 'scope': 'all'}).encode()
                            with open(latest_json_path, 'wb') as fh:
                                fh.write(expected_raw)

                        release_prio.set()
                        t_prio.join(timeout=5.0)
                        self.assertFalse(t_prio.is_alive())
                        self.assertEqual(errors, [])

                        if variant == 'chmod_000':
                            self.assertEqual(
                                os.stat(latest_json_path).st_mode & 0o777,
                                0,
                                'chmod_000: latest.json was replaced/overwritten by older priority scan',
                            )
                            os.chmod(latest_json_path, 0o600)
                        with open(latest_json_path, 'rb') as fh:
                            self.assertEqual(fh.read(), expected_raw, f'{variant}: latest.json was overwritten')
                        with open(latest_txt_path) as fh:
                            self.assertEqual(fh.read(), published_txt, f'{variant}: latest.txt was rolled back')
                        self.assertTrue(prio_out['res'].get('write_skipped'))
                finally:
                    if os.path.exists(latest_json_path):
                        os.chmod(latest_json_path, 0o600)

                # (b) Direct uncontended check (healthy meta/state, corrupted latest.json):
                # _read_latest_report_ms must fail closed (not return None) and refuse to overwrite
                # latest.json / latest.txt; restoring valid latest.json permits normal updates.
                wd_direct = os.path.join(self.tmp.name, f'wd-r5-bad-latest-direct-{variant}')
                dj_path = os.path.join(wd_direct, 'latest.json')
                dt_path = os.path.join(wd_direct, 'latest.txt')
                try:
                    with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_direct}), \
                         patch.object(WD, 'bb_json', return_value=threads), \
                         patch.object(WD, 'fetch_events', return_value=[dict(seq=2, createdAt=10_000, type='message', payload={})]):
                        WD.run(include_all=True, now=10_000, write=True, policy=policy)
                        with open(dt_path) as fh:
                            orig_txt = fh.read()
                        if variant == 'chmod_000':
                            with open(dj_path, 'rb') as fh:
                                expected_raw = fh.read()
                            os.chmod(dj_path, 0)
                        elif variant == 'truncated':
                            expected_raw = b'{"generated_ms":'
                            with open(dj_path, 'wb') as fh:
                                fh.write(expected_raw)
                        elif variant == 'string_generated_ms':
                            expected_raw = json.dumps({'generated_ms': '30000', 'scope': 'all'}).encode()
                            with open(dj_path, 'wb') as fh:
                                fh.write(expected_raw)
                        else:
                            expected_raw = json.dumps({'generated_ms': True, 'scope': 'all'}).encode()
                            with open(dj_path, 'wb') as fh:
                                fh.write(expected_raw)

                        read_ms = WD._read_latest_report_ms(wd_direct)
                        self.assertIsNotNone(read_ms)
                        self.assertIsNot(type(read_ms), int)

                        blocked = WD.run(include_all=False, now=20_000, write=True, policy=policy)
                        self.assertTrue(blocked.get('write_skipped'))
                        self.assertEqual(blocked.get('write_skip_reason'), 'unreadable_latest_report')
                        if variant == 'chmod_000':
                            os.chmod(dj_path, 0o600)
                        with open(dj_path, 'rb') as fh:
                            self.assertEqual(fh.read(), expected_raw)
                        with open(dt_path) as fh:
                            self.assertEqual(fh.read(), orig_txt)

                        # Restoring valid latest.json lets a newer scan update both reports cleanly.
                        with open(dj_path, 'w') as fh:
                            json.dump({'generated_ms': 30_000, 'scope': 'all', 'examined': 2, 'flagged': 0, 'threads': []}, fh)
                        recovered = WD.run(include_all=False, now=40_000, write=True, policy=policy)
                        self.assertFalse(recovered.get('write_skipped'))
                        with open(dj_path) as fh:
                            self.assertEqual(json.load(fh)['generated_ms'], 40_000)
                        with open(dt_path) as fh:
                            self.assertEqual(fh.read(), WD.render(recovered))
                finally:
                    if os.path.exists(dj_path):
                        os.chmod(dj_path, 0o600)

    def test_watchdog_state_save_failure_never_advances_meta_and_post_state_meta_failure_blocks_resurrection(self):
        # R5 P3-3: state.json must be written BEFORE watchdog.meta.json so a state write failure
        # never advances meta; if _save_meta fails AFTER state.json succeeded, older scans must
        # fail closed and reactivated unreadable cursors must never be resurrected; and a zombie
        # cursor with _gen < meta["last_all_commit_gen"] must never be retained on read failure.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]

        # Part A (Codex repro): inject failure writing state.json during --all omitting e2:5 ->
        # watchdog.meta.json MUST NOT advance gen or last_all_commit_gen!
        wd_a = os.path.join(self.tmp.name, 'wd-r5-state-write-fail')
        real_atomic = WD._atomic_write_text

        def fail_state_write(path, text):
            if os.path.basename(path) == 'state.json':
                raise OSError('injected state.json write failure')
            return real_atomic(path, text)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_a}), \
             patch.object(WD, 'bb_json', return_value=both_active), \
             patch.object(WD, 'fetch_events', return_value=[dict(seq=5, createdAt=10_000, type='message', payload={})]):
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
        with open(os.path.join(wd_a, 'watchdog.meta.json')) as fh:
            meta_before = json.load(fh)
        self.assertEqual((meta_before['gen'], meta_before['last_all_commit_gen']), (1, 1))

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_a}), \
             patch.object(WD, 'bb_json', return_value=e2_idle), \
             patch.object(WD, 'fetch_events', return_value=[dict(seq=9, createdAt=20_000, type='message', payload={})]), \
             patch.object(WD, '_atomic_write_text', side_effect=fail_state_write):
            with self.assertRaises(OSError):
                WD.run(include_all=True, now=20_000, write=True, policy=policy)

        with open(os.path.join(wd_a, 'watchdog.meta.json')) as fh:
            meta_after = json.load(fh)
        self.assertEqual(
            meta_after,
            meta_before,
            'failed state.json write must never advance watchdog.meta.json or advertise an unpersisted prune',
        )
        self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_a, 'state.json')).items()}, {'e1': 5, 'e2': 5})

        # Part B: state.json write succeeds pruning e2:5, then _save_meta() fails -> older scan
        # carrying e2:5 fails closed, and reactivated unreadable e2 is NEVER resurrected!
        wd_b = os.path.join(self.tmp.name, 'wd-r5-post-state-meta-fail')
        older_paused = threading.Event()
        release_older = threading.Event()
        tl = threading.local()
        calls = {'list': 0}
        lock = threading.Lock()
        errors = []
        older_out = {}

        def fake_bb_json_b(args, extra=()):
            with lock:
                calls['list'] += 1
                tl.step = calls['list']
            if tl.step == 3:
                return e2_idle
            return both_active

        def fake_fetch_b(tid, after_seq):
            if tl.step == 1:
                return [dict(seq=5, createdAt=10_000, type='message', payload={})]
            if tl.step == 2:
                if tid == 'e2':
                    older_paused.set()
                    assert release_older.wait(timeout=5.0)
                return [dict(seq=5, createdAt=20_000, type='message', payload={})]
            if tl.step == 3:
                return [dict(seq=9, createdAt=30_000, type='message', payload={})]
            if tid == 'e2':
                raise RuntimeError('reactivated e2 unreadable')
            return [dict(seq=12, createdAt=40_000, type='message', payload={})]

        def run_older_b():
            try:
                older_out['res'] = WD.run(include_all=True, now=20_000, write=True, policy=policy)
            except BaseException as exc:
                errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_b}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json_b), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch_b):
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
            t_old = threading.Thread(target=run_older_b)
            t_old.start()
            self.assertTrue(older_paused.wait(timeout=5.0))

            with patch.object(WD, '_save_meta', side_effect=OSError('injected _save_meta failure')):
                with self.assertRaises(OSError):
                    WD.run(include_all=True, now=30_000, write=True, policy=policy)

            # state.json already reflects the prune of e2:5 before _save_meta failed.
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_b, 'state.json')).items()}, {'e1': 9})

            release_older.set()
            t_old.join(timeout=5.0)
            self.assertFalse(t_old.is_alive())
            self.assertEqual(errors, [])
            self.assertTrue(older_out['res'].get('write_skipped'))
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_b, 'state.json')).items()}, {'e1': 9})

            # Fresh scan sees reactivated e2 with an unreadable log -> flags unreadable, never resurrects e2:5.
            res_react = WD.run(include_all=True, now=40_000, write=True, policy=policy)
            self.assertFalse(res_react.get('write_skipped'))
            self.assertEqual(res_react['flagged'], 1)
            self.assertEqual(res_react['threads'][0]['thread'], 'e2')
            self.assertEqual(res_react['threads'][0]['flags'][0]['kind'], 'unreadable')
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(os.path.join(wd_b, 'state.json')).items()}, {'e1': 12})

        # Part C (belt-and-suspenders): even if a zombie cursor at _gen < last_all_commit_gen
        # exists in state.json, failed-read retention must NEVER preserve or re-stamp it.
        import hashlib
        wd_c = os.path.join(self.tmp.name, 'wd-r5-zombie-cursor')
        os.makedirs(wd_c, exist_ok=True)
        epoch_c = 'deadbeef' * 4
        state_c_path = os.path.join(wd_c, 'state.json')
        with open(state_c_path, 'w') as fh:
            json.dump({
                'e1': dict(WD.new_tstate(), seq=9, _gen=2, _epoch=epoch_c),
                'e2': dict(WD.new_tstate(), seq=5, _gen=1, _epoch=epoch_c),
            }, fh)
        with open(state_c_path, 'rb') as fh:
            st_c = os.fstat(fh.fileno())
            sha_c = hashlib.sha256(fh.read()).hexdigest()
        with open(os.path.join(wd_c, 'watchdog.meta.json'), 'w') as fh:
            json.dump(dict(
                epoch_id=epoch_c,
                gen=2,
                last_all_commit_gen=2,
                last_report_ms=20_000,
                last_report_gen=2,
                state_sha256=sha_c,
                state_ino=st_c.st_ino,
            ), fh)

        def fetch_c(tid, after_seq):
            if tid == 'e2':
                raise RuntimeError('e2 log unreadable')
            return [dict(seq=11, createdAt=30_000, type='message', payload={})]

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_c}), \
             patch.object(WD, 'bb_json', return_value=both_active), \
             patch.object(WD, 'fetch_events', side_effect=fetch_c):
            res_c = WD.run(include_all=True, now=30_000, write=True, policy=policy)
        self.assertEqual(res_c['flagged'], 1)
        self.assertEqual(res_c['threads'][0]['thread'], 'e2')
        self.assertEqual(
            {k: v['seq'] for k, v in WD.load_state(os.path.join(wd_c, 'state.json')).items()},
            {'e1': 11},
            'cursor with _gen < meta["last_all_commit_gen"] must never be retained on failed read',
        )

    def test_watchdog_missing_required_meta_key_fails_closed(self):
        # R5 P3-4: Deleting ANY required key (including last_report_ms / last_report_gen) from
        # watchdog.meta.json while a scan is paused must be rejected by _read_meta_strict() and
        # cause the paused scan to fail closed without committing or advancing generation.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        threads = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
        ]
        required_keys = (
            'epoch_id',
            'gen',
            'last_all_commit_gen',
            'last_report_ms',
            'last_report_gen',
            'state_sha256',
            'state_ino',
        )

        for missing_key in required_keys:
            with self.subTest(missing_key=missing_key):
                wd_dir = os.path.join(self.tmp.name, f'wd-r5-missing-key-{missing_key}')
                meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
                state_path = os.path.join(wd_dir, 'state.json')
                scan_paused = threading.Event()
                release_scan = threading.Event()
                tl = threading.local()
                calls = {'list': 0}
                lock = threading.Lock()
                errors = []
                paused_out = {}

                def fake_bb_json(args, extra=()):
                    with lock:
                        calls['list'] += 1
                        tl.step = calls['list']
                    return threads

                def fake_fetch(tid, after_seq):
                    if tl.step == 1:
                        return [dict(seq=5, createdAt=10_000, type='message', payload={})]
                    if tl.step == 2:
                        scan_paused.set()
                        assert release_scan.wait(timeout=5.0)
                        return [dict(seq=9, createdAt=20_000, type='message', payload={})]
                    return [dict(seq=12, createdAt=30_000, type='message', payload={})]

                def run_paused():
                    try:
                        paused_out['res'] = WD.run(include_all=True, now=20_000, write=True, policy=policy)
                    except BaseException as exc:
                        errors.append(exc)

                with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
                     patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
                     patch.object(WD, 'fetch_events', side_effect=fake_fetch):
                    WD.run(include_all=True, now=10_000, write=True, policy=policy)

                    t_scan = threading.Thread(target=run_paused)
                    t_scan.start()
                    self.assertTrue(scan_paused.wait(timeout=5.0))

                    with open(meta_path) as fh:
                        mutated_meta = json.load(fh)
                    del mutated_meta[missing_key]
                    with open(meta_path, 'w') as fh:
                        json.dump(mutated_meta, fh)

                    self.assertIsNone(
                        WD._read_meta_strict(wd_dir),
                        f'_read_meta_strict must reject metadata missing {missing_key!r}',
                    )

                    release_scan.set()
                    t_scan.join(timeout=5.0)
                    self.assertFalse(t_scan.is_alive())
                    self.assertEqual(errors, [])
                    self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 5})
                    with open(meta_path) as fh:
                        self.assertEqual(json.load(fh), mutated_meta)
                    self.assertTrue(paused_out['res'].get('write_skipped'))
                    self.assertEqual(paused_out['res'].get('write_skip_reason'), 'meta_invalid_or_missing')

                    # Subsequent fresh scan recovers cleanly into a new epoch with all keys restored.
                    recovered = WD.run(include_all=True, now=30_000, write=True, policy=policy)
                    self.assertFalse(recovered.get('write_skipped'))
                    self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 12})
                    with open(meta_path) as fh:
                        recovered_meta = json.load(fh)
                    self.assertEqual(set(required_keys).issubset(recovered_meta.keys()), True)
                    self.assertEqual(recovered_meta['gen'], 1)

        # Also reject malformed or inconsistent state_sha256 / state_ino values.
        wd_bad_state = os.path.join(self.tmp.name, 'wd-r6-bad-state-binding')
        os.makedirs(wd_bad_state, exist_ok=True)
        bad_meta_path = os.path.join(wd_bad_state, 'watchdog.meta.json')
        base_valid = dict(
            epoch_id='a' * 32,
            gen=1,
            last_all_commit_gen=1,
            last_report_ms=10_000,
            last_report_gen=1,
            state_sha256='0' * 64,
            state_ino=42,
        )
        invalid_variants = (
            dict(base_valid, state_sha256=None, state_ino=None),  # None forbidden when gen > 0
            dict(base_valid, gen=0, last_all_commit_gen=0, last_report_ms=None, last_report_gen=0, state_sha256=None),
            dict(base_valid, gen=0, last_all_commit_gen=0, last_report_ms=None, last_report_gen=0, state_ino=None),
            dict(base_valid, state_sha256='z' * 64),
            dict(base_valid, state_sha256='0' * 63),
            dict(base_valid, state_ino=True),
            dict(base_valid, state_ino=-1),
        )
        for idx, bad_meta in enumerate(invalid_variants):
            with self.subTest(invalid_state_binding=idx):
                with open(bad_meta_path, 'w') as fh:
                    json.dump(bad_meta, fh)
                self.assertIsNone(WD._read_meta_strict(wd_bad_state))

    def test_watchdog_interrupted_empty_prune_meta_save_failure_never_resurrects(self):
        # R6 P3: Exact Codex R5 repro (10,000 / 20,000 / 21,000 / 30,000 / 35,000 ms):
        # Seed empty full scan -> pause priority scan discovering untracked e2:5 -> commit another
        # priority inserting e2:5 -> start empty full scan at 30,000 ms -> let priority at 35,000 ms
        # publish first -> resume full scan persisting state.json={} then fail _save_meta() ->
        # older 20,000 ms priority scan MUST fail closed (never resurrect e2:5), and fresh full scan
        # with reactivated unreadable e2 MUST rotate epoch and never retain e2:5.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        no_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e2', 'Exec prio', 'c1'), status='idle'),
        ]
        e2_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e2', 'Exec prio', 'c1'), status='active'),
        ]
        e1_and_e2_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e1', 'Exec prio 1', 'c1'), status='active'),
            dict(thread('e2', 'Exec prio', 'c1'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-r6-empty-prune-meta-fail')
        state_path = os.path.join(wd_dir, 'state.json')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        latest_path = os.path.join(wd_dir, 'latest.json')
        tl = threading.local()
        prio_paused = threading.Event()
        release_prio = threading.Event()
        full_paused = threading.Event()
        release_full = threading.Event()
        prio_errors = []
        full_errors = []
        prio_out = {}
        real_save_meta = WD._save_meta

        def guarded_save_meta(d, meta):
            if getattr(tl, 'fail_meta_save', False):
                raise OSError('injected _save_meta failure after empty prune')
            return real_save_meta(d, meta)

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            role = tl.role
            if role in ('seed', 'prio_35k'):
                return no_active
            if role in ('paused_prio', 'insert_e2_prio'):
                return e2_active
            if role == 'empty_full':
                full_paused.set()
                assert release_full.wait(timeout=5.0), 'timed out waiting for prio_35k'
                tl.fail_meta_save = True
                return no_active
            if role == 'reactivated_full':
                return e1_and_e2_active
            raise AssertionError(f'unexpected role: {role}')

        def fake_fetch(tid, after_seq):
            role = tl.role
            if role == 'paused_prio':
                if tid == 'e2':
                    prio_paused.set()
                    assert release_prio.wait(timeout=5.0), 'timed out waiting to release paused_prio'
                    return [dict(seq=5, createdAt=20_000, type='message', payload={})]
            if role == 'insert_e2_prio':
                if tid == 'e2':
                    return [dict(seq=5, createdAt=21_000, type='message', payload={})]
            if role == 'reactivated_full':
                if tid == 'e2':
                    raise RuntimeError('reactivated e2 unreadable')
                if tid == 'e1':
                    return [dict(seq=11, createdAt=40_000, type='message', payload={})]
            return []

        def run_paused_prio():
            try:
                tl.role = 'paused_prio'
                prio_out['res'] = WD.run(include_all=False, now=20_000, write=True, policy=policy)
            except BaseException as exc:
                prio_errors.append(exc)

        def run_empty_full():
            try:
                tl.role = 'empty_full'
                WD.run(include_all=True, now=30_000, write=True, policy=policy)
            except BaseException as exc:
                full_errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch), \
             patch.object(WD, '_save_meta', side_effect=guarded_save_meta):
            # 1. Seed empty full scan at 10,000 ms.
            tl.role = 'seed'
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
            self.assertEqual(WD.load_state(state_path), {})

            # 2. Pause priority scan at 20,000 ms after discovering previously untracked e2.
            t_prio = threading.Thread(target=run_paused_prio)
            t_prio.start()
            self.assertTrue(prio_paused.wait(timeout=5.0))

            # 3. Commit another priority scan inserting e2:5 at 21,000 ms.
            tl.role = 'insert_e2_prio'
            WD.run(include_all=False, now=21_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e2': 5})

            # 4. Start empty full scan at 30,000 ms; allow priority scan at 35,000 ms to publish first.
            t_full = threading.Thread(target=run_empty_full)
            t_full.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            tl.role = 'prio_35k'
            WD.run(include_all=False, now=35_000, write=True, policy=policy)
            with open(latest_path) as fh:
                self.assertEqual(json.load(fh)['generated_ms'], 35_000)

            # 5. Resume empty full scan: state.json={} persists, then _save_meta() fails.
            release_full.set()
            t_full.join(timeout=5.0)
            self.assertFalse(t_full.is_alive())
            self.assertEqual(len(full_errors), 1)
            self.assertIsInstance(full_errors[0], OSError)
            self.assertEqual(WD.load_state(state_path), {})
            with open(latest_path) as fh:
                self.assertEqual(json.load(fh)['generated_ms'], 35_000)
            with open(meta_path) as fh:
                epoch_before_resume = json.load(fh)['epoch_id']

            # 6. Resume older 20,000 ms priority scan -> MUST fail closed and keep state.json={}.
            release_prio.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(prio_errors, [])
            self.assertEqual(
                WD.load_state(state_path),
                {},
                'older priority scan must never resurrect e2:5 after interrupted empty prune (_save_meta failure)',
            )
            self.assertTrue(prio_out['res'].get('write_skipped'))
            self.assertEqual(prio_out['res'].get('write_skip_reason'), 'state_meta_mismatch')

            # 7. Reactivate e2 with an unreadable log -> fresh full scan rotates epoch and never retains e2:5.
            tl.role = 'reactivated_full'
            res_fresh = WD.run(include_all=True, now=40_000, write=True, policy=policy)
            self.assertFalse(res_fresh.get('write_skipped'))
            self.assertEqual(res_fresh['flagged'], 1)
            self.assertEqual(res_fresh['threads'][0]['thread'], 'e2')
            self.assertEqual(res_fresh['threads'][0]['flags'][0]['kind'], 'unreadable')
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(state_path).items()},
                {'e1': 11},
                'fresh full scan must never retain resurrected e2:5',
            )
            with open(meta_path) as fh:
                epoch_after_recovery = json.load(fh)['epoch_id']
            self.assertNotEqual(epoch_after_recovery, epoch_before_resume)

    def test_watchdog_interrupted_empty_prune_latest_json_failure_never_resurrects(self):
        # R6 P3: Exact Codex R5 repro with latest.json write failure after empty _save_state():
        # watchdog.meta.json must commit state generation & state identity BEFORE writing latest.json,
        # so an injected latest.json failure leaves zero state/meta skew and permanently fences out
        # the older paused priority scan carrying e2:5.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        no_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e2', 'Exec prio', 'c1'), status='idle'),
        ]
        e2_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e2', 'Exec prio', 'c1'), status='active'),
        ]
        e1_and_e2_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e1', 'Exec prio 1', 'c1'), status='active'),
            dict(thread('e2', 'Exec prio', 'c1'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-r6-empty-prune-latest-fail')
        state_path = os.path.join(wd_dir, 'state.json')
        latest_path = os.path.join(wd_dir, 'latest.json')
        tl = threading.local()
        prio_paused = threading.Event()
        release_prio = threading.Event()
        full_paused = threading.Event()
        release_full = threading.Event()
        prio_errors = []
        full_errors = []
        prio_out = {}
        real_atomic = WD._atomic_write_text

        def guarded_atomic_write(path, text):
            if getattr(tl, 'fail_latest_json', False) and os.path.basename(path) == 'latest.json':
                raise OSError('injected latest.json write failure after empty prune')
            return real_atomic(path, text)

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            role = tl.role
            if role in ('seed', 'prio_30k'):
                return no_active
            if role in ('paused_prio', 'insert_e2_prio'):
                return e2_active
            if role == 'empty_full':
                full_paused.set()
                assert release_full.wait(timeout=5.0), 'timed out waiting for prio_30k'
                tl.fail_latest_json = True
                return no_active
            if role == 'reactivated_full':
                return e1_and_e2_active
            raise AssertionError(f'unexpected role: {role}')

        def fake_fetch(tid, after_seq):
            role = tl.role
            if role == 'paused_prio':
                if tid == 'e2':
                    prio_paused.set()
                    assert release_prio.wait(timeout=5.0), 'timed out waiting to release paused_prio'
                    return [dict(seq=5, createdAt=20_000, type='message', payload={})]
            if role == 'insert_e2_prio':
                if tid == 'e2':
                    return [dict(seq=5, createdAt=21_000, type='message', payload={})]
            if role == 'reactivated_full':
                if tid == 'e2':
                    raise RuntimeError('reactivated e2 unreadable')
                if tid == 'e1':
                    return [dict(seq=11, createdAt=40_000, type='message', payload={})]
            return []

        def run_paused_prio():
            try:
                tl.role = 'paused_prio'
                prio_out['res'] = WD.run(include_all=False, now=20_000, write=True, policy=policy)
            except BaseException as exc:
                prio_errors.append(exc)

        def run_empty_full():
            try:
                tl.role = 'empty_full'
                WD.run(include_all=True, now=35_000, write=True, policy=policy)
            except BaseException as exc:
                full_errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch), \
             patch.object(WD, '_atomic_write_text', side_effect=guarded_atomic_write):
            # 1. Seed empty full scan at 10,000 ms.
            tl.role = 'seed'
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
            self.assertEqual(WD.load_state(state_path), {})

            # 2. Pause priority scan at 20,000 ms after discovering previously untracked e2.
            t_prio = threading.Thread(target=run_paused_prio)
            t_prio.start()
            self.assertTrue(prio_paused.wait(timeout=5.0))

            # 3. Commit another priority scan inserting e2:5 at 21,000 ms.
            tl.role = 'insert_e2_prio'
            WD.run(include_all=False, now=21_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e2': 5})

            # 4. Start empty full scan at 35,000 ms; allow priority scan at 30,000 ms to publish first.
            t_full = threading.Thread(target=run_empty_full)
            t_full.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            tl.role = 'prio_30k'
            WD.run(include_all=False, now=30_000, write=True, policy=policy)
            with open(latest_path) as fh:
                self.assertEqual(json.load(fh)['generated_ms'], 30_000)

            # 5. Resume empty full scan: state.json={} persists, then latest.json write fails.
            release_full.set()
            t_full.join(timeout=5.0)
            self.assertFalse(t_full.is_alive())
            self.assertEqual(len(full_errors), 1)
            self.assertIsInstance(full_errors[0], OSError)
            self.assertEqual(WD.load_state(state_path), {})
            with open(latest_path) as fh:
                self.assertEqual(json.load(fh)['generated_ms'], 30_000)

            # 6. Resume older 20,000 ms priority scan -> MUST fail closed and keep state.json={}.
            release_prio.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(prio_errors, [])
            self.assertEqual(
                WD.load_state(state_path),
                {},
                'older priority scan must never resurrect e2:5 after latest.json write failure during empty prune',
            )
            self.assertTrue(prio_out['res'].get('write_skipped'))
            self.assertEqual(prio_out['res'].get('write_skip_reason'), 'superseded_by_all_scan')

            # 7. Reactivate e2 with an unreadable log -> fresh full scan keeps {} / {'e1': 11} without e2:5.
            tl.role = 'reactivated_full'
            res_fresh = WD.run(include_all=True, now=40_000, write=True, policy=policy)
            self.assertFalse(res_fresh.get('write_skipped'))
            self.assertEqual(res_fresh['flagged'], 1)
            self.assertEqual(res_fresh['threads'][0]['thread'], 'e2')
            self.assertEqual(res_fresh['threads'][0]['flags'][0]['kind'], 'unreadable')
            self.assertEqual(
                {k: v['seq'] for k, v in WD.load_state(state_path).items()},
                {'e1': 11},
                'fresh full scan must never retain resurrected e2:5',
            )

    def test_watchdog_interrupted_empty_to_empty_prune_meta_save_failure_caught_by_inode(self):
        # R6 P3: Even when state.json transitions {} -> {} (identical bytes & identical SHA-256!)
        # and _save_meta() fails immediately after _save_state(), POSIX st_ino replacement catches
        # the uncommitted empty prune so older paused priority scans fail closed and fresh scans
        # rotate epoch cleanly.
        import threading
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        no_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e2', 'Exec prio', 'c1'), status='idle'),
        ]
        e2_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e2', 'Exec prio', 'c1'), status='active'),
        ]
        e1_and_e2_active = [
            thread('c1', 'Prio | coordinator'),
            dict(thread('e1', 'Exec prio 1', 'c1'), status='active'),
            dict(thread('e2', 'Exec prio', 'c1'), status='active'),
        ]
        wd_dir = os.path.join(self.tmp.name, 'wd-r6-empty-to-empty-inode')
        state_path = os.path.join(wd_dir, 'state.json')
        meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
        tl = threading.local()
        prio_paused = threading.Event()
        release_prio = threading.Event()
        full_paused = threading.Event()
        release_full = threading.Event()
        prio_errors = []
        full_errors = []
        prio_out = {}
        real_save_meta = WD._save_meta

        def guarded_save_meta(d, meta):
            if getattr(tl, 'fail_meta_save', False):
                raise OSError('injected _save_meta failure on empty->empty prune')
            return real_save_meta(d, meta)

        def fake_bb_json(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            role = tl.role
            if role in ('seed', 'prio_35k'):
                return no_active
            if role == 'paused_prio':
                return e2_active
            if role == 'empty_full':
                full_paused.set()
                assert release_full.wait(timeout=5.0), 'timed out waiting for prio_35k'
                tl.fail_meta_save = True
                return no_active
            if role == 'reactivated_full':
                return e1_and_e2_active
            raise AssertionError(f'unexpected role: {role}')

        def fake_fetch(tid, after_seq):
            role = tl.role
            if role == 'paused_prio':
                if tid == 'e2':
                    prio_paused.set()
                    assert release_prio.wait(timeout=5.0), 'timed out waiting to release paused_prio'
                    return [dict(seq=5, createdAt=20_000, type='message', payload={})]
            if role == 'reactivated_full':
                if tid == 'e2':
                    raise RuntimeError('reactivated e2 unreadable')
                if tid == 'e1':
                    return [dict(seq=11, createdAt=40_000, type='message', payload={})]
            return []

        def run_paused_prio():
            try:
                tl.role = 'paused_prio'
                prio_out['res'] = WD.run(include_all=False, now=20_000, write=True, policy=policy)
            except BaseException as exc:
                prio_errors.append(exc)

        def run_empty_full():
            try:
                tl.role = 'empty_full'
                WD.run(include_all=True, now=30_000, write=True, policy=policy)
            except BaseException as exc:
                full_errors.append(exc)

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch), \
             patch.object(WD, '_save_meta', side_effect=guarded_save_meta):
            # 1. Seed empty full scan at 10,000 ms (state.json = {}).
            tl.role = 'seed'
            WD.run(include_all=True, now=10_000, write=True, policy=policy)

            # 2. Pause priority scan at 20,000 ms carrying previously untracked e2:5.
            t_prio = threading.Thread(target=run_paused_prio)
            t_prio.start()
            self.assertTrue(prio_paused.wait(timeout=5.0))

            # 3. Start empty full scan at 30,000 ms; let empty priority at 35,000 ms publish first.
            t_full = threading.Thread(target=run_empty_full)
            t_full.start()
            self.assertTrue(full_paused.wait(timeout=5.0))

            tl.role = 'prio_35k'
            WD.run(include_all=False, now=35_000, write=True, policy=policy)
            with open(state_path, 'rb') as fh:
                bytes_before = fh.read()
            self.assertEqual(bytes_before, b'{}')
            ino_before = os.stat(state_path).st_ino
            with open(meta_path) as fh:
                epoch_before = json.load(fh)['epoch_id']

            # 4. Resume empty full scan: replaces {} -> {} (identical bytes, new st_ino!), then fails _save_meta().
            release_full.set()
            t_full.join(timeout=5.0)
            self.assertFalse(t_full.is_alive())
            self.assertEqual(len(full_errors), 1)
            self.assertIsInstance(full_errors[0], OSError)
            with open(state_path, 'rb') as fh:
                bytes_after = fh.read()
            self.assertEqual(bytes_after, bytes_before)
            self.assertNotEqual(os.stat(state_path).st_ino, ino_before)

            # 5. Resume older priority scan -> state_ino mismatch MUST fail closed despite identical SHA-256!
            release_prio.set()
            t_prio.join(timeout=5.0)
            self.assertFalse(t_prio.is_alive())
            self.assertEqual(prio_errors, [])
            self.assertEqual(
                WD.load_state(state_path),
                {},
                'identical-bytes {} -> {} interrupted empty prune must still fence older priority scan via st_ino',
            )
            self.assertTrue(prio_out['res'].get('write_skipped'))
            self.assertEqual(prio_out['res'].get('write_skip_reason'), 'state_meta_mismatch')

            # 6. Fresh full scan detects st_ino drift, rotates epoch, and keeps e2 unresurrected.
            tl.role = 'reactivated_full'
            res_fresh = WD.run(include_all=True, now=40_000, write=True, policy=policy)
            self.assertFalse(res_fresh.get('write_skipped'))
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 11})
            with open(meta_path) as fh:
                recovered_meta = json.load(fh)
            self.assertNotEqual(recovered_meta['epoch_id'], epoch_before)
            self.assertEqual(recovered_meta['state_ino'], os.stat(state_path).st_ino)

    def test_watchdog_state_rollback_against_newer_meta_never_resurrects_pruned_cursor(self):
        # R7 P3: Exact 4-step Codex R6 repro (10/10 iterations):
        # 1. At 10,000 ms, full (--all) scan commits e1:7 and e2:5; save state.json bytes.
        # 2. At 20,000 ms, full (--all) scan prunes e2, advancing last_all_commit_gen to 2.
        # 3. Restore Step 1 state.json bytes while retaining Step 2 watchdog.meta.json.
        # 4. At 30,000 ms, reactivate e2 with an unreadable event log and advance e1 to 11 ->
        #    drift recovery must strip pre-prune rolled-back cursors before epoch rotation so e2
        #    fetches from offset 0 (not 5) and final cursors are {'e1': 11} without e2.
        import hashlib
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        both_active = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other', 'c2'), status='idle'),
        ]

        for iteration in range(10):
            with self.subTest(iteration=iteration):
                wd_dir = os.path.join(self.tmp.name, f'wd-r7-state-rollback-{iteration}')
                state_path = os.path.join(wd_dir, 'state.json')
                meta_path = os.path.join(wd_dir, 'watchdog.meta.json')
                phase = {'step': 0}
                step4_offsets = {}

                def fake_bb_json(args, extra=()):
                    if args[:2] != ['thread', 'list']:
                        raise AssertionError(f'unexpected bb_json: {args}')
                    if phase['step'] == 2:
                        return e2_idle
                    return both_active

                def fake_fetch(tid, after_seq):
                    step = phase['step']
                    if step == 1:
                        if tid == 'e1':
                            return [dict(seq=7, createdAt=10_000, type='message', payload={})]
                        if tid == 'e2':
                            return [dict(seq=5, createdAt=10_000, type='message', payload={})]
                    if step == 2:
                        if tid == 'e1':
                            return [dict(seq=9, createdAt=20_000, type='message', payload={})]
                    if step == 4:
                        step4_offsets[tid] = after_seq
                        if tid == 'e2':
                            raise RuntimeError('reactivated e2 unreadable')
                        if tid == 'e1':
                            evs = [
                                dict(seq=7, createdAt=10_000, type='message', payload={}),
                                dict(seq=9, createdAt=20_000, type='message', payload={}),
                                dict(seq=11, createdAt=30_000, type='message', payload={}),
                            ]
                            return [ev for ev in evs if ev['seq'] > after_seq]
                    return []

                with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_dir}), \
                     patch.object(WD, 'bb_json', side_effect=fake_bb_json), \
                     patch.object(WD, 'fetch_events', side_effect=fake_fetch):
                    # 1. At 10,000 ms, commit full scan with e1:7 and e2:5; save state.json bytes.
                    phase['step'] = 1
                    WD.run(include_all=True, now=10_000, write=True, policy=policy)
                    self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 7, 'e2': 5})
                    with open(state_path, 'rb') as fh:
                        step1_state_bytes = fh.read()

                    # 2. At 20,000 ms, commit full scan pruning e2, advancing last_all_commit_gen to 2.
                    phase['step'] = 2
                    WD.run(include_all=True, now=20_000, write=True, policy=policy)
                    self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_path).items()}, {'e1': 9})
                    with open(meta_path) as fh:
                        step2_meta = json.load(fh)
                    self.assertEqual(step2_meta['last_all_commit_gen'], 2)

                    # 3. Restore Step 1 state.json bytes while retaining Step 2 watchdog.meta.json
                    #    (alternate in-place overwrite and atomic replace across iterations).
                    if iteration % 2 == 0:
                        with open(state_path, 'wb') as fh:
                            fh.write(step1_state_bytes)
                    else:
                        tmp_restore = state_path + '.restore'
                        with open(tmp_restore, 'wb') as fh:
                            fh.write(step1_state_bytes)
                        os.replace(tmp_restore, state_path)

                    # 4. At 30,000 ms, reactivate e2 (unreadable) and advance e1 to 11.
                    phase['step'] = 4
                    res = WD.run(include_all=True, now=30_000, write=True, policy=policy)

                self.assertFalse(res.get('write_skipped'))
                self.assertEqual(
                    step4_offsets.get('e2'),
                    0,
                    'reactivated pruned e2 must fetch from offset 0 after state rollback, never 5',
                )
                self.assertEqual(res['flagged'], 1)
                self.assertEqual(res['threads'][0]['thread'], 'e2')
                self.assertEqual(res['threads'][0]['flags'][0]['kind'], 'unreadable')
                final_state = WD.load_state(state_path)
                self.assertEqual(
                    {k: v['seq'] for k, v in final_state.items()},
                    {'e1': 11},
                    'state rollback against newer watchdog.meta.json must never resurrect pruned e2:5',
                )
                self.assertNotIn('e2', final_state)
                with open(meta_path) as fh:
                    step4_meta = json.load(fh)
                self.assertNotEqual(step4_meta['epoch_id'], step2_meta['epoch_id'])
                with open(state_path, 'rb') as fh:
                    st = os.fstat(fh.fileno())
                    sha = hashlib.sha256(fh.read()).hexdigest()
                self.assertEqual(step4_meta['state_ino'], st.st_ino)
                self.assertEqual(step4_meta['state_sha256'], sha)

    def test_watchdog_drift_recovery_preserves_forward_cursors_and_handles_corrupt_state(self):
        # R7 P3 companion:
        # Part A: Forward interrupted commit (_save_state wrote _gen=3 while keeping surviving _gen=2
        #         cursor, then _save_meta failed against last_all_commit_gen=2) -> drift recovery
        #         rotates epoch WITHOUT dropping valid _gen >= prev_prune_gen cursors.
        # Part B: Foreign-epoch or legacy (missing _epoch/_gen) rolled-back cursors are stripped
        #         immediately even if the recovery scan is priority-only (include_all=False).
        # Part C: Corrupt / non-dict state.json during drift recovery never crashes _ensure_meta or run().
        from unittest.mock import patch

        policy = self.use([('coordinators = []', 'coordinators = ["Prio |"]')])
        all_three = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other 2', 'c2'), status='active'),
            dict(thread('e3', 'Exec other 3', 'c2'), status='active'),
        ]
        e2_idle = [
            thread('c1', 'Prio | coordinator'),
            thread('c2', 'Other coordinator'),
            dict(thread('e1', 'Exec prio', 'c1'), status='active'),
            dict(thread('e2', 'Exec other 2', 'c2'), status='idle'),
            dict(thread('e3', 'Exec other 3', 'c2'), status='active'),
        ]

        # Part A: Forward interrupted commit preserves surviving _gen >= prev_prune_gen cursors.
        wd_fwd = os.path.join(self.tmp.name, 'wd-r7-forward-drift')
        state_fwd = os.path.join(wd_fwd, 'state.json')
        meta_fwd = os.path.join(wd_fwd, 'watchdog.meta.json')
        phase = {'step': 0}
        fwd_offsets = {}

        def fake_bb_fwd(args, extra=()):
            if args[:2] != ['thread', 'list']:
                raise AssertionError(f'unexpected bb_json: {args}')
            if phase['step'] == 1:
                return all_three
            return e2_idle

        def fake_fetch_fwd(tid, after_seq):
            step = phase['step']
            if step == 1:
                seqs = {'e1': 7, 'e2': 5, 'e3': 4}
                return [dict(seq=seqs[tid], createdAt=10_000, type='message', payload={})]
            if step == 2:
                if tid == 'e1':
                    return [dict(seq=9, createdAt=20_000, type='message', payload={})]
                return []
            if step == 3:
                if tid == 'e1':
                    return [dict(seq=10, createdAt=25_000, type='message', payload={})]
                return []
            if step == 4:
                fwd_offsets[tid] = after_seq
                if tid == 'e3':
                    raise RuntimeError('temporary e3 read error')
                if tid == 'e1':
                    return [dict(seq=12, createdAt=30_000, type='message', payload={})]
            return []

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_fwd}), \
             patch.object(WD, 'bb_json', side_effect=fake_bb_fwd), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch_fwd):
            phase['step'] = 1
            WD.run(include_all=True, now=10_000, write=True, policy=policy)
            phase['step'] = 2
            WD.run(include_all=True, now=20_000, write=True, policy=policy)
            self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_fwd).items()}, {'e1': 9, 'e3': 4})
            with open(meta_fwd) as fh:
                meta_before = json.load(fh)
            self.assertEqual((meta_before['gen'], meta_before['last_all_commit_gen']), (2, 2))

            # Step 3: Priority scan writes e1:10 (_gen=3) and keeps e3:4 (_gen=2), then fails _save_meta().
            phase['step'] = 3
            real_save_meta = WD._save_meta

            def fail_commit_meta(d, meta):
                if meta['gen'] == 3:
                    raise OSError('injected _save_meta failure after forward priority commit')
                return real_save_meta(d, meta)

            with patch.object(WD, '_save_meta', side_effect=fail_commit_meta):
                with self.assertRaises(OSError):
                    WD.run(include_all=False, now=25_000, write=True, policy=policy)

            drifted = WD.load_state(state_fwd)
            self.assertEqual({k: (v['seq'], v['_gen']) for k, v in drifted.items()}, {'e1': (10, 3), 'e3': (4, 2)})

            # Step 4: Fresh full scan recovers from forward drift; e1:10 (_gen=3) and e3:4 (_gen=2)
            # BOTH satisfy _gen >= prev_prune_gen (2) and MUST be preserved.
            phase['step'] = 4
            res_fwd = WD.run(include_all=True, now=30_000, write=True, policy=policy)

        self.assertFalse(res_fwd.get('write_skipped'))
        self.assertEqual(fwd_offsets, {'e1': 10, 'e3': 4})
        self.assertEqual(res_fwd['flagged'], 1)
        self.assertEqual(res_fwd['threads'][0]['thread'], 'e3')
        self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_fwd).items()}, {'e1': 12, 'e3': 4})
        with open(meta_fwd) as fh:
            meta_after = json.load(fh)
        self.assertNotEqual(meta_after['epoch_id'], meta_before['epoch_id'])

        # Part B: Foreign-epoch and legacy (missing _epoch/_gen) rolled-back cursors are stripped
        # immediately even when recovery runs as a priority-only scan (include_all=False).
        wd_foreign = os.path.join(self.tmp.name, 'wd-r7-foreign-rollback')
        state_foreign = os.path.join(wd_foreign, 'state.json')
        meta_foreign = os.path.join(wd_foreign, 'watchdog.meta.json')
        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_foreign}), \
             patch.object(WD, 'bb_json', return_value=e2_idle), \
             patch.object(WD, 'fetch_events', return_value=[dict(seq=9, createdAt=20_000, type='message', payload={})]):
            WD.run(include_all=True, now=20_000, write=True, policy=policy)
        with open(meta_foreign) as fh:
            foreign_meta = json.load(fh)
        self.assertEqual(foreign_meta['last_all_commit_gen'], 1)
        with open(state_foreign, 'w') as fh:
            json.dump({
                'e1': dict(WD.new_tstate(), seq=9, _gen=1, _epoch=foreign_meta['epoch_id']),
                'e2': dict(WD.new_tstate(), seq=5, _gen=99, _epoch='0' * 32),  # foreign epoch
                'e4': dict(WD.new_tstate(), seq=3),  # legacy missing _epoch/_gen
                'e5': dict(WD.new_tstate(), seq=6, _gen=0, _epoch=foreign_meta['epoch_id']),  # same-epoch pre-prune
                'e6': 'corrupt-non-dict',  # non-dict cursor entry
            }, fh)
        prio_offsets = {}

        def fake_fetch_foreign(tid, after_seq):
            prio_offsets[tid] = after_seq
            return [dict(seq=11, createdAt=30_000, type='message', payload={})]

        with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_foreign}), \
             patch.object(WD, 'bb_json', return_value=e2_idle), \
             patch.object(WD, 'fetch_events', side_effect=fake_fetch_foreign):
            res_prio = WD.run(include_all=False, now=30_000, write=True, policy=policy)
        self.assertFalse(res_prio.get('write_skipped'))
        self.assertEqual(prio_offsets, {'e1': 9})
        self.assertEqual({k: v['seq'] for k, v in WD.load_state(state_foreign).items()}, {'e1': 11})

        # Part C: Corrupt / non-dict state.json during drift recovery must fail closed cleanly without crashing.
        for label, bad_payload in (('corrupt_json', '{not-json'), ('non_dict_json', '[1, 2, 3]')):
            with self.subTest(bad_state=label):
                wd_bad = os.path.join(self.tmp.name, f'wd-r7-bad-state-{label}')
                state_bad = os.path.join(wd_bad, 'state.json')
                with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_bad}), \
                     patch.object(WD, 'bb_json', return_value=e2_idle), \
                     patch.object(WD, 'fetch_events', return_value=[dict(seq=9, createdAt=20_000, type='message', payload={})]):
                    WD.run(include_all=True, now=20_000, write=True, policy=policy)
                with open(state_bad, 'w') as fh:
                    fh.write(bad_payload)
                self.assertIsNone(WD._ensure_meta(wd_bad))
                with patch.dict(os.environ, {'EXECUTOR_WATCHDOG_DIR': wd_bad}), \
                     patch.object(WD, 'bb_json', return_value=e2_idle), \
                     patch.object(WD, 'fetch_events', return_value=[dict(seq=11, createdAt=30_000, type='message', payload={})]):
                    res_bad = WD.run(include_all=True, now=30_000, write=True, policy=policy)
                self.assertTrue(res_bad.get('write_skipped'))
                self.assertEqual(res_bad.get('write_skip_reason'), 'unreadable_state')


if __name__ == '__main__':
    unittest.main()
