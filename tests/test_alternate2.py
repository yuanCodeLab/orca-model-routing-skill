"""Hermetic tests for the alternate2 fallback tier, validation, remote --on, trial-report, and guard handoff."""
import hermetic  # noqa: F401  (isolate Orca state before importing route/quota)
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_session_headroom import NOW, pool, session, weekly

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import quota  # noqa: E402
import quota_guard as qg  # noqa: E402
import route  # noqa: E402


def build_alt2_config():
    cfg = hermetic.read_routes()
    alt2_chains = {
        'feature': dict(primary='neon_high', alternate='opus_high', alternate2='sol',
                        trial_profiles=['neon_xhigh', 'carbon_high']),
        'bugfix': dict(primary='opus_high', alternate='neon_high', alternate2='sol',
                       trial_profiles=['neon_xhigh', 'carbon_high']),
        'review': dict(primary='opus_high', alternate='neon_high', alternate2='sol_high',
                       trial_profiles=['neon_xhigh', 'carbon_high']),
        'complex': dict(primary='opus_high', alternate='neon_xhigh', alternate2='sol_high',
                        trial_profiles=['neon_high', 'carbon_high']),
        'bounded': dict(primary='terra_medium', alternate='hydrogen_high', alternate2='haiku_high',
                        trial_profiles=['hydrogen_medium']),
        'mechanical': dict(primary='terra_low', alternate='hydrogen_medium', alternate2='haiku_high',
                           trial_profiles=['hydrogen_high']),
    }
    for kind, chain in alt2_chains.items():
        cfg['tasks'][kind].pop('alternate3', None)
        cfg['tasks'][kind].pop('alternate_mode', None)
        cfg['tasks'][kind].update(chain)
    return cfg


CONFIG = build_alt2_config()


def gemini_pool(session_avail=90, weekly_used=10, age=0):
    return dict(
        status='ok',
        updatedAt=(NOW - age) * 1000,
        buckets=[
            dict(session(session_avail), group='Gemini Models'),
            dict(weekly(weekly_used), group='Gemini Models'),
        ],
    )


def claude_pool(session_avail=90, weekly_used=10, age=0, fable_used=10):
    entry = pool(session(session_avail), weekly(weekly_used))
    entry['updatedAt'] = (NOW - age) * 1000
    entry['fableWeekly'] = weekly(fable_used)
    return entry


def codex_pool(session_avail=90, weekly_used=10, age=0):
    entry = pool(session(session_avail), weekly(weekly_used))
    entry['updatedAt'] = (NOW - age) * 1000
    return entry


class Alternate2Harness:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = copy.deepcopy(CONFIG)
        self.config['quota_policy']['codex_session_log']['enabled'] = False
        self.limits = {
            'codex': codex_pool(90, 10),
            'claude': claude_pool(90, 10),
            'antigravity': gemini_pool(90, 10),
        }

    def runner(self, argv, **kwargs):
        self.assertIn(argv, (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD))
        payload = {'result': {'rateLimits': self.limits,
                              'claude': {'activeAccountId': 'acct-claude'},
                              'codex': {'activeAccountId': 'acct-codex'}}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), '')

    def invoke(self, argv, *, preview=True):
        (self.root / 'routes.json').write_text(json.dumps(self.config))
        out, err = io.StringIO(), io.StringIO()
        full_argv = ['route.py', *argv] + (['--preview'] if preview else [])
        with (patch.object(route, 'ROOT', self.root),
              patch.object(sys, 'argv', full_argv),
              patch.object(quota.time, 'time', return_value=NOW),
              patch.object(route.time, 'time', return_value=NOW),
              patch.object(quota.subprocess, 'run', self.runner),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                code = route.main()
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def plan(self, kind, complexity='normal', *extra, preview=True):
        return self.invoke(['plan', '--kind', kind, '--complexity', complexity, *extra], preview=preview)


class Alternate2Regression(Alternate2Harness, unittest.TestCase):
    def assert_identical_without_alternate2(self, kind, complexity):
        code_with, out_with, err_with = self.plan(kind, complexity)
        saved = self.config
        self.config = copy.deepcopy(saved)
        for rule in self.config['tasks'].values():
            rule.pop('alternate2', None)
            rule.pop('alternate3', None)
        try:
            code_without, out_without, err_without = self.plan(kind, complexity)
        finally:
            self.config = saved
        self.assertEqual((code_with, err_with), (code_without, err_without))
        self.assertEqual(out_with['launchable'], out_without['launchable'])
        self.assertEqual(out_with['blocked_reason'], out_without['blocked_reason'])
        self.assertEqual(out_with['argv_prefix'], out_without['argv_prefix'])
        self.assertEqual(out_with['plan'], out_without['plan'])
        pa_with = [c for c in out_with['quota']['candidates'] if c['role'] in ('primary', 'alternate')]
        self.assertEqual(pa_with, out_without['quota']['candidates'])
        alt2_cands = [c for c in out_with['quota']['candidates'] if c['role'] == 'alternate2']
        if 'alternate2' in saved['tasks'][kind]:
            self.assertEqual(len(alt2_cands), 1)
            self.assertEqual(alt2_cands[0]['profile'], saved['tasks'][kind]['alternate2'])
            self.assertIsNone(alt2_cands[0]['score'])
            self.assertTrue(all('normalized' not in w for w in alt2_cands[0]['windows'].values()))
        else:
            self.assertEqual(alt2_cands, [])
        alt3_cands = [c for c in out_with['quota']['candidates'] if c['role'] == 'alternate3']
        self.assertEqual([c['profile'] for c in alt3_cands], [saved['tasks'][kind]['alternate3']]
                         if 'alternate3' in saved['tasks'][kind] else [])
        self.assertTrue(all(c['score'] is None for c in alt3_cands))

    def test_regression_primary_selectable_matches_without_alternate2(self):
        for kind in self.config['tasks']:
            if self.config['tasks'][kind].get('remote_only'):
                continue
            for complexity in ('normal', 'hard'):
                with self.subTest(kind=kind, complexity=complexity):
                    self.assert_identical_without_alternate2(kind, complexity)

    def test_regression_alternate_selectable_and_score_comparison_matches_without_alternate2(self):
        scenarios = [
            ('claude_overspending', dict(claude=claude_pool(90, 80), antigravity=gemini_pool(90, 10), codex=codex_pool(90, 10))),
            ('antigravity_overspending', dict(claude=claude_pool(90, 10), antigravity=gemini_pool(90, 80), codex=codex_pool(90, 10))),
            ('claude_insufficient', dict(claude=claude_pool(1, 10), antigravity=gemini_pool(90, 10), codex=codex_pool(90, 10))),
            ('antigravity_insufficient', dict(claude=claude_pool(90, 10), antigravity=gemini_pool(1, 10), codex=codex_pool(90, 10))),
            ('codex_headroom_short', dict(claude=claude_pool(90, 10), antigravity=gemini_pool(90, 10), codex=codex_pool(15, 10))),
        ]
        for label, limits in scenarios:
            self.limits = limits
            for kind in ('feature', 'bugfix', 'complex', 'review', 'bounded', 'mechanical'):
                for complexity in ('normal', 'hard'):
                    with self.subTest(scenario=label, kind=kind, complexity=complexity):
                        self.assert_identical_without_alternate2(kind, complexity)


class Alternate2Selection(Alternate2Harness, unittest.TestCase):
    def test_bugfix_cascading_selection(self):
        self.config['quota_policy']['fast_mode'].update(enabled=True, mode='always')
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual(out['plan']['profile'], 'opus_high')
        self.assertEqual([c['role'] for c in out['quota']['candidates']], ['primary', 'alternate', 'alternate2'])

        self.limits['claude'] = claude_pool(1, 10)
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual(out['plan']['profile'], 'neon_high')
        self.assertEqual(out['plan']['agent'], 'antigravity')
        self.assertIsNone(out['plan']['effort'])

        self.limits['antigravity'] = gemini_pool(1, 10)
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 0)
        self.assertTrue(out['launchable'])
        self.assertEqual(out['plan']['profile'], 'sol')
        self.assertEqual(out['plan']['role'], 'alternate2')
        self.assertIn('主选与备选均不可用，使用第二备选 sol', out['plan']['selection_reason'])
        self.assertIn('第二备选', out['plan']['selection_reason'])
        self.assertTrue(out['plan']['fast_mode']['apply'])
        alt2 = next(c for c in out['quota']['candidates'] if c['role'] == 'alternate2')
        self.assertEqual((alt2['profile'], alt2['status'], alt2['score']), ('sol', 'eligible', None))

        self.limits['codex'] = codex_pool(10, 10)
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 2)
        self.assertFalse(out['launchable'])
        self.assertEqual(out['plan']['blocked_code'], 'quota_insufficient')
        for name in ('opus_high', 'neon_high', 'sol'):
            self.assertIn(name, out['blocked_reason'])

    def test_bugfix_primary_unknown_still_blocks_even_when_alt2_is_eligible(self):
        del self.limits['claude']
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 2)
        self.assertFalse(out['launchable'])
        self.assertEqual(out['plan']['blocked_code'], 'quota_unknown')

    def test_bugfix_primary_insufficient_and_alt_unknown_falls_back_to_alt2(self):
        self.limits['claude'] = claude_pool(1, 10)
        del self.limits['antigravity']
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual((out['plan']['profile'], out['plan']['role']), ('sol', 'alternate2'))
        self.assertIn('主选与备选均不可用，使用第二备选 sol', out['plan']['selection_reason'])

    def test_primary_disabled_and_alt_unavailable_falls_back_to_alt2_or_blocks_all_three(self):
        self.config['models']['opus_high']['enabled'] = False
        self.limits['antigravity'] = gemini_pool(1, 10)
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual((out['plan']['profile'], out['plan']['role']), ('sol', 'alternate2'))
        self.assertIn('主选与备选均不可用，使用第二备选 sol', out['plan']['selection_reason'])

        self.limits['codex'] = codex_pool(10, 10)
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 2)
        self.assertEqual(out['plan']['blocked_code'], 'no_candidate')
        for name in ('opus_high', 'neon_high', 'sol'):
            self.assertIn(name, out['blocked_reason'])

    def test_feature_falls_back_to_sol_alternate2(self):
        self.config['quota_policy']['fast_mode'].update(enabled=True, mode='always')
        self.limits['antigravity'] = gemini_pool(1, 10)
        self.limits['claude'] = claude_pool(1, 10)
        code, out, _ = self.plan('feature', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual(out['plan']['profile'], 'sol')
        self.assertEqual(out['plan']['role'], 'alternate2')
        self.assertIn('主选与备选均不可用，使用第二备选 sol', out['plan']['selection_reason'])
        self.assertTrue(out['plan']['fast_mode']['apply'])

        self.limits['codex'] = codex_pool(30, 10)
        code, out, _ = self.plan('feature', 'normal')
        self.assertEqual(code, 2)
        self.assertEqual(out['plan']['blocked_code'], 'quota_insufficient')
        for name in ('neon_high', 'opus_high', 'sol'):
            self.assertIn(name, out['blocked_reason'])

    def test_bounded_headroom_and_hydrogen_short_falls_back_to_haiku_high(self):
        self.limits['codex'] = codex_pool(15, 10)
        self.limits['antigravity'] = gemini_pool(1, 10)
        code, out, _ = self.plan('bounded', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual(out['plan']['profile'], 'haiku_high')
        self.assertEqual(out['plan']['role'], 'alternate2')
        self.assertIn('主选与备选均不可用，使用第二备选 haiku_high', out['plan']['selection_reason'])
        primary = next(c for c in out['quota']['candidates'] if c['role'] == 'primary')
        self.assertFalse(primary['windows']['session']['session_headroom']['passed'])
        alt2 = next(c for c in out['quota']['candidates'] if c['role'] == 'alternate2')
        self.assertNotIn('session_headroom', alt2['windows']['session'])
        self.assertEqual(alt2['status'], 'eligible')

    def test_complex_and_review_and_mechanical_fall_back_to_alternate2(self):
        self.limits['claude'] = claude_pool(1, 10)
        self.limits['antigravity'] = gemini_pool(1, 10)
        code, out, _ = self.plan('complex', 'hard')
        self.assertEqual(code, 0)
        self.assertEqual((out['plan']['profile'], out['plan']['effort'], out['plan']['role']),
                         ('sol_high', 'xhigh', 'alternate2'))
        self.assertNotIn('fable_high', [c['profile'] for c in out['quota']['candidates']])

        code, out, _ = self.plan('review', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual((out['plan']['profile'], out['plan']['effort'], out['plan']['read_only'], out['plan']['role']),
                         ('sol_high', 'high', True, 'alternate2'))

        self.limits['claude'] = claude_pool(90, 10)
        self.limits['codex'] = codex_pool(15, 10)
        self.limits['antigravity'] = gemini_pool(1, 10)
        code, out, _ = self.plan('mechanical', 'normal')
        self.assertEqual(code, 0)
        self.assertEqual((out['plan']['profile'], out['plan']['role']), ('haiku_high', 'alternate2'))

    def test_unknown_alternate2_is_never_auto_selected(self):
        self.limits['claude'] = claude_pool(1, 10)
        self.limits['antigravity'] = gemini_pool(1, 10)
        del self.limits['codex']
        code, out, _ = self.plan('bugfix', 'normal')
        self.assertEqual(code, 2)
        self.assertFalse(out['launchable'])
        self.assertEqual(out['plan']['blocked_code'], 'quota_unknown')
        for name in ('opus_high', 'neon_high', 'sol'):
            self.assertIn(name, out['blocked_reason'])
        alt2 = next(c for c in out['quota']['candidates'] if c['role'] == 'alternate2')
        self.assertEqual(alt2['status'], 'unknown')

    def test_explicit_profile_accepts_alternate2_locally_and_remotely(self):
        code, out, _ = self.plan('bugfix', 'normal', '--profile', 'sol')
        self.assertEqual(code, 0)
        self.assertTrue(out['launchable'])
        self.assertEqual((out['plan']['profile'], out['plan']['role']), ('sol', 'alternate2'))
        cand, = out['quota']['candidates']
        self.assertEqual((cand['profile'], cand['role'], cand['status']), ('sol', 'alternate2', 'eligible'))

        self.limits['codex'] = codex_pool(20, 10)
        code, out, _ = self.plan('bugfix', 'normal', '--profile', 'sol')
        self.assertEqual(code, 2)
        self.assertEqual(out['plan']['blocked_code'], 'quota_insufficient')

        with patch.object(quota, 'select', side_effect=AssertionError('remote queried local quota')):
            code, out, _ = self.plan('bugfix', 'normal', '--on', 'remote-host', '--profile', 'sol',
                                     '--worktree', 'name:remote')
        self.assertEqual(code, 0)
        self.assertTrue(out['launchable'])
        self.assertEqual((out['plan']['profile'], out['plan']['role']), ('sol', 'alternate2'))
        self.assertFalse(out['quota']['checked'])


class Alternate2Validation(Alternate2Harness, unittest.TestCase):
    def test_invalid_alternate2_rejected_at_both_entry_points(self):
        cases = [
            ('absent_profile', 'tasks.complex.alternate2'),
            (None, 'tasks.complex.alternate2'),
            ('opus_high', 'tasks.complex.alternate2'),
            ('neon_xhigh', 'tasks.complex.alternate2'),
            ('fable_high', 'tasks.complex.alternate2'),
            ('carbon_high', 'tasks.complex.trial_profiles'),
        ]
        for bad_alt2, expected_field in cases:
            with self.subTest(alternate2=bad_alt2):
                self.config = copy.deepcopy(CONFIG)
                self.config['tasks']['complex']['alternate2'] = bad_alt2
                code, out, err = self.plan('bugfix', 'normal')
                self.assertEqual(code, 2)
                self.assertIsNone(out)
                self.assertIn(expected_field, err)
                with self.assertRaisesRegex(quota.PolicyError, expected_field.replace('.', r'\.')):
                    quota.select(self.config, 'complex', 'normal', runner=self.runner, clock=lambda: NOW)


class Alternate2GuardHandoff(Alternate2Harness, unittest.TestCase):
    def test_guard_backend_plan_excludes_same_pool_and_can_use_other_pool_alternate2(self):
        calls = []
        def respond_bugfix(cmd, **kw):
            calls.append(cmd)
            profile = cmd[cmd.index('--profile') + 1]
            self.assertNotEqual(profile, 'sol')
            if profile == 'opus_high':
                out = json.dumps({'launchable': False, 'plan': {'profile': None},
                                  'quota': {'candidates': [{'profile': 'opus_high', 'status': 'insufficient', 'auto_selectable': True}]}})
                return subprocess.CompletedProcess(cmd, 2, out, '')
            out = json.dumps({'launchable': True, 'plan': {'profile': profile},
                              'quota': {'candidates': [{'profile': profile, 'status': 'eligible', 'auto_selectable': True}]}})
            return subprocess.CompletedProcess(cmd, 0, out, '')

        backend = qg.Backend(self.config, {'agent': 'codex', 'kind': 'bugfix', 'complexity': 'normal', 'dispatch_id': 'ctx_b'},
                             self.root, runner=respond_bugfix)
        backend.clock = lambda: NOW
        self.assertEqual(backend.plan(), 'neon_high')
        self.assertEqual([c[c.index('--profile') + 1] for c in calls], ['opus_high', 'neon_high'])

        calls.clear()
        def respond_bounded(cmd, **kw):
            calls.append(cmd)
            profile = cmd[cmd.index('--profile') + 1]
            self.assertNotEqual(profile, 'terra_medium')
            if profile == 'hydrogen_high':
                out = json.dumps({'launchable': False, 'plan': {'profile': None},
                                  'quota': {'candidates': [{'profile': 'hydrogen_high', 'status': 'insufficient', 'auto_selectable': True}]}})
                return subprocess.CompletedProcess(cmd, 2, out, '')
            out = json.dumps({'launchable': True, 'plan': {'profile': profile},
                              'quota': {'candidates': [{'profile': profile, 'status': 'eligible', 'auto_selectable': True}]}})
            return subprocess.CompletedProcess(cmd, 0, out, '')

        backend = qg.Backend(self.config, {'agent': 'codex', 'kind': 'bounded', 'complexity': 'normal', 'dispatch_id': 'ctx_bd'},
                             self.root, runner=respond_bounded)
        self.assertEqual(backend.plan(), 'haiku_high')
        self.assertEqual([c[c.index('--profile') + 1] for c in calls], ['hydrogen_high', 'haiku_high'])

    def test_takeover_flag_allows_other_pool_alternate2_and_refuses_same_pool_alternate2(self):
        state = self.root / 'guard'
        state.mkdir()
        (state / 'ctx_bd.json').write_text(json.dumps(dict(
            dispatch_id='ctx_bd', task_id='task_bd', run_id='run_bd',
            kind='bounded', complexity='normal', agent='codex')))
        (state / 'ctx_ft.json').write_text(json.dumps(dict(
            dispatch_id='ctx_ft', task_id='task_ft', run_id='run_ft',
            kind='feature', complexity='normal', agent='codex')))
        self.limits['claude'] = claude_pool(90, 10, age=1800)
        me = os.getppid()
        with patch.object(qg, 'STATE', state), \
             patch.object(qg, 'active_guards', return_value=[
                 dict(dispatch_id='ctx_bd', pid=me),
                 dict(dispatch_id='ctx_ft', pid=me),
             ]):
            code, out, _ = self.plan('bounded', 'normal', '--profile', 'haiku_high',
                                     '--quota-guard-takeover', 'ctx_bd', preview=False)
            self.assertEqual((code, out['launchable'], out['plan']['profile']), (0, True, 'haiku_high'))
            self.assertEqual(out['plan']['role'], 'alternate2')
            self.assertEqual(out['plan']['stale_takeover']['age_seconds'], 1800)

            code, out, _ = self.plan('feature', 'normal', '--profile', 'sol',
                                     '--quota-guard-takeover', 'ctx_ft', preview=False)
            self.assertEqual((code, out['launchable']), (2, False))
            self.assertIn('其他账户池', out['blocked_reason'])

            code, out, _ = self.plan('feature', 'normal', '--profile', 'carbon_high',
                                     '--quota-guard-takeover', 'ctx_ft', preview=False)
            self.assertEqual((code, out['launchable']), (2, False))
            self.assertIn('必须显式指定', out['blocked_reason'])


class Alternate2TrialReport(unittest.TestCase):
    def test_trial_report_keeps_stable_baseline_and_labels_current_alternate2(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        stable_cfg = hermetic.read_routes()
        stable_cfg['tasks']['bugfix']['trial_profiles'] = ['neon_high']
        stable_cfg['tasks']['feature']['trial_profiles'] = ['neon_high']
        stable_cfg['tasks']['browser_flow']['trial_profiles'] = ['hydrogen_high']
        current_cfg = copy.deepcopy(stable_cfg)
        current_cfg['tasks']['bugfix']['alternate2'] = 'neon_high'
        current_cfg['tasks']['feature']['alternate2'] = 'agy_opus_high'
        (root / route.STABLE_ROUTES).write_text(json.dumps(stable_cfg))
        (root / 'routes.json').write_text(json.dumps(current_cfg))
        local = root / 'usage-log.jsonl'
        remote = root / 'remote-usage-log.jsonl'
        local.write_text('\n'.join([
            json.dumps(dict(event='settle', at='2026-11-30T05:00:00Z', dispatch_id='ctx_1',
                            kind='bugfix', profile='neon_high', minutes=10, consumed_pp={'session': 2}, verdict='pass')),
            json.dumps(dict(event='settle', at='2026-11-30T06:00:00Z', dispatch_id='ctx_2',
                            kind='bugfix', profile='sol', minutes=12, consumed_pp={'session': 4}, verdict='rework')),
        ]) + '\n')
        out = io.StringIO()
        with (patch.multiple(route, ROOT=root, USAGE_LOG=local, REMOTE_LOG=remote),
              patch.object(sys, 'argv', ['route.py', 'trial-report', '--since', '2026-11-30']),
              contextlib.redirect_stdout(out)):
            code = route.main()
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report['comparisons']['bugfix']['stable'], ['opus_high', 'sol'])
        self.assertEqual(report['comparisons']['bugfix']['alternate2'], 'neon_high')
        self.assertEqual(report['comparisons']['feature']['alternate2'], 'agy_opus_high')
        self.assertIsNone(report['comparisons']['browser_flow']['alternate2'])
        self.assertEqual(report['by_kind']['bugfix']['sol']['tasks'], 1)
        self.assertEqual(report['by_kind']['bugfix']['sol']['rework_count'], 1)
        self.assertEqual(report['by_kind']['bugfix']['neon_high']['pass_count'], 1)


if __name__ == '__main__':
    unittest.main()
