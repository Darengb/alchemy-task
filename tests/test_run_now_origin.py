import json

from alchemy_task import discovery, runtime, task_tools
from fakes import FakeCtx


def test_chat_run_now_keeps_the_invoking_session_on_the_cron_completion(data_dir, monkeypatch):
    ctx = FakeCtx({}, data_dir)
    runtime.bind(ctx)
    monkeypatch.setattr(discovery, '_get', lambda *_: {'name': 'personal', 'job_id': 'personal-job'})
    dispatched = []

    def cron(name, args, **context):
        dispatched.append((name, args, context))
        return '{"success":true,"job":{"execution_mode":"background"}}'

    monkeypatch.setattr(ctx, 'dispatch_tool', cron)
    result = json.loads(task_tools.discovery_stream({'action': 'run_now', 'name': 'personal'},
                                                    session_id='invoking-session'))
    assert result['ok'] and result['started']
    assert dispatched == [('cronjob_manage', {'action': 'run', 'job_id': 'personal-job'},
                            {'session_id': 'invoking-session'})]


def test_chat_run_now_without_a_session_starts_no_job(data_dir, monkeypatch):
    ctx = FakeCtx({}, data_dir)
    runtime.bind(ctx)
    monkeypatch.setattr(discovery, '_get', lambda *_: {'name': 'personal', 'job_id': 'personal-job'})
    dispatched = []
    monkeypatch.setattr(ctx, 'dispatch_tool', lambda *a, **k: dispatched.append((a, k)))

    for missing in ('', None, '   '):
        result = json.loads(task_tools.discovery_stream({'action': 'run_now', 'name': 'personal'},
                                                        session_id=missing))
        assert not result['ok']
        assert 'dashboard' in json.dumps(result)
    assert not dispatched
    from alchemy_task.core.precheck import RUN_REQUEST_STATE
    assert ctx.state.get(RUN_REQUEST_STATE) is None


def _dashboard(data_dir, monkeypatch, job_id='personal-job'):
    """The real dashboard Run now route with a bound chat on the request, and the threads it starts."""
    import asyncio
    import threading
    from types import SimpleNamespace

    import pytest
    pytest.importorskip('fastapi')
    from alchemy_task.dashboard import settings_api, tasks_api
    from tools.approval_context import set_current_session_key

    ctx = FakeCtx({}, data_dir)
    monkeypatch.setattr(discovery, '_get', lambda *_: {'name': 'Personal', 'job_id': job_id, 'id': job_id})
    monkeypatch.setattr(settings_api, 'runtime', lambda: SimpleNamespace(ctx=ctx))
    monkeypatch.setattr(tasks_api, '_sweep_job_state', lambda *_: 'enabled')
    threads = []
    real_thread = threading.Thread

    def record_thread(*args, **kwargs):
        # Start the worker as an interpreter that hands threads their starter's context would (free-threaded
        # builds do): the request's bound chat reaches the worker unless the plugin clears it.
        import contextvars
        kwargs.setdefault('context', contextvars.copy_context())
        thread = real_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(threading, 'Thread', record_thread)

    async def handle(_request, run, _fields):
        return await asyncio.to_thread(run, {})  # as the real handler: the request's context is copied

    monkeypatch.setattr(settings_api, 'handle', handle)

    def click():
        async def start():
            set_current_session_key('agent:main:telegram:dm:123')  # a chat bound where the request runs
            return await settings_api.run_stream(None, 'personal')
        answer = asyncio.run(start())
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
        return answer

    return ctx, click


def _stock_cron(monkeypatch, ctx):
    """Route dispatch through Hermes's real manual-run code, with only the job's execution stubbed."""
    from tools import cronjob_tools as cron

    background, outcomes = [], []
    monkeypatch.setattr(cron, '_hand_off_primary_routed_run', lambda *_a, **_kw: None)
    monkeypatch.setattr(cron, '_reap_stale_executions', lambda *_: None)
    monkeypatch.setattr(cron, '_claim_for_manual_run', lambda *_: background.append(True) or
                        (None, {'claimed': False}))
    monkeypatch.setattr(cron, '_forward_relay_fronted_run', lambda *_a, **_kw: None)
    monkeypatch.setattr(cron, '_execute_job_now', lambda *_a, **_kw: {'claimed': True, 'success': True})
    monkeypatch.setattr(cron, '_notify_provider_jobs_changed_safe', lambda: None)
    monkeypatch.setattr(cron, '_refreshed_job_view', lambda *_: {})

    def dispatch(_name, args, **context):
        raw = cron._action_run({'id': args['job_id'], 'name': 'Personal'},
                               {**args, 'session_id': context.get('session_id'), 'prompt': None})
        outcomes.append(json.loads(raw))
        return raw

    monkeypatch.setattr(ctx, 'dispatch_tool', dispatch)
    return background, outcomes


def test_dashboard_run_starts_no_chat_completion_even_with_a_chat_bound_on_the_request(data_dir, monkeypatch):
    monkeypatch.delenv('HERMES_SESSION_KEY', raising=False)
    ctx, click = _dashboard(data_dir, monkeypatch)
    background, outcomes = _stock_cron(monkeypatch, ctx)

    answer = click()

    assert answer['ok'] and not answer.get('queued')
    assert not background  # Hermes never took its background (chat completion) path
    assert outcomes == [{'success': True, 'job': {'executed': True, 'execution_success': True}}]


def test_dashboard_run_on_a_server_started_from_a_chat_is_queued_not_run(data_dir, monkeypatch):
    monkeypatch.setenv('HERMES_SESSION_KEY', 'agent:main:telegram:dm:456')
    ctx, click = _dashboard(data_dir, monkeypatch)
    background, outcomes = _stock_cron(monkeypatch, ctx)

    answer = click()

    assert answer['ok'] and answer['queued']
    assert not background and not outcomes  # nothing was started from this process
    from alchemy_task.core.precheck import RUN_REQUEST_STATE
    assert 'Personal' in (ctx.state.get(RUN_REQUEST_STATE) or {})  # the stream's own check starts it

    from alchemy_task.dashboard import tasks_api
    monkeypatch.setattr(ctx.state, 'get', lambda key, default=None: {'research-sweep': {'job_id': 'sweep'}}
                        if key == 'jobs' else default)
    assert tasks_api._start_sweep(SimpleNamespaceRt(ctx)) == 'unknown'
    assert not background and not outcomes


def test_dashboard_run_says_so_when_hermes_ties_the_run_to_a_chat(data_dir, monkeypatch):
    monkeypatch.delenv('HERMES_SESSION_KEY', raising=False)
    ctx, click = _dashboard(data_dir, monkeypatch)
    monkeypatch.setattr(ctx, 'dispatch_tool', lambda *_a, **_k:
                        '{"success":true,"job":{"execution_mode":"background","delegation_id":"deleg_1"}}')

    answer = click()

    assert answer['ok'] and 'chat' in answer['message']
    from alchemy_task.dashboard.detached_run import LEAK_STATE
    assert [leak['handle'] for leak in ctx.state.get(LEAK_STATE)] == ['deleg_1']


class SimpleNamespaceRt:
    def __init__(self, ctx):
        self.ctx = ctx
