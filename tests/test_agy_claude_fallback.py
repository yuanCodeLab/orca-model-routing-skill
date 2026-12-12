"""Tests for cascading fallback across Claude, Antigravity Claude group, Antigravity Gemini group, and Codex."""
import hermetic  # noqa: F401
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import quota


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _orca_runner(now_ms, claude_used, codex_used, fable_used=None):
    if fable_used is None:
        fable_used = claude_used
    payload = {
        'ok': True,
        'result': {
            'rateLimits': {
                'claude': {
                    'status': 'ok',
                    'updatedAt': now_ms - 5000,
                    'session': {'usedPercent': claude_used, 'windowMinutes': 300, 'resetsAt': now_ms + 120 * 60000},
                    'weekly': {'usedPercent': claude_used, 'windowMinutes': 10080, 'resetsAt': now_ms + 3 * 86400000},
                    'fableWeekly': {'usedPercent': fable_used, 'windowMinutes': 10080, 'resetsAt': now_ms + 3 * 86400000},
                },
                'codex': {
                    'status': 'ok',
                    'updatedAt': now_ms - 5000,
                    'session': {'usedPercent': codex_used, 'windowMinutes': 300, 'resetsAt': now_ms + 120 * 60000},
                    'weekly': {'usedPercent': codex_used, 'windowMinutes': 10080, 'resetsAt': now_ms + 5 * 86400000},
                },
            }
        }
    }
    raw = json.dumps(payload).encode('utf-8')

    def run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=raw, stderr=b'')

    return run


def _agy_runner(now_ms, gemini_remaining_frac, claude_gpt_remaining_frac):
    groups = [
        {
            'name': 'Gemini Models',
            'buckets': [
                {'window': '5h', 'remaining_fraction': gemini_remaining_frac, 'reset_time': _iso(now_ms + 120 * 60000)},
                {'window': 'weekly', 'remaining_fraction': gemini_remaining_frac, 'reset_time': _iso(now_ms + 4 * 86400000)},
            ],
        },
        {
            'name': 'Claude and GPT models',
            'buckets': [
                {'window': '5h', 'remaining_fraction': claude_gpt_remaining_frac, 'reset_time': _iso(now_ms + 120 * 60000)},
                {'window': 'weekly', 'remaining_fraction': claude_gpt_remaining_frac, 'reset_time': _iso(now_ms + 4 * 86400000)},
            ],
        },
    ]
    payload = {'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': groups}}}
    raw = json.dumps(payload).encode('utf-8')

    def run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=raw, stderr=b'')

    return run


def synthetic_cascade_config():
    cfg = hermetic.read_routes()
    cfg['tasks']['feature'].update(primary='neon_high', alternate='opus_high',
                                   alternate2='agy_opus_high', alternate3='sol')
    cfg['tasks']['bugfix'].update(primary='opus_high', alternate='agy_opus_high',
                                  alternate2='neon_high', alternate3='sol', alternate_mode='fallback_only')
    cfg['tasks']['review'].update(primary='opus_high', alternate='agy_opus_high',
                                  alternate2='neon_high', alternate3='sol_high', alternate_mode='fallback_only')
    cfg['tasks']['complex'].update(primary='opus_high', alternate='agy_opus_high',
                                   alternate2='neon_high', alternate3='astra',
                                   alternate_mode='fallback_only', escalation='fable_high')
    cfg['tasks']['architecture'].update(primary='fable_high', alternate='astra',
                                        alternate2='neon_high', alternate3='opus_high',
                                        alternate_mode='fallback_only')
    cfg['tasks']['architecture'].pop('escalation', None)
    cfg['tasks']['browser_check'].update(primary='sonnet_high', alternate='agy_sonnet_high',
                                         alternate2='neon_high', alternate3='terra_medium',
                                         alternate_mode='fallback_only')
    cfg['tasks']['browser_debug'].update(primary='opus_xhigh', alternate='neon_xhigh',
                                         alternate2='sol_high', alternate_mode='fallback_only')
    for kind in ('browser_external', 'browser'):
        cfg['tasks'][kind].update(primary='sonnet_high', alternate='opus_high',
                                  alternate2='agy_sonnet_high', alternate3='neon_high')
    cfg['quota_policy']['codex_session_log']['enabled'] = False
    cfg['quota_policy']['usage_refresh']['enabled'] = False
    return cfg


class AgyClaudeFallbackTests(unittest.TestCase):
    def setUp(self):
        self.config = synthetic_cascade_config()
        self.now_ms = 1796300000000
        self.clock = lambda: self.now_ms / 1000.0
        self.tmpdir = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get('ORCA_ROUTING_STATE_DIR')
        os.environ['ORCA_ROUTING_STATE_DIR'] = self.tmpdir.name

    def tearDown(self):
        if self._old_state is None:
            os.environ.pop('ORCA_ROUTING_STATE_DIR', None)
        else:
            os.environ['ORCA_ROUTING_STATE_DIR'] = self._old_state
        self.tmpdir.cleanup()

    def _select(self, kind, claude_used, agy_claude_rem, agy_gemini_rem, codex_used=10, fable_used=None,
                complexity='normal'):
        cache = Path(self.tmpdir.name) / 'agy-quota.json'
        cache.unlink(missing_ok=True)
        return quota.select(
            self.config, kind, complexity,
            runner=_orca_runner(self.now_ms, claude_used, codex_used, fable_used),
            clock=self.clock,
            refresher=lambda pol, clk: dict(attempted=False, outcome='noop'),
            agy_runner=_agy_runner(self.now_ms, agy_gemini_rem, agy_claude_rem),
        )

    def test_config_validation_passes(self):
        quota.validate_trial_profiles(self.config)
        pol = quota.validate_policy(self.config['quota_policy'])
        self.assertEqual(
            quota.provider_key_for(self.config['models']['agy_opus_high'], pol),
            'antigravity:Claude and GPT models',
        )
        self.assertEqual(
            quota.provider_key_for(self.config['models']['neon_high'], pol),
            'antigravity',
        )

    def test_claude_full_routes_to_agy_claude_matching_model_and_tier(self):
        expected = {
            'bugfix': ('agy_opus_high', 'test-agy-opus-high'),
            'review': ('agy_opus_high', 'test-agy-opus-high'),
            'complex': ('agy_opus_high', 'test-agy-opus-high'),
            'architecture': ('astra', 'test-astra'),
            'browser_check': ('agy_sonnet_high', 'test-agy-sonnet-high'),
            'browser_debug': ('neon_xhigh', 'test-neon-xhigh'),
            'browser_external': ('agy_sonnet_high', 'test-agy-sonnet-high'),
            'browser': ('agy_sonnet_high', 'test-agy-sonnet-high'),
        }
        for kind, (prof, model) in expected.items():
            with self.subTest(kind=kind):
                res = self._select(kind, claude_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.8)
                self.assertEqual(res['selection']['selected'], prof)
                self.assertEqual(self.config['models'][prof]['model'], model)

    def test_claude_and_agy_claude_full_routes_to_gemini_neon_matching_tier(self):
        expected = {
            'bugfix': ('neon_high', 'test-neon-high'),
            'review': ('neon_high', 'test-neon-high'),
            'complex': ('neon_high', 'test-neon-high'),
            'architecture': ('astra', 'test-astra'),
            'browser_check': ('neon_high', 'test-neon-high'),
            'browser_debug': ('neon_xhigh', 'test-neon-xhigh'),
            'browser_external': ('neon_high', 'test-neon-high'),
            'browser': ('neon_high', 'test-neon-high'),
        }
        for kind, (prof, model) in expected.items():
            with self.subTest(kind=kind):
                res = self._select(kind, claude_used=100, agy_claude_rem=0.0, agy_gemini_rem=0.6)
                self.assertEqual(res['selection']['selected'], prof)
                self.assertEqual(self.config['models'][prof]['model'], model)

    def test_all_claude_and_neon_full_falls_back_to_alternate3_or_blocks(self):
        expected = {
            'bugfix': 'sol',
            'review': 'sol_high',
            'complex': 'astra',
            'browser_check': 'terra_medium',
            'browser_debug': 'sol_high',
            'architecture': 'astra',
            'browser_external': None,
        }
        for kind, prof in expected.items():
            with self.subTest(kind=kind):
                res = self._select(kind, claude_used=100, agy_claude_rem=0.0, agy_gemini_rem=0.0, codex_used=10)
                self.assertEqual(res['selection']['selected'], prof)
                if prof is None:
                    self.assertEqual(res['selection']['blocked_code'], 'quota_insufficient')

    def test_complex_degrades_to_astra_with_matching_effort(self):
        astra = self.config['models']['astra']
        self.assertEqual((astra['agent'], astra['model'], astra['enabled']), ('codex', 'test-astra', True))
        self.assertEqual((astra['effort'], astra['hard_effort']), ('high', 'xhigh'))
        for complexity in ('normal', 'hard'):
            with self.subTest(complexity=complexity):
                res = self._select('complex', claude_used=100, agy_claude_rem=0.0, agy_gemini_rem=0.0,
                                   codex_used=10, complexity=complexity)
                self.assertEqual(res['selection']['selected'], 'astra')
        res = self._select('complex', claude_used=100, agy_claude_rem=0.0, agy_gemini_rem=0.0, codex_used=100)
        self.assertIsNone(res['selection']['selected'])
        self.assertEqual(res['selection']['blocked_code'], 'quota_insufficient')

    def test_architecture_cascade_fable_astra_neon_opus(self):
        steps = [
            (dict(claude_used=10, agy_claude_rem=0.8, agy_gemini_rem=0.8, codex_used=10), 'fable_high'),
            (dict(claude_used=10, fable_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.8, codex_used=10), 'astra'),
            (dict(claude_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.8, codex_used=10), 'astra'),
            (dict(claude_used=10, fable_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.8, codex_used=100),
             'neon_high'),
            (dict(claude_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.8, codex_used=100), 'neon_high'),
            (dict(claude_used=10, fable_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.0, codex_used=100),
             'opus_high'),
        ]
        for pools, expected in steps:
            with self.subTest(pools=pools):
                res = self._select('architecture', **pools)
                self.assertEqual(res['selection']['selected'], expected)
        res = self._select('architecture', claude_used=100, agy_claude_rem=0.8, agy_gemini_rem=0.0, codex_used=100)
        self.assertIsNone(res['selection']['selected'])
        self.assertEqual(res['selection']['blocked_code'], 'quota_insufficient')
        self.assertEqual([c['profile'] for c in res['candidates']],
                         ['fable_high', 'astra', 'neon_high', 'opus_high'])
        self.assertNotIn('agy_opus_high', [c['profile'] for c in res['candidates']])

    def test_dual_agy_groups_are_independent(self):
        res = self._select('feature', claude_used=100, agy_claude_rem=0.95, agy_gemini_rem=0.0)
        self.assertEqual(res['selection']['selected'], 'agy_opus_high')


if __name__ == '__main__':
    unittest.main()
