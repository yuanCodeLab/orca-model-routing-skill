"""Trial profile routing via route.main and a fake Orca account/launch runner."""
import hermetic  # noqa: F401  (isolate Orca state before importing route)
import contextlib
import copy
import io
import json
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
import quota_guard  # noqa: E402
import route  # noqa: E402

CONFIG = hermetic.read_routes()


class PlanHarness:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = copy.deepcopy(CONFIG)
        self.config['quota_policy']['codex_session_log']['enabled'] = False
        self.config['tasks']['feature'].pop('alternate2', None)
        self.config['tasks']['feature'].pop('alternate3', None)
        self.config['tasks']['feature'].update(primary='sol', alternate='opus_high', trial_profiles=['neon_high'])
        self.limits = {
            'codex': pool(session(90), weekly(10)),
            'claude': dict(pool(session(90), weekly(10)), fableWeekly=weekly(10)),
        }
        self.set_gemini_quota(90, 10)
        self.starts = []

    def set_gemini_quota(self, session_available, weekly_used):
        self.limits['antigravity'] = dict(status='ok', updatedAt=NOW * 1000, buckets=[
            dict(session(session_available), group='Gemini Models'),
            dict(weekly(weekly_used), group='Gemini Models'),
        ])

    def runner(self, argv, **kwargs):
        if argv in (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD):
            return subprocess.CompletedProcess(argv, 0, json.dumps({'result': {'rateLimits': self.limits}}))
        self.assertEqual(argv[:3], [route.ORCA, 'orchestration', 'worker-start'])
        self.starts.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"result":{"dispatchId":"ctx_mock"}}')

    def invoke(self, argv):
        (self.root / 'routes.json').write_text(json.dumps(self.config))
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(route, 'ROOT', self.root),
              patch.object(sys, 'argv', ['route.py', *argv, '--preview']),
              patch.object(quota.time, 'time', return_value=NOW),
              patch.object(route.time, 'time', return_value=NOW),
              patch.object(route.subprocess, 'run', self.runner),
              patch.object(quota.subprocess, 'run', self.runner),
              patch.object(quota_guard, 'prepare_context', return_value={}),
              patch.object(quota_guard, 'register_start', return_value={'started': False}),
              patch.object(route, 'log_start'),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                code = route.main()
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def plan(self, *args, kind='feature', complexity='normal'):
        return self.invoke(['plan', '--kind', kind, '--complexity', complexity, *args])

    def trial_plan(self, *args):
        return self.plan('--profile', 'neon_high', *args)


class Trials(PlanHarness, unittest.TestCase):
    def test_trials_do_not_change_automatic_plans(self):
        for kind in self.config['tasks']:
            for complexity in ('normal', 'hard'):
                with self.subTest(kind=kind, complexity=complexity):
                    with_trials = self.plan(kind=kind, complexity=complexity)
                    original = self.config
                    self.config = copy.deepcopy(original)
                    try:
                        for rule in self.config['tasks'].values():
                            rule.pop('trial_profiles', None)
                        self.assertEqual(with_trials, self.plan(kind=kind, complexity=complexity))
                    finally:
                        self.config = original
                    self.assertIsNotNone(with_trials[1])

    def test_eligible_trial_launchable_without_scoring(self):
        code, out, _ = self.trial_plan()
        self.assertEqual(code, 0)
        self.assertTrue(out['launchable'])
        plan = out['plan']
        self.assertEqual((plan['profile'], plan['role']), ('neon_high', 'trial'))
        self.assertIn('试用档位，仅手动指定', plan['trial_note'])
        candidate, = out['quota']['candidates']
        self.assertEqual(candidate['role'], 'trial')
        self.assertEqual(candidate['status'], 'eligible')
        self.assertFalse(candidate['auto_selectable'])
        self.assertIsNone(candidate['score'])
        self.assertTrue(all('normalized' not in w for w in candidate['windows'].values()))

    def test_unknown_without_reserve_warns_and_allows(self):
        del self.limits['antigravity']
        code, out, _ = self.trial_plan()
        self.assertEqual(code, 0)
        self.assertTrue(out['launchable'])
        self.assertEqual(out['quota']['candidates'][0]['status'], 'unknown')
        self.assertIn('未经额度校验', '；'.join(out['plan']['warnings']))

    def test_unknown_with_reserve_or_block_policy_is_blocked(self):
        del self.limits['antigravity']
        for reserve, policy in ((10, 'allow'), (0, 'block')):
            with self.subTest(reserve=reserve, policy=policy):
                self.config['quota_policy']['reserves']['antigravity'] = {'session': reserve}
                self.config['quota_policy']['unknown_policy']['primary_without_reserve'] = policy
                code, out, _ = self.trial_plan()
                self.assertEqual(code, 2)
                self.assertFalse(out['launchable'])
                self.assertEqual(out['plan']['blocked_code'], 'quota_unknown')

    def test_known_shortfall_blocks_trial(self):
        for no_quota in ((1, 10), (90, 99)):
            with self.subTest(quotas=no_quota):
                self.set_gemini_quota(*no_quota)
                code, out, _ = self.trial_plan()
                self.assertEqual(code, 2)
                self.assertFalse(out['launchable'])
                self.assertEqual(out['plan']['blocked_code'], 'quota_insufficient')

    def test_disabled_trial_is_rejected(self):
        self.config['models']['neon_high']['enabled'] = False
        code, out, _ = self.trial_plan()
        self.assertEqual(code, 2)
        self.assertFalse(out['launchable'])
        self.assertEqual(out['quota']['candidates'][0]['status'], 'disabled')

    def test_disabled_quota_policy_cannot_bypass_trial_budget(self):
        self.config['quota_policy']['enabled'] = False
        self.set_gemini_quota(1, 10)
        code, out, _ = self.trial_plan()
        self.assertEqual(code, 2)
        self.assertFalse(out['launchable'])
        self.assertEqual(out['plan']['blocked_code'], 'quota_insufficient')

    def test_trial_requires_task_membership_at_both_entry_points(self):
        for kind, profile in (('browser_external', 'carbon_high'), ('browser', 'carbon_high'),
                              ('bounded', 'neon_high'), ('architecture', 'carbon_high')):
            with self.subTest(kind=kind):
                code, out, err = self.plan('--profile', profile, kind=kind)
                self.assertEqual(code, 2)
                self.assertIsNone(out)
                self.assertIn('trial_profiles', err)
                with self.assertRaisesRegex(ValueError, 'trial_profiles'):
                    quota.select(self.config, kind, 'normal', explicit_profile=profile, runner=self.runner)

    def test_invalid_trial_config_is_rejected_at_both_entry_points(self):
        self.config['tasks']['feature']['escalation'] = 'fable_high'
        for invalid in (['absent_trial'], ['sol'], ['opus_high'], ['fable_high'], 'neon_high', [None]):
            with self.subTest(trial_profiles=invalid):
                self.config['tasks']['feature']['trial_profiles'] = invalid
                code, _, err = self.plan(kind='bounded')
                self.assertEqual(code, 2)
                self.assertIn('tasks.feature.trial_profiles', err)
                with self.assertRaisesRegex(quota.PolicyError, r'tasks\.feature\.trial_profiles'):
                    quota.select(self.config, 'feature', 'normal', runner=self.runner)

    def test_effort_is_embedded(self):
        code, out, err = self.trial_plan('--effort', 'high')
        self.assertEqual(code, 2)
        self.assertIsNone(out)
        self.assertIn('已内嵌在模型 ID，不接受 --effort', err)

    def test_start_builds_expected_worker_argv(self):
        spec = self.root / 'spec.md'
        spec.write_text('trial routing test')
        code, _, _ = self.invoke(['start', '--kind', 'feature', '--profile', 'neon_high',
                                  '--expected-profile', 'neon_high', '--run', 'run_trial', '--spec-file', str(spec)])
        self.assertEqual(code, 0)
        argv, = self.starts
        self.assertEqual(argv[argv.index('--agent') + 1], 'antigravity')
        self.assertEqual(argv[argv.index('--model') + 1], 'test-neon-high')
        self.assertNotIn('--effort', argv)

    def test_remote_trial_checks_host_agent_and_keeps_manual_quota(self):
        args = ('--on', 'remote-host', '--worktree', 'name:remote')
        self.config['remote_hosts']['remote-host']['agents'] = ['codex', 'cursor']
        code, _, err = self.trial_plan(*args)
        self.assertEqual(code, 2)
        self.assertIn('agent antigravity 不在远程主机', err)
        self.config['remote_hosts']['remote-host']['agents'].append('antigravity')
        with patch.object(quota, 'select', side_effect=AssertionError('remote queried local quota')):
            code, out, _ = self.trial_plan(*args)
        self.assertEqual(code, 0)
        self.assertEqual(out['plan']['role'], 'trial')
        self.assertFalse(out['quota']['checked'])


if __name__ == '__main__':
    unittest.main()
