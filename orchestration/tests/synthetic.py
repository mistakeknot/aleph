"""Synthetic operator values shared by the orchestration tests.

Every value here is invented for the tests and mirrors no deployment. tests/fixtures/alex-full.toml carries
the executor values below; SyntheticFixtureTests checks that the two agree, so a test that reads a value
from this module and a fixture edit that names the same value cannot drift apart."""
import json

PER_COORDINATOR_CAP = 2
HOST_CEILING = 7
LOW_HEADROOM_SWITCH = 0.25
PACE_PENALTY = 0.1875
STALE_SECONDS = 1500
LADDER = ((0.625, 4, False), (0.375, 2, True), (0.125, 1, False))
RESERVE = LADDER[-1][0]
PRIORITY_TOP_RUNG = 5
PRIORITY_HOST_CEILING = 13
CPU_PRESSURE_MAX = 40.0
TOP_RUNG_OVERRIDE = ('Shop |', 8)
HUB_DIR = '~/tracker'

BOOST_CAP = 5
BOOST_HOST_CEILING = 18
BOOST_PRIORITY_HOST_CEILING = 26
BOOST_CAP_OVERRIDE = 10

WEEKLY_RULES = {
    'timezone': 'Asia/Tokyo',
    'reserved_accounts': ['zz11aa22', 'qq33'],
    'reserved_weekdays': [4, 5],
    'keep_share': 0.25,
    'keep_until_weekday': 1,
    'keep_until_hour': 9,
}
RESERVED_DAY_NOON = (2027, 1, 8, 12)
KEEP_DEADLINE_TEXT = 'Tuesday 09:00 Asia/Tokyo'

WIP_CAP = 2
WIP_ACTOR_PREFIXES = ['crew', 'deck']
WIP_TRIAL_DAYS = 3
FOLD_DAY = (2027, 10, 31)
GAP_DAY = (2027, 3, 28)

NEON_ROUTE_ID = 'synthetic-neon-route'


def rung_text(index, inclusive=None):
    """The fixture text of one ladder rung, with its inclusivity replaced when `inclusive` is given."""
    floor, allowed, default = LADDER[index]
    flag = default if inclusive is None else inclusive
    return 'floor = %r\nallowed = %d\nfloor_inclusive = %s' % (floor, allowed, 'true' if flag else 'false')


def toml_table(name, values):
    """A TOML table of strings, numbers and lists of them, for a config edit."""
    body = ''.join('%s = %s\n' % (key, json.dumps(value)) for key, value in values.items())
    return '[%s]\n%s' % (name, body)
