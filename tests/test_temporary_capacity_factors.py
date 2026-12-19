"""Hermetic tests for quota_policy.temporary_capacity_factors with a synthetic config and test-* models."""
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

UNTIL = '2030-06-01T03:06:00Z'
DEADLINE = datetime.fromisoformat('2030-06-01T03:06:00+00:00').timestamp()
BEFORE = DEADLINE - 3600
AFTER = DEADLINE + 1
REASON = 'Temporarily double the antigravity weight before its weekly reset'


def build_base_config():
    """Synthetic routes with the chains, weights and windows these scoring assertions were written for."""
    cfg = hermetic.read_routes()
    cfg['models']['gemini']['enabled'] = False
    cfg['tasks']['feature'].update(
        primary='neon_high', alternate='opus_high', alternate2='agy_opus_high', alternate3='sol',
        trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['bounded'].update(
        primary='terra_medium', alternate='hydrogen_high', alternate2='haiku_high',
        trial_profiles=['hydrogen_medium'],
    )
    policy = cfg['quota_policy']
    policy['capacity_factors'] = {'codex': 1, 'claude': 8, 'antigravity': 8}
    policy['windows']['session']['weight'] = 0.4
    policy['windows']['weekly']['weight'] = 0.6
    policy['quota_guard']['pools'] = ['codex', 'antigravity']
    return cfg


class TemporaryCapacityFactorsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = build_base_config()
        policy = self.config['quota_policy']
        policy['temporary_capacity_factors'] = {
            'until': UNTIL, 'reason': REASON, 'factors': {'antigravity': 16},
        }
        policy['codex_session_log']['enabled'] = False
        policy['usage_refresh']['enabled'] = False
        policy['restore_reminder']['enabled'] = False
        policy['antigravity_agy_quota']['enabled'] = False
        for task in self.config['tasks'].values():
            task.pop('temporary_chain', None)
        self.now = BEFORE
        # Default snapshot: halfway through both windows (session 150m, weekly 5040m).
        self.session_reset_s = 150 * 60
        self.weekly_reset_s = 5040 * 60
        self.claude_usage = (35.0, 37.5)
        self.codex_usage = (10.0, 10.0)
        self.agy_gemini_usage = (60.0, 55.0)
        self.agy_claude_usage = (20.0, 20.0)

    def quota_runner(self, argv, **kwargs):
        self.assertIn(argv, (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD))

        def window(used, minutes, reset_in):
            return dict(usedPercent=used, windowMinutes=minutes, resetsAt=(self.now + reset_in) * 1000)

        def pool(usage):
            return dict(status='ok', updatedAt=self.now * 1000,
                        session=window(usage[0], 300, self.session_reset_s),
                        weekly=window(usage[1], 10080, self.weekly_reset_s))

        claude = pool(self.claude_usage)
        claude['fableWeekly'] = window(self.claude_usage[1], 10080, self.weekly_reset_s)
        buckets = [
            dict(group=quota.AGY_DEFAULT_GROUP, **window(self.agy_gemini_usage[0], 300, self.session_reset_s)),
            dict(group=quota.AGY_DEFAULT_GROUP, **window(self.agy_gemini_usage[1], 10080, self.weekly_reset_s)),
            dict(group=quota.AGY_CLAUDE_GROUP, **window(self.agy_claude_usage[0], 300, self.session_reset_s)),
            dict(group=quota.AGY_CLAUDE_GROUP, **window(self.agy_claude_usage[1], 10080, self.weekly_reset_s)),
        ]
        limits = dict(claude=claude, codex=pool(self.codex_usage),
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

    def plan(self, kind='feature', complexity='normal', *flags, config=None):
        argv = ['plan', '--kind', kind, '--complexity', complexity] + list(flags)
        if '--quota-guard-takeover' not in flags:
            argv += ['--preview']
        proc = self.cli(argv, config)
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        data = json.loads(proc.stdout)
        self.assertTrue(data['launchable'])
        return data


class ExampleConfig(unittest.TestCase):
    """The public template documents the key but never ships an override that is still in effect."""

    def test_example_documents_key_without_an_active_override(self):
        example = json.loads((ROOT / 'routes.example.json').read_text())
        policy = example['quota_policy']
        self.assertIn('temporary_capacity_factors', policy['_comment_temporary_capacity_factors'])
        pol = quota.validate_policy(policy, now=BEFORE)
        self.assertEqual(pol['factors'], pol['base_factors'])
        notice = pol['temporary_capacity_factors']
        self.assertTrue(notice is None or notice['active'] is False, notice)
        for agent, value in policy['capacity_factors'].items():
            with self.subTest(agent=agent):
                self.assertIn(agent, policy['provider_keys'])
                self.assertGreater(value, 0)


class ActiveAndExpiredBehavior(TemporaryCapacityFactorsBase):
    def test_active_period_overrides_antigravity_only_and_scores_with_16(self):
        # Verify feature candidates: neon_high (antigravity=16), opus_high (claude=8),
        # agy_opus_high (antigravity=16), sol (codex=1).
        result = self.plan('feature', 'normal')
        cands = {c['profile']: c for c in result['quota']['candidates']}
        self.assertEqual(cands['neon_high']['capacity_factor'], 16.0)
        self.assertEqual(cands['agy_opus_high']['capacity_factor'], 16.0)
        self.assertEqual(cands['opus_high']['capacity_factor'], 8.0)
        self.assertEqual(cands['sol']['capacity_factor'], 1.0)

        # Check exact raw and normalized score math under 16:8:
        # neon_high: session avail=40, raw=16*40/150; weekly avail=45, raw=16*45/5040
        # opus_high: prorated reserve session=5 -> avail=60, raw=8*60/150;
        #            prorated reserve weekly=2.5 -> avail=60, raw=8*60/5040
        neon_s_raw = 16.0 * 40.0 / 150.0
        opus_s_raw = 8.0 * 60.0 / 150.0
        neon_w_raw = 16.0 * 45.0 / 5040.0
        opus_w_raw = 8.0 * 60.0 / 5040.0
        expected_neon_score = round(
            0.4 * (neon_s_raw / (neon_s_raw + opus_s_raw)) +
            0.6 * (neon_w_raw / (neon_w_raw + opus_w_raw)), 6)
        expected_opus_score = round(
            0.4 * (opus_s_raw / (neon_s_raw + opus_s_raw)) +
            0.6 * (opus_w_raw / (neon_w_raw + opus_w_raw)), 6)

        self.assertAlmostEqual(cands['neon_high']['windows']['session']['raw'], round(neon_s_raw, 6))
        self.assertAlmostEqual(cands['neon_high']['windows']['weekly']['raw'], round(neon_w_raw, 6))
        self.assertAlmostEqual(cands['opus_high']['windows']['session']['raw'], round(opus_s_raw, 6))
        self.assertAlmostEqual(cands['opus_high']['windows']['weekly']['raw'], round(opus_w_raw, 6))
        self.assertEqual(cands['neon_high']['score'], expected_neon_score)
        self.assertEqual(cands['opus_high']['score'], expected_opus_score)

        # Check plan metadata and selection_reason notice.
        self.assertEqual(result['plan']['temporary_capacity_factors'], dict(
            active=True, until=UNTIL, reason=REASON, factors={'antigravity': 16}))
        self.assertIn('临时权重生效至 ' + UNTIL + '（UTC）', result['plan']['selection_reason'])

        # Check bounded too: codex (terra_medium) stays 1.0, antigravity (hydrogen_high) is 16.0.
        bounded = self.plan('bounded', 'normal')
        bcands = {c['profile']: c for c in bounded['quota']['candidates']}
        self.assertEqual(bcands['terra_medium']['capacity_factor'], 1.0)
        self.assertEqual(bcands['hydrogen_high']['capacity_factor'], 16.0)
        self.assertEqual(bcands['haiku_high']['capacity_factor'], 8.0)

    def test_feature_scoring_picks_neon_while_active_and_opus_after_expiry(self):
        # Active (antigravity=16 vs claude=8): neon_high wins by score (weekly pace_ratio=0.9 < 1.3).
        self.now = BEFORE
        active = self.plan('feature', 'normal')
        self.assertEqual(active['plan']['profile'], 'neon_high')
        self.assertTrue(active['plan']['temporary_capacity_factors']['active'])
        active_cands = {c['profile']: c for c in active['quota']['candidates']}
        self.assertLess(active_cands['neon_high']['windows']['weekly']['pace_ratio'], 1.3)
        self.assertGreater(active_cands['neon_high']['score'], active_cands['opus_high']['score'])

        # Same quota snapshot at/after expiry (8:8): opus_high wins by score.
        for ts in (DEADLINE, AFTER):
            with self.subTest(now=ts):
                self.now = ts
                expired = self.plan('feature', 'normal')
                self.assertEqual(expired['plan']['profile'], 'opus_high')
                self.assertFalse(expired['plan']['temporary_capacity_factors']['active'])
                exp_cands = {c['profile']: c for c in expired['quota']['candidates']}
                self.assertEqual(exp_cands['neon_high']['capacity_factor'], 8.0)
                self.assertEqual(exp_cands['opus_high']['capacity_factor'], 8.0)
                self.assertGreater(exp_cands['opus_high']['score'], exp_cands['neon_high']['score'])

    def test_expired_and_at_deadline_match_unconfigured_plan_apart_from_notice(self):
        base = copy.deepcopy(self.config)
        del base['quota_policy']['temporary_capacity_factors']
        for ts in (DEADLINE, AFTER):
            for kind in ('feature', 'bounded'):
                with self.subTest(now=ts, kind=kind):
                    self.now = ts
                    result = self.plan(kind, 'normal')
                    notice = result['plan'].pop('temporary_capacity_factors')
                    self.assertFalse(notice['active'])
                    self.assertEqual(notice['until'], UNTIL)
                    self.assertEqual(notice['reason'], REASON)
                    self.assertEqual(notice['factors'], {'antigravity': 16})
                    self.assertIn('临时权重已过期', notice['message'])
                    self.assertNotIn('临时权重生效至', result['plan']['selection_reason'])
                    self.assertEqual(result, self.plan(kind, 'normal', config=base))

    def test_unconfigured_key_leaves_behavior_and_output_unchanged(self):
        del self.config['quota_policy']['temporary_capacity_factors']
        result = self.plan('feature', 'normal')
        self.assertNotIn('temporary_capacity_factors', result['plan'])
        self.assertNotIn('临时权重', result['plan']['selection_reason'])
        cands = {c['profile']: c for c in result['quota']['candidates']}
        self.assertEqual(cands['neon_high']['capacity_factor'], 8.0)
        self.assertEqual(cands['opus_high']['capacity_factor'], 8.0)
        self.assertEqual(cands['sol']['capacity_factor'], 1.0)
        self.assertEqual(result['plan']['profile'], 'opus_high')

    def test_timezone_offset_and_omitted_reason(self):
        self.config['quota_policy']['temporary_capacity_factors'] = {
            'until': '2030-06-01T11:06:00+08:00',
            'factors': {'antigravity': 16},
        }
        self.now = DEADLINE - 1
        result = self.plan('feature', 'normal')
        self.assertEqual(result['plan']['temporary_capacity_factors'], dict(
            active=True, until=UNTIL, reason=None, factors={'antigravity': 16}))
        self.assertIn('临时权重生效至 ' + UNTIL + '（UTC）', result['plan']['selection_reason'])
        self.now = DEADLINE
        expired = self.plan('feature', 'normal')
        self.assertFalse(expired['plan']['temporary_capacity_factors']['active'])
        self.assertEqual(expired['plan']['temporary_capacity_factors']['until'], UNTIL)

    def test_quota_guard_handoff_uses_same_plan_logic(self):
        # Codex worker exhausted -> guard calls route.py plan for next pool (antigravity: hydrogen_high).
        self.codex_usage = (100.0, 100.0)
        meta = dict(dispatch_id='ctx_test', agent='codex', profile='terra_medium',
                    kind='bounded', complexity='normal')
        seen_plans = []

        def run(argv, **kwargs):
            self.assertEqual(Path(argv[1]), ROOT / 'scripts' / 'route.py')
            proc = self.cli(argv[2:])
            if proc.stdout.strip():
                seen_plans.append(json.loads(proc.stdout))
            return proc

        guard = quota_guard.Backend(self.config, meta, runner=run)
        guard.clock = lambda: self.now
        with (patch.object(quota_guard, 'load_meta', return_value=meta),
              patch.object(quota_guard, 'active_guards',
                           return_value=[dict(dispatch_id='ctx_test', pid=quota_guard.os.getppid())])):
            self.now = BEFORE
            self.assertEqual(guard.plan(), 'hydrogen_high')
            self.assertEqual(seen_plans[-1]['plan']['temporary_capacity_factors']['active'], True)
            self.assertEqual(seen_plans[-1]['quota']['candidates'][0]['capacity_factor'], 16.0)

            self.now = AFTER
            self.assertEqual(guard.plan(), 'hydrogen_high')
            self.assertEqual(seen_plans[-1]['plan']['temporary_capacity_factors']['active'], False)
            self.assertEqual(seen_plans[-1]['quota']['candidates'][0]['capacity_factor'], 8.0)


class ValidationErrors(TemporaryCapacityFactorsBase):
    def test_invalid_temporary_capacity_factors_rejected(self):
        cases = (
            (None, 'temporary_capacity_factors'),
            ([], 'temporary_capacity_factors'),
            ('bad', 'temporary_capacity_factors'),
            ({}, 'until'),
            ({'until': '2030-06-01', 'factors': {'antigravity': 16}}, 'until'),
            ({'until': '2030-06-01T03:06:00', 'factors': {'antigravity': 16}}, 'until'),
            ({'until': 12345, 'factors': {'antigravity': 16}}, 'until'),
            ({'until': 'not-a-dateT00:00:00Z', 'factors': {'antigravity': 16}}, 'until'),
            ({'until': UNTIL, 'factors': {'antigravity': 16}, 'unknown_key': 1}, 'unknown_key'),
            ({'until': UNTIL, 'factors': {'antigravity': 16}, 'reason': 123}, 'reason'),
            ({'until': UNTIL, 'factors': {'antigravity': 16}, 'reason': None}, 'reason'),
            ({'until': UNTIL}, 'factors'),
            ({'until': UNTIL, 'factors': {}}, 'factors'),
            ({'until': UNTIL, 'factors': []}, 'factors'),
            ({'until': UNTIL, 'factors': {'cursor': 16}}, 'cursor'),
            ({'until': UNTIL, 'factors': {'unknown_pool': 16}}, 'unknown_pool'),
            ({'until': UNTIL, 'factors': {'antigravity': 0}}, '必须为正'),
            ({'until': UNTIL, 'factors': {'antigravity': -1}}, 'antigravity'),
            ({'until': UNTIL, 'factors': {'antigravity': True}}, 'antigravity'),
            ({'until': UNTIL, 'factors': {'antigravity': '16'}}, 'antigravity'),
            ({'until': UNTIL, 'factors': {'antigravity': None}}, 'antigravity'),
        )
        for overlay, expected in cases:
            with self.subTest(overlay=overlay):
                cfg = copy.deepcopy(self.config)
                cfg['quota_policy']['temporary_capacity_factors'] = overlay
                with self.assertRaisesRegex(quota.PolicyError, expected):
                    quota.validate_policy(cfg['quota_policy'], now=BEFORE)
                # Invalid config must still fail validation even after the deadline.
                with self.assertRaisesRegex(quota.PolicyError, expected):
                    quota.validate_policy(cfg['quota_policy'], now=AFTER)
                proc = self.cli(['plan', '--kind', 'feature', '--preview'], config=cfg)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                out = json.loads(proc.stdout)
                self.assertFalse(out['launchable'])
                self.assertEqual(out['plan']['blocked_code'], 'policy_invalid')
                self.assertIn(expected, out['blocked_reason'])

    def test_non_finite_factor_rejected(self):
        for bad in (float('inf'), float('nan')):
            with self.subTest(bad=bad):
                cfg = copy.deepcopy(self.config)
                cfg['quota_policy']['temporary_capacity_factors'] = {
                    'until': UNTIL,
                    'factors': {'antigravity': bad},
                }
                with self.assertRaises(quota.PolicyError):
                    quota.validate_policy(cfg['quota_policy'], now=BEFORE)


class RestoreReminderUsesBaseFactors(TemporaryCapacityFactorsBase):
    def setUp(self):
        super().setUp()
        self.config['quota_policy']['restore_reminder']['enabled'] = True
        # 50% elapsed, 10% used -> 90% remaining, 80% projected unused (well above reminder thresholds).
        self.claude_usage = (10.0, 10.0)

    def test_active_temp_increase_above_restore_value_still_reminds_using_base(self):
        self.config['quota_policy']['capacity_factors']['claude'] = 2
        self.config['quota_policy']['temporary_capacity_factors'] = {
            'until': UNTIL,
            'reason': 'temp raise claude above 4',
            'factors': {'claude': 10},
        }
        pol = quota.validate_policy(self.config['quota_policy'], now=BEFORE)
        self.assertEqual(pol['factors']['claude'], 10.0)
        self.assertEqual(pol['base_factors']['claude'], 2.0)

        snap = quota.fetch_snapshot(pol, runner=self.quota_runner, clock=lambda: BEFORE)
        view = quota.restore_reminder(pol, snap, int(BEFORE * 1000))
        self.assertTrue(view['active'], view)
        self.assertEqual(view['current_capacity_factor'], 2.0)

        # End-to-end via route.py plan: candidate uses 10.0, reminder still active on base 2.0.
        out = self.plan('feature', 'normal')
        cands = {c['profile']: c for c in out['quota']['candidates']}
        self.assertEqual(cands['opus_high']['capacity_factor'], 10.0)
        self.assertTrue(out['restore_reminder']['active'])
        self.assertEqual(out['restore_reminder']['current_capacity_factor'], 2.0)

    def test_active_temp_decrease_below_restore_value_does_not_trigger_reminder(self):
        self.config['quota_policy']['capacity_factors']['claude'] = 8
        self.config['quota_policy']['temporary_capacity_factors'] = {
            'until': UNTIL,
            'reason': 'temp lower claude below 4',
            'factors': {'claude': 2},
        }
        pol = quota.validate_policy(self.config['quota_policy'], now=BEFORE)
        self.assertEqual(pol['factors']['claude'], 2.0)
        self.assertEqual(pol['base_factors']['claude'], 8.0)

        out = self.plan('feature', 'normal')
        cands = {c['profile']: c for c in out['quota']['candidates']}
        self.assertEqual(cands['opus_high']['capacity_factor'], 2.0)
        self.assertFalse(out['restore_reminder']['active'])
        self.assertIn('恢复值', out['restore_reminder']['reason'])


if __name__ == '__main__':
    unittest.main()
