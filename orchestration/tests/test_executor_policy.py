import contextlib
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
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(ROOT / 'lib'))
sys.dont_write_bytecode = True
import executor_policy
import orch_platform
from orch_store import Store

FIXTURE = (ROOT / 'tests' / 'fixtures' / 'alex-full.toml').read_text()
WEEK_MS = 7 * 24 * 3600 * 1000
FIVE_H_MS = 5 * 3600 * 1000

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
               'QUOTA_GOVERNOR_STATE': str(self.root / 'governor-absent.json'),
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
        os.environ.pop('BB_THREAD_ID', None)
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
        cases = [(1.0, 3), (up(0.5), 3), (0.5, 2), (down(0.5), 2), (0.3, 2),
                 (up(0.25), 2), (0.25, 2), (down(0.25), 1), (0.2, 1),
                 (up(0.1), 1), (0.1, 0), (down(0.1), 0), (0.05, 0), (0.0, 0)]
        for headroom, expected in cases:
            with self.subTest(headroom=headroom):
                self.assertEqual(self.policy.rung(headroom)[1], expected)
                self.assertEqual(EH.ladder(headroom, self.policy), expected)

    def test_rung_index_is_none_below_the_last_floor(self):
        self.assertEqual(self.policy.rung(1.0)[0], 0)
        self.assertEqual(self.policy.rung(0.4)[0], 1)
        self.assertEqual(self.policy.rung(0.2)[0], 2)
        self.assertIsNone(self.policy.rung(0.1)[0])

    def test_flipped_inclusivity_moves_each_boundary(self):
        policy = self.use([('floor = 0.50\nallowed = 3\nfloor_inclusive = false',
                            'floor = 0.50\nallowed = 3\nfloor_inclusive = true'),
                           ('floor = 0.25\nallowed = 2\nfloor_inclusive = true',
                            'floor = 0.25\nallowed = 2\nfloor_inclusive = false'),
                           ('floor = 0.10\nallowed = 1\nfloor_inclusive = false',
                            'floor = 0.10\nallowed = 1\nfloor_inclusive = true')])
        for headroom, expected in [(0.5, 3), (math.nextafter(0.5, -1.0), 2), (0.25, 1),
                                   (math.nextafter(0.25, 2.0), 2), (0.1, 1),
                                   (math.nextafter(0.1, -1.0), 0)]:
            with self.subTest(headroom=headroom):
                self.assertEqual(policy.rung(headroom)[1], expected)

    def test_ladder_values_come_from_the_config(self):
        policy = self.use([('floor = 0.50\nallowed = 3', 'floor = 0.75\nallowed = 5')])
        self.assertEqual(policy.rung(0.8)[1], 5)
        self.assertEqual(policy.rung(0.75)[1], 2)
        self.assertEqual(policy.rung(0.5)[1], 2)

    def test_pool_places_exact_binary_headrooms_on_the_boundaries(self):
        now = now_ms()
        for utilization, expected, top in [(0.0, 3, True), (0.25, 3, True), (0.5, 2, False),
                                           (0.75, 2, False), (0.875, 1, False), (0.9375, 0, False)]:
            with self.subTest(utilization=utilization):
                self.pool([account(five=utilization)])
                allowed, headroom, detail, is_top = EH.pool_allowed('claude', now, self.policy)
                self.assertEqual((allowed, is_top), (expected, top))
        self.pool([account(five=0.9)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[0], 0)
        self.pool([account(five=1.0)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[0], 0)

    def test_pool_boundary_follows_flipped_inclusivity(self):
        self.use([('floor = 0.50\nallowed = 3\nfloor_inclusive = false',
                   'floor = 0.50\nallowed = 3\nfloor_inclusive = true')])
        self.pool([account(five=0.5)])
        allowed, _, _, top = EH.pool_allowed('claude', now_ms(), self.policy)
        self.assertEqual((allowed, top), (3, True))

    def test_best_account_wins_and_weekly_pace_penalty_applies(self):
        now = now_ms()
        self.pool([account(ident='aaaa0001', five=0.9), account(ident='bbbb0002', five=0.2)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[1], 0.8)
        self.pool([account(seven=0.5, seven_elapsed=0.25)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[1], 0.35)
        self.pool([account(seven=0.5, seven_elapsed=0.75)])
        self.assertEqual(EH.pool_allowed('claude', now, self.policy)[1], 0.5)

    def test_pace_penalty_comes_from_the_config(self):
        self.use([('pace_penalty = 0.15', 'pace_penalty = 0.05')])
        self.pool([account(seven=0.5, seven_elapsed=0.25)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[1], 0.45)

    def test_stale_seconds_come_from_the_config(self):
        self.pool([account(five=0.1, age_ms=1000 * 1000)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], 3)
        self.pool([account(five=0.1, age_ms=1900 * 1000)])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], 0)
        self.use([('stale_seconds = 1800', 'stale_seconds = 3600')])
        self.assertEqual(EH.pool_allowed('claude', now_ms(), self.policy)[0], 3)
        self.use([('stale_seconds = 1800', 'stale_seconds = 600')])
        self.pool([account(five=0.1, age_ms=1000 * 1000)])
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
        self.pool([], threads=self.fleet(own=1, others=5))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling 6 reached', d['reason'])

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
        self.assertEqual(policy.top_rung_for('Prio | coordinator'), 4)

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
        self.top_pool(self.fleet(others=6))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling 6 reached', d['reason'])
        self.top_pool(self.fleet(others=5))
        self.assertTrue(self.decide()['spawn'])
        self.use([('host_ceiling = 6', 'host_ceiling = 3')])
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
        self.assertEqual(self.decide()['allowed'], 4)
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
        self.assertEqual(policy.top_rung_for('Shop | coordinator'), 6)
        self.assertEqual(policy.top_rung_for('Prio | coordinator'), 4)
        self.top_pool(self.fleet(title='Shop | coordinator'))
        self.assertEqual(self.decide()['allowed'], 6)

    def test_top_rung_and_overrides_come_from_the_config(self):
        self.prio([('top_rung = 4', 'top_rung = 5'), ('"Shop |" = 6', '"Shop |" = 7')])
        self.top_pool(self.fleet(title='Prio | coordinator'))
        self.assertEqual(self.decide()['allowed'], 5)
        self.top_pool(self.fleet(title='Shop | coordinator'))
        self.assertEqual(self.decide()['allowed'], 7)

    def test_priority_host_ceiling_is_higher_and_comes_from_the_config(self):
        self.prio()
        self.top_pool(self.fleet(title='Prio | coordinator', others=6))
        self.assertTrue(self.decide()['spawn'])
        self.top_pool(self.fleet(title='Prio | coordinator', others=14))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling 14 reached', d['reason'])
        self.prio([('host_ceiling = 14', 'host_ceiling = 8')])
        self.top_pool(self.fleet(title='Prio | coordinator', others=8))
        self.assertIn('host ceiling 8 reached', self.decide()['reason'])
        self.top_pool(self.fleet(title='Plain coordinator', others=6))
        self.assertIn('host ceiling 6 reached', self.decide()['reason'])

    def test_cpu_pressure_above_the_limit_refuses_a_priority_spawn(self):
        self.prio()
        self.top_pool(self.fleet(title='Prio | coordinator'))
        for value, expected in [('50.00', True), ('50.01', False), ('0.00', True), ('99.00', False)]:
            with self.subTest(pressure=value):
                self.set_pressure(value)
                d = self.decide()
                self.assertEqual(d['spawn'], expected)
                self.assertEqual('cpu pressure' in d['reason'], not expected)

    def test_cpu_pressure_limit_comes_from_the_config(self):
        self.prio([('cpu_pressure_max = 50.0', 'cpu_pressure_max = 10.0')])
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

    BOOST = ('[executors.priority]\n', '[executors.codex_boost]\nenabled = true\nper_coordinator_cap = 4\n'
             'host_ceiling = 16\npriority_host_ceiling = 22\n\n[executors.priority]\n')

    def codex_top(self, threads):
        self.pool([account(provider='codex', five=0.1)], threads=threads)

    def boost(self, extra=()):
        return self.prio([self.BOOST] + list(extra))

    def test_codex_boost_raises_cap_and_ceiling_for_codex_picks_only(self):
        self.boost()
        self.codex_top(self.fleet(title='Plain coordinator', own=3, others=10))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (4, True))
        self.assertIn('codex boost', d['reason'])
        self.codex_top(self.fleet(title='Plain coordinator', own=4))
        self.assertFalse(self.decide('codex')['spawn'])
        self.codex_top(self.fleet(title='Plain coordinator', own=2, others=14))
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling 16 reached', d['reason'])

    def test_codex_boost_leaves_claude_limits_unchanged(self):
        self.boost()
        self.top_pool(self.fleet(title='Plain coordinator', own=2))
        d = self.decide('claude')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))
        self.top_pool(self.fleet(title='Plain coordinator', own=0, others=6))
        self.assertIn('host ceiling 6 reached', self.decide('claude')['reason'])

    OVERRIDE = [('priority_host_ceiling = 22\n',
                 'priority_host_ceiling = 22\n\n[executors.codex_boost.cap_overrides]\n"sample |" = 10\n')]

    def test_codex_boost_cap_override_applies_to_one_coordinator_only(self):
        self.boost(self.OVERRIDE)
        self.codex_top(self.fleet(title='sample | coordinator', own=9, others=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (10, True))
        self.codex_top(self.fleet(title='sample | coordinator', own=10))
        self.assertFalse(self.decide('codex')['spawn'])
        self.codex_top(self.fleet(title='Plain coordinator', own=4))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (4, False))

    def test_codex_boost_cap_override_keeps_the_other_limits(self):
        self.boost(self.OVERRIDE)
        self.codex_top(self.fleet(title='sample | coordinator', own=3, others=13))
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling 16 reached', d['reason'])
        self.codex_top(self.fleet(title='sample | coordinator', own=2))
        self.set_pressure('50.01')
        self.assertIn('cpu pressure', self.decide('codex')['reason'])
        self.set_pressure('1.00')
        self.top_pool(self.fleet(title='sample | coordinator', own=2))
        self.assertEqual((self.decide('claude')['allowed'], self.decide('claude')['spawn']), (2, False))
        self.pool([account(provider='codex', five=0.6)], threads=self.fleet(title='sample | coordinator', own=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))

    def test_codex_boost_cap_override_outside_the_boost_limits_is_refused(self):
        for bad in ('3', '17'):
            with self.assertRaises(ValueError):
                self.boost([('priority_host_ceiling = 22\n',
                             'priority_host_ceiling = 22\n\n[executors.codex_boost.cap_overrides]\n"sample |" = %s\n' % bad)])

    def test_codex_boost_cap_override_empty_prefix_is_refused(self):
        with self.assertRaises(ValueError):
            self.boost([('priority_host_ceiling = 22\n',
                         'priority_host_ceiling = 22\n\n[executors.codex_boost.cap_overrides]\n"" = 10\n')])

    def test_codex_boost_cap_override_root_key_is_not_a_path(self):
        self.boost([('priority_host_ceiling = 22\n',
                     'priority_host_ceiling = 22\n\n[executors.codex_boost.cap_overrides]\n"root" = 10\n')])
        self.codex_top(self.fleet(title='root coordinator', own=9))
        self.assertEqual(self.decide('codex')['allowed'], 10)

    def test_codex_boost_cap_override_most_specific_prefix_wins(self):
        for body in ('"sample |" = 5\n"sample | coordinator" = 10\n',
                     '"sample | coordinator" = 10\n"sample |" = 5\n'):
            self.boost([('priority_host_ceiling = 22\n',
                         'priority_host_ceiling = 22\n\n[executors.codex_boost.cap_overrides]\n' + body)])
            self.codex_top(self.fleet(title='sample | coordinator', own=9))
            self.assertEqual(self.decide('codex')['allowed'], 10)
            self.codex_top(self.fleet(title='sample | other', own=4))
            self.assertEqual(self.decide('codex')['allowed'], 5)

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
        self.set_pressure('50.01')
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('cpu pressure', d['reason'])
        self.set_pressure('50.00')
        self.assertTrue(self.decide('codex')['spawn'])
        self.pressure.unlink()
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('not applied', d['reason'])
        self.set_pressure('1.00')

    def test_codex_boost_priority_ceiling_and_top_rung(self):
        self.boost()
        self.codex_top(self.fleet(title='Prio | coordinator', own=3, others=18))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (4, True))
        self.codex_top(self.fleet(title='Prio | coordinator', own=1, others=21))
        self.assertIn('host ceiling 22 reached', self.decide('codex')['reason'])
        self.codex_top(self.fleet(title='Prio | coordinator', own=1, others=14))
        self.assertTrue(self.decide('claude')['spawn'] is False)

    def test_codex_boost_needs_the_pool_strictly_above_the_floor(self):
        self.boost()
        self.pool([account(provider='codex', five=0.5)], threads=self.fleet(title='Plain coordinator', own=2))
        d = self.decide('codex')
        self.assertEqual((d['allowed'], d['spawn']), (2, False))
        self.assertNotIn('codex boost', d['reason'])

    def test_codex_boost_keeps_the_claude_priority_ceiling(self):
        self.boost()
        self.top_pool(self.fleet(title='Prio | coordinator', own=1, others=13))
        self.assertIn('host ceiling 14 reached', self.decide('claude')['reason'])

    def test_codex_boost_priority_refuses_under_cpu_pressure(self):
        self.boost()
        self.codex_top(self.fleet(title='Prio | coordinator', own=1))
        self.set_pressure('50.01')
        d = self.decide('codex')
        self.assertFalse(d['spawn'])
        self.assertIn('cpu pressure', d['reason'])
        self.set_pressure('1.00')

    def test_a_boost_host_ceiling_below_the_ordinary_limits_is_refused(self):
        with self.assertRaises(ValueError):
            self.boost([('host_ceiling = 16', 'host_ceiling = 5')])
        with self.assertRaises(ValueError):
            self.boost([('priority_host_ceiling = 22', 'priority_host_ceiling = 15')])

    def test_a_boost_below_the_ordinary_limits_is_refused(self):
        with self.assertRaises(ValueError):
            self.boost([('per_coordinator_cap = 4', 'per_coordinator_cap = 1')])

    def reserved(self):
        return 'Pack | coordinator'

    def test_reservation_exempts_only_the_first_executor_from_the_host_ceiling(self):
        self.top_pool(self.fleet(title=self.reserved(), others=6))
        d = self.decide()
        self.assertTrue(d['spawn'])
        self.assertIn('pack slot exempt from host ceiling', d['reason'])
        self.top_pool(self.fleet(title=self.reserved(), own=1, others=6))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertIn('host ceiling 6 reached', d['reason'])

    def test_reservation_applies_only_to_its_prefix(self):
        self.top_pool(self.fleet(title='Plain coordinator', others=6))
        d = self.decide()
        self.assertFalse(d['spawn'])
        self.assertNotIn('exempt', d['reason'])
        self.assertIsNone(self.policy.reservation('Packaging coordinator'))
        self.assertEqual(self.policy.reservation('Pack | coordinator'), 'Pack |')

    def test_reservation_leaves_the_cap_and_the_ladder_unchanged(self):
        self.pool([account(five=0.95)], threads=self.fleet(title=self.reserved(), others=6))
        self.assertFalse(self.decide()['spawn'])
        self.top_pool(self.fleet(title=self.reserved(), own=2))
        self.assertFalse(self.decide()['spawn'])

    def test_reservations_come_from_the_config(self):
        self.use([('title_prefix = "Pack |"', 'title_prefix = "Core |"')])
        self.top_pool(self.fleet(title='Core | coordinator', others=6))
        d = self.decide()
        self.assertTrue(d['spawn'])
        self.assertIn('core slot exempt', d['reason'])
        self.top_pool(self.fleet(title='Pack | coordinator', others=6))
        self.assertFalse(self.decide()['spawn'])

    def test_exempt_executors_extends_the_exemption_to_a_second_executor(self):
        self.use([('first_executor_exempt_from_host_ceiling = true\n',
                   'first_executor_exempt_from_host_ceiling = true\nexempt_executors = 2\n')])
        self.top_pool(self.fleet(title=self.reserved(), own=1, others=6))
        d = self.decide()
        self.assertTrue(d['spawn'])
        self.assertIn('pack slot exempt from host ceiling', d['reason'])
        self.top_pool(self.fleet(title=self.reserved(), own=2, others=6))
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


class ReservedAccountTests(ToolCase):
    MONDAY_NOON_PACIFIC = 1796673600000

    def usable(self, ident):
        return EH.usability(account(ident=ident, five=0.2), self.MONDAY_NOON_PACIFIC, self.policy)

    def test_reserved_prefix_is_empty_by_default(self):
        with patch.dict(os.environ, {'EXECUTOR_HEADROOM_WEEKLY_RULES': 'on'}):
            os.environ.pop('EXECUTOR_HEADROOM_RESERVED_ACCOUNTS', None)
            self.assertEqual(EH.reserved_accounts(), ())
            self.assertIsNone(self.usable('zz11aa22-0000'))

    def test_reserved_prefix_blocks_only_matching_accounts_on_reserved_days(self):
        env = {'EXECUTOR_HEADROOM_WEEKLY_RULES': 'on', 'EXECUTOR_HEADROOM_RESERVED_ACCOUNTS': ' zz11aa22 , ,qq33'}
        with patch.dict(os.environ, env):
            self.assertEqual(EH.reserved_accounts(), ('zz11aa22', 'qq33'))
            self.assertEqual(self.usable('zz11aa22-0000'), 'reserved-mon-wed')
            self.assertEqual(self.usable('qq33-0000'), 'reserved-mon-wed')
            self.assertIsNone(self.usable('other-0000'))
            thursday = self.MONDAY_NOON_PACIFIC + 3 * 86400000
            acct = dict(account(ident='zz11aa22-0000', five=0.2), observedAt=thursday - 60000)
            self.assertIsNone(EH.usability(acct, thursday, self.policy))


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
        self.both(0.2, 0.75)
        r = self.pick()
        self.assertEqual(r['provider'], 'claude')
        self.assertIn('below 30%', r['reason'])

    def test_switch_boundary_and_config(self):
        self.both(0.2, 0.7)
        self.assertEqual(self.pick()['provider'], 'codex')
        self.both(0.2, 0.701)
        self.assertEqual(self.pick()['provider'], 'claude')
        self.use([('low_headroom_switch = 0.30', 'low_headroom_switch = 0.50')])
        self.both(0.2, 0.6)
        r = self.pick()
        self.assertEqual(r['provider'], 'claude')
        self.assertIn('below 50%', r['reason'])

    def test_none_when_codex_is_low_and_claude_refuses(self):
        self.both(0.95, 0.75)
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
        self.config.write_text(self.instance_text([('host_ceiling = 6', 'host_ceiling = 0')]))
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
