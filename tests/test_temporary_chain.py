"""Temporary routing chains and fast mode through the CLI and quota guard, with no live account reads."""
import contextlib
import copy
from datetime import datetime
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import hermetic  # noqa: F401

sys.path.insert(0, str(ROOT / 'scripts'))
import quota
import quota_guard
import route

UNTIL = '2026-12-10T09:10:00Z'
DEADLINE = datetime.fromisoformat('2026-12-10T09:10:00+00:00').timestamp()
BEFORE = DEADLINE - 3600
ROLE_KEYS = ('primary', 'alternate', 'alternate2', 'alternate3')
CHAINS = {
    'feature': ('sol', 'neon_high', 'opus_high', 'agy_opus_high'),
    'bugfix': ('sol', 'opus_high', 'agy_opus_high', 'neon_high'),
    'review': ('sol_high', 'opus_high', 'agy_opus_high', 'neon_high'),
    'complex': ('sol_high', 'opus_high', 'agy_opus_high', 'neon_high'),
}
REASON = 'Temporary pool priority before weekly reset; falls back along the base chain when short'


def build_base_config():
    cfg = hermetic.read_routes()
    cfg['models']['gemini']['enabled'] = False
    cfg['tasks']['feature'].update(
        primary='neon_high', alternate='opus_high', alternate2='agy_opus_high', alternate3='sol',
        trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['bugfix'].update(
        primary='opus_high', alternate='agy_opus_high', alternate2='neon_high', alternate3='sol',
        alternate_mode='fallback_only', trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['review'].update(
        primary='opus_high', alternate='agy_opus_high', alternate2='neon_high', alternate3='sol_high',
        alternate_mode='fallback_only', trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['complex'].update(
        primary='opus_high', alternate='agy_opus_high', alternate2='neon_high', alternate3='astra',
        alternate_mode='fallback_only', escalation='fable_high', trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['browser_flow'].update(primary='neon_high', alternate='opus_xhigh')
    policy = cfg['quota_policy']
    policy['codex_session_log']['enabled'] = False
    policy['usage_refresh']['enabled'] = False
    policy['restore_reminder']['enabled'] = False
    return cfg


class RoutingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = build_base_config()
        self.now = BEFORE
        self.codex = (10, 10)

    def quota_runner(self, argv, **kwargs):
        self.assertIn(argv, (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD))

        def window(used, minutes, reset_in):
            return dict(usedPercent=used, windowMinutes=minutes, resetsAt=(self.now + reset_in) * 1000)

        def pool(session, weekly):
            return dict(status='ok', updatedAt=self.now * 1000,
                        session=window(session, 300, 7200), weekly=window(weekly, 10080, 3 * 86400))

        claude = pool(10, 10)
        claude['fableWeekly'] = window(10, 10080, 3 * 86400)
        buckets = [dict(group=group, **win)
                   for group in (quota.AGY_DEFAULT_GROUP, quota.AGY_CLAUDE_GROUP)
                   for win in (window(1, 300, 7200), window(1, 10080, 3 * 86400))]
        limits = dict(claude=claude, codex=pool(*self.codex),
                      antigravity=dict(status='ok', updatedAt=self.now * 1000, buckets=buckets))
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(result=dict(rateLimits=limits))), '')

    def cli(self, argv, config=None):
        (self.root / 'routes.json').write_text(json.dumps(self.config if config is None else config))
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(route, 'ROOT', self.root),
              patch.object(sys, 'argv', ['route.py'] + argv),
              patch.object(quota.time, 'time', lambda: self.now),
              patch.object(route.time, 'time', lambda: self.now),
              patch.object(quota.subprocess, 'run', self.quota_runner),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                status = route.main()
            except SystemExit as exc:
                status = exc.code
        return subprocess.CompletedProcess(argv, status, out.getvalue(), err.getvalue())

    def plan(self, kind='bugfix', complexity='normal', *flags, config=None):
        argv = ['plan', '--kind', kind, '--complexity', complexity] + list(flags)
        if '--quota-guard-takeover' not in flags:
            argv += ['--preview']
        proc = self.cli(argv, config)
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        plan = json.loads(proc.stdout)
        self.assertTrue(plan['launchable'])
        return plan


class TemporaryChain(RoutingTest):
    def setUp(self):
        super().setUp()
        for kind, chain in CHAINS.items():
            self.config['tasks'][kind]['temporary_chain'] = dict(
                zip(ROLE_KEYS, chain), until=UNTIL, reason=REASON, alternate_mode='fallback_only')

    def test_bugfix_picks_sol(self):
        plan = self.plan()['plan']
        self.assertEqual(plan['profile'], 'sol')
        self.assertEqual(plan['temporary_chain'], dict(active=True, until=UNTIL, reason=REASON))
        self.assertTrue(plan['selection_reason'].startswith('临时链生效至 ' + UNTIL + '（UTC）'))

    def test_bugfix_falls_back_to_opus_with_insufficient_codex(self):
        self.codex = (99, 99)
        result = self.plan()
        self.assertEqual(result['plan']['profile'], 'opus_high')
        self.assertEqual(result['quota']['candidates'][0]['status'], 'insufficient')

    def test_complex_hard_picks_sol_high_xhigh(self):
        result = self.plan('complex', 'hard')
        self.assertEqual(result['plan']['profile'], 'sol_high')
        self.assertEqual(result['plan']['effort'], 'xhigh')
        self.assertEqual(result['argv_prefix'][-2:], ['--effort', 'xhigh'])
        self.assertEqual(self.plan('complex', 'hard', '--profile', 'fable_high')['plan']['profile'],
                         'fable_high')

    def test_feature_picks_sol_without_scoring_against_neon(self):
        result = self.plan('feature')
        self.assertEqual(result['plan']['profile'], 'sol')
        self.assertIn('不与备选比较', result['plan']['selection_reason'])
        candidates = result['quota']['candidates']
        self.assertEqual(tuple(c['profile'] for c in candidates), CHAINS['feature'])
        self.assertTrue(all(c['score'] is None for c in candidates))

    def test_expired_plans_equal_base_plans_apart_from_notice(self):
        self.now = DEADLINE + 1
        base = copy.deepcopy(self.config)
        for kind in CHAINS:
            del base['tasks'][kind]['temporary_chain']
        for kind in CHAINS:
            with self.subTest(kind=kind):
                level = 'hard' if kind == 'complex' else 'normal'
                result = self.plan(kind, level)
                notice = result['plan'].pop('temporary_chain')
                self.assertFalse(notice['active'])
                self.assertEqual(notice['until'], UNTIL)
                self.assertIn('临时链已过期', notice['message'])
                self.assertEqual(result, self.plan(kind, level, config=base))

    def test_at_deadline_the_chain_is_expired(self):
        self.now = DEADLINE
        plan = self.plan()['plan']
        self.assertEqual(plan['profile'], 'opus_high')
        self.assertFalse(plan['temporary_chain']['active'])

    def test_unconfigured_task_is_unchanged(self):
        base = copy.deepcopy(self.config)
        for kind in CHAINS:
            del base['tasks'][kind]['temporary_chain']
        result = self.plan('architecture')
        self.assertNotIn('temporary_chain', result['plan'])
        self.assertEqual(result, self.plan('architecture', config=base))

    def test_explicit_base_profile_is_still_allowed_after_removal_from_overlay(self):
        self.config['tasks']['bugfix']['temporary_chain']['alternate'] = None
        automatic = self.plan()['quota']['candidates']
        self.assertNotIn('opus_high', [candidate['profile'] for candidate in automatic])
        explicit = self.plan('bugfix', 'normal', '--profile', 'opus_high')
        self.assertEqual(explicit['plan']['profile'], 'opus_high')
        self.assertEqual(explicit['quota']['candidates'][0]['role'], 'primary')

    def test_omitted_keys_inherit_and_null_removes_role(self):
        self.config['tasks']['bugfix']['temporary_chain'] = dict(
            until='2026-12-10T10:10:00+01:00', primary=None, alternate3=None)
        result = self.plan()
        self.assertEqual(result['plan']['profile'], 'agy_opus_high')
        candidates = result['quota']['candidates']
        self.assertEqual([(c['role'], c['profile']) for c in candidates],
                         [('alternate', 'agy_opus_high'), ('alternate2', 'neon_high')])
        self.assertIn(UNTIL + '（UTC）', result['plan']['selection_reason'])

    def test_removing_primary_preserves_alternate_capability_check(self):
        rule = self.config['tasks']['bugfix']
        rule['alternate_capability_confirmed'] = False
        rule['temporary_chain'] = dict(until=UNTIL, primary=None)
        result = self.plan()
        self.assertEqual(result['plan']['profile'], 'neon_high')
        self.assertFalse(result['quota']['candidates'][0]['auto_selectable'])

    def test_removing_all_automatic_roles_blocks_automatic_selection(self):
        self.config['tasks']['bugfix']['temporary_chain'] = dict.fromkeys(ROLE_KEYS) | dict(until=UNTIL)
        proc = self.cli(['plan', '--kind', 'bugfix', '--preview'])
        self.assertEqual(proc.returncode, 2)
        result = json.loads(proc.stdout)
        self.assertFalse(result['launchable'])
        self.assertEqual(result['plan']['blocked_code'], 'no_candidate')
        self.assertIsNone(result['argv_prefix'])
        self.assertEqual(self.plan('bugfix', 'normal', '--profile', 'opus_high')['plan']['profile'], 'opus_high')

    def test_configuration_errors(self):
        for overlay, field in (
            ([], 'temporary_chain'),
            ({}, 'until'),
            ({'until': '2026-12-10'}, 'until'),
            ({'until': '2026-12-10T09:10:00'}, 'until'),
            ({'until': 1}, 'until'),
            ({'until': UNTIL, 'unrecognized': True}, 'unrecognized'),
            ({'until': UNTIL, 'alternate_mode': 'random'}, 'alternate_mode'),
            ({'until': UNTIL, 'primary': 'nonexistent'}, 'primary'),
            ({'until': UNTIL, 'primary': 'gemini'}, 'primary'),
            ({'until': UNTIL, 'primary': 'agy_opus_high'}, '重复'),
            ({'until': UNTIL, 'primary': 'neon_xhigh'}, 'trial_profiles'),
        ):
            with self.subTest(overlay=overlay):
                self.config['tasks']['bugfix']['temporary_chain'] = overlay
                proc = self.cli(['plan', '--kind', 'bugfix', '--preview'])
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertIn(field, proc.stderr)

    def test_trial_deduplication_uses_effective_chain(self):
        self.config['tasks']['bugfix']['temporary_chain']['alternate2'] = None
        self.config['tasks']['bugfix']['trial_profiles'].append('agy_opus_high')
        result = self.plan('bugfix', 'normal', '--profile', 'agy_opus_high')
        self.assertEqual(result['plan']['profile'], 'agy_opus_high')
        self.assertEqual(result['plan']['role'], 'trial')

    def test_guard_uses_effective_order_and_excludes_all_codex_profiles(self):
        self.codex = (100, 100)
        meta = dict(dispatch_id='ctx_test', agent='codex', profile='sol',
                    kind='bugfix', complexity='normal')
        self.config['tasks']['bugfix'].update(primary='neon_high', alternate='agy_opus_high',
                                             alternate2='opus_high')
        self.config['tasks']['bugfix']['temporary_chain'].update(
            alternate='sol_high', alternate2='opus_high', alternate3='neon_high')
        called = []

        def run(argv, **kwargs):
            self.assertEqual(Path(argv[1]), ROOT / 'scripts' / 'route.py')
            called.append(argv[argv.index('--profile') + 1])
            return self.cli(argv[2:])

        guard = quota_guard.Backend(self.config, meta, runner=run)
        guard.clock = lambda: self.now
        with (patch.object(quota_guard, 'load_meta', return_value=meta),
              patch.object(quota_guard, 'active_guards',
                           return_value=[dict(dispatch_id='ctx_test', pid=quota_guard.os.getppid())])):
            self.assertEqual(guard.plan(), 'opus_high')
            self.assertTrue(guard.recheck('opus_high'))
            self.assertFalse(guard.recheck('sol_high'))
            self.assertIn('其他账户池', guard.plan_detail)
        self.assertEqual(called, ['opus_high', 'opus_high', 'sol_high'])


class FastMode(RoutingTest):
    def setUp(self):
        super().setUp()
        self.config['tasks']['bugfix'].pop('temporary_chain', None)
        self.fast = self.config['quota_policy']['fast_mode']
        self.fast['enabled'] = True

    def test_disabled_fast_mode_never_applies_even_with_always_mode(self):
        cfg = copy.deepcopy(self.config)
        cfg['quota_policy']['fast_mode'].update(enabled=False, mode='always')
        result = self.plan('bugfix', 'normal', '--profile', 'sol', config=cfg)
        self.assertEqual(result['plan']['agent'], 'codex')
        self.assertEqual(result['plan']['fast_mode'],
                         dict(apply=False, reason='fast_mode 未启用'))

    def test_always_mode_applies_when_pace_is_low_and_doubled_budget_does_not_fit(self):
        self.fast['mode'] = 'always'
        self.codex = (10, 93)
        result = self.plan('bugfix', 'normal', '--profile', 'sol', '--budget-weekly', '5')
        weekly = result['quota']['candidates'][0]['windows']['weekly']
        self.assertLess(weekly['pace_ratio'], self.fast['min_weekly_pace_ratio'])
        self.assertLess(weekly['available_pp'], weekly['budget_pp'] * self.fast['usage_multiplier'])
        self.assertEqual(result['plan']['fast_mode'],
                         dict(apply=True, reason='用户设定 Codex 默认开快速模式'))

    def test_always_mode_does_not_apply_to_claude_or_remote_codex(self):
        self.fast['mode'] = 'always'
        local = self.plan('bugfix', 'normal', '--profile', 'opus_high')
        self.assertFalse(local['plan']['fast_mode']['apply'])
        self.config['remote_hosts']['remote-host']['agents'] = ['codex']
        remote = self.plan('bugfix', 'normal', '--profile', 'sol', '--on', 'remote-host',
                           '--worktree', 'name:test')
        self.assertFalse(remote['plan']['fast_mode']['apply'])

    def test_always_mode_does_not_make_insufficient_codex_launchable(self):
        self.fast['mode'] = 'always'
        self.codex = (100, 100)
        proc = self.cli(['plan', '--kind', 'bugfix', '--profile', 'sol', '--preview'])
        self.assertEqual(proc.returncode, 2)
        result = json.loads(proc.stdout)
        self.assertFalse(result['launchable'])
        self.assertFalse(result['plan']['fast_mode']['apply'])

    def test_conditional_and_omitted_mode_retain_old_behavior(self):
        for usage, applies in (((10, 10), True), ((10, 93), False)):
            with self.subTest(usage=usage):
                self.codex = usage
                self.fast.pop('mode', None)
                flags = ('--profile', 'sol', '--budget-weekly', '5')
                default = self.plan('bugfix', 'normal', *flags)
                self.fast['mode'] = 'conditional'
                conditional = self.plan('bugfix', 'normal', *flags)
                self.assertEqual(default, conditional)
                self.assertEqual(conditional['plan']['fast_mode']['apply'], applies)

    def test_invalid_mode_is_a_configuration_error(self):
        self.fast['mode'] = 'sometimes'
        with self.assertRaisesRegex(quota.PolicyError, 'fast_mode.mode'):
            quota.validate_policy(self.config['quota_policy'])
        proc = self.cli(['plan', '--kind', 'bugfix', '--preview'])
        self.assertEqual(proc.returncode, 2)
        self.assertIn('fast_mode.mode', proc.stdout)


if __name__ == '__main__':
    unittest.main()
