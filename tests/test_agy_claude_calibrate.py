"""Hermetic tests for Antigravity Claude group guard burn calibration,
per-pool dispatch thresholds, and unused-window (1 + 1970 epoch) parsing.

No real Orca, agy, terminal or worker is ever invoked.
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
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import hermetic  # noqa: F401  (must precede route/quota imports)

sys.path.insert(0, str(ROOT / 'scripts'))
import quota  # noqa: E402
import quota_guard as qg  # noqa: E402
import route  # noqa: E402
from test_quota_guard import FakeBackend  # noqa: E402

AGY_CLAUDE_KEY = 'antigravity:' + quota.AGY_CLAUDE_GROUP
NOW = 1900000000
MS = 1000
SESSION_RESET = NOW + 6000
WEEKLY_RESET = NOW + 200000


def synthetic_config():
    cfg = hermetic.read_routes()
    cfg['tasks']['feature'].update(primary='neon_high', alternate='opus_high',
                                   alternate2='agy_opus_high', alternate3='sol')
    cfg['tasks']['bugfix'].update(primary='opus_high', alternate='agy_opus_high',
                                  alternate2='neon_high', alternate3='sol', alternate_mode='fallback_only')
    cfg['tasks']['complex'].update(primary='opus_high', alternate='agy_opus_high',
                                   alternate2='neon_high', alternate3='astra',
                                   alternate_mode='fallback_only', escalation='fable_high')
    cfg['tasks']['browser_flow'].update(primary='neon_high', alternate='opus_xhigh')
    cfg['tasks']['browser_debug'].update(primary='opus_xhigh', alternate='neon_xhigh',
                                         alternate2='sol_high', alternate_mode='fallback_only')
    qp = cfg['quota_policy']
    qp['codex_session_log']['enabled'] = False
    qp['usage_refresh']['enabled'] = False
    qp['min_remaining_pp_by_pool'] = {AGY_CLAUDE_KEY: dict(session=20, weekly=13)}
    qp['quota_guard']['pools'] = ['codex', 'antigravity']
    qp['quota_guard']['default_burn_pp_per_min'] = dict(session=1.5, weekly=0.25)
    qp['quota_guard']['default_burn_pp_per_min_by_pool'] = {
        'antigravity': dict(session=0.6, weekly=0.15),
        AGY_CLAUDE_KEY: dict(session=3.25, weekly=1.63),
    }
    return cfg


def _iso(sec):
    return datetime.fromtimestamp(sec, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _win(used, minutes, reset_sec):
    return dict(usedPercent=used, windowMinutes=minutes, resetsAt=int(reset_sec * MS))


def _pool(session_used=10.0, weekly_used=10.0, age=0, extra=None):
    entry = dict(
        status='ok',
        updatedAt=int((NOW - age) * MS),
        session=_win(session_used, 300, SESSION_RESET),
        weekly=_win(weekly_used, 10080, WEEKLY_RESET),
    )
    if extra:
        entry.update(extra)
    return entry


def _agy_group_entry(session_used=10.0, weekly_used=10.0, group=quota.AGY_CLAUDE_GROUP, age=0, source='agy_quota'):
    return dict(
        status='ok',
        updatedAt=int((NOW - age) * MS),
        data_source=source,
        quota_group=group,
        session=_win(session_used, 300, SESSION_RESET),
        weekly=_win(weekly_used, 10080, WEEKLY_RESET),
    )


def _orca_payload(claude=(10, 10), codex=(10, 10), agy_buckets=None):
    limits = dict(
        claude=_pool(claude[0], claude[1], extra={'fableWeekly': _win(claude[1], 10080, WEEKLY_RESET)}),
        codex=_pool(codex[0], codex[1]),
    )
    if agy_buckets is not None:
        limits['antigravity'] = dict(status='ok', updatedAt=int(NOW * MS), buckets=agy_buckets)
    return json.dumps({
        'result': {
            'rateLimits': limits,
            'claude': {'activeAccountId': 'acct-claude'},
            'codex': {'activeAccountId': 'acct-codex'},
        }
    })


def _orca_runner(payload_str):
    def run(argv, **kw):
        assert argv in (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD), argv
        return subprocess.CompletedProcess(argv, 0, payload_str, '')
    return run


def _agy_payload(gemini_5h=(0.8, _iso(SESSION_RESET)), gemini_w=(0.8, _iso(WEEKLY_RESET)),
                 claude_5h=(0.5, _iso(SESSION_RESET)), claude_w=(0.5, _iso(WEEKLY_RESET))):
    groups = [
        {
            'name': quota.AGY_DEFAULT_GROUP,
            'buckets': [
                {'window': '5h', 'remaining_fraction': gemini_5h[0], 'reset_time': gemini_5h[1]},
                {'window': 'weekly', 'remaining_fraction': gemini_w[0], 'reset_time': gemini_w[1]},
            ],
        },
        {
            'name': quota.AGY_CLAUDE_GROUP,
            'buckets': [
                {'window': '5h', 'remaining_fraction': claude_5h[0], 'reset_time': claude_5h[1]},
                {'window': 'weekly', 'remaining_fraction': claude_w[0], 'reset_time': claude_w[1]},
            ],
        },
    ]
    return json.dumps({'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': groups}}})


def _agy_runner(payload_str):
    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, payload_str, '')
    return run


class GuardBurnCalibrationTests(unittest.TestCase):
    def setUp(self):
        self.config = synthetic_config()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(self.dir / 'state')}))

    def test_threshold_strictly_above_guard_trigger_line(self):
        cfg = qg.settings(self.config)
        thresholds = self.config['quota_policy']['min_remaining_pp_by_pool'][AGY_CLAUDE_KEY]
        for w in ('session', 'weekly'):
            burn = qg.default_burn_rate(cfg, 'antigravity', w, provider_key=AGY_CLAUDE_KEY)
            trigger_line = cfg['floor_pp'] + burn * cfg['grace_minutes']
            self.assertGreater(thresholds[w], trigger_line,
                               f'{w} threshold {thresholds[w]} must exceed guard trigger {trigger_line}')
            projected, reset_exempt, triggered = qg.window_trigger(cfg, w, thresholds[w], 1000.0, burn)
            self.assertFalse(reset_exempt)
            self.assertFalse(triggered)
            self.assertGreater(projected, cfg['floor_pp'])

    def test_default_burn_rate_lookup_order(self):
        cfg = qg.settings(self.config)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'antigravity', 'session', provider_key=AGY_CLAUDE_KEY), 3.25)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'antigravity', 'weekly', provider_key=AGY_CLAUDE_KEY), 1.63)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'antigravity', 'session', provider_key='antigravity'), 0.6)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'antigravity', 'weekly', provider_key='antigravity'), 0.15)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'antigravity', 'session', provider_key='antigravity:Other'), 0.6)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'codex', 'session', provider_key='codex'), 1.5)
        self.assertAlmostEqual(qg.default_burn_rate(cfg, 'codex', 'weekly', provider_key='codex'), 0.25)

    def test_predict_uses_distinct_rates_for_agy_claude_neon_and_codex(self):
        snap = dict(ok=True, providers={
            'codex': _pool(session_used=90.5, weekly_used=10.0),
            'antigravity': _agy_group_entry(session_used=93.2, weekly_used=10.0, group=quota.AGY_DEFAULT_GROUP),
            AGY_CLAUDE_KEY: _agy_group_entry(session_used=85.25, weekly_used=10.0, group=quota.AGY_CLAUDE_GROUP),
        })
        agy_c = qg.predict(self.config, 'antigravity', snap, NOW, profile=self.config['models']['agy_opus_high'])
        self.assertTrue(agy_c['valid'])
        self.assertEqual(agy_c['provider_key'], AGY_CLAUDE_KEY)
        self.assertAlmostEqual(agy_c['windows']['session']['burn_pp_per_min'], 3.25)
        self.assertAlmostEqual(agy_c['windows']['weekly']['burn_pp_per_min'], 1.63)
        self.assertEqual(agy_c['windows']['session']['burn_source'], 'default')
        self.assertAlmostEqual(agy_c['windows']['session']['projected_remaining_pp'], 5.0)
        self.assertEqual(agy_c['trigger_windows'], ['session'])

        snap_miss = copy.deepcopy(snap)
        snap_miss['providers'][AGY_CLAUDE_KEY]['session']['usedPercent'] = 85.24
        agy_c_miss = qg.predict(self.config, 'antigravity', snap_miss, NOW, profile=self.config['models']['agy_opus_high'])
        self.assertEqual(agy_c_miss['trigger_windows'], [])

        snap_w = copy.deepcopy(snap)
        snap_w['providers'][AGY_CLAUDE_KEY]['session']['usedPercent'] = 10.0
        snap_w['providers'][AGY_CLAUDE_KEY]['weekly']['usedPercent'] = 90.11
        agy_c_w = qg.predict(self.config, 'antigravity', snap_w, NOW, profile=self.config['models']['agy_opus_high'])
        self.assertEqual(agy_c_w['trigger_windows'], ['weekly'])
        self.assertAlmostEqual(agy_c_w['windows']['weekly']['projected_remaining_pp'], 5.0)

        neon = qg.predict(self.config, 'antigravity', snap, NOW, profile=self.config['models']['neon_high'])
        self.assertEqual(neon['provider_key'], 'antigravity')
        self.assertAlmostEqual(neon['windows']['session']['burn_pp_per_min'], 0.6)
        self.assertAlmostEqual(neon['windows']['weekly']['burn_pp_per_min'], 0.15)
        self.assertEqual(neon['trigger_windows'], ['session'])

        codex = qg.predict(self.config, 'codex', snap, NOW, profile=self.config['models']['sol'])
        self.assertEqual(codex['provider_key'], 'codex')
        self.assertAlmostEqual(codex['windows']['session']['burn_pp_per_min'], 1.5)
        self.assertAlmostEqual(codex['windows']['weekly']['burn_pp_per_min'], 0.25)
        self.assertEqual(codex['trigger_windows'], ['session'])

    def test_measured_burn_still_overrides_calibrated_default(self):
        latest = _agy_group_entry(session_used=60.0, weekly_used=30.0, age=0)
        earlier = _agy_group_entry(session_used=50.0, weekly_used=25.0, age=300)
        snap = dict(ok=True, providers={AGY_CLAUDE_KEY: latest})
        pred = qg.predict(self.config, 'antigravity', snap, NOW, samples=[earlier],
                          profile=self.config['models']['agy_opus_high'])
        self.assertEqual(pred['windows']['session']['burn_source'], 'measured')
        self.assertAlmostEqual(pred['windows']['session']['burn_pp_per_min'], 2.0)
        self.assertEqual(pred['windows']['weekly']['burn_source'], 'measured')
        self.assertAlmostEqual(pred['windows']['weekly']['burn_pp_per_min'], 1.0)

    def test_guard_reads_claude_gpt_group_not_gemini_group_for_agy_opus_high(self):
        meta = dict(
            dispatch_id='ctx_agy_claude', run_id='run_1', task_id='task_1',
            profile='agy_opus_high', agent='antigravity', kind='bugfix', complexity='normal',
            worktree='id:repo::/tmp/worktree', worktree_path='/tmp/worktree',
            original_spec_file='/tmp/orig.md', coordinator='term_lead',
        )
        backend = FakeBackend(self.dir, dispatch='ctx_agy_claude')
        backend.time = NOW
        backend.target = 'neon_high'
        guard = qg.Guard(self.config, meta, backend, self.dir)
        self.assertNotEqual(guard.pool_lock.path.name, 'handoff-antigravity.flock')

        snap_gemini_low = dict(ok=True, providers={
            'antigravity': _agy_group_entry(session_used=99.0, weekly_used=99.0, group=quota.AGY_DEFAULT_GROUP),
            AGY_CLAUDE_KEY: _agy_group_entry(session_used=20.0, weekly_used=20.0, group=quota.AGY_CLAUDE_GROUP),
        })
        self.assertEqual(guard.tick(snap_gemini_low), 'continue')
        for forbidden in ('notify:dispatch', 'stop', 'fail_task', 'start'):
            self.assertNotIn(forbidden, backend.events)
        self.assertEqual(len(guard.samples), 1)
        self.assertEqual(guard.samples[0]['quota_group'], quota.AGY_CLAUDE_GROUP)

        snap_claude_low = dict(ok=True, providers={
            'antigravity': _agy_group_entry(session_used=1.0, weekly_used=1.0, group=quota.AGY_DEFAULT_GROUP),
            AGY_CLAUDE_KEY: _agy_group_entry(session_used=86.0, weekly_used=20.0, group=quota.AGY_CLAUDE_GROUP),
        })
        self.assertEqual(guard.tick(snap_claude_low), 'handoff')
        self.assertIn('stop', backend.events)
        self.assertEqual(backend.recorded['old_profile'], 'agy_opus_high')
        self.assertEqual(backend.recorded['new_profile'], 'neon_high')

    def test_plan_warnings_use_agy_claude_calibrated_rate(self):
        cand_agy_c = dict(profile='agy_opus_high', agent='antigravity', windows=dict(
            session=dict(remaining_pp=14.5, minutes_to_reset=120),
            weekly=dict(remaining_pp=50.0, minutes_to_reset=5000)))
        cand_neon = dict(profile='neon_high', agent='antigravity', windows=dict(
            session=dict(remaining_pp=14.5, minutes_to_reset=120),
            weekly=dict(remaining_pp=50.0, minutes_to_reset=5000)))
        self.assertEqual(len(qg.plan_warnings(self.config, cand_agy_c)), 1)
        self.assertEqual(qg.plan_warnings(self.config, cand_neon), [])

    def test_status_and_dry_run_report_agy_claude_provider_key_and_rate(self):
        state = self.dir / 'guard-state'
        state.mkdir()
        meta = dict(
            dispatch_id='ctx_agy_c_stat', run_id='run_s', task_id='task_s',
            profile='agy_opus_high', agent='antigravity', provider_key=AGY_CLAUDE_KEY,
            kind='bugfix', complexity='normal', worktree='id:repo::/tmp/wt',
            worktree_path='/tmp/wt', original_spec_file='/tmp/orig.md', coordinator='term_lead',
        )
        qg.write_private(state / 'ctx_agy_c_stat.json', json.dumps(meta))
        lock = qg.DispatchLock(state, 'ctx_agy_c_stat')
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.close)
        qg.write_private(state / 'ctx_agy_c_stat-heartbeat.json',
                         json.dumps(dict(at=NOW - 5, limit_seconds=300, protection_degraded=None)))
        status = qg.status_report(state, now=NOW)
        row = status['active_guards'][0]
        self.assertEqual(row['agent'], 'antigravity')
        self.assertEqual(row['profile'], 'agy_opus_high')
        self.assertEqual(row['provider_key'], AGY_CLAUDE_KEY)

        cache_dir = self.dir / 'cache-state'
        cache_dir.mkdir()
        cached = dict(
            cache_version=quota.AGY_CACHE_VERSION,
            updatedAt=int(NOW * MS),
            session=_win(5.0, 300, SESSION_RESET),
            weekly=_win(5.0, 10080, WEEKLY_RESET),
            groups={
                quota.AGY_DEFAULT_GROUP: dict(
                    updatedAt=int(NOW * MS),
                    session=_win(5.0, 300, SESSION_RESET),
                    weekly=_win(5.0, 10080, WEEKLY_RESET),
                ),
                quota.AGY_CLAUDE_GROUP: dict(
                    updatedAt=int(NOW * MS),
                    session=_win(86.0, 300, SESSION_RESET),
                    weekly=_win(20.0, 10080, WEEKLY_RESET),
                ),
            },
        )
        (cache_dir / 'agy-quota.json').write_text(json.dumps(cached))
        buf = io.StringIO()
        orca_snap = dict(ok=True, providers={'codex': _pool(10.0, 10.0)})
        with (patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(cache_dir)}),
              patch.object(qg, 'load_config', return_value=self.config),
              patch.object(qg.quota, 'fetch_snapshot', return_value=orca_snap),
              patch.object(qg.quota.time, 'time', return_value=NOW),
              patch.object(qg.time, 'time', return_value=NOW),
              patch.object(qg.Backend, 'show', return_value=dict(worker=dict(state='ready'))),
              patch.object(qg.Backend, 'attempts', return_value=1),
              patch.object(qg.Backend, 'original', return_value='orig'),
              patch.object(qg.Backend, 'plan', return_value='neon_high'),
              contextlib.redirect_stdout(buf)):
            self.assertEqual(qg.main(['watch', '--dry-run', '--dispatch', 'ctx_agy_c_stat', '--state-dir', str(state)]), 0)
        dry = json.loads(buf.getvalue())
        self.assertIn(AGY_CLAUDE_KEY, dry['predictions'])
        self.assertNotIn('antigravity', dry['predictions'])
        pred = dry['predictions'][AGY_CLAUDE_KEY]
        self.assertTrue(pred['valid'])
        self.assertEqual(pred['trigger_windows'], ['session'])
        self.assertAlmostEqual(pred['windows']['session']['burn_pp_per_min'], 3.25)

    def test_agy_screen_decision_accepts_claude_footer(self):
        rule = '─' * 60
        term = dict(handle='term_c', connected=True, writable=True, orphaned=False,
                    agentIdentity='antigravity', incarnationId='inc_1', executionHostId='local')
        screen = dict(handle='term_c', status='running', source='screen', tail=[
            '  Done.', rule, '>', rule,
            '? for shortcuts                                      auto · Claude Opus 5.5 · high',
        ])
        res = qg.agy_screen_decision(term, screen, 'term_c')
        self.assertTrue(res['safe'], res)


class ThresholdAndUnusedWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.state_dir = self.dir / 'state'
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(self.state_dir)}))
        self.config = synthetic_config()

    def _clear_cache(self):
        (self.state_dir / 'agy-quota.json').unlink(missing_ok=True)

    def _select_via_agy(self, kind, claude=(99, 99), codex=(10, 10),
                        gemini_5h=(0.8, _iso(SESSION_RESET)), gemini_w=(0.8, _iso(WEEKLY_RESET)),
                        claude_5h=(0.5, _iso(SESSION_RESET)), claude_w=(0.15, _iso(WEEKLY_RESET)),
                        explicit_profile=None, config=None):
        self._clear_cache()
        return quota.select(
            config or self.config, kind, 'normal',
            explicit_profile=explicit_profile,
            runner=_orca_runner(_orca_payload(claude=claude, codex=codex)),
            clock=lambda: NOW,
            refresher=lambda pol, clk: dict(attempted=False, outcome='noop'),
            agy_runner=_agy_runner(_agy_payload(gemini_5h=gemini_5h, gemini_w=gemini_w,
                                                claude_5h=claude_5h, claude_w=claude_w)),
        )

    def test_bugfix_thresholds_when_claude_insufficient(self):
        res = self._select_via_agy('bugfix', claude_5h=(0.50, _iso(SESSION_RESET)), claude_w=(0.15, _iso(WEEKLY_RESET)))
        self.assertEqual(res['selection']['selected'], 'agy_opus_high')

        res_eq = self._select_via_agy('bugfix', claude_5h=(0.20, _iso(SESSION_RESET)), claude_w=(0.13, _iso(WEEKLY_RESET)))
        self.assertEqual(res_eq['selection']['selected'], 'agy_opus_high')

        res_w = self._select_via_agy('bugfix', claude_5h=(0.50, _iso(SESSION_RESET)), claude_w=(0.12, _iso(WEEKLY_RESET)))
        self.assertEqual(res_w['selection']['selected'], 'neon_high')
        agy_cand = next(c for c in res_w['candidates'] if c['profile'] == 'agy_opus_high')
        self.assertEqual(agy_cand['status'], 'insufficient')
        self.assertTrue(any('Antigravity Claude 组周额度剩余 12% 低于派发门槛 13%' in r for r in agy_cand['reasons']),
                        agy_cand['reasons'])

        res_s = self._select_via_agy('bugfix', claude_5h=(0.19, _iso(SESSION_RESET)), claude_w=(0.50, _iso(WEEKLY_RESET)))
        self.assertEqual(res_s['selection']['selected'], 'neon_high')
        agy_cand_s = next(c for c in res_s['candidates'] if c['profile'] == 'agy_opus_high')
        self.assertEqual(agy_cand_s['status'], 'insufficient')
        self.assertTrue(any('Antigravity Claude 组5 小时额度剩余 19% 低于派发门槛 20%' in r for r in agy_cand_s['reasons']),
                        agy_cand_s['reasons'])

        res_u = self._select_via_agy('bugfix', claude_5h=(1, '1970-01-01T00:00:00Z'), claude_w=(0.15, _iso(WEEKLY_RESET)))
        self.assertEqual(res_u['selection']['selected'], 'agy_opus_high')
        agy_cand_u = next(c for c in res_u['candidates'] if c['profile'] == 'agy_opus_high')
        self.assertEqual(agy_cand_u['status'], 'eligible')
        self.assertEqual(agy_cand_u['windows']['session']['remaining_pp'], 100.0)
        self.assertEqual(agy_cand_u['windows']['session']['minutes_to_reset'], 300.0)

    def test_threshold_checks_raw_remaining_before_reserves(self):
        cfg = copy.deepcopy(self.config)
        cfg['quota_policy']['reserves']['claude'] = dict(session=10, weekly=10)
        cfg['quota_policy']['min_remaining_pp_by_pool']['claude'] = dict(session=15, weekly=12)
        res = self._select_via_agy('bugfix', claude=(50, 87), config=cfg)
        self.assertEqual(res['selection']['selected'], 'opus_high')
        res2 = self._select_via_agy('bugfix', claude=(50, 89), config=cfg)
        self.assertEqual(res2['selection']['selected'], 'agy_opus_high')
        opus = next(c for c in res2['candidates'] if c['profile'] == 'opus_high')
        self.assertEqual(opus['status'], 'insufficient')
        self.assertTrue(any('低于派发门槛 12%' in r for r in opus['reasons']))

    def test_explicit_profile_below_threshold_is_blocked_with_threshold_reason(self):
        res = self._select_via_agy('bugfix', explicit_profile='agy_opus_high',
                                   claude_5h=(0.50, _iso(SESSION_RESET)), claude_w=(0.12, _iso(WEEKLY_RESET)))
        sel = res['selection']
        self.assertIsNone(sel['selected'])
        self.assertEqual(sel['blocked_code'], 'quota_insufficient')
        self.assertIn('派发门槛', sel['blocked_reason'])
        self.assertIn('低于派发门槛 13%', sel['blocked_reason'])

        routes_file = self.dir / 'routes.json'
        routes_file.write_text(json.dumps(self.config))
        out, err = io.StringIO(), io.StringIO()
        self._clear_cache()
        orca_p = _orca_payload(claude=(99, 99), codex=(10, 10), agy_buckets=[
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(10, 300, SESSION_RESET)),
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(10, 10080, WEEKLY_RESET)),
            dict(group=quota.AGY_CLAUDE_GROUP, **_win(81, 300, SESSION_RESET)),
            dict(group=quota.AGY_CLAUDE_GROUP, **_win(50, 10080, WEEKLY_RESET)),
        ])
        with (patch.object(route, 'ROOT', self.dir),
              patch.object(quota.time, 'time', return_value=NOW),
              patch.object(route.time, 'time', return_value=NOW),
              patch.object(quota.subprocess, 'run', side_effect=_orca_runner(orca_p)),
              patch.object(sys, 'argv', ['route.py', 'plan', '--kind', 'bugfix', '--profile', 'agy_opus_high']),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = route.main()
        body = json.loads(out.getvalue())
        self.assertEqual(code, 2)
        self.assertFalse(body['launchable'])
        self.assertIn('派发门槛', body['blocked_reason'])
        self.assertIn('19%', body['blocked_reason'])
        self.assertIn('低于派发门槛 20%', body['blocked_reason'])

    def test_unused_window_parsing_agy_and_orca_both_groups(self):
        now_ms = int(NOW * MS)
        raw = _agy_payload(
            gemini_5h=(1, '1970-01-01T00:00:00Z'),
            gemini_w=(1.0, '1970-01-01T00:00:00Z'),
            claude_5h=(1, '1970-01-01T00:00:00Z'),
            claude_w=(0.49, _iso(WEEKLY_RESET)),
        )
        status, parsed = quota._parse_agy_quota(raw, now_ms)
        self.assertEqual(status, 'ok')
        self.assertEqual(parsed['cache_version'], quota.AGY_CACHE_VERSION)
        self.assertEqual(parsed['groups'][quota.AGY_DEFAULT_GROUP]['session'],
                         dict(usedPercent=0.0, windowMinutes=300, resetsAt=now_ms + 300 * 60000))
        self.assertEqual(parsed['groups'][quota.AGY_DEFAULT_GROUP]['weekly'],
                         dict(usedPercent=0.0, windowMinutes=10080, resetsAt=now_ms + 10080 * 60000))
        self.assertEqual(parsed['groups'][quota.AGY_CLAUDE_GROUP]['session'],
                         dict(usedPercent=0.0, windowMinutes=300, resetsAt=now_ms + 300 * 60000))
        self.assertAlmostEqual(parsed['groups'][quota.AGY_CLAUDE_GROUP]['weekly']['usedPercent'], 51.0)

        bad_gemini = _agy_payload(gemini_5h=(0.99, '1970-01-01T00:00:00Z'))
        self.assertEqual(quota._parse_agy_quota(bad_gemini, now_ms), ('invalid', None))

        bad_claude = _agy_payload(claude_5h=(0.95, '1970-01-01T00:00:00Z'))
        st_bc, parsed_bc = quota._parse_agy_quota(bad_claude, now_ms)
        self.assertEqual(st_bc, 'ok')
        self.assertNotIn(quota.AGY_CLAUDE_GROUP, parsed_bc['groups'])

        orca_unused = _orca_payload(claude=(99, 99), agy_buckets=[
            dict(group=quota.AGY_DEFAULT_GROUP, usedPercent=0, windowMinutes=300, resetsAt=0),
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(5, 10080, WEEKLY_RESET)),
            dict(group=quota.AGY_CLAUDE_GROUP, usedPercent=0, windowMinutes=300, resetsAt=0),
            dict(group=quota.AGY_CLAUDE_GROUP, **_win(51, 10080, WEEKLY_RESET)),
        ])
        res_orca = quota.select(self.config, 'complex', 'normal', runner=_orca_runner(orca_unused), clock=lambda: NOW)
        self.assertEqual(res_orca['selection']['selected'], 'agy_opus_high')
        agy_c = next(c for c in res_orca['candidates'] if c['profile'] == 'agy_opus_high')
        self.assertEqual(agy_c['windows']['session']['remaining_pp'], 100.0)
        self.assertEqual(agy_c['windows']['session']['minutes_to_reset'], 300.0)

        orca_bad = _orca_payload(claude=(99, 99), agy_buckets=[
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(5, 300, SESSION_RESET)),
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(5, 10080, WEEKLY_RESET)),
            dict(group=quota.AGY_CLAUDE_GROUP, usedPercent=10, windowMinutes=300, resetsAt=0),
            dict(group=quota.AGY_CLAUDE_GROUP, **_win(51, 10080, WEEKLY_RESET)),
        ])
        res_bad = quota.select(self.config, 'complex', 'normal', runner=_orca_runner(orca_bad), clock=lambda: NOW)
        agy_c_bad = next(c for c in res_bad['candidates'] if c['profile'] == 'agy_opus_high')
        self.assertEqual(agy_c_bad['status'], 'unknown')

    def test_old_cache_does_not_defeat_unused_window_fix(self):
        cache_path = self.state_dir / 'agy-quota.json'
        self.state_dir.mkdir(parents=True, exist_ok=True)
        old_v1 = dict(
            updatedAt=int(NOW * MS),
            session=_win(10, 300, SESSION_RESET),
            weekly=_win(10, 10080, WEEKLY_RESET),
            groups={
                quota.AGY_DEFAULT_GROUP: dict(
                    updatedAt=int(NOW * MS),
                    session=_win(10, 300, SESSION_RESET),
                    weekly=_win(10, 10080, WEEKLY_RESET),
                )
            },
        )
        cache_path.write_text(json.dumps(old_v1))
        agy_mock = Mock(side_effect=_agy_runner(
            _agy_payload(claude_5h=(1, '1970-01-01T00:00:00Z'), claude_w=(0.49, _iso(WEEKLY_RESET)))
        ))
        res = quota.select(
            self.config, 'complex', 'normal',
            runner=_orca_runner(_orca_payload(claude=(99, 99))),
            clock=lambda: NOW,
            refresher=lambda pol, clk: dict(attempted=False, outcome='noop'),
            agy_runner=agy_mock,
        )
        self.assertEqual(agy_mock.call_count, 1)
        self.assertEqual(res['selection']['selected'], 'agy_opus_high')
        written = json.loads(cache_path.read_text())
        self.assertEqual(written['cache_version'], quota.AGY_CACHE_VERSION)
        self.assertIn(quota.AGY_CLAUDE_GROUP, written['groups'])

        cache_path.write_text(json.dumps(dict(failedAt=int((NOW - 10) * MS))))
        agy_mock.reset_mock()
        res2 = quota.select(
            self.config, 'complex', 'normal',
            runner=_orca_runner(_orca_payload(claude=(99, 99))),
            clock=lambda: NOW,
            refresher=lambda pol, clk: dict(attempted=False, outcome='noop'),
            agy_runner=agy_mock,
        )
        self.assertEqual(agy_mock.call_count, 1)
        self.assertEqual(res2['selection']['selected'], 'agy_opus_high')

    def test_guard_handoff_target_skips_agy_claude_below_threshold(self):
        state = self.dir / 'guard'
        state.mkdir()
        meta = dict(
            dispatch_id='ctx_neon_ho', run_id='run_ho', task_id='task_ho',
            profile='neon_high', agent='antigravity', kind='feature', complexity='normal',
            worktree='id:repo::/tmp/worktree', worktree_path='/tmp/worktree',
            original_spec_file='/tmp/orig.md', coordinator='term_lead',
        )
        (state / 'ctx_neon_ho.json').write_text(json.dumps(meta))
        active = [dict(dispatch_id='ctx_neon_ho', pid=os.getppid())]
        routes_file = self.dir / 'routes.json'
        routes_file.write_text(json.dumps(self.config))

        def make_orca(agy_c_session_used, agy_c_weekly_used):
            return _orca_payload(claude=(99, 99), codex=(10, 10), agy_buckets=[
                dict(group=quota.AGY_DEFAULT_GROUP, **_win(95, 300, SESSION_RESET)),
                dict(group=quota.AGY_DEFAULT_GROUP, **_win(10, 10080, WEEKLY_RESET)),
                dict(group=quota.AGY_CLAUDE_GROUP, **_win(agy_c_session_used, 300, SESSION_RESET)),
                dict(group=quota.AGY_CLAUDE_GROUP, **_win(agy_c_weekly_used, 10080, WEEKLY_RESET)),
            ])

        def run_plan(orca_text):
            probed = []
            def runner(cmd, **kw):
                probed.append(cmd[cmd.index('--profile') + 1])
                out, err = io.StringIO(), io.StringIO()
                argv = ['route.py'] + cmd[cmd.index('plan'):]
                with (patch.object(route, 'ROOT', self.dir),
                      patch.object(qg, 'STATE', state),
                      patch.object(qg, 'active_guards', return_value=active),
                      patch.object(quota.time, 'time', return_value=NOW),
                      patch.object(route.time, 'time', return_value=NOW),
                      patch.object(quota.subprocess, 'run', side_effect=_orca_runner(orca_text)),
                      patch.object(sys, 'argv', argv),
                      contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                    try:
                        code = route.main()
                    except SystemExit as exc:
                        code = exc.code
                return subprocess.CompletedProcess(cmd, code, out.getvalue(), err.getvalue())
            backend = qg.Backend(self.config, meta, state, runner=runner)
            backend.clock = lambda: NOW
            return backend.plan(), probed

        target, probed = run_plan(make_orca(50, 88))
        self.assertEqual(target, 'sol')
        self.assertEqual(probed, ['opus_high', 'agy_opus_high', 'sol'])

        target_ok, probed_ok = run_plan(make_orca(50, 85))
        self.assertEqual(target_ok, 'agy_opus_high')
        self.assertEqual(probed_ok, ['opus_high', 'agy_opus_high'])

    def test_regression_pools_without_threshold_are_unchanged(self):
        cfg_without = copy.deepcopy(self.config)
        cfg_without['quota_policy'].pop('min_remaining_pp_by_pool', None)
        orca_p = _orca_payload(claude=(25, 40), codex=(20, 30), agy_buckets=[
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(30, 300, SESSION_RESET)),
            dict(group=quota.AGY_DEFAULT_GROUP, **_win(20, 10080, WEEKLY_RESET)),
            dict(group=quota.AGY_CLAUDE_GROUP, **_win(40, 300, SESSION_RESET)),
            dict(group=quota.AGY_CLAUDE_GROUP, **_win(40, 10080, WEEKLY_RESET)),
        ])
        for kind in ('bounded', 'mechanical', 'browser_flow', 'browser_debug', 'feature'):
            with self.subTest(kind=kind):
                r1 = quota.select(self.config, kind, 'normal', runner=_orca_runner(orca_p), clock=lambda: NOW)
                r2 = quota.select(cfg_without, kind, 'normal', runner=_orca_runner(orca_p), clock=lambda: NOW)
                self.assertEqual(r1['selection'], r2['selection'])
                for c1, c2 in zip(r1['candidates'], r2['candidates']):
                    if quota.provider_key_for(self.config['models'][c1['profile']],
                                              quota.validate_policy(self.config['quota_policy'])) != AGY_CLAUDE_KEY:
                        self.assertEqual(c1, c2)

    def test_config_validation_rejects_invalid_thresholds(self):
        bad_cases = [
            'not-a-dict',
            {AGY_CLAUDE_KEY: {'session': -1}},
            {AGY_CLAUDE_KEY: {'weekly': -0.01}},
            {AGY_CLAUDE_KEY: {'session': 100.1}},
            {AGY_CLAUDE_KEY: {'weekly': 101}},
            {AGY_CLAUDE_KEY: {'session': True}},
            {AGY_CLAUDE_KEY: {'session': float('nan')}},
            {AGY_CLAUDE_KEY: {}},
            {AGY_CLAUDE_KEY: {'monthly': 10}},
            {'unknown_pool': {'session': 10}},
            {'antigravity:Unknown Group': {'session': 10}},
            {'agy_opus_high': {'session': 10}},
            {'': {'session': 10}},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                cfg = copy.deepcopy(self.config)
                cfg['quota_policy']['min_remaining_pp_by_pool'] = bad
                with self.assertRaises(quota.PolicyError):
                    quota.validate_policy(cfg['quota_policy'])

        cfg_ok = copy.deepcopy(self.config)
        cfg_ok['quota_policy']['min_remaining_pp_by_pool'] = {
            AGY_CLAUDE_KEY: {'session': 0, 'weekly': 100},
            'antigravity': {'session': 5},
            'codex': {'weekly': 10},
            'claude': {'session': 5, 'weekly': 5},
        }
        pol = quota.validate_policy(cfg_ok['quota_policy'])
        self.assertEqual(pol['min_remaining'][AGY_CLAUDE_KEY], {'session': 0.0, 'weekly': 100.0})


if __name__ == '__main__':
    unittest.main()
