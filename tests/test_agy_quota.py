import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import hermetic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import quota
import route


class AgyQuotaTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'ORCA_ROUTING_STATE_DIR': directory}))
        self.config = hermetic.read_routes()
        self.config['tasks']['feature']['trial_profiles'] = ['neon_high']
        self.policy = self.config['quota_policy']
        self.policy['usage_refresh']['enabled'] = False
        self.policy['antigravity_agy_quota'] = {'enabled': True}
        self.now = 1900000000
        self.cache = Path(directory) / 'agy-quota.json'
        self.providers = {}
        self.orca = Mock(side_effect=lambda *a, **kw: subprocess.CompletedProcess(
            a, 0, json.dumps({'result': {'rateLimits': self.providers}})))
        self.agy = Mock(side_effect=lambda *a, **kw: self.reply(self.payload()))

    def payload(self):
        reset = datetime.fromtimestamp(self.now + 3600, timezone.utc).isoformat()
        return {'status': 'SUCCESS', 'command': {'data': {'groups': [
            {'name': group, 'buckets': [
                {'window': window, 'remaining_fraction': fraction, 'reset_time': reset}
                for window in ('5h', 'weekly')
            ]} for group, fraction in [('Claude and GPT models', 0.01), ('Gemini Models', 0.8)]
        ]}}}

    def reply(self, payload):
        return subprocess.CompletedProcess([], 0, json.dumps(payload), 'synthetic@example.test')

    def plan(self, *, preview=False, injected=True):
        result = quota.select(
            self.config, 'feature', 'normal', explicit_profile='neon_high',
            runner=self.orca, agy_runner=self.agy if injected else None, clock=lambda: self.now,
            refresher=None if preview else Mock(side_effect=AssertionError))
        report = route.build_report(result)
        return report['agy_quota_status'], report['candidates'][0], report

    def assert_unknown(self, status, **kwargs):
        actual, candidate, _ = self.plan(**kwargs)
        self.assertEqual(actual, status)
        self.assertEqual(candidate['status'], 'unknown')

    def test_missing_orca_reads_gemini_and_keeps_only_numbers(self):
        status, candidate, report = self.plan()
        self.assertEqual(status, 'ok')
        self.assertEqual(candidate['status'], 'eligible')
        self.assertEqual(candidate['data_source'], 'agy_quota')
        self.assertEqual(report['provider_data_source']['antigravity'], 'agy_quota')
        self.assertEqual([candidate['windows'][w]['remaining_pp'] for w in quota.WINDOWS], [80, 80])
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o600)
        self.assertNotIn('@', self.cache.read_text())
        self.assertNotIn('@', json.dumps(report))
        argv, = self.agy.call_args.args
        self.assertEqual(argv, ['agy', '-p', '/quota', '--output-format', 'json', '--print-timeout', '45s'])
        self.assertEqual(self.agy.call_args.kwargs['stderr'], subprocess.DEVNULL)
        self.assertEqual(self.agy.call_args.kwargs['timeout'], 45)

    def test_valid_orca_takes_precedence(self):
        self.providers['antigravity'] = dict(status='ok', updatedAt=self.now * 1000, buckets=[
            dict(group='Gemini Models', usedPercent=10, windowMinutes=minutes,
                 resetsAt=(self.now + 3600) * 1000) for minutes in (300, 10080)])
        status, candidate, _ = self.plan()
        self.assertEqual(status, 'orca_ok_not_needed')
        self.assertEqual(candidate['data_source'], 'orca')
        self.agy.assert_not_called()

    def test_refresh_after_cache_age(self):
        self.assertEqual(self.plan()[0], 'ok')
        first = self.cache.read_text()
        self.now += 300
        self.assertEqual(self.plan()[0], 'cached')
        self.assertEqual(self.agy.call_count, 1)
        self.now += 1
        self.assertEqual(self.plan()[0], 'ok')
        self.assertEqual(self.agy.call_count, 2)
        self.assertNotEqual(first, self.cache.read_text())

    def test_preview_reads_cache_only(self):
        self.assert_unknown('preview_cache_only', preview=True)
        self.agy.assert_not_called()
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.plan()[0], 'ok')
        self.assertEqual(self.plan(preview=True)[0], 'cached')
        self.assertEqual(self.agy.call_count, 1)

    def test_timeout_and_retry_window(self):
        self.agy.side_effect = subprocess.TimeoutExpired('agy', 45, stderr=b'synthetic@example.test')
        self.assert_unknown('timeout')
        self.now += 119
        self.assert_unknown('retry_wait')
        self.assertEqual(self.agy.call_count, 1)
        self.assertNotIn('@', self.cache.read_text())
        self.now += 1
        self.assert_unknown('timeout')
        self.assertEqual(self.agy.call_count, 2)

    def test_bad_json(self):
        self.agy.side_effect = None
        self.agy.return_value = subprocess.CompletedProcess([], 0, b'{broken')
        self.assert_unknown('parse_error')

    def test_invalid_payloads(self):
        for case, expected in [('other_group', 'no_gemini_group'), ('status', 'invalid'),
                               ('epoch', 'invalid'), ('fraction', 'invalid'),
                               ('duplicate_window', 'invalid'), ('missing_window', 'invalid'),
                               ('duplicate_group', 'invalid')]:
            with self.subTest(case=case):
                self.cache.unlink(missing_ok=True)
                payload = self.payload()
                groups = payload['command']['data']['groups']
                buckets = groups[1]['buckets']
                if case == 'other_group':
                    groups.pop()
                elif case == 'status':
                    payload['status'] = 'ERROR'
                elif case == 'epoch':
                    buckets[0]['reset_time'] = '1970-01-01T00:00:00Z'
                elif case == 'fraction':
                    buckets[0]['remaining_fraction'] = 1.1
                elif case == 'duplicate_window':
                    buckets.append(buckets[0])
                elif case == 'missing_window':
                    buckets.pop()
                else:
                    groups.append(groups[1])
                self.agy.side_effect = None
                self.agy.return_value = self.reply(payload)
                self.assert_unknown(expected)

    def test_first_complete_json_only(self):
        self.agy.side_effect = None
        self.agy.return_value = subprocess.CompletedProcess(
            [], 0, 'cli startup\n' + json.dumps(self.payload(), indent=2) + '\n{"status":"ERROR"}')
        self.assertEqual(self.plan()[0], 'ok')

    def test_disabled_ignores_cache(self):
        self.assertEqual(self.plan()[0], 'ok')
        self.policy['antigravity_agy_quota']['enabled'] = False
        self.assert_unknown('disabled')
        self.assertEqual(self.agy.call_count, 1)

    def test_no_live_command_under_hermetic(self):
        with patch.object(quota.subprocess, 'run', side_effect=AssertionError):
            self.assert_unknown('preview_cache_only', injected=False)

    def test_busy_lock_returns_unknown_without_running(self):
        with patch.object(quota, '_bounded_flock', return_value=False):
            self.assert_unknown('busy')
        self.agy.assert_not_called()
