"""Hermetic tests for route.py --on <host> remote worker dispatch to a paired Orca server.

Every Orca call goes through a recording fake runner, local quota functions are replaced by mocks
that fail if called, and both usage logs live in a temporary directory.
"""
import hermetic  # noqa: F401  (must come first: keeps tests away from the real Orca state)
import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import quota  # noqa: E402
import quota_guard as qg  # noqa: E402
import route  # noqa: E402

CONFIG = hermetic.read_routes()
CONFIG['models']['gemini']['enabled'] = False
CONFIG['tasks']['browser_flow'].update(primary='neon_high', alternate='opus_xhigh')
ENV = CONFIG['remote_hosts']['remote-host']['environment']
ENV_NAME = CONFIG['remote_hosts']['remote-host']['environment_name']
ORCA = route.ORCA
WT = 'id:repo-remote-1::/workspace/example-repo'
REMOTE = ['--on', 'remote-host', '--profile', 'opus_high', '--worktree', WT]
LEGACY_PLAN_KEYS = {'plan', 'quota', 'decision_mode', 'restore_reminder', 'argv_prefix', 'will_launch',
                    'launchable', 'blocked_reason', 'explain'}


def failing(name):
    return MagicMock(side_effect=AssertionError(name + ' must not be called for a remote dispatch'))


class Harness(unittest.TestCase):
    """route.main / route.settle with a recording fake Orca and isolated logs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.spec = self.dir / 'spec.md'
        self.spec.write_text('authorized remote task')
        self.remote_log = self.dir / 'remote-usage-log.jsonl'
        self.usage_log = self.dir / 'usage-log.jsonl'
        self.state = self.dir / 'guard'
        self.state.mkdir()
        self.calls = []
        self.worker_show = {'ok': True, 'result': {'worker': {'state': 'succeeded'},
                                                   'dispatch': {'status': 'completed'}}}
        self.config = copy.deepcopy(CONFIG)
        self.config['remote_hosts']['remote-host']['agents'] = ['claude', 'codex']
        for name in ('select', 'fetch_snapshot', 'fresh_snapshot', 'refresh_usage_rpc',
                     'claim_reminder', 'reminder_for_output'):
            setattr(self, 'mock_' + name, failing('quota.' + name))
        self.prepare_context = MagicMock(return_value={})
        self.register_start = MagicMock(return_value=dict(started=False, reason='test'))

    def fake_run(self, cmd, **kw):
        cmd = list(cmd)
        self.calls.append(cmd)
        if 'worker-start' in cmd:
            out = {'ok': True, 'result': {'dispatchId': 'ctx_r', 'taskId': 'task_r'}}
        elif 'worker-show' in cmd:
            out = self.worker_show
        else:
            out = {'ok': True, 'result': {}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), '')

    def patches(self, argv):
        (self.dir / 'routes.json').write_text(json.dumps(self.config))
        stack = contextlib.ExitStack()
        stack.enter_context(patch.object(sys, 'argv', ['route.py'] + list(argv)))
        stack.enter_context(patch.object(route, 'ROOT', self.dir))
        stack.enter_context(patch.object(route.subprocess, 'run', self.fake_run))
        stack.enter_context(patch.object(route, 'REMOTE_LOG', self.remote_log))
        stack.enter_context(patch.object(route, 'USAGE_LOG', self.usage_log))
        stack.enter_context(patch.object(qg, 'STATE', self.state))
        stack.enter_context(patch.object(qg, 'prepare_context', self.prepare_context))
        stack.enter_context(patch.object(qg, 'register_start', self.register_start))
        for name in ('select', 'fetch_snapshot', 'fresh_snapshot', 'refresh_usage_rpc',
                     'claim_reminder', 'reminder_for_output'):
            stack.enter_context(patch.object(quota, name, getattr(self, 'mock_' + name)))
        return stack

    def main(self, argv, evaluate=None):
        out, err = io.StringIO(), io.StringIO()
        with self.patches(argv) as stack:
            if evaluate is not None:
                stack.enter_context(patch.object(route, 'evaluate', return_value=evaluate))
                stack.enter_context(patch.object(route, 'log_start'))
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    code = route.main()
                except SystemExit as exc:
                    code = exc.code
        try:
            parsed = json.loads(out.getvalue())
        except ValueError:
            parsed = None
        return code, parsed, err.getvalue()

    def plan(self, kind='bugfix', extra=REMOTE):
        return self.main(['plan', '--kind', kind, '--complexity', 'normal'] + list(extra))

    def start(self, kind='bugfix', extra=REMOTE):
        return self.main(['start', '--kind', kind, '--complexity', 'normal', '--run', 'run_r',
                          '--spec-file', str(self.spec)] + list(extra))

    def assert_untouched(self):
        """No Orca call and no read of local quota happened."""
        self.assertEqual(self.calls, [])
        for name in ('select', 'fetch_snapshot', 'fresh_snapshot', 'refresh_usage_rpc'):
            getattr(self, 'mock_' + name).assert_not_called()

    def assert_refused(self, result, *words):
        code, out, err = result
        self.assertEqual(code, 2)
        self.assertIsNone(out)
        for word in words:
            self.assertIn(word, err)
        self.assert_untouched()

    def stderr_json(self, err, key):
        for line in err.splitlines():
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and key in data:
                return data[key]
        return None

    def records(self, path):
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


class Resolve(unittest.TestCase):
    def test_alias_case_id_and_name_reach_the_same_environment(self):
        for selector in ('remote-host', 'REMOTE-HOST', ' Remote-Host ', ENV, ENV_NAME):
            host = route.resolve_host(CONFIG, selector)
            self.assertIsNotNone(host, selector)
            self.assertEqual((host['alias'], host['environment']), ('remote-host', ENV))

    def test_unknown_and_near_misses_are_not_resolved(self):
        for selector in ('nope', '', 'remote-host.example:17001', ENV.upper(), ENV[:8], 'remote'):
            self.assertIsNone(route.resolve_host(CONFIG, selector), selector)

    def test_invalid_tables_are_rejected(self):
        bad_tables = (
            {'remote-host': dict(environment=ENV, agents=['claude'], quota_source='remote_api')},
            {'remote-host': dict(environment=ENV, agents=['claude']), 'REMOTE-HOST': dict(environment='x', agents=['codex'])},
            {'remote-host': dict(environment=ENV, agents=[])},
            {'remote-host': dict(agents=['claude'])},
            ['remote-host'],
        )
        for table in bad_tables:
            with self.assertRaises(ValueError, msg=table):
                route.remote_hosts(dict(remote_hosts=table))

    def test_quota_source_is_chosen_per_host(self):
        host = route.resolve_host(CONFIG, 'remote-host')
        self.assertIs(route.REMOTE_QUOTA_SOURCES[host['quota_source']], route.remote_manual_quota)
        view = route.remote_manual_quota(host)
        self.assertEqual((view['mode'], view['host'], view['checked']), ('remote_manual', 'remote-host', False))


class LocalUnchanged(Harness):
    """Without --on nothing about the plan or the worker-start argv changes."""

    def local_plan(self, profile='sol'):
        plan = route.choose(self.config, 'feature', 'normal', profile)
        plan['fast_mode'] = {'apply': False}
        return plan

    def test_argv_for_without_host_is_the_legacy_argv(self):
        plan = self.local_plan()
        args = SimpleNamespace(worktree='current', run='run_x', coordinator=None, name=None, repo=None,
                               task=None, retry_of=None)
        expected = [ORCA, 'orchestration', 'worker-start', '--agent', 'codex', '--worktree', 'current',
                    '--model', plan['model'], '--effort', plan['effort'], '--run', 'run_x']
        self.assertEqual(route.argv_for(plan, args), expected)
        self.assertEqual(route.argv_for(plan, args, None), expected)

    def test_plan_output_keeps_its_shape(self):
        plan = self.local_plan()
        code, out, _ = self.main(['plan', '--kind', 'feature', '--complexity', 'normal'],
                                 evaluate=(plan, {'candidates': []}, {}))
        self.assertEqual(code, 0)
        self.assertEqual(set(out), LEGACY_PLAN_KEYS)
        self.assertEqual(out['argv_prefix'], [ORCA, 'orchestration', 'worker-start', '--agent', 'codex', '--worktree',
                                              'current', '--model', plan['model'], '--effort', plan['effort']])
        self.assertNotIn('host', out['plan'])
        self.assertEqual(out['explain'], route.explain(self.config))

    def test_start_argv_is_unchanged_and_guard_path_still_runs(self):
        plan = self.local_plan()
        code, _, err = self.main(['start', '--kind', 'feature', '--complexity', 'normal', '--run', 'run_x',
                                  '--spec-file', str(self.spec)], evaluate=(plan, {'candidates': []}, {}))
        self.assertEqual(code, 0)
        starts = [c for c in self.calls if 'worker-start' in c]
        self.assertEqual(len(starts), 1)
        argv = starts[0]
        spec = argv[argv.index('--spec') + 1]
        self.assertEqual(argv, [ORCA, 'orchestration', 'worker-start', '--agent', 'codex', '--worktree', 'current',
                                '--model', plan['model'], '--effort', plan['effort'], '--run', 'run_x',
                                '--spec', spec, '--task-title', plan['description'], '--json'])
        self.prepare_context.assert_called_once()
        self.register_start.assert_called_once()
        self.assertIsNone(self.stderr_json(err, 'remote_tracking'))
        self.assertFalse(self.remote_log.exists())

    def test_local_settle_still_reads_the_pools(self):
        self.usage_log.write_text(json.dumps(dict(event='start', dispatch_id='ctx_l', at_ms=0, kind='feature',
                                                  complexity='normal', profile='sol', agent='codex',
                                                  pool={'session': dict(remaining_pp=50, resets_at_ms=1)})) + '\n')
        self.mock_fetch_snapshot = MagicMock(return_value=dict(ok=False, providers={}))
        with self.patches([]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(route.settle('ctx_l'), 0)
        self.mock_fetch_snapshot.assert_called_once()
        self.assertEqual(self.records(self.usage_log)[-1]['event'], 'settle')
        self.assertFalse(self.remote_log.exists())


class RemoteArguments(Harness):
    def test_aliases_ids_and_names_resolve_to_one_environment(self):
        for selector in ('remote-host', 'REMOTE-HOST', ENV, ENV_NAME):
            self.calls.clear()
            code, out, _ = self.plan(extra=['--on', selector, '--profile', 'opus_high', '--worktree', WT])
            self.assertEqual(code, 0, selector)
            argv = out['argv_prefix']
            self.assertEqual(argv[argv.index('--on') + 1], ENV)
            self.assertEqual(out['plan']['host']['environment'], ENV)

    def test_unknown_host_lists_the_aliases(self):
        self.assert_refused(self.plan(extra=['--on', 'nope', '--profile', 'opus_high', '--worktree', WT]),
                            '无法解析', 'remote-host')
        self.assert_refused(self.plan(extra=['--on', 'remote-host.example:17001', '--profile', 'opus_high',
                                             '--worktree', WT]), 'remote-host')

    def test_profile_is_required(self):
        self.assert_refused(self.plan(extra=['--on', 'remote-host', '--worktree', WT]), '--profile')
        self.assert_refused(self.start(extra=['--on', 'remote-host', '--worktree', WT]), '--profile')

    def test_disabled_profile_is_refused(self):
        self.assertFalse(CONFIG['models']['gemini']['enabled'])
        self.assertIn('antigravity', CONFIG['remote_hosts']['remote-host']['agents'])
        self.config['remote_hosts']['remote-host']['agents'] = ['claude', 'codex', 'antigravity']
        self.config['tasks']['bugfix']['alternate'] = 'gemini'
        self.assert_refused(self.plan(extra=['--on', 'remote-host', '--profile', 'gemini', '--worktree', WT]), '已禁用', 'gemini')
        self.config = copy.deepcopy(CONFIG)
        self.config['models']['opus_high']['enabled'] = False
        self.assert_refused(self.start(), '已禁用', 'opus_high')

    def test_profile_outside_the_task_is_refused(self):
        self.assert_refused(self.plan(extra=['--on', 'remote-host', '--profile', 'terra_medium', '--worktree', WT]),
                            'primary', 'alternate')

    def test_escalation_profile_is_allowed(self):
        code, out, _ = self.plan(kind='complex', extra=['--on', 'remote-host', '--profile', 'fable_high', '--worktree', WT])
        self.assertEqual(code, 0)
        self.assertEqual(out['plan']['profile'], 'fable_high')
        self.assertIn('escalation_note', out['plan'])

    def test_agent_must_be_on_the_host(self):
        self.assert_refused(self.plan(kind='browser_flow', extra=['--on', 'remote-host', '--profile', 'neon_high',
                                                                  '--worktree', WT]), 'antigravity', 'agents')
        self.config['remote_hosts']['remote-host']['agents'] = ['codex']
        self.assert_refused(self.plan(), 'claude', 'agents')
        code, out, _ = self.plan(extra=['--on', 'remote-host', '--profile', 'sol', '--worktree', WT])
        self.assertEqual((code, out['plan']['agent']), (0, 'codex'))

    def test_worktree_must_be_a_remote_selector(self):
        base = ['--on', 'remote-host', '--profile', 'opus_high']
        self.assert_refused(self.plan(extra=base), '--worktree')
        self.assert_refused(self.start(extra=base), '--worktree')
        for local in ('current', 'active'):
            self.assert_refused(self.plan(extra=base + ['--worktree', local]), local)
            self.assert_refused(self.start(extra=base + ['--worktree', local]), local)

    def test_new_worktrees_need_a_remote_repo(self):
        base = ['--on', 'remote-host', '--profile', 'opus_high']
        for mode in ('new-child', 'new-top-level'):
            self.assert_refused(self.plan(extra=base + ['--worktree', mode]), '--repo')
            self.assert_refused(self.start(extra=base + ['--worktree', mode]), '--repo')
        code, out, _ = self.plan(extra=base + ['--worktree', 'new-top-level', '--repo', 'id:remote-repo'])
        self.assertEqual(code, 0)
        argv = out['argv_prefix']
        self.assertEqual(argv[argv.index('--repo') + 1], 'id:remote-repo')

    def test_retry_and_guard_flags_are_refused(self):
        self.assert_refused(self.start(extra=REMOTE + ['--task', 'task_r', '--retry-of', 'ctx_old']), '--retry-of')
        self.assert_refused(self.plan(extra=REMOTE + ['--quota-guard-takeover', 'ctx_old']), '--quota-guard-takeover')


class RemotePlan(Harness):
    def test_plan_reads_no_quota_and_is_marked_manual(self):
        code, out, _ = self.plan()
        self.assertEqual(code, 0)
        self.assertTrue(out['launchable'])
        self.assertFalse(out['will_launch'])
        self.assertIsNone(out['blocked_reason'])
        q = out['quota']
        self.assertEqual((q['mode'], q['host'], q['environment'], q['checked']), ('remote_manual', 'remote-host', ENV, False))
        self.assertEqual(q['candidates'], [])
        self.assertIsNone(out['restore_reminder'])
        self.assertEqual(out['plan']['profile'], 'opus_high')
        self.assertEqual(out['plan']['selection_basis'], 'explicit_profile_remote')
        self.assertFalse(out['plan']['fast_mode']['apply'])
        self.assertEqual(out['plan']['warnings'], [])
        self.assertIn(route.REMOTE_EXPLAIN, out['explain'])
        self.assert_untouched()
        self.mock_claim_reminder.assert_not_called()
        self.mock_reminder_for_output.assert_not_called()
        self.assertFalse(any('account' in c for c in self.calls))

    def test_plan_argv_carries_on_and_the_remote_worktree(self):
        out = self.plan()[1]
        argv = out['argv_prefix']
        self.assertEqual(argv[:5], [ORCA, 'orchestration', 'worker-start', '--agent', 'claude'])
        self.assertEqual(argv[argv.index('--worktree') + 1], WT)
        self.assertEqual(argv[-2:], ['--on', ENV])

    def test_plan_tracking_hint_addresses_by_dispatch(self):
        hint = self.plan()[1]['remote_tracking']
        self.assertEqual(hint['environment'], ENV)
        self.assertTrue(all('--environment' not in c for c in hint['by_dispatch']))
        self.assertTrue(all('--environment ' + ENV in c for c in hint['on_remote_server']))

    def test_session_headroom_and_primary_first_do_not_apply(self):
        out = self.plan(kind='feature', extra=['--on', 'remote-host', '--profile', 'sol', '--worktree', WT])[1]
        plan_text = json.dumps(out['plan'], ensure_ascii=False)
        self.assertEqual(out['quota']['candidates'], [])
        self.assertNotIn('windows', out['quota'])
        self.assertNotIn('session_headroom', plan_text)
        self.assertNotIn('主选优先', plan_text)
        self.assertEqual(out['plan']['profile'], 'sol')
        self.mock_select.assert_not_called()


class RemoteStart(Harness):
    def test_start_passes_on_and_records_the_host_apart(self):
        code, out, err = self.start(extra=REMOTE + ['--expected-profile', 'opus_high'])
        self.assertEqual(code, 0)
        self.assertEqual(out['result']['dispatchId'], 'ctx_r')
        starts = [c for c in self.calls if 'worker-start' in c]
        self.assertEqual(len(starts), 1)
        argv = starts[0]
        self.assertEqual(argv[argv.index('--on') + 1], ENV)
        self.assertEqual(argv[argv.index('--worktree') + 1], WT)
        self.assertEqual(argv[argv.index('--run') + 1], 'run_r')
        spec = argv[argv.index('--spec') + 1]
        self.assertNotIn('额度交接入口', spec)
        self.assertIn('路由约束', spec)
        self.prepare_context.assert_not_called()
        self.register_start.assert_not_called()
        self.assertEqual(self.stderr_json(err, 'quota_guard'), dict(started=False, reason=route.REMOTE_UNGUARDED))
        self.assertEqual(self.stderr_json(err, 'remote_tracking')['by_dispatch'][0],
                         '%s orchestration worker-show --dispatch ctx_r --json' % ORCA)
        records = self.records(self.remote_log)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual((rec['event'], rec['dispatch_id'], rec['task_id'], rec['run_id']),
                         ('start', 'ctx_r', 'task_r', 'run_r'))
        self.assertEqual((rec['host'], rec['environment'], rec['profile'], rec['agent']),
                         ('remote-host', ENV, 'opus_high', 'claude'))
        self.assertEqual(rec['quota'], dict(mode='remote_manual', source='manual', checked=False))
        self.assertNotIn('pool', rec)
        self.assertFalse(self.usage_log.exists())
        self.assert_no_quota_read()

    def assert_no_quota_read(self):
        for name in ('select', 'fetch_snapshot', 'fresh_snapshot', 'refresh_usage_rpc', 'claim_reminder'):
            getattr(self, 'mock_' + name).assert_not_called()
        self.assertFalse(any('account' in c for c in self.calls))

    def test_new_top_level_start_passes_the_remote_repo(self):
        code, _, _ = self.start(extra=['--on', 'REMOTE-HOST', '--profile', 'sol', '--worktree', 'new-top-level',
                                       '--repo', 'id:repo-remote-1', '--name', 'fix-x'])
        self.assertEqual(code, 0)
        argv = next(c for c in self.calls if 'worker-start' in c)
        self.assertEqual(argv[argv.index('--repo') + 1], 'id:repo-remote-1')
        self.assertEqual(argv[argv.index('--on') + 1], ENV)
        self.assertEqual(argv[argv.index('--agent') + 1], 'codex')

    def test_expected_profile_still_guards_the_launch(self):
        code, out, _ = self.start(extra=REMOTE + ['--expected-profile', 'sol'])
        self.assertEqual(code, 3)
        self.assertEqual(out['profile_changed'], {'expected': 'sol', 'current': 'opus_high'})
        self.assertFalse(any('worker-start' in c for c in self.calls))

    def test_guard_refuses_a_remote_registration(self):
        plan = dict(kind='bugfix', complexity='normal', profile='sol', agent='codex', host={'environment': ENV})
        with patch.object(qg.Backend, 'command', side_effect=AssertionError('no Orca call')):
            self.assertEqual(qg.register_start(CONFIG, plan, SimpleNamespace(), {}, {}, state=self.state),
                             dict(started=False, reason=qg.REMOTE_UNGUARDED))
            self.assertEqual(qg.register_start(CONFIG, dict(plan, host=None), SimpleNamespace(on='remote-host'), {}, {},
                                               state=self.state)['reason'], qg.REMOTE_UNGUARDED)
        self.assertEqual(qg.REMOTE_UNGUARDED, route.REMOTE_UNGUARDED)


class RemoteSettle(Harness):
    def write_start(self):
        self.remote_log.write_text(json.dumps(dict(
            event='start', at_ms=0, dispatch_id='ctx_r', task_id='task_r', run_id='run_r', host='remote-host',
            environment=ENV, kind='bugfix', complexity='normal', profile='opus_high', agent='claude',
            model='test-opus', quota=dict(mode='remote_manual', checked=False))) + '\n')

    def settle(self, dispatch='ctx_r'):
        out = io.StringIO()
        with self.patches([]), contextlib.redirect_stdout(out):
            code = route.settle(dispatch)
        return code, json.loads(out.getvalue())

    def test_settle_books_only_the_remote_record(self):
        self.write_start()
        code, out = self.settle()
        self.assertEqual(code, 0)
        self.assertTrue(out['settled'])
        self.assertEqual((out['host'], out['environment']), ('remote-host', ENV))
        self.assertIsNone(out['consumed_pp'])
        self.assertEqual(out['quota'], dict(mode='remote_manual', checked=False))
        self.assertEqual(out['worker'], dict(read=True, worker_state='succeeded', dispatch_status='completed',
                                             server_record_as_of=None))
        self.assertEqual(self.calls, [[ORCA, 'orchestration', 'worker-show', '--dispatch', 'ctx_r', '--json', '--full']])
        records = self.records(self.remote_log)
        self.assertEqual([r['event'] for r in records], ['start', 'settle'])
        self.assertEqual(records[-1]['host'], 'remote-host')
        self.mock_fetch_snapshot.assert_not_called()
        self.mock_select.assert_not_called()
        self.assertFalse(self.usage_log.exists())

    def test_unreachable_server_is_recorded_from_the_home_record(self):
        self.write_start()
        self.worker_show = {'ok': True, 'result': {'worker': {'state': 'running'}, 'dispatch': {'status': 'dispatched'},
                                                   'server': {'name': ENV_NAME, 'asOf': '2026-11-19T10:00:00Z'}}}
        out = self.settle()[1]
        self.assertEqual(out['worker']['server_record_as_of'], '2026-11-19T10:00:00Z')

    def test_settle_survives_a_failed_worker_show(self):
        self.write_start()

        def broken(cmd, **kw):
            self.calls.append(list(cmd))
            raise OSError('orca missing')
        out = io.StringIO()
        with self.patches([]), patch.object(route.subprocess, 'run', broken), contextlib.redirect_stdout(out):
            self.assertEqual(route.settle('ctx_r'), 0)
        self.assertEqual(json.loads(out.getvalue())['worker'], dict(read=False))
        self.assertFalse(self.usage_log.exists())

    def test_unknown_dispatch_falls_through_to_the_local_path(self):
        self.write_start()
        out = io.StringIO()
        with self.patches([]), contextlib.redirect_stdout(out):
            self.assertEqual(route.settle('ctx_other'), 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.records(self.remote_log)), 1)


class GuardBackendEnvironment(unittest.TestCase):
    """Backend calls for a record that names a remote environment."""
    META = dict(dispatch_id='ctx_r', task_id='task_r', run_id='run_r', coordinator='term_c', agent='codex',
                kind='bugfix', complexity='normal', worktree='id:w', worktree_path='/nonexistent')

    def backend(self, environment=None, stdout=None):
        self.calls = []
        meta = dict(self.META, **({'environment': environment} if environment else {}))

        def runner(cmd, **kw):
            self.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(stdout or {'ok': True, 'result': {
                'terminal': {'incarnationId': 'inc'}, 'send': {'accepted': True, 'prompt': {'requestId': 'req'}}}}), '')
        return qg.Backend(CONFIG, meta, state=tempfile.gettempdir(), runner=runner)

    def test_environment_args_follow_the_record(self):
        self.assertEqual(self.backend(ENV).environment_args(), ['--environment', ENV])
        self.assertEqual(self.backend().environment_args(), [])
        self.assertEqual(qg.Backend(CONFIG, None).environment_args(), [])

    def test_terminal_commands_go_to_the_server_that_issued_the_handle(self):
        view = {'worker': {'agentTerminalHandle': 'term_w'}, 'terminal': {'incarnationId': 'inc'}}
        b = self.backend(ENV)
        b.codex_running(view)
        self.assertEqual([c[:3] for c in self.calls], [[qg.ORCA, 'terminal', 'show'], [qg.ORCA, 'terminal', 'read']])
        for cmd in self.calls:
            self.assertEqual(cmd[cmd.index('--environment') + 1], ENV)
        self.calls.clear()
        text = qg.delivery_input_text('/tmp/ctx_r-handoff.md')
        b.terminal_input('term_w', text)
        self.assertEqual(self.calls[0][:3], [qg.ORCA, 'terminal', 'send'])
        self.assertEqual(self.calls[0][self.calls[0].index('--environment') + 1], ENV)

    def test_local_records_add_nothing(self):
        view = {'worker': {'agentTerminalHandle': 'term_w'}, 'terminal': {'incarnationId': 'inc'}}
        b = self.backend()
        b.codex_running(view)
        b.terminal_input('term_w', qg.delivery_input_text('/tmp/ctx_r-handoff.md'))
        self.assertTrue(self.calls)
        self.assertTrue(all('--environment' not in c for c in self.calls))

    def test_dispatch_and_run_commands_stay_on_this_orca(self):
        b = self.backend(ENV, stdout={'ok': True, 'result': {'tasks': [{'id': 'task_r', 'status': 'dispatched'}],
                                                             'dispatch': {'id': 'ctx_r'}}})
        b.show()
        b.stop()
        b.send('dispatch:ctx_r', 'body')
        b.send_status('run:run_r', 'body')
        b.fail_task()
        b.task_state()
        b.latest_dispatch()
        b.command(['worker-read', '--dispatch', 'ctx_r', '--limit', '60'], check=False)
        verbs = [c[2] for c in self.calls]
        self.assertEqual(verbs, ['worker-show', 'worker-stop', 'send', 'send', 'task-update', 'task-list',
                                 'dispatch-show', 'worker-read'])
        self.assertTrue(all('--environment' not in c for c in self.calls))

    def test_takeover_start_repeats_the_placement(self):
        b = self.backend(ENV)
        b.state = Path(tempfile.gettempdir())
        b.log = lambda message: None
        b.start('opus_high', 'spec')
        cmd = self.calls[0]
        self.assertEqual(cmd[cmd.index('--on') + 1], ENV)
        b2 = self.backend()
        b2.log = lambda message: None
        b2.start('opus_high', 'spec')
        self.assertNotIn('--on', self.calls[0])

    def test_watch_exits_without_guarding_a_remote_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'ctx_r.json').write_text(json.dumps(dict(self.META, environment=ENV)))
            enabled = dict(qg.settings(CONFIG), enabled=True, pools=['codex', 'claude'])
            with patch.object(qg, 'load_config', return_value=CONFIG), \
                    patch.object(qg, 'settings', return_value=enabled), \
                    patch.object(qg, 'DispatchLock', side_effect=AssertionError('no lock for a remote record')):
                self.assertEqual(qg.main(['watch', '--dispatch', 'ctx_r', '--state-dir', tmp]), 0)


class RouteTerminalHelpers(unittest.TestCase):
    def test_fast_mode_terminal_calls_take_the_environment(self):
        calls = []

        def run(cmd, **kw):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'result': {'terminal': {'tail': ['high fast · x']}}}))
        with patch.object(route.subprocess, 'run', run):
            self.assertEqual(route.status_tier('term_w', ENV), 'fast')
            self.assertEqual(route.status_tier('term_w'), 'fast')
        self.assertEqual(calls[0][calls[0].index('--environment') + 1], ENV)
        self.assertNotIn('--environment', calls[1])


if __name__ == '__main__':
    unittest.main()
