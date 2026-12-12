"""Hermetic tests for fallback_only mode (alternate_mode='fallback_only') and multi-tier fallback chains.

Quota is read from an in-memory fake `orca account list` payload carrying both Antigravity
groups (Gemini Models, Claude and GPT models), so no real Orca, agy, or refresh RPC is reached.
"""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import hermetic  # noqa: F401  (must precede route/quota imports)

sys.path.insert(0, str(ROOT / 'scripts'))
import quota  # noqa: E402
import quota_guard as qg  # noqa: E402
import route  # noqa: E402

NOW = 1900000000
MS = 1000
CHAIN = ('primary', 'alternate', 'alternate2', 'alternate3')


def build_config():
    cfg = hermetic.read_routes()
    cfg['models']['gemini']['enabled'] = False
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
    cfg['tasks']['architecture'].update(
        primary='fable_high', alternate='astra', alternate2='neon_high', alternate3='opus_high',
        alternate_mode='fallback_only',
    )
    cfg['tasks']['architecture'].pop('escalation', None)
    cfg['tasks']['browser_check'].update(
        primary='sonnet_high', alternate='agy_sonnet_high', alternate2='neon_high', alternate3='terra_medium',
        alternate_mode='fallback_only', trial_profiles=['hydrogen_high'],
    )
    cfg['tasks']['browser_debug'].update(
        primary='opus_xhigh', alternate='neon_xhigh', alternate2='sol_high',
        alternate_mode='fallback_only', trial_profiles=['neon_high'],
    )
    cfg['tasks']['browser_flow'].update(
        primary='neon_high', alternate='opus_xhigh', trial_profiles=['hydrogen_high'],
    )
    cfg['tasks']['feature'].update(
        primary='neon_high', alternate='opus_high', alternate2='agy_opus_high', alternate3='sol',
        trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    for kind in ('browser_external', 'browser'):
        cfg['tasks'][kind].update(
            primary='sonnet_high', alternate='opus_high', alternate2='agy_sonnet_high', alternate3='neon_high',
        )
    return cfg


SYNTHETIC = build_config()
SCORE_ARCHITECTURE = dict(
    primary='fable_high', alternate='opus_high', alternate2='agy_opus_high', alternate3='neon_high',
    read_only=True, description='Assess architecture',
)


def chain(config, kind):
    rule = config['tasks'][kind]
    return [rule[r] for r in CHAIN if rule.get(r)]


def win(used, minutes, reset_in):
    return dict(usedPercent=used, windowMinutes=minutes, resetsAt=(NOW + reset_in) * MS)


def pool(session, weekly, extra=None):
    entry = dict(status='ok', updatedAt=NOW * MS, session=win(session, 300, 6000),
                 weekly=win(weekly, 10080, 3 * 86400))
    entry.update(extra or {})
    return entry


def limits(claude=(10, 10), agy_claude=(10, 10), gemini=(10, 10), codex=(10, 10)):
    """(session used %, weekly used %) per pool; Antigravity groups arrive as Orca buckets."""
    buckets = []
    for group, (s, w) in (('Gemini Models', gemini), ('Claude and GPT models', agy_claude)):
        buckets += [dict(group=group, **win(s, 300, 6000)), dict(group=group, **win(w, 10080, 3 * 86400))]
    return dict(
        claude=pool(*claude, extra={'fableWeekly': win(claude[1], 10080, 3 * 86400)}),
        codex=pool(*codex),
        antigravity=dict(status='ok', updatedAt=NOW * MS, buckets=buckets),
    )


def orca_runner(rate_limits):
    payload = json.dumps({'result': {'rateLimits': rate_limits,
                                     'claude': {'activeAccountId': 'acct-claude'},
                                     'codex': {'activeAccountId': 'acct-codex'}}})

    def run(argv, **kw):
        assert argv in (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD), argv
        return subprocess.CompletedProcess(argv, 0, payload, '')
    return run


def no_agy(*a, **kw):
    raise AssertionError('agy must not be called in this test')


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(self.dir / 'state')}))
        self.config = copy.deepcopy(SYNTHETIC)
        self.config['quota_policy']['codex_session_log']['enabled'] = False
        self.config['quota_policy']['usage_refresh']['enabled'] = False

    def select(self, kind, complexity='normal', config=None, **pools):
        return quota.select(config or self.config, kind, complexity, runner=orca_runner(limits(**pools)),
                            clock=lambda: NOW, agy_runner=no_agy)

    def picked(self, kind, complexity='normal', config=None, **pools):
        sel = self.select(kind, complexity, config, **pools)['selection']
        return sel['selected'], sel['reason']

    def score_mode(self, kind):
        cfg = copy.deepcopy(self.config)
        cfg['tasks'][kind].pop('alternate_mode', None)
        return cfg

    def score_architecture(self):
        cfg = copy.deepcopy(self.config)
        cfg['tasks']['architecture'] = copy.deepcopy(SCORE_ARCHITECTURE)
        return cfg


class AlternateModeValidation(unittest.TestCase):
    def test_valid_chain_and_invalid_alternate_mode_rejected(self):
        quota.validate_trial_profiles(SYNTHETIC, now=NOW)
        for bad in ('fallback', 'SCORE', '', None, 1):
            cfg = copy.deepcopy(SYNTHETIC)
            cfg['tasks']['bugfix']['alternate_mode'] = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(quota.PolicyError, 'alternate_mode'):
                quota.validate_trial_profiles(cfg, now=NOW)
        for good in ('score', 'fallback_only'):
            cfg = copy.deepcopy(SYNTHETIC)
            cfg['tasks']['feature']['alternate_mode'] = good
            quota.validate_trial_profiles(cfg, now=NOW)


class Bugfix(Base):
    def test_claude_ok_but_agy_scores_higher_still_picks_opus(self):
        pools = dict(claude=(30, 80), agy_claude=(1, 1))
        self.assertEqual(self.picked('bugfix', config=self.score_mode('bugfix'), **pools)[0], 'agy_opus_high')
        name, why = self.picked('bugfix', **pools)
        self.assertEqual(name, 'opus_high')
        self.assertIn('主选 opus_high 额度合格，按满额才降级规则直接选用', why)

    def test_claude_short_agy_claude_ok(self):
        name, why = self.picked('bugfix', claude=(99, 99))
        self.assertEqual(name, 'agy_opus_high')
        self.assertIn('主选 opus_high 额度不足', why)
        self.assertIn('降级到备选 agy_opus_high', why)

    def test_claude_and_agy_claude_short_goes_to_neon_high(self):
        name, why = self.picked('bugfix', claude=(99, 99), agy_claude=(99, 99))
        self.assertEqual(name, 'neon_high')
        self.assertIn('满额才降级', why)

    def test_everything_but_codex_short_goes_to_sol(self):
        self.assertEqual(self.picked('bugfix', claude=(99, 99), agy_claude=(99, 99), gemini=(99, 99))[0], 'sol')

    def test_nothing_left_blocks(self):
        sel = self.select('bugfix', claude=(99, 99), agy_claude=(99, 99), gemini=(99, 99), codex=(99, 99))['selection']
        self.assertIsNone(sel['selected'])
        self.assertEqual(sel['blocked_code'], 'quota_insufficient')

    def test_unknown_claude_still_blocks_instead_of_degrading(self):
        rate = limits(agy_claude=(1, 1))
        del rate['claude']
        sel = quota.select(self.config, 'bugfix', 'normal', runner=orca_runner(rate), clock=lambda: NOW,
                           agy_runner=no_agy)['selection']
        self.assertIsNone(sel['selected'])
        self.assertEqual(sel['blocked_code'], 'quota_unknown')


class ComplexHard(Base):
    def test_chain(self):
        steps = [
            (dict(claude=(30, 80), agy_claude=(1, 1)), 'opus_high'),
            (dict(claude=(99, 99)), 'agy_opus_high'),
            (dict(claude=(99, 99), agy_claude=(99, 99)), 'neon_high'),
            (dict(claude=(99, 99), agy_claude=(99, 99), gemini=(99, 99)), 'astra'),
        ]
        for pools, expected in steps:
            with self.subTest(expected=expected):
                self.assertEqual(self.picked('complex', 'hard', **pools)[0], expected)

    def test_astra_effort_high_normal_xhigh_hard(self):
        pools = dict(claude=(99, 99), agy_claude=(99, 99), gemini=(99, 99))
        rule, astra = self.config['tasks']['complex'], self.config['models']['astra']
        for complexity, effort in (('normal', 'high'), ('hard', 'xhigh')):
            with self.subTest(complexity=complexity):
                name, why = self.picked('complex', complexity, **pools)
                self.assertEqual(name, 'astra')
                self.assertIn('满额才降级', why)
                self.assertEqual(route.effort_for(rule, astra, complexity), effort)
        sel = self.select('complex', 'hard', codex=(99, 99), **pools)['selection']
        self.assertIsNone(sel['selected'])
        self.assertEqual(sel['blocked_code'], 'quota_insufficient')


class Architecture(Base):
    def fable_short(self, **pools):
        rate = limits(**pools)
        rate['claude']['fableWeekly'] = win(99, 10080, 3 * 86400)
        return rate

    def picked_rate(self, rate, complexity='normal'):
        sel = quota.select(self.config, 'architecture', complexity, runner=orca_runner(rate), clock=lambda: NOW,
                           agy_runner=no_agy)['selection']
        return sel['selected'], sel['reason']

    def test_fable_ok_is_used_directly_even_if_codex_scores_higher(self):
        pools = dict(claude=(85, 85), codex=(1, 1))
        self.assertEqual(self.picked('architecture', config=self.score_mode('architecture'), **pools)[0], 'astra')
        name, why = self.picked('architecture', **pools)
        self.assertEqual(name, 'fable_high')
        self.assertIn('主选 fable_high 额度合格，按满额才降级规则直接选用', why)

    def test_fable_short_goes_to_astra(self):
        name, why = self.picked_rate(self.fable_short())
        self.assertEqual(name, 'astra')
        self.assertIn('主选 fable_high 额度不足', why)
        self.assertEqual(self.picked('architecture', claude=(99, 99))[0], 'astra')

    def test_fable_and_codex_short_goes_to_neon_high(self):
        self.assertEqual(self.picked_rate(self.fable_short(codex=(99, 99)))[0], 'neon_high')

    def test_claude_and_codex_short_goes_to_neon_high(self):
        self.assertEqual(self.picked('architecture', claude=(99, 99), codex=(99, 99))[0], 'neon_high')

    def test_fable_codex_and_gemini_short_goes_to_opus_high(self):
        self.assertEqual(self.picked_rate(self.fable_short(codex=(99, 99), gemini=(99, 99)))[0], 'opus_high')

    def test_nothing_left_blocks_and_unlisted_pool_is_not_used(self):
        res = self.select('architecture', claude=(99, 99), codex=(99, 99), gemini=(99, 99), agy_claude=(1, 1))
        self.assertIsNone(res['selection']['selected'])
        self.assertEqual(res['selection']['blocked_code'], 'quota_insufficient')
        self.assertEqual([c['profile'] for c in res['candidates']],
                         ['fable_high', 'astra', 'neon_high', 'opus_high'])
        self.assertNotIn('agy_opus_high', [c['profile'] for c in res['candidates']])


class Browser(Base):
    def test_browser_debug_claude_short_goes_straight_to_neon_xhigh(self):
        res = self.select('browser_debug', claude=(99, 99), agy_claude=(1, 1))
        self.assertEqual(res['selection']['selected'], 'neon_xhigh')
        self.assertNotIn('agy_opus_high', [c['profile'] for c in res['candidates']])
        self.assertEqual(self.picked('browser_debug', claude=(30, 80), gemini=(1, 1))[0], 'opus_xhigh')
        self.assertEqual(self.picked('browser_debug', claude=(99, 99), gemini=(99, 99))[0], 'sol_high')

    def test_browser_flow_has_no_agy_claude(self):
        res = self.select('browser_flow', gemini=(99, 99), claude=(99, 99), agy_claude=(1, 1))
        self.assertEqual([c['profile'] for c in res['candidates']], ['neon_high', 'opus_xhigh'])
        self.assertIsNone(res['selection']['selected'])

    def test_browser_check_fallback_only(self):
        self.assertEqual(self.picked('browser_check', claude=(30, 80), agy_claude=(1, 1))[0], 'sonnet_high')
        self.assertEqual(self.picked('browser_check', claude=(99, 99))[0], 'agy_sonnet_high')

    def test_browser_external_cascade(self):
        self.assertEqual(self.picked('browser_external', claude=(99, 99))[0], 'agy_sonnet_high')
        self.assertEqual(self.picked('browser_external', claude=(99, 99), agy_claude=(99, 99))[0], 'neon_high')


class ScoreModeRegression(Base):
    """Tasks without fallback_only resolve identically to score mode."""

    SCENARIOS = [dict(), dict(claude=(30, 80), agy_claude=(1, 1)), dict(claude=(99, 99)),
                 dict(gemini=(70, 85)), dict(gemini=(99, 99)), dict(claude=(5, 5), gemini=(60, 90)),
                 dict(claude=(99, 99), agy_claude=(99, 99), gemini=(99, 99))]

    def test_same_selection_as_plain_score_resolution(self):
        score_arch = self.score_architecture()
        for kind, cfg in (('architecture', score_arch), ('feature', None), ('browser_external', None),
                          ('browser_flow', None), ('bounded', None)):
            cfg = cfg or self.config
            for pools in self.SCENARIOS:
                with self.subTest(kind=kind, pools=pools):
                    res = self.select(kind, config=cfg, **pools)
                    rule = cfg['tasks'][kind]
                    self.assertNotIn('alternate_mode', rule)
                    legacy = quota.resolve(res['candidates'], quota.validate_policy(self.config['quota_policy']),
                                           prefer_primary=bool(rule.get('prefer_primary')))
                    self.assertEqual(res['selection'], legacy)

    def test_explicit_score_equals_default(self):
        score_arch = self.score_architecture()
        explicit = copy.deepcopy(score_arch)
        explicit['tasks']['architecture']['alternate_mode'] = 'score'
        explicit['tasks']['feature']['alternate_mode'] = 'score'
        for kind in ('architecture', 'feature'):
            for pools in self.SCENARIOS:
                with self.subTest(kind=kind, pools=pools):
                    self.assertEqual(self.select(kind, config=explicit, **pools)['selection'],
                                     self.select(kind, config=score_arch, **pools)['selection'])

    def test_score_vs_fallback_only_reasons(self):
        name, why = self.picked('feature', gemini=(70, 85))
        self.assertNotIn('满额才降级', why)
        name, why = self.picked('architecture', config=self.score_architecture())
        self.assertNotIn('满额才降级', why)
        name, why = self.picked('architecture')
        self.assertEqual(name, 'fable_high')
        self.assertIn('满额才降级', why)


class GuardHandoff(Base):
    def run_route_plan(self, cmd, state, active, rate):
        routes_file = self.dir / 'routes.json'
        routes_file.write_text(json.dumps(self.config))
        out, err = io.StringIO(), io.StringIO()

        def fake_orca(argv, **kw):
            return orca_runner(rate)(argv)

        argv = ['route.py'] + cmd[cmd.index('plan'):]
        with (patch.object(route, 'ROOT', self.dir),
              patch.object(qg, 'STATE', state),
              patch.object(qg, 'active_guards', return_value=active),
              patch.object(quota.time, 'time', return_value=NOW),
              patch.object(route.time, 'time', return_value=NOW),
              patch.object(quota.subprocess, 'run', side_effect=fake_orca),
              patch.object(quota, 'refresh_usage_rpc', side_effect=AssertionError('no refresh RPC')),
              patch.object(sys, 'argv', argv),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                code = route.main()
            except SystemExit as exc:
                code = exc.code
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), err.getvalue())

    def test_agy_claude_worker_hands_off_to_neon_high_not_back_to_agy(self):
        state = self.dir / 'guard'
        state.mkdir()
        meta = dict(dispatch_id='ctx_bug_agy', run_id='run_x', task_id='task_x', profile='agy_opus_high',
                    agent='antigravity', kind='bugfix', complexity='normal', worktree='id:repo::/tmp/wt',
                    worktree_path='/tmp/wt', original_spec_file='/tmp/spec.md', coordinator='term_lead')
        (state / 'ctx_bug_agy.json').write_text(json.dumps(meta))
        active = [dict(dispatch_id='ctx_bug_agy', pid=os.getppid())]
        rate = limits(claude=(99, 99), agy_claude=(100, 100))
        probed = []

        def runner(cmd, **kw):
            probed.append(cmd[cmd.index('--profile') + 1])
            return self.run_route_plan(cmd, state, active, rate)

        backend = qg.Backend(self.config, meta, state, runner=runner)
        backend.clock = lambda: NOW
        self.assertEqual(backend.plan(), 'neon_high')
        self.assertEqual(probed, ['opus_high', 'neon_high'])
        pol = quota.validate_policy(self.config['quota_policy'])
        self.assertNotEqual(quota.provider_key_for(self.config['models']['neon_high'], pol),
                            quota.provider_key_for(self.config['models']['agy_opus_high'], pol))

        probed.clear()
        rate.update(limits(claude=(99, 99), agy_claude=(100, 100), gemini=(99, 99)))
        self.assertEqual(backend.plan(), 'sol')
        self.assertEqual(probed, ['opus_high', 'neon_high', 'sol'])


class ExplicitDisabledProfile(Base):
    def test_disabled_profile_is_refused(self):
        (self.dir / 'routes.json').write_text(json.dumps(self.config))
        for kind in ('browser_flow', 'feature'):
            err = io.StringIO()
            argv = ['route.py', 'plan', '--kind', kind, '--profile', 'gemini']
            with (patch.object(route, 'ROOT', self.dir),
                  patch.object(sys, 'argv', argv), contextlib.redirect_stderr(err),
                  contextlib.redirect_stdout(io.StringIO()),
                  patch.object(quota.subprocess, 'run', side_effect=AssertionError('no Orca'))):
                with self.assertRaises(SystemExit) as cm:
                    route.main()
            with self.subTest(kind=kind):
                self.assertEqual(cm.exception.code, 2)
                self.assertIn('--profile 只能是任务', err.getvalue())
        cand = quota.evaluate_candidate('gemini', self.config['models']['gemini'], 'trial',
                                        quota.validate_policy(self.config['quota_policy']),
                                        dict(ok=True, providers={}), {'session': 1, 'weekly': 1}, NOW * MS)
        self.assertEqual(cand['status'], 'disabled')


if __name__ == '__main__':
    unittest.main()
