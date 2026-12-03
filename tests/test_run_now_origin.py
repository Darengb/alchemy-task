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
