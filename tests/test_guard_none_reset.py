"""Regression: guard error TypeError("unsupported operand type(s) for -: 'NoneType' and 'float'").

Seen on Antigravity guards for a quota_group pool on the first ticks after the worker started: the grouped
5h bucket was unstarted, so Orca reported it as usedPercent=0 with resetsAt=null. quota._window accepts
exactly that as an idle full window, so predict went on and computed resetsAt - now*1000 with resetsAt=None.
Hermetic: synthetic config and test-* models, no real Orca, agy or worker.
"""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
import hermetic  # noqa: F401,E402  (must precede route/quota imports)

sys.path.insert(0, str(ROOT / 'scripts'))
import quota  # noqa: E402
import quota_guard as qg  # noqa: E402
from test_quota_guard import FakeBackend, worker  # noqa: E402



def build_config():
    cfg = hermetic.read_routes()
    qg_cfg = cfg['quota_policy']['quota_guard']
    qg_cfg['pools'] = ['codex', 'antigravity']
    qg_cfg['default_burn_pp_per_min'] = dict(session=1.5, weekly=0.25)
    qg_cfg['default_burn_pp_per_min_by_pool'] = {
        'antigravity': dict(session=0.6, weekly=0.15),
        'antigravity:Claude and GPT models': dict(session=3.25, weekly=1.63),
    }
    return cfg


SYNTHETIC_CONFIG = build_config()
NOW = 1900000000
KEY = 'antigravity:Claude and GPT models'


def claude_gpt_provider(session=None, weekly=None, age=0):
    return dict(status='ok', updatedAt=(NOW - age) * 1000, data_source='orca', quota_group='Claude and GPT models',
                session=session if session is not None else dict(usedPercent=0, windowMinutes=300, resetsAt=None),
                weekly=weekly if weekly is not None else dict(usedPercent=15, windowMinutes=10080,
                                                               resetsAt=(NOW + 9000 * 60) * 1000))


def snapshot(**kw):
    return dict(ok=True, providers={KEY: claude_gpt_provider(**kw)}, agy_quota_status='orca_ok_not_needed')


def meta(**over):
    return dict(dict(dispatch_id='ctx_none', run_id='run_none', task_id='task_none', profile='agy_opus_high',
                     agent='antigravity', kind='bugfix', complexity='normal', worktree='id:repo::/tmp/worktree',
                     worktree_path='/tmp/worktree', original_spec_file='/tmp/original.md', coordinator='term_lead'),
                **over)


def orca_payload(session_reset):
    """Orca account list --json as observed for antigravity, with the Claude/GPT 5h bucket unstarted."""
    def bucket(group, used, mins, reset):
        return dict(group=group, usedPercent=used, windowMinutes=mins, resetsAt=reset, resetDescription=None)
    return json.dumps({'result': {'rateLimits': {'antigravity': dict(
        provider='antigravity', status='ok', updatedAt=NOW * 1000, error=None,
        session=dict(usedPercent=8, windowMinutes=300, resetsAt=(NOW + 6000) * 1000),
        weekly=dict(usedPercent=17, windowMinutes=10080, resetsAt=(NOW + 400000) * 1000),
        buckets=[bucket('Gemini Models', 17, 10080, (NOW + 400000) * 1000),
                 bucket('Gemini Models', 8, 300, (NOW + 6000) * 1000),
                 bucket('Claude and GPT models', 15, 10080, (NOW + 540000) * 1000),
                 bucket('Claude and GPT models', 0, 300, session_reset)])}}})


class Base(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(SYNTHETIC_CONFIG)
        self.pol = quota.validate_policy(self.config['quota_policy'])
        self.profile = self.config['models']['agy_opus_high']

    def predict(self, snap, samples=None, now=float(NOW)):  # float like time.time() in the live guard
        return qg.predict(self.config, 'antigravity', snap, now, samples, profile=self.profile)


class IdleWindowPredict(Base):
    def test_router_accepts_unstarted_window_as_idle_full_window(self):
        # The existing rule the guard has to follow: an unstarted 0%-used window is known, not missing.
        cand = quota.evaluate_candidate('agy_opus_high', self.profile, 'primary', self.pol, snapshot(),
                                        self.pol['budgets']['normal'], NOW * 1000)
        self.assertNotEqual(cand['status'], 'unknown', cand['reasons'])
        self.assertEqual(cand['windows']['session']['minutes_to_reset'], 300.0)

    def test_idle_session_window_does_not_crash_and_uses_full_window(self):
        pred = self.predict(snapshot())
        self.assertTrue(pred['valid'], pred['reasons'])
        session = pred['windows']['session']
        self.assertEqual(session['remaining_pp'], 100)
        # Conservative like quota._window: a full window, never a near reset that would exempt it.
        self.assertEqual(session['minutes_to_reset'], 300.0)
        self.assertFalse(session['reset_exempt'])
        self.assertEqual(pred['trigger_windows'], [])

    def test_idle_session_does_not_hide_a_low_weekly_window(self):
        pred = self.predict(snapshot(weekly=dict(usedPercent=99, windowMinutes=10080,
                                                 resetsAt=(NOW + 9000 * 60) * 1000)))
        self.assertTrue(pred['valid'], pred['reasons'])
        self.assertEqual(pred['trigger_windows'], ['weekly'])

    def test_idle_weekly_window_is_handled_the_same_way(self):
        pred = self.predict(snapshot(session=dict(usedPercent=40, windowMinutes=300, resetsAt=(NOW + 3600) * 1000),
                                     weekly=dict(usedPercent=0, windowMinutes=10080, resetsAt=None)))
        self.assertTrue(pred['valid'], pred['reasons'])
        self.assertEqual(pred['windows']['weekly']['minutes_to_reset'], 10080.0)
        self.assertEqual(pred['trigger_windows'], [])

    def test_used_window_without_reset_stays_unknown_not_full(self):
        # Partial usage with no reset time is missing data: unknown, never treated as quota available.
        pred = self.predict(snapshot(session=dict(usedPercent=60, windowMinutes=300, resetsAt=None)))
        self.assertFalse(pred['valid'])
        self.assertTrue(any('resetsAt' in r for r in pred['reasons']), pred['reasons'])
        self.assertEqual(pred['windows'], {})

    def test_samples_from_previous_window_do_not_crash_burn_measurement(self):
        # The last window expired, the new one has not started yet: earlier samples carry a numeric resetsAt.
        old = claude_gpt_provider(session=dict(usedPercent=70, windowMinutes=300, resetsAt=(NOW - 60) * 1000),
                                  age=300)
        pred = self.predict(snapshot(), samples=[old])
        self.assertTrue(pred['valid'], pred['reasons'])
        self.assertEqual(pred['windows']['session']['burn_source'], 'default')

    def test_idle_samples_then_started_window_measures_nothing_across_the_gap(self):
        idle = claude_gpt_provider(age=300)
        started = snapshot(session=dict(usedPercent=20, windowMinutes=300, resetsAt=(NOW + 295 * 60) * 1000))
        pred = self.predict(started, samples=[idle])
        self.assertTrue(pred['valid'], pred['reasons'])
        self.assertEqual(pred['windows']['session']['burn_source'], 'default')


class GuardLoop(Base):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.backend = FakeBackend(self.dir, dispatch='ctx_none')
        self.backend.time = float(NOW)
        self.guard = qg.Guard(self.config, meta(), self.backend, self.dir)

    def test_ticks_on_unstarted_window_from_orca_continue_without_degrading(self):
        runner = Mock(side_effect=lambda *a, **kw: subprocess.CompletedProcess(a, 0, orca_payload(None)))
        snap = quota.fetch_snapshot(self.pol, runner=runner, clock=lambda: NOW)
        self.assertIsNone(snap['providers'][KEY]['session']['resetsAt'])
        for _ in range(3):
            self.assertEqual(self.guard.tick(snap), 'continue')
            self.backend.time += 60
            snap = copy.deepcopy(snap)
            snap['providers'][KEY]['updatedAt'] = self.backend.time * 1000
        self.assertFalse(any(m.startswith('guard error') for m in self.backend.logs), self.backend.logs)
        self.assertIsNone(self.guard.invalid_since)
        self.assertEqual(self.backend.sent, [])
        self.assertNotIn('stop', self.backend.events)

    def test_watch_survives_the_logged_sequence(self):
        # Unstarted bucket for the first ticks, then the window starts: no guard error, no alert, no exit.
        payloads = [orca_payload(None)] * 6 + [orca_payload((NOW + 600 + 294 * 60) * 1000)]
        self.backend.views = [worker()]
        ticks = []

        def fetch(pol):
            text = payloads[min(len(ticks), len(payloads) - 1)]
            ticks.append(1)
            runner = Mock(side_effect=lambda *a, **kw: subprocess.CompletedProcess(a, 0, text))
            snap = quota.fetch_snapshot(pol, runner=runner, clock=lambda: self.backend.time)
            snap['providers'][KEY]['updatedAt'] = self.backend.time * 1000
            return snap

        def on_sleep():
            if len(ticks) >= len(payloads):
                self.backend.views = [worker('succeeded')]
        self.backend.on_sleep = on_sleep
        code = qg.watch(self.guard, meta(), self.backend, lambda: self.config, fetch)
        self.assertEqual(code, 0)
        self.assertFalse(any(m.startswith('guard error') for m in self.backend.logs), self.backend.logs)
        self.assertEqual(self.backend.sent, [])


class GuardErrorTraceback(Base):
    def test_guard_error_log_names_the_failing_frame(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        backend = FakeBackend(Path(tmp.name), dispatch='ctx_none')
        guard = qg.Guard(self.config, meta(), backend, Path(tmp.name))

        def broken_fetch(pol):
            return None - 1.0  # the same TypeError shape as the incident

        backend.on_sleep = lambda: setattr(backend, 'views', [worker('succeeded')])
        qg.watch(guard, meta(), backend, lambda: self.config, broken_fetch)
        errors = [m for m in backend.logs if m.startswith('guard error')]
        self.assertEqual(len(errors), 1, backend.logs)
        line = errors[0]
        self.assertIn("TypeError(\"unsupported operand type(s) for -: 'NoneType' and 'float'\")", line)
        # The last frames say where it happened, so the next incident needs no reproduction to locate.
        self.assertIn('test_guard_none_reset.py', line)
        self.assertIn('broken_fetch', line)
        self.assertIn('quota_guard.py', line)
        self.assertNotIn('\n', line, 'one log line per error keeps the log greppable')


if __name__ == '__main__':
    unittest.main()
