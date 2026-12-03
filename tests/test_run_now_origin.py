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


def test_dashboard_run_uses_stock_cron_without_a_chat_completion(data_dir, monkeypatch):
    import asyncio
    import threading
    from types import SimpleNamespace

    import pytest
    pytest.importorskip('fastapi')
    from alchemy_task.dashboard import settings_api, tasks_api
    from tools import cronjob_tools as cron
    from tools.approval_context import get_current_session_key, set_current_session_key

    monkeypatch.setenv('HERMES_SESSION_KEY', 'agent:main:telegram:dm:456')
    ctx = FakeCtx({}, data_dir)
    job = {'name': 'Personal', 'job_id': 'personal-job', 'id': 'personal-job'}
    monkeypatch.setattr(discovery, '_get', lambda *_: job)
    monkeypatch.setattr(settings_api, 'runtime', lambda: SimpleNamespace(ctx=ctx))
    monkeypatch.setattr(tasks_api, '_sweep_job_state', lambda *_: 'idle')
    threads = []
    real_thread = threading.Thread

    def record_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(threading, 'Thread', record_thread)

    async def handle(_request, run, _fields):
        return run({})

    monkeypatch.setattr(settings_api, 'handle', handle)
    routes = []
    background_dispatches = []
    outcomes = []
    monkeypatch.setattr(cron, '_hand_off_primary_routed_run', lambda *_a, **_kw: None)
    monkeypatch.setattr(cron, '_reap_stale_executions', lambda *_: None)
    monkeypatch.setattr(cron, '_claim_for_manual_run', lambda *_: background_dispatches.append(True) or
                        (None, {'claimed': False}))
    monkeypatch.setattr(cron, '_forward_relay_fronted_run', lambda *_a, **_kw: None)
    monkeypatch.setattr(cron, '_execute_job_now', lambda *_a, **_kw: {'claimed': True, 'success': True})
    monkeypatch.setattr(cron, '_notify_provider_jobs_changed_safe', lambda: None)
    monkeypatch.setattr(cron, '_refreshed_job_view', lambda *_: {})

    def dispatch(_name, args, **context):
        routes.append((get_current_session_key(default=''), context))
        outcomes.append(json.loads(cron._action_run(job, {**args, 'session_id': context.get('session_id'),
                                                          'prompt': None})))

    monkeypatch.setattr(ctx, 'dispatch_tool', dispatch)

    async def start():
        set_current_session_key('agent:main:telegram:dm:123')
        return await settings_api.run_stream(None, 'personal')

    assert asyncio.run(start())['ok']
    assert len(threads) == 1
    threads[0].join(timeout=5)
    assert not threads[0].is_alive()
    assert routes == [('', {})]
    assert not background_dispatches
    assert outcomes == [{'success': True, 'job': {'executed': True, 'execution_success': True}}]
