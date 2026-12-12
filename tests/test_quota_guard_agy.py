"""Hermetic tests for extending quota_guard to the Antigravity (Gemini) account pool.

No real Orca, agy, terminal or worker is ever launched.
"""
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import hermetic  # noqa: F401  (must precede route/quota imports to isolate state and disable real agy)

sys.path.insert(0, str(ROOT / 'scripts'))
import quota  # noqa: E402
import quota_guard as qg  # noqa: E402
import route  # noqa: E402
from test_quota_guard import FakeBackend, worker  # noqa: E402


def build_agy_guard_config():
    cfg = hermetic.read_routes()
    cfg['tasks']['feature'].update(
        primary='neon_high', alternate='opus_high', alternate2='agy_opus_high', alternate3='sol',
        trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['bugfix'].update(
        primary='opus_high', alternate='agy_opus_high', alternate2='neon_high', alternate3='sol',
        alternate_mode='fallback_only', trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    qg_cfg = cfg['quota_policy']['quota_guard']
    qg_cfg['pools'] = ['codex', 'antigravity']
    qg_cfg['default_burn_pp_per_min'] = dict(session=1.5, weekly=0.25)
    qg_cfg['default_burn_pp_per_min_by_pool'] = {
        'antigravity': dict(session=0.6, weekly=0.15),
        'antigravity:Claude and GPT models': dict(session=3.25, weekly=1.63),
    }
    return cfg


SYNTHETIC_CONFIG = build_agy_guard_config()
NOW = 1900000000
SESSION_RESET = NOW + 6000
WEEKLY_RESET = NOW + 100000
HANDLE = 'term_agy_test'
INC = 'inc_agy_1'

AGY_RULE = '─' * 86
AGY_IDLE_UI = [
    '  • 验证：全部测试通过。',
    AGY_RULE,
    '>',
    AGY_RULE,
    '? for shortcuts                                            auto · Gemini 4 Neon · high',
]
AGY_WORKING_UI = [
    '○ Thought for 25.2s (Inspecting files...)',
    '● Ran 3 commands',
    '⣟  Running command... 1s',
    '└ Tip: Use /model to switch between available models.',
    AGY_RULE,
    '>',
    AGY_RULE,
    'esc to cancel                                             auto · Gemini 4 Neon · xhigh',
]
CODEX_UI = [
    '• Working (1m 00s • esc to interrupt)',
    '› Ask Codex to do anything',
    '  GPT-6.2-Sol high · ~/project · task',
    '  ? for shortcuts       ⚠ 4 warnings · f2 to view',
]


def agy_terminal(**changes):
    return dict(dict(handle=HANDLE, connected=True, writable=True, orphaned=False,
                     agentIdentity='antigravity', incarnationId=INC, executionHostId='local'), **changes)


def agy_screen(lines=None, **changes):
    return dict(dict(handle=HANDLE, status='running', source='screen',
                     tail=list(AGY_IDLE_UI if lines is None else lines)), **changes)


def agy_provider(used=94.0, weekly=10.0, age=0, session_reset=SESSION_RESET, weekly_reset=WEEKLY_RESET,
                 source='agy_quota', status='ok'):
    return dict(
        status=status,
        updatedAt=(NOW - age) * 1000,
        data_source=source,
        quota_group='Gemini Models',
        session=dict(usedPercent=used, windowMinutes=300, resetsAt=session_reset * 1000),
        weekly=dict(usedPercent=weekly, windowMinutes=10080, resetsAt=weekly_reset * 1000),
    )


def agy_snapshot(*args, agy_status='ok', **kwargs):
    return dict(ok=True, providers={'antigravity': agy_provider(*args, **kwargs)}, agy_quota_status=agy_status)


def agy_quota_payload(now_sec=NOW, session_remaining=0.8, weekly_remaining=0.9,
                      session_reset_offset=3600, weekly_reset_offset=100800):
    s_reset = datetime.fromtimestamp(now_sec + session_reset_offset, timezone.utc).isoformat()
    w_reset = datetime.fromtimestamp(now_sec + weekly_reset_offset, timezone.utc).isoformat()
    return {
        'status': 'SUCCESS',
        'command': {
            'data': {
                'groups': [
                    {
                        'name': 'Claude and GPT models',
                        'buckets': [
                            {'window': '5h', 'remaining_fraction': 0.01, 'reset_time': s_reset},
                            {'window': 'weekly', 'remaining_fraction': 0.01, 'reset_time': w_reset},
                        ],
                    },
                    {
                        'name': 'Gemini Models',
                        'buckets': [
                            {'window': '5h', 'remaining_fraction': session_remaining, 'reset_time': s_reset},
                            {'window': 'weekly', 'remaining_fraction': weekly_remaining, 'reset_time': w_reset},
                        ],
                    },
                ],
            },
        },
    }


def agy_meta(**over):
    base = dict(
        dispatch_id='ctx_agy_old',
        run_id='run_agy',
        task_id='task_agy',
        profile='neon_high',
        agent='antigravity',
        kind='feature',
        complexity='normal',
        worktree='id:repo::/tmp/worktree',
        worktree_path='/tmp/worktree',
        original_spec_file='/tmp/original.md',
        coordinator='term_lead',
    )
    base.update(over)
    return base


def agy_unknown_view():
    view = worker('start_unknown', dispatch='pending')
    view['worker'].update(
        stage='turn_start_unobserved',
        agentTerminalHandle=HANDLE,
        lastError="Dispatch input was written, but antigravity's turn start was not observed.",
    )
    view['terminal'] = agy_terminal()
    view['dispatch']['processIncarnation'] = 'repo::/tmp/worktree@@pty:' + INC
    return view


def pool_entry(used=10.0, weekly=10.0, age=0, now_sec=NOW, extra=None):
    entry = dict(
        status='ok',
        updatedAt=(now_sec - age) * 1000,
        session=dict(usedPercent=used, windowMinutes=300, resetsAt=(now_sec + 6000) * 1000),
        weekly=dict(usedPercent=weekly, windowMinutes=10080, resetsAt=(now_sec + 100000) * 1000),
    )
    if extra:
        entry.update(extra)
    return entry


def gemini_orca_entry(used=10.0, weekly=10.0, age=0, now_sec=NOW):
    return dict(
        status='ok',
        updatedAt=(now_sec - age) * 1000,
        buckets=[
            dict(group='Gemini Models', usedPercent=used, windowMinutes=300, resetsAt=(now_sec + 6000) * 1000),
            dict(group='Gemini Models', usedPercent=weekly, windowMinutes=10080, resetsAt=(now_sec + 100000) * 1000),
        ],
    )


class PerPoolRatesAndProtection(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(SYNTHETIC_CONFIG)

    def test_protected_pools_respect_configuration(self):
        cfg = qg.settings(self.config)
        self.assertTrue(qg.protected(cfg, 'codex'))
        self.assertTrue(qg.protected(cfg, 'antigravity'))
        self.assertFalse(qg.protected(cfg, 'claude'))

    def test_per_pool_burn_rates_apply_distinctly_to_antigravity_and_codex(self):
        agy_hit = qg.predict(self.config, 'antigravity', agy_snapshot(used=93.2, weekly=10), NOW)
        agy_miss = qg.predict(self.config, 'antigravity', agy_snapshot(used=93.1, weekly=10), NOW)
        self.assertEqual(agy_hit['trigger_windows'], ['session'])
        self.assertAlmostEqual(agy_hit['windows']['session']['burn_pp_per_min'], 0.6)
        self.assertEqual(agy_hit['windows']['session']['burn_source'], 'default')
        self.assertAlmostEqual(agy_hit['windows']['session']['projected_remaining_pp'], 5.0)
        self.assertEqual(agy_miss['trigger_windows'], [])

        agy_w_hit = qg.predict(self.config, 'antigravity', agy_snapshot(used=10, weekly=94.55), NOW)
        agy_w_miss = qg.predict(self.config, 'antigravity', agy_snapshot(used=10, weekly=94.54), NOW)
        self.assertEqual(agy_w_hit['trigger_windows'], ['weekly'])
        self.assertAlmostEqual(agy_w_hit['windows']['weekly']['burn_pp_per_min'], 0.15)
        self.assertEqual(agy_w_miss['trigger_windows'], [])

        codex_snap = dict(ok=True, providers={'codex': pool_entry(used=90.5, weekly=10)})
        codex_hit = qg.predict(self.config, 'codex', codex_snap, NOW)
        self.assertEqual(codex_hit['trigger_windows'], ['session'])
        self.assertAlmostEqual(codex_hit['windows']['session']['burn_pp_per_min'], 1.5)
        self.assertAlmostEqual(codex_hit['windows']['weekly']['burn_pp_per_min'], 0.25)

        self.assertEqual(qg.predict(self.config, 'codex',
                                    dict(ok=True, providers={'codex': pool_entry(used=92.0)}), NOW)['trigger_windows'],
                         ['session'])
        self.assertEqual(qg.predict(self.config, 'antigravity',
                                    agy_snapshot(used=92.0), NOW)['trigger_windows'], [])

    def test_plan_warnings_use_per_pool_rate(self):
        cand_hit = dict(agent='antigravity', windows=dict(
            session=dict(remaining_pp=6.8, minutes_to_reset=120),
            weekly=dict(remaining_pp=50, minutes_to_reset=5000)))
        cand_miss = dict(agent='antigravity', windows=dict(
            session=dict(remaining_pp=7.0, minutes_to_reset=120),
            weekly=dict(remaining_pp=50, minutes_to_reset=5000)))
        self.assertEqual(len(qg.plan_warnings(self.config, cand_hit)), 1)
        self.assertIn('session 剩余 6.8 点', qg.plan_warnings(self.config, cand_hit)[0])
        self.assertEqual(qg.plan_warnings(self.config, cand_miss), [])

    def test_reset_exemption_matches_codex_for_antigravity(self):
        exempt = qg.predict(self.config, 'antigravity', agy_snapshot(used=99.0, session_reset=NOW + 180), NOW)
        self.assertEqual(exempt['trigger_windows'], [])
        self.assertTrue(exempt['windows']['session']['reset_exempt'])

        triggered = qg.predict(self.config, 'antigravity', agy_snapshot(used=99.0, session_reset=NOW + 181), NOW)
        self.assertEqual(triggered['trigger_windows'], ['session'])
        self.assertFalse(triggered['windows']['session']['reset_exempt'])

        weekly_only = qg.predict(self.config, 'antigravity',
                                 agy_snapshot(used=99.0, weekly=99.0, session_reset=NOW + 120), NOW)
        self.assertEqual(weekly_only['trigger_windows'], ['weekly'])

    def test_cache_age_up_to_300s_is_valid_and_past_stale_is_unknown(self):
        cached_300 = qg.predict(self.config, 'antigravity', agy_snapshot(used=50.0, age=300), NOW)
        self.assertTrue(cached_300['valid'])
        self.assertAlmostEqual(cached_300['data_age_minutes'], 5.0)
        self.assertEqual(cached_300['data_source'], 'agy_quota')
        fresh = qg.predict(self.config, 'antigravity', agy_snapshot(used=50.0, age=0), NOW)
        self.assertEqual(cached_300['windows']['session']['projected_remaining_pp'],
                         fresh['windows']['session']['projected_remaining_pp'])

        stale = qg.predict(self.config, 'antigravity', agy_snapshot(used=99.0, age=901), NOW)
        self.assertFalse(stale['valid'])
        self.assertEqual(stale['trigger_windows'], [])

    def test_invalid_per_pool_burn_settings_are_rejected(self):
        for bad in (
            'antigravity',
            {'': {'session': 0.6}},
            {'antigravity': {}},
            {'antigravity': {'session': 0}},
            {'antigravity': {'session': -0.5}},
            {'antigravity': {'monthly': 0.5}},
            {'antigravity': {'session': True}},
            {'antigravity': {'session': float('inf')}},
        ):
            with self.subTest(bad=bad):
                cfg = copy.deepcopy(self.config)
                cfg['quota_policy']['quota_guard']['default_burn_pp_per_min_by_pool'] = bad
                with self.assertRaises(ValueError):
                    qg.settings(cfg)


class StartAndRegistration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(os.path.realpath(tmp.name))
        self.state = self.dir / 'state'
        self.wt = self.dir / 'wt'
        (self.wt / '.git').mkdir(parents=True)
        self.spec = self.dir / 'spec.md'
        self.spec.write_text('Implement feature with observable checks')
        self.config = copy.deepcopy(SYNTHETIC_CONFIG)
        self.config['quota_policy']['codex_session_log']['enabled'] = False
        self.calls = []

    def run_start(self, profile, extra_args=None):
        self.calls.clear()
        plan_cfg = self.config
        wid = 'repo::%s' % self.wt
        worker_show = {
            'ok': True,
            'result': {
                'worker': {'worktreeId': wid},
                'terminal': {'handle': HANDLE, 'worktreeId': wid, 'worktreePath': str(self.wt), 'executionHostId': 'local'},
                'dispatch': {'hostScope': {'kind': 'local'}},
            },
        }
        dispatch_show = {'ok': True, 'result': {'dispatch': {'creator_handle': 'term_lead'}}}
        start_receipt = {'ok': True, 'result': {'dispatchId': 'ctx_agy_new', 'taskId': 'task_agy_new', 'state': 'ready'}}
        limits = {
            'claude': pool_entry(used=10, weekly=10, extra={'fableWeekly': dict(usedPercent=10, windowMinutes=10080, resetsAt=(NOW + 100000) * 1000)}),
            'codex': pool_entry(used=10, weekly=10),
            'antigravity': gemini_orca_entry(used=10, weekly=10),
        }

        def fake_run(argv, **kwargs):
            self.calls.append(list(argv))
            if argv in (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD):
                return subprocess.CompletedProcess(argv, 0, json.dumps({'result': {'rateLimits': limits}}), '')
            if 'worker-start' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(start_receipt), '')
            if 'worker-show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(worker_show), '')
            if 'dispatch-show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(dispatch_show), '')
            raise AssertionError('unexpected command: %r' % (argv,))

        argv = ['route.py', 'start', '--kind', 'feature', '--complexity', 'normal', '--profile', profile,
                '--run', 'run_agy', '--spec-file', str(self.spec), '--worktree', 'id:' + wid, '--from', 'term_lead']
        if extra_args:
            argv += list(extra_args)

        routes_copy = self.dir / 'routes.json'
        routes_copy.write_text(json.dumps(plan_cfg))
        out, err = io.StringIO(), io.StringIO()
        spawned = []

        def fake_spawn(meta, state=qg.STATE):
            spawned.append(dict(meta))
            return dict(started=True, pid=42424, log=str(Path(state) / (meta['dispatch_id'] + '.log')))

        with (patch.object(route, 'ROOT', self.dir),
              patch.object(qg, 'STATE', self.state),
              patch.object(qg, 'spawn_guard', side_effect=fake_spawn),
              patch.object(quota.time, 'time', return_value=NOW),
              patch.object(route.time, 'time', return_value=NOW),
              patch.object(route.subprocess, 'run', side_effect=fake_run),
              patch.object(quota.subprocess, 'run', side_effect=fake_run),
              patch.object(qg.subprocess, 'run', side_effect=fake_run),
              patch.object(route, 'log_start'),
              patch.object(sys, 'argv', argv),
              contextlib.redirect_stdout(out),
              contextlib.redirect_stderr(err)):
            code = route.main()
        return code, out.getvalue(), err.getvalue(), spawned

    def test_antigravity_start_appends_mandatory_entry_and_spawns_guard(self):
        code, _, err, spawned = self.run_start('neon_high')
        self.assertEqual(code, 0)
        ws = next(c for c in self.calls if 'worker-start' in c)
        self.assertEqual(ws[ws.index('--agent') + 1], 'antigravity')
        spec_sent = ws[ws.index('--spec') + 1]
        self.assertIn('额度交接入口（每次接单、任何动作前必须读取）：', spec_sent)
        self.assertEqual(len(spawned), 1)
        self.assertEqual((spawned[0]['agent'], spawned[0]['profile'], spawned[0]['dispatch_id']),
                         ('antigravity', 'neon_high', 'ctx_agy_new'))
        self.assertTrue(Path(spawned[0]['context_file']).is_file())
        self.assertTrue(Path(spawned[0]['original_spec_file']).is_file())
        self.assertIn(spawned[0]['context_file'], spec_sent)
        guard_line = next(json.loads(line)['quota_guard'] for line in err.splitlines()
                          if line.startswith('{"quota_guard"'))
        self.assertTrue(guard_line['started'])

    def test_pools_without_antigravity_does_not_append_entry_or_spawn_guard(self):
        self.config['quota_policy']['quota_guard']['pools'] = ['codex']
        code, _, err, spawned = self.run_start('neon_high')
        self.assertEqual(code, 0)
        ws = next(c for c in self.calls if 'worker-start' in c)
        spec_sent = ws[ws.index('--spec') + 1]
        self.assertNotIn('额度交接入口', spec_sent)
        self.assertEqual(spawned, [])
        self.assertFalse(self.state.exists())
        guard_line = next(json.loads(line)['quota_guard'] for line in err.splitlines()
                          if line.startswith('{"quota_guard"'))
        self.assertFalse(guard_line['started'])


class AgySnapshotCacheAndConcurrency(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(self.state_dir)}))
        self.config = copy.deepcopy(SYNTHETIC_CONFIG)
        self.pol = quota.validate_policy(self.config['quota_policy'])
        self.now = NOW
        self.orca_runner = Mock(side_effect=lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, json.dumps({'result': {'rateLimits': {}}})))

    def test_fresh_snapshot_uses_agy_cache_and_skips_orca_refresh_when_missing(self):
        agy_calls = []

        def fake_agy(cmd, **kw):
            agy_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(agy_quota_payload(self.now, 0.06, 0.90)), '')

        refresher = Mock(side_effect=AssertionError('missing antigravity must not burn shared Orca refresh slot'))
        snap1 = quota.fresh_snapshot(self.pol, ['antigravity'], runner=self.orca_runner,
                                     clock=lambda: self.now, refresher=refresher, agy_runner=fake_agy)
        self.assertEqual(snap1['agy_quota_status'], 'ok')
        self.assertEqual(len(agy_calls), 1)
        refresher.assert_not_called()

        pred1 = qg.predict(self.config, 'antigravity', snap1, self.now)
        self.assertTrue(pred1['valid'])
        self.assertEqual(pred1['data_source'], 'agy_quota')
        self.assertEqual(pred1['trigger_windows'], ['session'])

        self.now += 299
        snap2 = quota.fresh_snapshot(self.pol, ['antigravity'], runner=self.orca_runner,
                                     clock=lambda: self.now, refresher=refresher, agy_runner=fake_agy)
        self.assertEqual(snap2['agy_quota_status'], 'cached')
        self.assertEqual(len(agy_calls), 1)
        pred2 = qg.predict(self.config, 'antigravity', snap2, self.now)
        self.assertTrue(pred2['valid'])
        self.assertAlmostEqual(pred2['data_age_minutes'], 299 / 60, places=2)

        self.now += 2
        snap3 = quota.fresh_snapshot(self.pol, ['antigravity'], runner=self.orca_runner,
                                     clock=lambda: self.now, refresher=refresher, agy_runner=fake_agy)
        self.assertEqual(snap3['agy_quota_status'], 'ok')
        self.assertEqual(len(agy_calls), 2)

    def test_concurrent_guards_share_lock_and_invoke_agy_only_once(self):
        agy_calls = []
        entered = threading.Event()
        release = threading.Event()

        def slow_agy(cmd, **kw):
            agy_calls.append(cmd)
            entered.set()
            release.wait(timeout=5)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(agy_quota_payload(self.now, 0.50, 0.80)), '')

        results = {}
        errors = []
        refresher = Mock(side_effect=AssertionError('must not refresh Orca'))

        def worker_fetch(name):
            try:
                results[name] = quota.fresh_snapshot(
                    self.pol, ['antigravity'], runner=self.orca_runner,
                    clock=lambda: self.now, refresher=refresher, agy_runner=slow_agy)
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker_fetch, args=('g1',))
        t2 = threading.Thread(target=worker_fetch, args=('g2',))
        t1.start()
        self.assertTrue(entered.wait(timeout=5))
        t2.start()
        time.sleep(0.15)
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(len(agy_calls), 1, 'concurrent guards must invoke agy only once')
        self.assertEqual({results['g1']['agy_quota_status'], results['g2']['agy_quota_status']}, {'ok', 'cached'})
        for name in ('g1', 'g2'):
            pred = qg.predict(self.config, 'antigravity', results[name], self.now)
            self.assertTrue(pred['valid'])
            self.assertAlmostEqual(pred['windows']['session']['remaining_pp'], 50.0)

    def test_watch_skips_slow_snapshot_when_worker_already_settled(self):
        dir_path = self.state_dir / 'guard'
        backend = FakeBackend(dir_path, dispatch='ctx_agy_old')
        backend.views = [worker('succeeded')]
        guard = qg.Guard(self.config, agy_meta(), backend, dir_path)
        fetch = Mock(side_effect=AssertionError('settled worker must not block on agy snapshot'))
        code = qg.watch(guard, agy_meta(), backend, lambda: self.config, fetch)
        self.assertEqual(code, 0)
        fetch.assert_not_called()

    def test_agy_quota_failure_or_unknown_degrades_and_alerts_without_handoff(self):
        dir_path = self.state_dir / 'guard'
        backend = FakeBackend(dir_path, dispatch='ctx_agy_old')
        backend.time = NOW
        guard = qg.Guard(self.config, agy_meta(), backend, dir_path)
        failing_agy = Mock(side_effect=subprocess.TimeoutExpired('agy', 45))
        refresher = Mock(side_effect=AssertionError('must not refresh Orca'))

        snap = quota.fresh_snapshot(self.pol, ['antigravity'], runner=self.orca_runner,
                                    clock=lambda: backend.time, refresher=refresher, agy_runner=failing_agy)
        self.assertEqual(snap['agy_quota_status'], 'timeout')
        self.assertEqual(guard.tick(snap), 'continue')
        self.assertEqual(backend.bodies('dispatch:'), [])
        self.assertNotIn('stop', backend.events)
        self.assertNotIn('fail_task', backend.events)
        self.assertNotIn('start', backend.events)
        self.assertIn('agy 额度状态：timeout', backend.bodies('run:')[0])
        self.assertIn('没有保护', backend.bodies('run:')[0])

        backend.time += qg.NO_DATA_ALERT_SECONDS + 1
        snap_retry_wait = dict(ok=True, providers={}, agy_quota_status='retry_wait')
        self.assertEqual(guard.tick(snap_retry_wait), 'continue')
        highs = [body for _, body, high in backend.sent if high]
        self.assertEqual(len(highs), 1)
        self.assertIn('agy /quota', highs[0])
        self.assertNotIn('stop', backend.events)
        self.assertNotIn('fail_task', backend.events)


class AgyHandoffTargetsAndTakeover(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(self.dir / 'routing-state')}))
        self.config = copy.deepcopy(SYNTHETIC_CONFIG)
        self.config['quota_policy']['codex_session_log']['enabled'] = False
        self.limits = {
            'claude': pool_entry(used=10, weekly=10, extra={'fableWeekly': dict(usedPercent=10, windowMinutes=10080, resetsAt=(NOW + 100000) * 1000)}),
            'codex': pool_entry(used=10, weekly=10),
            'antigravity': gemini_orca_entry(used=95, weekly=10),
        }

    def run_route_plan(self, cmd, state_dir, active_list):
        """Execute route.main() in-process against fake Orca limits, returning CompletedProcess."""
        routes_file = self.dir / 'routes.json'
        routes_file.write_text(json.dumps(self.config))
        out, err = io.StringIO(), io.StringIO()

        def fake_orca(argv, **kw):
            self.assertIn(argv, (quota.ORCA_ACCOUNT_CMD, quota.ORCA_PATH_ACCOUNT_CMD))
            payload = {
                'result': {
                    'rateLimits': self.limits,
                    'claude': {'activeAccountId': 'acct-claude'},
                    'codex': {'activeAccountId': 'acct-codex'},
                },
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), '')

        argv = ['route.py'] + cmd[cmd.index('plan'):]
        with (patch.object(route, 'ROOT', self.dir),
              patch.object(qg, 'STATE', state_dir),
              patch.object(qg, 'active_guards', return_value=active_list),
              patch.object(quota.time, 'time', return_value=NOW),
              patch.object(route.time, 'time', return_value=NOW),
              patch.object(quota.subprocess, 'run', side_effect=fake_orca),
              patch.object(sys, 'argv', argv),
              contextlib.redirect_stdout(out),
              contextlib.redirect_stderr(err)):
            try:
                code = route.main()
            except SystemExit as exc:
                code = exc.code
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), err.getvalue())

    def test_feature_antigravity_hands_off_to_opus_high_then_alternate2_sol(self):
        state = self.dir / 'guard'
        state.mkdir()
        meta = agy_meta(kind='feature', profile='neon_high', dispatch_id='ctx_feat')
        (state / 'ctx_feat.json').write_text(json.dumps(meta))
        active = [dict(dispatch_id='ctx_feat', pid=os.getppid())]
        probed = []

        def runner(cmd, **kw):
            probed.append(cmd[cmd.index('--profile') + 1])
            return self.run_route_plan(cmd, state, active)

        backend = qg.Backend(self.config, meta, state, runner=runner)
        backend.clock = lambda: NOW
        self.assertEqual(backend.plan(), 'opus_high')
        self.assertEqual(probed, ['opus_high'])

        probed.clear()
        self.limits['claude'] = pool_entry(used=99, weekly=10)
        self.assertEqual(backend.plan(), 'sol')
        self.assertEqual(probed, ['opus_high', 'agy_opus_high', 'sol'])

    def test_bugfix_antigravity_alternate_hands_off_to_opus_high_or_sol(self):
        state = self.dir / 'guard'
        state.mkdir()
        meta = agy_meta(kind='bugfix', profile='neon_high', dispatch_id='ctx_bug')
        (state / 'ctx_bug.json').write_text(json.dumps(meta))
        active = [dict(dispatch_id='ctx_bug', pid=os.getppid())]
        probed = []

        def runner(cmd, **kw):
            probed.append(cmd[cmd.index('--profile') + 1])
            return self.run_route_plan(cmd, state, active)

        backend = qg.Backend(self.config, meta, state, runner=runner)
        backend.clock = lambda: NOW
        self.assertEqual(backend.plan(), 'opus_high')
        self.assertEqual(probed, ['opus_high'])

        probed.clear()
        self.limits['claude'] = pool_entry(used=99, weekly=10)
        self.assertEqual(backend.plan(), 'sol')
        self.assertEqual(probed, ['opus_high', 'agy_opus_high', 'sol'])

    def test_takeover_constraints_for_antigravity_guard(self):
        state = self.dir / 'guard'
        state.mkdir()
        meta = agy_meta(kind='feature', profile='neon_high', dispatch_id='ctx_take')
        (state / 'ctx_take.json').write_text(json.dumps(meta))
        active = [dict(dispatch_id='ctx_take', pid=os.getppid())]

        def plan_with(profile):
            cmd = [sys.executable, str(ROOT / 'scripts/route.py'), 'plan', '--kind', 'feature',
                   '--complexity', 'normal', '--profile', profile, '--quota-guard-takeover', 'ctx_take']
            proc = self.run_route_plan(cmd, state, active)
            return proc.returncode, json.loads(proc.stdout)

        code, out = plan_with('neon_high')
        self.assertEqual((code, out['launchable']), (2, False))
        self.assertIn('其他账户池', out['blocked_reason'])

        code, out = plan_with('carbon_high')
        self.assertEqual((code, out['launchable']), (2, False))
        self.assertIn('必须显式指定', out['blocked_reason'])

        self.limits['claude'] = pool_entry(used=10, weekly=10, age=1800)
        code, out = plan_with('opus_high')
        self.assertEqual((code, out['launchable'], out['plan']['profile']), (0, True, 'opus_high'))
        self.assertEqual(out['plan']['stale_takeover']['age_seconds'], 1800)

        code, out = plan_with('sol')
        self.assertEqual((code, out['launchable'], out['plan']['profile']), (0, True, 'sol'))

    def test_antigravity_guard_tick_triggers_handoff_to_other_pool(self):
        backend = FakeBackend(self.dir, dispatch='ctx_agy_old')
        backend.time = NOW
        backend.target = 'opus_high'
        guard = qg.Guard(self.config, agy_meta(), backend, self.dir)
        outcome = guard.tick(agy_snapshot(used=93.5, weekly=10.0))
        self.assertEqual(outcome, 'handoff')
        self.assertIn('notify:dispatch', backend.events)
        self.assertIn('stop', backend.events)
        self.assertIn('fail_task', backend.events)
        self.assertIn('start', backend.events)
        self.assertEqual(backend.recorded['old_profile'], 'neon_high')
        self.assertEqual(backend.recorded['new_profile'], 'opus_high')


class AgyScreenSafety(unittest.TestCase):
    def decide(self, lines=None, meta=None, registered=None, **screen_changes):
        return qg.agy_screen_decision(
            agy_terminal() if meta is None else meta,
            agy_screen(lines, **screen_changes),
            HANDLE,
            registered,
        )

    def test_idle_and_working_agy_screens_are_confirmed(self):
        for label, lines in (
            ('idle_neon_high', AGY_IDLE_UI),
            ('working_neon_xhigh', AGY_WORKING_UI),
            ('idle_short_rule', ['─' * 46, '>', '─' * 46,
                                 '? for shortcuts     auto · Gemini 4 Neon · high']),
            ('working_hydrogen', ['⢿  Running command... 5s', AGY_RULE, '>', AGY_RULE,
                                  'esc to cancel   auto · Gemini 4 Hydrogen · medium']),
            ('idle_flash', [AGY_RULE, '>', AGY_RULE, '? for shortcuts   auto · Gemini 3.8 Flash · high']),
            ('plan_mode', [AGY_RULE, '>', AGY_RULE, '? for shortcuts   plan · Gemini 4 Carbon · high']),
        ):
            with self.subTest(label=label):
                res = self.decide(lines)
                self.assertTrue(res['safe'], res)
                self.assertIn('Antigravity', res['reason'])
                self.assertNotIn('Codex', res['reason'])
                self.assertEqual(res['incarnation_id'], INC)

    def test_shell_prompts_below_or_above_composer_are_refused(self):
        for prompt in ('dev@workstation project % ', '❯ ', '$ ', '➜ project ', '/tmp/worktree # ', 'PS /tmp/wt>'):
            with self.subTest(position='below', prompt=prompt):
                res = self.decide(AGY_IDLE_UI + [prompt])
                self.assertFalse(res['safe'])
                self.assertTrue(res['reason'].startswith('无法确认 Antigravity 在运行：'), res['reason'])
                self.assertIn('shell', res['reason'])
            with self.subTest(position='above', prompt=prompt):
                res = self.decide([prompt] + AGY_IDLE_UI)
                self.assertFalse(res['safe'])
                self.assertTrue(res['reason'].startswith('无法确认 Antigravity 在运行：'), res['reason'])
                self.assertIn('shell', res['reason'])

    def test_truncated_screens_and_drafts_are_refused(self):
        for label, lines in (
            ('empty', []),
            ('missing_footer', AGY_IDLE_UI[:-1]),
            ('missing_top_rule', ['>', AGY_RULE, AGY_IDLE_UI[-1]]),
            ('missing_bottom_rule', [AGY_RULE, '>', AGY_IDLE_UI[-1]]),
            ('short_markdown_rule_not_box', ['──────', '>', '──────', AGY_IDLE_UI[-1]]),
            ('nonempty_composer', [AGY_RULE, '> unfinished prompt', AGY_RULE, AGY_IDLE_UI[-1]]),
            ('multiline_composer', [AGY_RULE, '> line 1', 'line 2', AGY_RULE, AGY_IDLE_UI[-1]]),
            ('only_footer', [AGY_IDLE_UI[-1]]),
        ):
            with self.subTest(label=label):
                res = self.decide(lines)
                self.assertFalse(res['safe'], res)
                self.assertNotIn('Codex', res['reason'])
        res = self.decide(AGY_IDLE_UI, draft='unsent')
        self.assertFalse(res['safe'])
        self.assertIn('草稿', res['reason'])

    def test_codex_screen_is_refused(self):
        res_id = self.decide(CODEX_UI, meta=agy_terminal(agentIdentity='codex'))
        self.assertFalse(res_id['safe'])
        self.assertEqual(res_id['reason'], 'Antigravity 未运行：终端身份是 codex')
        res_ui = self.decide(CODEX_UI, meta=agy_terminal(agentIdentity='antigravity'))
        self.assertFalse(res_ui['safe'])
        self.assertTrue(res_ui['reason'].startswith('无法确认 Antigravity 在运行：'), res_ui['reason'])

    def test_stale_frames_and_replaced_processes_are_refused(self):
        for label, meta_over, screen_over, reg in (
            ('stream_source', {}, dict(source='stream'), None),
            ('screen_unavailable', {}, dict(source='screen-unavailable'), None),
            ('exited_status', {}, dict(status='exited'), None),
            ('handle_mismatch_screen', {}, dict(handle='term_other'), None),
            ('handle_mismatch_meta', dict(handle='term_other'), {}, None),
            ('disconnected', dict(connected=False), {}, None),
            ('not_writable', dict(writable=False), {}, None),
            ('orphaned_unregistered', dict(orphaned=True), {}, None),
            ('registered_replaced', dict(orphaned=False), {}, 'inc_old'),
            ('scrolled_old_frame', {}, dict(tail=AGY_IDLE_UI + ['some later output line']), None),
        ):
            with self.subTest(label=label):
                res = self.decide(meta=agy_terminal(**meta_over), registered=reg, **screen_over)
                self.assertFalse(res['safe'], res)
                self.assertTrue(res['reason'].startswith('无法确认 Antigravity 在运行：'), res['reason'])

        ok = self.decide(meta=agy_terminal(orphaned=True), registered=INC)
        self.assertTrue(ok['safe'], ok)


class AgyStartUnknownAndDeliveryFallback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(self.dir / 'routing-state')}))
        self.config = copy.deepcopy(SYNTHETIC_CONFIG)
        self.meta = agy_meta(context_file=str(self.dir / 'context.md'))
        Path(self.meta['context_file']).write_text('Original Antigravity task')
        self.backend = FakeBackend(self.dir, dispatch='ctx_agy_old')
        self.backend.time = NOW
        self.backend.target = 'opus_high'
        self.guard = qg.Guard(self.config, self.meta, self.backend, self.dir)

    def make_real_probe(self, meta=None, frame=None):
        def run(args, **kw):
            body = (agy_screen() if frame is None else frame) if args[2] == 'read' else (
                agy_terminal() if meta is None else meta)
            return subprocess.CompletedProcess(args, 0, json.dumps(dict(ok=True, result=dict(terminal=body))), '')
        return qg.Backend(self.config, self.meta, self.dir, runner=run).worker_running

    def test_start_unknown_confirmed_agy_screen_proceeds_to_handoff(self):
        self.backend.views = [agy_unknown_view()]
        self.backend.task = dict(status='blocked', result='', dispatch_id=None)
        self.backend.worker_running = self.make_real_probe(frame=agy_screen(AGY_WORKING_UI))
        self.assertEqual(self.guard.tick(agy_snapshot(used=94.0)), 'handoff')
        self.assertIn('notify:dispatch', self.backend.events)
        self.assertIn('stop', self.backend.events)
        self.assertIn('fail_task', self.backend.events)
        self.assertIn('start', self.backend.events)
        phase = json.loads((self.dir / 'ctx_agy_old-phase.json').read_text())
        self.assertEqual(phase['agent'], 'antigravity')
        self.assertIn('Antigravity', phase['start_unknown']['evidence'])

    def test_start_unknown_unconfirmed_agy_screen_alerts_only_without_stop_or_task_edit(self):
        for label, frame in (
            ('shell_prompt', agy_screen(AGY_IDLE_UI + ['dev@workstation repo % '])),
            ('truncated', agy_screen(AGY_IDLE_UI[:-1])),
            ('codex_screen', agy_screen(CODEX_UI)),
            ('stale_stream', agy_screen(AGY_IDLE_UI, source='stream')),
        ):
            with self.subTest(label=label):
                self.setUp()
                self.backend.views = [agy_unknown_view()]
                self.backend.task = dict(status='blocked', result='', dispatch_id=None)
                self.backend.worker_running = self.make_real_probe(frame=frame)
                self.assertEqual(self.guard.tick(agy_snapshot(used=94.0)), 'continue')
                self.assertEqual(self.backend.bodies('dispatch:'), [])
                for forbidden in ('stop', 'fail_task', 'start', 'quota_handoff'):
                    self.assertNotIn(forbidden, self.backend.events)
                self.assertEqual(self.backend.task['status'], 'blocked')
                highs = [body for _, body, high in self.backend.sent if high]
                self.assertEqual(len(highs), 1)
                self.assertIn('无法确认 Antigravity 在运行', highs[0])
                self.assertNotIn('无法确认 Codex 在运行', highs[0])

    def test_delivery_fallback_dispatches_to_agy_screen_and_inputs_once(self):
        self.backend.handoff_on_notify = None
        self.backend.views = [dict(worker(), terminal=agy_terminal())]
        real_send = self.backend.send
        self.backend.send = lambda to, body, high=False: (real_send(to, body, high), dict(messageId='msg_agy'))[1]
        self.backend.delivery_status = lambda mid, h: dict(state='pending', source='fake')
        self.backend.worker_running = self.make_real_probe(frame=agy_screen(AGY_IDLE_UI))
        inputs = []
        self.backend.terminal_input = lambda h, text, retry_request=None: (
            inputs.append((h, text)), dict(accepted=True, request_id='req-agy-1'))[1]

        self.assertEqual(self.guard.tick(agy_snapshot(used=94.0)), 'blocked')
        self.assertEqual(len(inputs), 1)
        self.assertEqual(inputs[0][0], HANDLE)
        self.assertIn('额度守卫请求交接', inputs[0][1])

    def test_delivery_fallback_unconfirmed_agy_never_inputs(self):
        self.backend.handoff_on_notify = None
        self.backend.views = [dict(worker(), terminal=agy_terminal())]
        real_send = self.backend.send
        self.backend.send = lambda to, body, high=False: (real_send(to, body, high), dict(messageId='msg_agy'))[1]
        self.backend.delivery_status = lambda mid, h: dict(state='pending', source='fake')
        self.backend.worker_running = self.make_real_probe(frame=agy_screen(CODEX_UI))
        inputs = []
        self.backend.terminal_input = lambda *a, **kw: inputs.append(a)

        self.guard.tick(agy_snapshot(used=94.0))
        self.assertEqual(inputs, [])
        phase = json.loads((self.dir / 'ctx_agy_old-phase.json').read_text())
        self.assertIn('无法确认 Antigravity 在运行', phase['handoff_delivery']['skip_reason'])

    def test_start_unknown_evidence_lost_at_grace_end_abandons_without_stop(self):
        self.backend.handoff_on_notify = None
        self.backend.views = [agy_unknown_view()]
        self.backend.task = dict(status='blocked', result='', dispatch_id=None)
        self.config['quota_policy']['quota_guard']['delivery_fallback']['enabled'] = False
        self.guard = qg.Guard(self.config, self.meta, self.backend, self.dir)
        frames = [
            agy_screen(AGY_WORKING_UI),
            agy_screen(AGY_WORKING_UI),
            agy_screen(AGY_IDLE_UI + ['dev@workstation repo % ']),
        ]
        def next_probe(view, agent=None):
            frame = frames.pop(0) if len(frames) > 1 else frames[0]
            return self.make_real_probe(frame=frame)(view, agent=agent)
        self.backend.worker_running = next_probe

        self.assertEqual(self.guard.tick(agy_snapshot(used=94.0)), 'abandoned')
        self.assertNotIn('stop', self.backend.events)
        self.assertNotIn('fail_task', self.backend.events)
        self.assertNotIn('start', self.backend.events)
        self.assertIn('无法确认 Antigravity 在运行', self.backend.bodies('run:')[-1])


class StatusAndDryRunDisplay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_status_shows_actual_agent_and_profile_for_antigravity_guard(self):
        meta = agy_meta()
        qg.write_private(self.dir / 'ctx_agy_old.json', json.dumps(meta))
        lock = qg.DispatchLock(self.dir, 'ctx_agy_old')
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.close)
        qg.write_private(self.dir / 'ctx_agy_old-heartbeat.json',
                         json.dumps(dict(at=NOW - 5, limit_seconds=300, protection_degraded=None)))
        report = qg.status_report(self.dir, now=NOW)
        self.assertEqual(len(report['active_guards']), 1)
        row = report['active_guards'][0]
        self.assertEqual(row['dispatch_id'], 'ctx_agy_old')
        self.assertEqual(row['agent'], 'antigravity')
        self.assertEqual(row['profile'], 'neon_high')

    def test_dry_run_includes_antigravity_from_cache_without_spawning_agy(self):
        cache_dir = self.dir / 'state'
        cache_dir.mkdir()
        cached = dict(
            cache_version=quota.AGY_CACHE_VERSION,
            updatedAt=NOW * 1000,
            session=dict(usedPercent=94.0, windowMinutes=300, resetsAt=(NOW + 6000) * 1000),
            weekly=dict(usedPercent=10.0, windowMinutes=10080, resetsAt=(NOW + 100000) * 1000),
        )
        (cache_dir / 'agy-quota.json').write_text(json.dumps(cached))
        buf = io.StringIO()
        orca_snap = dict(ok=True, providers={'codex': pool_entry(used=10.0)})
        with (patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': str(cache_dir)}),
              patch.object(qg, 'load_config', return_value=copy.deepcopy(SYNTHETIC_CONFIG)),
              patch.object(qg.quota, 'fetch_snapshot', return_value=orca_snap),
              patch.object(qg.quota.time, 'time', return_value=NOW),
              patch.object(qg.time, 'time', return_value=NOW),
              patch.object(qg.quota.subprocess, 'run', side_effect=AssertionError('dry-run must not run agy')),
              contextlib.redirect_stdout(buf)):
            self.assertEqual(qg.main(['--dry-run']), 0)
        report = json.loads(buf.getvalue())
        self.assertIn('antigravity', report['predictions'])
        self.assertTrue(report['predictions']['antigravity']['valid'])
        self.assertEqual(report['predictions']['antigravity']['trigger_windows'], ['session'])
        self.assertAlmostEqual(report['predictions']['antigravity']['windows']['session']['burn_pp_per_min'], 0.6)
        self.assertIn('Antigravity', report['actions'][0])


if __name__ == '__main__':
    unittest.main()
