import json

import pytest

from alchemy_task import runtime, task_tools, worksession
from alchemy_task.core import taskfile as tf
from fakes import FakeCtx


def test_checkbox_edits_are_exact_idempotent_and_ignore_hidden_items():
    body = '## Subtasks\n\n* [ ] Alpha  \n- [X] Beta\n```\n- [ ] Hidden\n```\n<!-- demo:start -->\n- [ ] Managed\n<!-- demo:end -->\n'
    changed, _ = tf.edit_subtasks(body, [{'op': 'check', 'title': 'Alpha'}, {'op': 'uncheck', 'title': 'Beta'}])
    assert changed == body.replace('[ ] Alpha', '[x] Alpha').replace('[X] Beta', '[ ] Beta')
    assert tf.remaining_subtasks(changed) == ['Beta']
    assert tf.edit_subtasks(changed, [{'op': 'check', 'title': 'Alpha'}]) == (changed, [])
    for title in ('alpha', 'Hidden', 'Managed', 'Absent'):
        with pytest.raises(tf.TaskFormatError, match='No subtask titled'):
            tf.edit_subtasks(body, [{'op': 'check', 'title': title}])
    with pytest.raises(tf.TaskFormatError, match='More than one'):
        tf.edit_subtasks('## Subtasks\n\n- [ ] Alpha\n- [x] Alpha\n', [{'op': 'check', 'title': 'Alpha'}])


def test_checkpoint_edits_and_progress_save_together_and_done_leaves_open_items(settings, data_dir, monkeypatch):
    ctx = FakeCtx({'workspace_root': settings.workspace_root, 'timezone': settings.timezone}, data_dir)
    runtime.bind(ctx)
    monkeypatch.setattr(worksession, '_ensure_sweeper', lambda *_: None)
    rt = runtime.Runtime()
    created = rt.store().create(title='Checkpoint progress fixture', area='work', due='today',
                                subtasks=['Draft', 'Optional'])
    task = created.task_id
    starting = json.loads(task_tools.task_work_start({'task': task}))
    assert starting['remaining_subtasks'] == ['Draft', 'Optional']
    before = rt.store().resolve(task).raw
    args = {'task': task, 'state': 'done', 'done': 'Completed the draft', 'evidence': 'Read the final draft'}
    edits = [{'op': 'rename', 'title': 'Draft', 'new_title': 'Final draft'}, {'op': 'add', 'title': 'Follow-up'}]
    failed = json.loads(task_tools.task_checkpoint({**args, 'subtask_edits': edits, 'subtasks_done': ['Missing']}))
    assert not failed['ok']
    assert rt.store().resolve(task).raw == before
    result = json.loads(task_tools.task_checkpoint({**args, 'subtask_edits': edits, 'subtasks_done': ['Final draft']}))
    assert result['ok'] and result['task']['status'] == 'done'
    assert result['remaining_subtasks'] == ['Optional', 'Follow-up']
    assert 'Subtasks left open: Optional; Follow-up' in result['message']
    doc = rt.store().resolve(task)
    assert '- [x] Final draft' in doc.body
    assert 'Checked subtask' in doc.body
    direct = json.loads(task_tools.task_update({'task': task, 'subtask_edits': [{'op': 'check', 'title': 'Optional'}]}))
    assert direct['ok'] and direct['task']['status'] == 'done'
    assert tf.remaining_subtasks(rt.store().resolve(task).body) == ['Follow-up']
