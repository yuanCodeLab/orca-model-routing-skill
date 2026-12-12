"""Hermetic regression tests for multi-tier rollout routing and acceptance verdicts."""
import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hermetic  # noqa: F401
import test_gemini4_trial as trials

route = trials.route
ROOT = trials.ROOT


def rollout_config():
    cfg = hermetic.read_routes()
    cfg['models']['gemini']['enabled'] = False
    cfg['tasks']['feature'].update(
        primary='neon_high', alternate='opus_high', alternate2='agy_opus_high', alternate3='sol',
        trial_profiles=['neon_xhigh', 'carbon_high'],
    )
    cfg['tasks']['browser_flow'].update(
        primary='neon_high', alternate='opus_xhigh', trial_profiles=['hydrogen_high'],
    )
    cfg['tasks']['bounded'].update(
        primary='terra_medium', alternate='hydrogen_high', alternate2='haiku_high',
        trial_profiles=['hydrogen_medium'],
    )
    cfg['tasks']['mechanical'].update(
        primary='terra_low', alternate='hydrogen_medium', alternate2='haiku_high',
        trial_profiles=['hydrogen_high'],
    )
    cfg['quota_policy']['codex_session_log']['enabled'] = False
    return cfg


class RolloutRoutes(trials.PlanHarness, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.config = rollout_config()

    def test_new_primary_fallback_and_manual_previous_primary(self):
        for kind, previous, previous_role, alternate in (
            ('feature', 'sol', 'alternate3', 'opus_high'),
            ('browser_flow', 'gemini', None, 'opus_xhigh'),
        ):
            with self.subTest(kind=kind):
                self.set_gemini_quota(90, 10)
                for complexity in ('normal', 'hard'):
                    code, output, _ = self.plan(kind=kind, complexity=complexity)
                    self.assertEqual(code, 0)
                    plan = output['plan']
                    self.assertEqual((plan['profile'], plan['agent'], plan['effort']),
                                     ('neon_high', 'antigravity', None))
                code, output, err = self.plan('--profile', previous, kind=kind)
                if previous_role is None:
                    self.assertEqual((code, output), (2, None))
                    self.assertIn('--profile 只能是任务 %s' % kind, err)
                else:
                    self.assertEqual(code, 0)
                    candidate, = output['quota']['candidates']
                    self.assertEqual((output['plan']['profile'], candidate['profile'], candidate['role']),
                                     (previous, previous, previous_role))
                self.set_gemini_quota(1, 10)
                code, output, _ = self.plan(kind=kind)
                self.assertEqual(code, 0)
                self.assertEqual(output['plan']['profile'], alternate)

    def test_browser_unknown_keeps_primary_with_warning(self):
        del self.limits['antigravity']
        code, output, _ = self.plan(kind='browser_flow')
        self.assertEqual(code, 0)
        self.assertEqual(output['plan']['profile'], 'neon_high')
        self.assertIn('未经额度校验', output['plan']['selection_reason'])
        self.assertTrue(output['plan']['warnings'])

    def test_codex_headroom_selects_new_alternates(self):
        self.limits['codex'] = trials.pool(trials.session(15), trials.weekly(10))
        expected = {'bounded': 'hydrogen_high', 'mechanical': 'hydrogen_medium'}
        for kind, alt in expected.items():
            with self.subTest(kind=kind):
                code, output, _ = self.plan(kind=kind)
                self.assertEqual(code, 0)
                self.assertEqual(output['plan']['profile'], alt)
                primary = next(c for c in output['quota']['candidates'] if c['role'] == 'primary')
                self.assertFalse(primary['windows']['session']['session_headroom']['passed'])


class VerdictLog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local = self.root / 'usage-log.jsonl'
        self.remote = self.root / 'remote-usage-log.jsonl'
        cfg = hermetic.read_routes()
        cfg['tasks']['feature']['trial_profiles'] = ['neon_high']
        (self.root / 'routes.json').write_text(json.dumps(cfg))
        (self.root / route.STABLE_ROUTES).write_text(json.dumps(cfg))
        self.enterContext(patch.multiple(route, ROOT=self.root, USAGE_LOG=self.local, REMOTE_LOG=self.remote))
        self.enterContext(patch.object(route.time, 'time', return_value=trials.NOW))
        self.snapshot = self.enterContext(patch.object(route.quota, 'fetch_snapshot',
                                                       return_value=dict(ok=False, providers={})))
        self.worker = self.enterContext(patch.object(route, 'worker_view', return_value=dict(read=True)))

    def invoke(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.object(route.sys, 'argv', ['route.py', *argv]),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            try:
                code = route.main()
            except SystemExit as exc:
                code = exc.code
        return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None, stderr.getvalue()

    def start(self, destination):
        start = dict(event='start', dispatch_id='ctx_test', at_ms=(trials.NOW - 60) * 1000,
                     kind='feature', complexity='normal', profile='sol', agent='codex',
                     pool={'session': dict(remaining_pp=42, resets_at_ms=1)})
        destination.write_text(json.dumps(start) + '\n')

    def settle(self, *args):
        return self.invoke('settle', '--dispatch', 'ctx_test', *args)

    def test_local_initial_verdict(self):
        self.start(self.local)
        code, result, _ = self.settle('--verdict', 'rework', '--verdict-note', '复核通过')
        self.assertEqual(code, 0)
        logged = json.loads(self.local.read_text().splitlines()[-1])
        self.assertEqual((logged['event'], logged['verdict'], logged['verdict_note']),
                         ('settle', 'rework', '复核通过'))
        self.assertEqual(result['verdict'], 'rework')

    def test_remote_verdict_and_append_only_update(self):
        self.start(self.remote)
        self.assertEqual(self.settle('--verdict', 'fail')[0], 0)
        before = self.remote.read_bytes()
        self.assertEqual(json.loads(before.splitlines()[-1])['verdict'], 'fail')
        self.assertEqual(self.settle('--verdict', 'pass', '--verdict-note', '复查')[0], 0)
        after = self.remote.read_bytes()
        self.assertTrue(after.startswith(before))
        record, = map(json.loads, after[len(before):].splitlines())
        self.assertEqual((record['event'], record['verdict'], record['verdict_note']),
                         ('verdict', 'pass', '复查'))
        self.worker.assert_called_once_with('ctx_test')
        self.snapshot.assert_not_called()
        self.assertFalse(self.local.exists())

    def test_invalid_options(self):
        for args in (('--verdict', 'invalid'), ('--verdict', 'pass', '--verdict-note', '字' * 201),
                     ('--verdict-note', '字' * 201)):
            with self.subTest(args=args):
                code, result, err = self.settle(*args)
                self.assertEqual(code, 2)
                self.assertIsNone(result)
                self.assertIn('error:', err)
        self.assertFalse(self.local.exists())

    def test_note_can_be_recorded_without_a_verdict(self):
        self.start(self.local)
        self.assertEqual(self.settle('--verdict-note', '字' * 200)[0], 0)
        record = json.loads(self.local.read_text().splitlines()[-1])
        self.assertEqual(record['verdict_note'], '字' * 200)
        self.assertNotIn('verdict', record)

    def test_legacy_local_record_and_backfill(self):
        self.start(self.local)
        self.assertEqual(self.settle()[0], 0)
        before = self.local.read_bytes()
        self.assertEqual(json.loads(before.splitlines()[-1]), dict(
            event='settle', at=route.iso(trials.NOW * 1000), at_ms=trials.NOW * 1000,
            dispatch_id='ctx_test', kind='feature', complexity='normal', profile='sol', agent='codex',
            fast=None, minutes=1.0, consumed_pp={'session': None}, query_ok=False))
        self.assertEqual(self.settle('--verdict', 'pass')[0], 0)
        after = self.local.read_bytes()
        self.assertTrue(after.startswith(before))
        record, = map(json.loads, after[len(before):].splitlines())
        self.assertEqual((record['event'], record['dispatch_id'], record['verdict']),
                         ('verdict', 'ctx_test', 'pass'))
        self.snapshot.assert_called_once()

    def test_trial_report_filters_settlements_and_applies_latest_verdict(self):
        day = '2026-11-30T00:00:00Z'
        def entry(dispatch, profile, minutes, consumed, **fields):
            return dict(event='settle', at=day, dispatch_id=dispatch, kind='feature',
                        profile=profile, minutes=minutes, consumed_pp=consumed, **fields)

        records = [
            dict(entry('older', 'neon_high', 999, {}), at='2026-11-29T23:59:59Z'),
            dict(entry('new', 'neon_high', 6, {'session': 1}), verdict='fail'),
            entry('new', 'neon_high', 8, {'session': 2, 'weekly': 'reset'}),
            entry('unreviewed', 'neon_high', 12, {'session': 4, 'weekly': None}),
            entry('stable', 'sol', 9, {'weekly': 6}, verdict='rework'),
            dict(event='verdict', dispatch_id='new', verdict='pass', at='2026-12-01T00:00:00Z'),
        ]
        before = '\n'.join(map(json.dumps, records))
        self.local.write_text(before)
        code, result, _ = self.invoke('trial-report', '--since', '2026-11-30')
        self.assertEqual(code, 0)
        stats = result['by_kind']['feature']
        self.assertEqual(stats['neon_high'], dict(tasks=2, pass_count=1, rework_count=0, fail_count=0,
                                                 unreviewed_count=1, average_minutes=10,
                                                 average_consumed_pp={'session': 3, 'weekly': None}))
        self.assertEqual(stats['sol'], dict(tasks=1, pass_count=0, rework_count=1, fail_count=0,
                                           unreviewed_count=0, average_minutes=9,
                                           average_consumed_pp={'weekly': 6}))
        self.assertIn('neon_high', result['comparisons']['feature']['trial'])
        self.assertIn('sol', result['comparisons']['feature']['stable'])
        self.assertEqual(self.local.read_text(), before)
        code, all_time, _ = self.invoke('trial-report')
        self.assertEqual(code, 0)
        self.assertEqual(all_time['by_kind']['feature']['neon_high']['tasks'], 3)
        self.assertEqual(self.invoke('trial-report', '--since', '2026-02-30')[0], 2)


if __name__ == '__main__':
    unittest.main()
