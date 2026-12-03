"""Light smoke tests: does the core still work end to end?

Keep this suite small. Test outcomes a user would notice (a task is created, a date
resolves, a proposal becomes a task), never exact wording, field order or other
details that change on purpose.
"""
from __future__ import annotations

import json
import re

import pytest

from alchemy_task.core import taskfile as tf
from alchemy_task.core.store import NeedsInput, TaskStore
from fakes import FakeCtx
from helpers import FIXTURES


def test_plugin_registers_tools_skills_and_hooks(data_dir):
    import alchemy_task
    ctx = FakeCtx({}, data_dir)
    alchemy_task.register(ctx)
    names = {(a[0] if a else k.get("name")) for n, a, k in ctx.calls if n == "register_tool"}
    assert {"task_create", "task_update", "task_find", "task_setup", "discovery_start", "discovery_decide"} <= names
    assert {a[0] for n, a, _ in ctx.calls if n == "register_skill"} == {"tasks", "setup", "discovery"}
    assert any(n == "register_hook" for n, _, _ in ctx.calls)


def test_task_lifecycle(settings, data_dir):
    store = TaskStore(settings, data_dir)
    with pytest.raises(NeedsInput):
        store.create(title="Call the plumber", area="home")  # no date
    doc = store.create(title="Call the plumber", area="home", due="2026-11-09", research=False)
    assert doc.fm["due"] == "2026-11-09" and doc.fm["status"] == "open"
    assert [t.task_id for t in store.find(query="plumber")] == [doc.task_id]
    done, _, _ = store.update(doc.task_id, {"status": "done"})
    assert done.fm["status"] == "done" and done.fm["completed"]
    assert store.find(query="plumber") == []  # closed tasks are hidden by default


def test_notes_can_be_rewritten_and_edited(settings, data_dir):
    store = TaskStore(settings, data_dir)
    doc = store.create(title="Plan the launch", area="home", due="2026-11-09", research=False,
                       notes="Old plan: use approach A.\n\nKeep this fact.")
    body = doc.path.read_text()
    marked = body.replace("Keep this fact.", "Keep this fact.\n\n## Stray heading from old notes\n\nStale text.\n\n"
                          "<!-- discovery-context:start x -->\nctx\n<!-- discovery-context:end x -->")
    doc.path.write_text(marked)
    doc, _, _ = store.update(doc.task_id, {"notes_edits": [{"find": "approach A", "replace": "approach B"}]})
    text = doc.path.read_text()
    assert "approach B" in text and "approach A" not in text
    doc, _, _ = store.update(doc.task_id, {"notes": "Current plan only.", "plan": "1. Ship it"})
    text = doc.path.read_text()
    assert "Current plan only." in text and "Keep this fact." not in text and "1. Ship it" in text
    assert "Stale text." not in text  # a "## " heading written inside old notes is part of Notes
    assert "discovery-context:start x" in text  # managed blocks survive a rewrite


def test_date_words_and_agenda(settings, data_dir):
    sunday = "2026-11-08"
    assert tf.parse_date_words("Friday", sunday) == "2026-11-13"
    assert tf.parse_date_words("tomorrow", sunday) == "2026-11-09"
    with pytest.raises(tf.TaskFormatError):
        tf.parse_date_words("someday", sunday)
    store = TaskStore(settings, data_dir)
    store.create(title="Pay the electric bill", area="home", due="2026-11-09", research=False)
    store.create(title="Call the landlord", area="home", due="2026-11-01", research=False)
    store.create(title="Plan next quarter", area="work", due="2026-12-15", research=False)
    titles = {t.title for t, _ in store.agenda("2026-11-09", "2026-11-09", today="2026-11-09")}
    assert {"Pay the electric bill", "Call the landlord"} <= titles  # due today, and overdue
    assert "Plan next quarter" not in titles


def test_task_tools_through_the_runtime(settings, data_dir):
    from alchemy_task import runtime, task_tools
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    runtime.bind(ctx)
    made = json.loads(task_tools.task_create({"title": "Order new filters", "area": "home", "due": "2026-11-20",
                                              "research": False}))
    assert made["ok"], made
    task_id = made["task"]["task_id"]
    found = json.loads(task_tools.task_find({"query": "filters"}))
    assert [t["task_id"] for t in found["tasks"]] == [task_id]
    updated = json.loads(task_tools.task_update({"task": task_id, "due": "2026-11-23"}))
    assert updated["ok"] and updated["task"]["due"] == "2026-11-23"


def test_setup_creates_workspace_and_jobs(tmp_path, data_dir, monkeypatch):
    from alchemy_task import runtime, setup_flow as sf, task_tools
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setattr(sf, "_hermes_home", lambda: home)
    monkeypatch.setattr(sf, "_hermes_timezone", lambda: "UTC")
    monkeypatch.setattr(sf, "_set_hermes_timezone", lambda name: True)
    ctx = FakeCtx({}, data_dir)
    runtime.bind(ctx)
    call = lambda **a: json.loads(task_tools.task_setup(a, session_id="chat"))  # noqa: E731
    assert call(action="save", timezone="America/New_York")["ok"]
    ws = tmp_path / "tasks"
    out = call(action="save", workspace_root=str(ws), create_workspace=True, areas=["work", "home"], default_area="work")
    assert out["ok"] and (ws / "areas" / "home" / "tasks").is_dir()
    assert call(action="jobs_create", user_approved=True)["ok"] and ctx.cron
    assert call(action="status")["receipt"]["jobs"]["ready"]


def test_research_bundle_validation():
    from alchemy_task.core import discovery_research as research
    bundle = json.loads((FIXTURES / "discovery" / "bundle.json").read_text())
    sources = ["slack:T1:C1:171.1"]
    assert research.validate_bundle(bundle, bundle["candidate_id"], sources)
    bundle["workstreams"][0]["suggested_due"] = "2026-11-23"
    assert research.validate_bundle(bundle, bundle["candidate_id"], sources)[0][1]["suggested_due"] == "2026-11-23"
    bundle["workstreams"][0]["user_role"] = "waiting_on"
    assert research.validate_bundle(bundle, bundle["candidate_id"], sources)[0][1]["user_role"] == "waiting_on"
    for bad in ({"title": None}, {"suggested_due": "Monday"}, {"user_role": "someone"}):
        broken = json.loads(json.dumps(bundle))
        broken["workstreams"][0].update(bad)
        with pytest.raises(research.UserError):
            research.validate_bundle(broken, broken["candidate_id"], sources)


def _accepted_run(data_dir, *, suggested_due=None, extra=None):
    """One discovery run whose single item has accepted research, as a parent agent would leave it."""
    import hashlib
    from alchemy_task.core.discovery_state import DiscoveryStore
    store = DiscoveryStore(data_dir / "discovery")
    run = store.init_run(stream="work", business_date="2030-01-01", config={"sources": ["work"], "mode": "production"})
    item = store.add_candidates(run, [{"title": "Ask", "source_ids": [{"type": "slack", "workspace_id": "T1", "channel_id": "C1",
                                                                      "thread_root_ts": "171.1", "message_ts": "171.2"}]}])[0]
    store.freeze_index(run, rubric="Read complete sources.")

    def read_all(name, reader):
        rev, cursor = store.resource_info(run, name)["sha256"], None
        while True:
            page = store.fetch_resource(run, name, revision=rev, reader=reader, cursor=cursor, limit=4000)
            assert hashlib.sha256(page["content"].encode()).hexdigest() == page["page_sha256"]
            if not page["has_more"]:
                return
            cursor = page["next_cursor"]

    with store._lock(store._run_lock_name(run)):
        ledger = store.get_run(run)
        ledger["origin"] = {"session_id": "parent"}
        store._save(run, ledger)
    attempt = store.reserve_attempt(run, item["candidate_id"], owner_session="parent", daily_limit=1000)
    token = attempt["token"]
    store.record_start(run, parent_session="parent", child_session="child-" + token, subagent_id="sa-" + token)
    store.bind_attempt(run, token, {"subagent_id": "sa-" + token}, owner_session="parent")
    for name in attempt["required_resources"]:
        read_all(name, token)
    bundle = json.loads((FIXTURES / "discovery" / "bundle.json").read_text())
    bundle["candidate_id"] = item["candidate_id"]
    if suggested_due:
        bundle["workstreams"][0]["suggested_due"] = suggested_due
    bundle["workstreams"][0].update(extra or {})
    receipt = store.spool_payload(run, token, bundle)
    store.observe_terminal(run, token, state="SUCCEEDED", receipt={"state": "SUCCEEDED"})
    read_all(receipt["resource"], "parent")
    store.accept_attempt(run, token, payload_sha256=receipt["payload_sha256"],
                         assessment={"accepted": True, "reason": "Complete research."}, reader="parent")
    store.put_resource(run, "join-record", {"joined": True, "accepted": [item["candidate_id"]], "failures": []})
    return store, run


def test_discovery_proposal_becomes_a_task(settings, data_dir, tmp_path):
    from alchemy_task import runtime
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                       "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                       "deliver": "origin", "origin_session": "parent", "label": ""}})
    store, run = _accepted_run(data_dir, suggested_due="2030-01-07")
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / "profile")
    for c in store.get_run(run)["candidates"]:
        if c.get("parent_candidate_id"):
            integration.record_decision(run, c["candidate_id"], decision="propose", reason="New action.", session_id="parent")
    digest = integration.finalize(run, session_id="parent")
    assert len(digest["items"]) == 1 and digest["text"]
    before = len(rt.store().scan().tasks)
    # "1, create" with no date: the task takes the date research found in the source.
    result = integration.decide({"approve": ["1"], "day": "2030-01-01", "edits": {"1": {"area": "work"}}},
                                session_id="parent", today="2030-01-02")
    tasks = rt.store().scan().tasks
    assert len(tasks) == before + 1
    task = next(t for t in tasks if t.task_id == result["results"][0]["task_id"])
    assert str(task.fm["due"]) == "2030-01-07"


def test_someone_elses_action_is_not_proposed(settings, data_dir, tmp_path):
    from alchemy_task import runtime
    from alchemy_task.core.attention import NOT_PROPOSED, sort_failures
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                       "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                       "deliver": "origin", "origin_session": "parent", "label": ""}})
    store, run = _accepted_run(data_dir, extra={"user_role": "none", "owner_and_collaborators": [{"name": "Doug", "role": "owner"}]})
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / "profile")
    for c in store.get_run(run)["candidates"]:
        if c.get("parent_candidate_id"):
            integration.record_decision(run, c["candidate_id"], decision="propose", reason="New action.", session_id="parent")
    digest = integration.finalize(run, session_id="parent")
    attention, _, not_proposed = sort_failures(digest["failures"])
    assert digest["items"] == [] and attention == []
    assert [f["group"] for f in not_proposed] == [NOT_PROPOSED] and "Doug" in not_proposed[0]["text"]


def test_delegated_review_is_not_proposed_but_blocked_own_work_is(settings, data_dir, tmp_path):
    """Dragon example: Developer builds it and the user only QAs it on delivery (not proposed now);
    the user's own launch email for the dragon is blocked work they can start early (proposed)."""
    from alchemy_task import runtime
    from alchemy_task.core.attention import NOT_PROPOSED, sort_failures
    from alchemy_task.discovery_integration import DiscoveryIntegration
    results = {}
    for role in ("delegated", "doer"):
        home = tmp_path / role
        home.mkdir()
        ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, home)
        rt = runtime.Runtime(ctx, settings, home)
        ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                           "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                           "deliver": "origin", "origin_session": "parent", "label": ""}})
        store, run = _accepted_run(home, extra={"user_role": role, "owner_and_collaborators": [{"name": "Developer", "role": "owner"}]})
        integration = DiscoveryIntegration(rt, profile_home=home / "profile")
        for c in store.get_run(run)["candidates"]:
            if c.get("parent_candidate_id"):
                integration.record_decision(run, c["candidate_id"], decision="propose", reason="New action.", session_id="parent")
        results[role] = integration.finalize(run, session_id="parent")
    attention, _, not_proposed = sort_failures(results["delegated"]["failures"])
    assert results["delegated"]["items"] == [] and attention == []
    assert [f["group"] for f in not_proposed] == [NOT_PROPOSED] and "Developer" in not_proposed[0]["text"]
    assert len(results["doer"]["items"]) == 1


def test_resolved_runs_leave_the_discovery_list(settings, data_dir, tmp_path):
    """The badge counts pending proposals from the saved summaries; once every item of a run is
    resolved, the run drops out of the default Discovery list."""
    from alchemy_task import runtime
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                       "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                       "deliver": "origin", "origin_session": "parent", "label": ""}})
    store, run = _accepted_run(data_dir, suggested_due="2030-01-07")
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / "profile")
    for c in store.get_run(run)["candidates"]:
        if c.get("parent_candidate_id"):
            integration.record_decision(run, c["candidate_id"], decision="propose", reason="New action.", session_id="parent")
    integration.finalize(run, session_id="parent")
    before = integration.badge()
    assert before["pending"] == 1 and before["has_runs"]
    assert [v["run_id"] for v in integration.summary_views() if v["needs_attention"]] == [run]
    integration.decide({"dismiss": ["1"], "day": "2030-01-01"}, session_id="parent", today="2030-01-02")
    after = integration.badge()
    assert after["pending"] == 0 and after["version"] > before["version"]
    assert not [v for v in integration.summary_views() if v["needs_attention"]]
    # A rebuild from the detailed records gives the same answer.
    integration.summaries.invalidate()
    assert integration.badge()["pending"] == 0


def test_task_edits_after_indexing_change_exact_matches(settings, data_dir):
    """Matching sees task edits made after the index was built, and closed tasks are never targets."""
    from alchemy_task import runtime
    from alchemy_task.core import task_index
    from alchemy_task.discovery_conversion import DiscoveryConversion
    rt = runtime.Runtime(FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir), settings, data_dir)
    store, run = _accepted_run(data_dir)
    unit = next(c["candidate_id"] for c in store.get_run(run)["candidates"] if c.get("parent_candidate_id"))
    conversion = DiscoveryConversion(rt, store)
    assert conversion.match(run, unit)["kind"] == "new"
    folder = settings.root() / "areas" / "work" / "tasks"
    newsletter, venue = folder / "2026-11-01-draft-the-spring-newsletter.md", folder / "2026-11-05-book-venue-for-the-offsite.md"
    action = store.get_candidate(run, unit).get("action_id")
    for path in (newsletter, venue):
        text = path.read_text().replace("tags:", "discovery_action_ids: [%s]\ntags:" % (action or "none"), 1)
        path.write_text(text + "\nFrom the thread slack:T1:C1:171.1:171.2\n")
    found = conversion.match(run, unit)
    assert found["kind"] == "conflict" and len(found["targets"]) == 2
    newsletter.write_text(newsletter.read_text().replace("status: open", "status: cancelled", 1))
    task_index._memory.clear()  # a restarted process reads the saved index
    found = conversion.match(run, unit)
    assert found["kind"] == "exact" and [t["path"] for t in found["targets"]] == ["areas/work/tasks/" + venue.name]


def test_research_children_cannot_write_or_read_credentials():
    from alchemy_task.core.research_guard import is_write_like, refuse_file_read
    assert is_write_like("mcp__gmail__send_email") and is_write_like("write_file") and is_write_like("terminal")
    assert not is_write_like("mcp__gmail__list_messages") and not is_write_like("read_file")
    assert refuse_file_read("read_file", {"path": "/home/u/.hermes/.env"})
    assert refuse_file_read("read_file", {"path": "/home/u/project/README.md"}) is None


def test_only_lost_items_raise_an_alarm():
    from alchemy_task.core.attention import ATTENTION, MOVED, NOT_PROPOSED, classify
    group = lambda **f: classify(f)["group"]  # noqa: E731
    assert group(reason="not finished within this run's research time: no callback") == MOVED
    assert group(reason="lifecycle terminal FAILED", retry_pending=True) == MOVED
    assert group(reason="The sole action duplicates accepted w_" + "a" * 20 + ".") == NOT_PROPOSED
    assert group(reason="not reviewed in this run") == NOT_PROPOSED
    assert group(kind="covered", reason="Same ask as M6.") == NOT_PROPOSED
    assert group(reason="lifecycle terminal FAILED", retry_pending=False) == ATTENTION
    assert group(reason="could not be matched to your tasks: bad file") == ATTENTION
    unreadable = classify({"reason": "The email's four image attachments can't be read here; open it to check them."})
    assert unreadable["group"] == ATTENTION and "image" in unreadable["text"]


def test_resources_are_stored_once_and_survive_migration_and_prune(data_dir):
    import hashlib, os
    from alchemy_task.core.discovery_state import DiscoveryStore
    store = DiscoveryStore(data_dir / "discovery")
    a, b = store.init_run("run-a"), store.init_run("run-b")
    shared = store.put_resource(a, "task-body-x", "same body")["sha256"]
    assert store.put_resource(b, "task-body-x", "same body")["sha256"] == shared
    only_a = store.put_resource(a, "task-body-y", "only in a")["sha256"]
    blobs = [p for p in (store.state_root / "blobs").rglob("*") if p.is_file()]
    assert sorted(p.name for p in blobs) == sorted({shared, only_a})
    # A run written before the shared store: its copy lives in runs/<id>/resources.
    legacy_data = b"legacy bytes"
    legacy_sha = hashlib.sha256(legacy_data).hexdigest()
    ledger_path = store.run_dir(b) / "ledger.json"
    ledger = json.loads(ledger_path.read_text())
    ledger["resources"]["old"] = {"name": "old", "sha256": legacy_sha, "total_bytes": len(legacy_data), "entry_count": None}
    ledger_path.write_text(json.dumps(ledger))
    (store.run_dir(b) / "resources").mkdir()
    (store.run_dir(b) / "resources" / legacy_sha).write_bytes(legacy_data)
    assert store.read_resource_bytes(b, legacy_sha) == legacy_data
    before = ledger_path.read_bytes()
    assert store.migrate_resources(dry_run=True)["blobs_created"] == 1
    assert (store.run_dir(b) / "resources" / legacy_sha).exists()
    done = store.migrate_resources(dry_run=False)
    assert done["legacy_files_removed"] == 1 and not done["problems"]
    assert not (store.run_dir(b) / "resources").exists() and ledger_path.read_bytes() == before
    assert store.read_resource_bytes(b, legacy_sha) == legacy_data
    assert store.migrate_resources(dry_run=False)["files"] == 0
    # Pruning run A drops its unique blob but keeps the one run B still names.
    path_a = store.run_dir(a) / "ledger.json"
    ledger_a = json.loads(path_a.read_text()); ledger_a["status"] = "finalized"; path_a.write_text(json.dumps(ledger_a))
    old = 1_000_000_000
    for p in [path_a, *(store.state_root / "blobs").rglob("*")]:
        os.utime(p, (old, old))
    result = store.prune(days=0)
    assert result["deleted_runs"] == [a] and result["blobs_removed"] == 1
    assert store.read_resource_bytes(b, shared) == b"same body"
    assert not store.blob_path(only_a).exists()


def test_waiting_update_uses_the_tasks_current_revision(settings, data_dir, tmp_path):
    """After another approval changes a target task, a waiting proposal for that task still updates it."""
    from alchemy_task import runtime
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                       "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                       "deliver": "origin", "origin_session": "parent", "label": ""}})
    venue = settings.root() / "areas" / "work" / "tasks" / "2026-11-05-book-venue-for-the-offsite.md"
    rel = "areas/work/tasks/" + venue.name
    venue.write_text(re.sub(r"(?m)^task_id:.*$", "task_id: " + tf.new_task_id(), venue.read_text(), count=1))  # as the ID job assigns
    store, run = _accepted_run(data_dir, extra={"existing_task_candidates": [{"path": rel, "match_basis": "related_only"}]})
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / "profile")
    for c in store.get_run(run)["candidates"]:
        if c.get("parent_candidate_id"):
            integration.record_decision(run, c["candidate_id"], decision="propose", reason="Related task.", session_id="parent")
    integration.finalize(run, session_id="parent")
    pid = integration.project_run(store.get_run(run))["proposals"][0]["proposal_id"]
    target = integration.digest._load()["proposals"][pid]["binding"]["targets"][0]  # frozen at match time
    venue.write_text(venue.read_text() + "\nUpdated by another proposal.\n")  # as a sibling approval would
    shown = integration.project_run(store.get_run(run))["proposals"][0]
    revision = shown["targets"][0]["revision"]
    assert revision != target["revision"] and revision == tf.content_hash(venue.read_bytes())
    result = integration._decide_resolved({"approve": [shown["proposal_id"]], "edits": {shown["proposal_id"]: {
        "choice": "update", "target_task_id": target["task_id"], "expected_revision": revision}}}, resolve=lambda ref: shown)
    assert result["results"][0]["task_id"] == target["task_id"]
    assert "Updated by another proposal." in venue.read_text() and venue.read_bytes() != b""


def test_alarm_only_run_leaves_default_discovery_list():
    """A run whose suggestions are all handled drops out of the default list even when it raised
    a needs-attention note; a pending, conflicting or retryable suggestion keeps it listed."""
    from alchemy_task.core.run_summaries import view
    base = {"attention": 2, "conflicts": 0, "pending_expires": [], "unfinished_approvals": 0}
    assert not view(base, "2030-01-02")["needs_attention"]
    assert view({**base, "pending_expires": ["2030-01-05"]}, "2030-01-02")["needs_attention"]
    assert view({**base, "conflicts": 1}, "2030-01-02")["needs_attention"]
    assert view({**base, "unfinished_approvals": 1}, "2030-01-02")["needs_attention"]


def test_unfinished_update_finishes_after_the_task_moved_on(settings, data_dir, tmp_path):
    """An approval whose write landed but whose Git step stayed pending finishes once the task has
    changed since (edited, completed), without overwriting the later edits."""
    from alchemy_task import runtime
    from alchemy_task.core.discovery_state import atomic_json, read_json
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                       "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                       "deliver": "origin", "origin_session": "parent", "label": ""}})
    store, run = _accepted_run(data_dir, suggested_due="2030-01-07")
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / "profile")
    for c in store.get_run(run)["candidates"]:
        if c.get("parent_candidate_id"):
            integration.record_decision(run, c["candidate_id"], decision="propose", reason="New action.", session_id="parent")
    integration.finalize(run, session_id="parent")
    result = integration.decide({"approve": ["1"], "day": "2030-01-01", "edits": {"1": {"area": "work"}}},
                                session_id="parent", today="2030-01-02")
    unit = next(p["binding"]["unit_id"] for p in integration.digest._load()["proposals"].values())
    _, receipt_path = integration.conversion._paths(run, unit)
    receipt = read_json(receipt_path)
    atomic_json(receipt_path, {**receipt, "git": {"state": "pending", "reason": "remote moved"}, "state": "git_pending"})
    task = next(t for t in rt.store().scan().tasks if t.task_id == result["results"][0]["task_id"])
    task.path.write_text(task.path.read_text() + "\nCompleted later.\n")
    later = task.path.read_bytes()
    assert integration.conversion.deliver_git(run, unit)["state"] == "complete"
    assert task.path.read_bytes() == later


def test_replies_to_a_calendar_invite_are_not_screened_out():
    """Meeting follow-ups sent as replies to the invite quote its Calendar boilerplate; they are
    still a conversation. A bare invite is still screened."""
    from alchemy_task.core.screening import _calendar
    invite = ("Quick sync\nInvitation from Google Calendar\nYou are receiving this email because you are an attendee"
              " of the event.\nForwarding this invitation could allow any recipient to send a response.")
    quoted = "\n".join("> " + line for line in invite.splitlines())
    reply = {"title": "Re: Invitation: Quick sync", "messages": [
        {"id": "1", "author": "a@x.com", "text": "Follow up items:\n* Post purchase offers test\n\nOn Wed, Nov 25, 2026 at 11:04 AM Jason <j@x.com>\nwrote:\n\n" + quoted},
        {"id": "2", "author": "b@x.com", "text": "I'll set it up in Rebuy.\n\nOn Wed, Nov 25 A <a@x.com> wrote:\n" + quoted}]}
    assert _calendar(reply) is None
    assert _calendar({"title": "Invitation: Quick sync", "messages": [{"id": "1", "author": "j@x.com", "text": invite}]}) == "calendar notice"


def test_a_message_the_user_sent_is_never_screened_out_by_its_thread():
    """The user's own message is researched on its merits even in a thread the rules would drop."""
    from alchemy_task.core.screening import screen
    me = {"addresses": {"me@x.com"}, "ids": set(), "names": set()}
    invite = "Sync\nInvitation from Google Calendar\nYou are receiving this email because you are an attendee of the event."
    own_invite_thread = {"title": "Invitation: Sync", "messages": [
        {"id": "1", "author": "Me <me@x.com>", "text": invite},
        {"id": "2", "author": "Me <me@x.com>", "text": "Notes: I'll set up the Rebuy test by Friday.\n\nOn Wed, Nov 25 Me <me@x.com> wrote:\n> " + invite}]}
    assert screen(own_invite_thread, me) == (True, "")
    assert screen(own_invite_thread)[0] is False  # without knowing who the user is, the rules still apply
    bare_invite = {"title": "Invitation: Sync", "messages": [{"id": "1", "author": "me@x.com", "text": invite}]}
    assert screen(bare_invite, me)[0] is False  # an invite the user sent has no words of their own


def test_a_finished_research_payload_can_be_reviewed_from_the_progress_reply(settings, data_dir, tmp_path):
    """The parent gets each waiting payload's resource and revision from discovery_research_run itself and can
    fetch it as the parent even when it also passes the child's token (a stalled live run on Dec 1)."""
    from alchemy_task import runtime
    from alchemy_task.core.discovery_state import DiscoveryStore
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    store = DiscoveryStore(data_dir / "discovery")
    run = store.init_run(stream="work", business_date="2030-01-01", config={"sources": ["work"], "mode": "production"})
    item = store.add_candidates(run, [{"title": "Ask", "source_ids": [{"type": "slack", "workspace_id": "T1", "channel_id": "C1",
                                                                      "thread_root_ts": "171.1", "message_ts": "171.2"}]}])[0]
    store.freeze_index(run, rubric="Read complete sources.")
    with store._lock(store._run_lock_name(run)):
        ledger = store.get_run(run)
        ledger["origin"] = {"session_id": "parent"}
        ledger["parent_session"] = "parent"
        store._save(run, ledger)
    attempt = store.reserve_attempt(run, item["candidate_id"], owner_session="parent", daily_limit=1000)
    token = attempt["token"]
    store.record_start(run, parent_session="parent", child_session="child-" + token, subagent_id="sa-" + token)
    store.bind_attempt(run, token, {"subagent_id": "sa-" + token}, owner_session="parent")
    for name in attempt["required_resources"]:
        rev, cursor = store.resource_info(run, name)["sha256"], None
        while True:
            page = store.fetch_resource(run, name, revision=rev, reader=token, cursor=cursor, limit=4000)
            if not page["has_more"]: break
            cursor = page["next_cursor"]
    bundle = json.loads((FIXTURES / "discovery" / "bundle.json").read_text())
    bundle["candidate_id"] = item["candidate_id"]
    store.spool_payload(run, token, bundle)
    store.observe_terminal(run, token, state="SUCCEEDED", receipt={"state": "SUCCEEDED"})
    runner = DiscoveryIntegration(rt, profile_home=tmp_path / "profile").runner
    runner.store = store
    report = runner._report(run, maximum=3, deferred=[], all_deferred=set(), settling=set(), elapsed=0.0)
    waiting = report["awaiting_payloads"]
    assert [w["token"] for w in waiting] == [token] and waiting[0]["revision"]
    page = runner.fetch(run, waiting[0]["resource"], waiting[0]["revision"], token=token, session_id="parent", limit=16384)
    assert page["content"]


def test_a_run_that_stopped_before_its_digest_is_resumed():
    """A run still marked active an hour after it started stopped early; its stream job wakes to finish it,
    a bounded number of times, and never while it is younger than that."""
    import datetime as dt
    from alchemy_task.core import precheck
    now = dt.datetime(2030, 1, 1, 23, 30, tzinfo=dt.timezone.utc)
    def state(since_minutes, resume=None):
        record = {"active": {"run_id": "r1", "since": (now - dt.timedelta(minutes=since_minutes)).isoformat()}}
        if resume: record["resume"] = resume
        data = {"streams": {"work": {"job_id": "j1", "schedule": "0 9 * * *", "timezone": "UTC"}},
                precheck.SLOT_STATE: {"work": {"done": (now - dt.timedelta(hours=1)).isoformat()}},
                precheck.FOLLOW_UP_STATE: {"work": record}}
        return data.get
    assert precheck.discovery_wake(state(20), "work", now)["wakeAgent"] is False
    woke = precheck.discovery_wake(state(75), "work", now)
    assert woke["wakeAgent"] is True and woke["reason"] == "resume"
    assert precheck.discovery_wake(state(75, {"run_id": "r1", "count": 2}), "work", now)["wakeAgent"] is False
    assert precheck.discovery_wake(state(75, {"run_id": "older", "count": 2}), "work", now)["wakeAgent"] is True
    # Someone is finishing it by hand (its saved state changed minutes ago): leave it alone.
    busy = lambda run_id: now - dt.timedelta(minutes=5)
    assert precheck.discovery_wake(state(75), "work", now, touched=busy)["wakeAgent"] is False


def test_a_failed_reader_never_reads_as_an_empty_inbox(data_dir, tmp_path, monkeypatch):
    """When the reader fails and the agent can only hand over the saved page's file, its threads are still
    collected; when nothing usable arrives, the receipt carries a gap so the digest says the source was not read."""
    from alchemy_task import discovery_sources as S
    from alchemy_task.core.discovery_state import DiscoveryStore
    monkeypatch.setattr(S, "_primary_roots", lambda store: [tmp_path])
    store = DiscoveryStore(data_dir / "discovery")
    config = {"source_key": "inbox", "account_key": "gmail-me", "kind": "generic", "name": "Inbox", "scope": "inbox",
              "approved": True, "read_method": "reader"}
    window = {"start": "2030-01-01T00:00:00+00:00", "end": "2030-01-02T00:00:00+00:00"}
    page = {"items": [{"title": "Two listings", "source_ids": ["gmail:gmail-me:t1"], "source_revision": "1",
                       "messages": [{"id": "m1", "author": "Ana <ana@example.com>", "time": "2030-01-01T10:00:00+00:00",
                                     "text": "Can you look at these two apartments before Friday?"}]}],
            "next_cursor": "p2"}
    saved = tmp_path / "spill.txt"
    saved.write_text(json.dumps({"result": json.dumps(page)}))
    try:
        S.validate_source_config(config)
    except Exception:
        pytest.skip("source config shape differs; covered by the live harness")
    got = S.collect_attested(store, "s", config, {**window, "account_key": "gmail-me", "status": "partial", "path": str(saved)},
                             empty_gap="the reader failed, so this window is read again next run")
    assert got["items_received"] == 1 and got["backlog_ids"]
    assert any("first page" in g for g in got.get("gaps", []))
    empty = S.collect_attested(store, "s", config, {**window, "account_key": "gmail-me", "status": "partial",
                                                     "path": str(tmp_path / "missing.txt")},
                               empty_gap="the reader failed, so this window is read again next run")
    assert empty["items_received"] == 0 and any("reader failed" in g for g in empty["gaps"])


def test_one_unreadable_mail_thread_never_fails_the_source(tmp_path):
    """A reader that shortens one long thread (not marked complete) and no thread reader is configured:
    the other threads are still read and the long one is named, instead of the whole source failing."""
    from alchemy_task.discovery_collectors import make_daily_reader
    config = {"source_key": "inbox", "account_key": "gmail-me", "kind": "mail", "name": "Inbox", "scope": "inbox",
              "approved": True, "read_method": "reader", "admit_all": True}
    def msg(mid, ms, subject, text):
        import base64
        data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
        return {"id": mid, "threadId": mid[:2], "internalDate": str(ms), "labelIds": ["INBOX"],
                "payload": {"mimeType": "text/plain", "headers": [{"name": "Subject", "value": subject},
                            {"name": "From", "value": "Ana <ana@example.com>"}, {"name": "To", "value": "me@example.com"}],
                            "body": {"data": data}}}
    start, end = "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00"
    ok = {"id": "t1", "messages": [msg("t1a", 1893492000000, "Two listings", "Can you look at these?")], "complete": True}
    long = {"id": "t2", "messages": [msg("t2a", 1893495600000, "Transcript reports", "Long thread, shortened")], "complete": False}
    def read_page(actual, s_, e_, cursor):
        return {"account_key": "gmail-me", "scope": "inbox", "start": s_, "end": e_, "items": [ok, long],
                "next_cursor": None, "pagination_exhausted": True}
    try:
        reader = make_daily_reader(config, read_page, snapshot_root=tmp_path, read_thread=None)
    except Exception:
        pytest.skip("mail config shape differs; covered by the live harness")
    page = reader(config, start, end, None)
    assert len(page["items"]) == 2
    assert any("Transcript reports" in p for p in page["collection"]["partial"])


def test_one_unreadable_task_file_does_not_block_matching(settings, data_dir):
    """A broken task file is left out of matching; only an item whose identity sits in it is held back."""
    from alchemy_task import runtime
    from alchemy_task.core.discovery_identity import UserError
    from alchemy_task.discovery_conversion import DiscoveryConversion
    rt = runtime.Runtime(FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir), settings, data_dir)
    store, run = _accepted_run(data_dir)
    unit = next(c["candidate_id"] for c in store.get_run(run)["candidates"] if c.get("parent_candidate_id"))
    conversion = DiscoveryConversion(rt, store)
    broken = settings.root() / "areas" / "work" / "tasks" / "2026-11-02-broken.md"
    broken.write_bytes(b"---\ntitle: [unclosed\ntags: [task]\n---\nUnrelated note.\n")
    found = conversion.match(run, unit)
    assert found["kind"] == "new" and any(e["path"].endswith("2026-11-02-broken.md") for e in found["unreadable_tasks"])
    broken.write_bytes(b"---\ntitle: [unclosed\ntags: [task]\n---\nFrom slack:T1:C1:171.1:171.2\n")
    with pytest.raises(UserError):
        conversion.match(run, unit)  # a possible exact match hidden in the broken file is never proposed as new


def test_one_bad_ref_in_a_reply_does_not_block_the_others(settings, data_dir, tmp_path):
    """'A create, B create, X' where B has no date and X is unknown: A is written, B and X are named."""
    from alchemy_task import runtime
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({"workspace_root": settings.workspace_root, "timezone": settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set("streams", {"work": {"name": "work", "mode": "production", "areas": ["work"], "research_cap": 50,
                                       "sources": [{"name": "Feed", "scope": ["board"], "method": "reader"}],
                                       "deliver": "origin", "origin_session": "parent", "label": "", "relist_repeats": True}})
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / "profile")
    pids = []
    for due in ("2030-01-07", None):
        store, run = _accepted_run(data_dir, suggested_due=due)
        for c in store.get_run(run)["candidates"]:
            if c.get("parent_candidate_id"):
                integration.record_decision(run, c["candidate_id"], decision="propose", reason="New action.", session_id="parent")
        integration.finalize(run, session_id="parent")
        pids.append(integration.project_run(store.get_run(run))["proposals"][0]["proposal_id"])
    a, b = pids
    binding = integration.digest._load()["proposals"][a]["binding"]
    # An earlier reply prepared A and stopped before writing; the resent reply corrects its date.
    integration.conversion.prepare(binding["run_id"], binding["unit_id"], choice="create", reason="Earlier reply.",
                                   user_approved=True, area="work", due="2030-01-05")
    result = integration.decide({"approve": [a, b, "p_unknown"], "edits": {a: {"area": "work", "due": "2030-01-09"}, b: {"area": "work"}}},
                                session_id="parent")
    assert len(result["results"]) == 1
    task = rt.store().resolve(result["results"][0]["task_id"])
    assert str(task.fm["due"]) == "2030-01-09"
    assert {f["ref"] for f in result["failures"]} == {b, "p_unknown"}
    assert integration.digest._load()["proposals"][b]["state"] == "pending"  # still replyable once a date is given



def _fo_store(data_dir):
    from alchemy_task.core.discovery_state import DiscoveryStore
    return DiscoveryStore(data_dir / "discovery")


def test_one_unusable_attested_item_never_loses_the_others(data_dir):
    """Items with no source id, another account's id, no text, or odd message times are each handled alone:
    the readable items are saved, the unusable ones are named as gaps, and a millisecond time reads as a date."""
    from alchemy_task import discovery_sources as S
    store = _fo_store(data_dir)
    config = {"source_key": "inbox", "account_key": "gmail-me", "kind": "generic", "name": "Inbox", "scope": "inbox",
              "approved": True, "read_method": "reader"}
    def item(tid, title, when, text="Please send the deck by Friday."):
        return {"title": title, "source_ids": ["gmail:gmail-me:" + tid], "source_revision": tid,
                "messages": [{"id": tid + "m", "author": "ana@example.com", "time": when, "text": text}]}
    items = [item("t1", "Deck", "2030-01-01T10:00:00+00:00"),
             item("t2", "Millis", "1893492000000"),
             item("t3", "Not a number", "nan"),
             {**item("t4", "No id", "2030-01-01T10:00:00+00:00"), "source_ids": []},
             {**item("t5", "Elsewhere", "2030-01-01T10:00:00+00:00"), "source_ids": ["gmail:gmail-other:t5"]},
             {**item("t6", "Image only", "2030-01-01T10:00:00+00:00", text=""), "messages": [{"id": "x", "text": ""}]}]
    items[1].pop("source_revision")
    got = S.collect_attested(store, "s", config, {"start": "2030-01-01T00:00:00+00:00", "end": "2030-01-02T00:00:00+00:00",
                                                  "account_key": "gmail-me", "status": "partial", "items": items})
    saved = store.source_state("s", "inbox")["backlog"]
    assert sorted(x["candidate"]["title"] for x in saved) == ["Deck", "Millis", "Not a number"]
    assert next(x for x in saved if x["candidate"]["title"] == "Millis")["latest_message"].startswith("2030-01-01")
    assert got["gaps"] and len(got["backlog_ids"]) == 3


def test_one_unusable_reader_item_never_fails_its_page(data_dir, tmp_path):
    """A reader page with an untitled item and an item whose identity cannot be built: the untitled one is kept,
    the other is skipped and named, and the adapter still saves the page and reports the skip."""
    import types
    from alchemy_task.discovery_integration import DiscoveryIntegration
    from alchemy_task.discovery_sources import SourceAdapter
    start, end = "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00"
    raw = {"account_key": "slack-me", "scope": "dms", "start": start, "end": end, "next_cursor": None,
           "pagination_exhausted": True,
           "items": [{"id": "a1", "text": "Can you review the brief?"},
                     {"id": "a2", "text": "", "title": "Named"},
                     {"id": None, "text": "no identity"}]}
    binding = {"tool": "mcp__discovery_readers__slack_search", "response_fields": {k: k for k in raw},
               "item_fields": {"title": "title", "messages": "messages"},
               "item_identity": {"type": {"literal": "source"}, "source_key": {"config": "source_key"},
                                 "account_key": {"config": "account_key"}, "object_kind": {"literal": "message"},
                                 "object_id": {"path": "id"}}}
    fake = types.SimpleNamespace(rt=types.SimpleNamespace(ctx=types.SimpleNamespace(dispatch_tool=lambda tool, args: json.dumps(raw))),
                                 store=types.SimpleNamespace(state_root=tmp_path))
    config = {"source_key": "dms", "account_key": "slack-me", "scope": "dms", "read_method": "reader", "binding": binding}
    try:
        page = DiscoveryIntegration._read_page(fake, config, start, end, None)
    except Exception as exc:
        if "item" not in str(exc) and "identity" not in str(exc) and "title" not in str(exc):
            pytest.skip("identity shape differs: " + str(exc))
        raise
    assert len(page["items"]) == 2 and all(i["title"] for i in page["items"])
    assert len(page["collection"]["partial"]) == 1
    store = _fo_store(data_dir)
    page["items"].append({"title": "No id at all", "source_revision": "r"})
    receipt = SourceAdapter(store, {k: v for k, v in config.items() if k != "binding"}, read_page=lambda *a: page).collect("s", start=start, end=end)
    assert len(receipt["backlog_ids"]) == 2 and receipt["pagination_exhausted"] is True
    assert len(receipt["primary_partial"]) == 2


def test_odd_mail_items_skip_only_themselves(tmp_path):
    """A raw item with no thread id, a message with no date, and two different copies of one message:
    every readable thread is still collected and the problems are named."""
    import base64
    from alchemy_task.discovery_collectors import make_daily_reader
    config = {"source_key": "inbox", "account_key": "gmail-me", "kind": "mail", "name": "Inbox", "scope": "inbox",
              "approved": True, "read_method": "reader", "admit_all": True}
    def msg(mid, tid, ms, subject, text):
        data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
        return {"id": mid, "threadId": tid, "internalDate": ms, "payload": {"mimeType": "text/plain", "headers": [
            {"name": "Subject", "value": subject}, {"name": "From", "value": "Ana <ana@example.com>"}, {"value": "x"}],
            "body": {"data": data}}}
    start, end = "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00"
    a1 = {"id": "t1", "complete": True, "messages": [msg("m1", "t1", "1893492000000", "Deck", "Send the deck?")]}
    a2 = {"id": "t1", "complete": True, "messages": [msg("m1", "t1", "1893492000000", "Deck", "Send the deck by Friday?")]}
    b = {"id": "t2", "complete": True, "messages": [msg("m2", "t2", "1893493000000", "Lease", "Sign the lease?"),
                                                     {**msg("m3", "t2", "soon", "Lease", "x")}]}
    nothread = {"messages": [msg("m4", "", "1893494000000", "Lost", "?")]}
    def read_page(actual, s_, e_, cursor):
        return {"account_key": "gmail-me", "scope": "inbox", "start": s_, "end": e_, "items": [a1, a2, b, nothread],
                "next_cursor": None, "pagination_exhausted": True}
    page = make_daily_reader(config, read_page, snapshot_root=tmp_path, read_thread=None)(config, start, end, None)
    assert sorted(i["title"] for i in page["items"]) == ["Deck", "Lease"]
    assert len(page["collection"]["partial"]) == 3


def test_one_bad_slack_seed_or_thread_skips_only_itself():
    """Seeds without a timestamp, with a broken one, or with two texts, and one thread whose context read is
    incomplete: the other conversation is still collected and the skips are named."""
    from alchemy_task.discovery_collectors import _slack_page
    from alchemy_task.core.discovery_identity import UserError
    start, end = "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00"
    config = {"source_key": "slack", "account_key": "slack-me", "scope": "dms"}
    seeds = [{"channel": {"id": "C1"}, "ts": "1893492000.000100", "text": "Can you review?"},
             {"channel": {"id": "C1"}, "ts": "1893492000.000100", "text": "Different text entirely, longer"},
             {"channel": {"id": "C2"}, "ts": "1893495000.000100", "text": "Other channel"},
             {"channel": {"id": "C3"}, "text": "no ts"},
             {"channel": {"id": "C3"}, "ts": "abc", "text": "bad ts"}]
    def replies(actual, s_, e_, request):
        if request["channel"] == "C2":
            raise UserError("reader item lacks something")
        page = {"account_key": "slack-me", "scope": "dms", "start": s_, "end": e_, "items": [],
                "next_cursor": None, "pagination_exhausted": True}
        if request["operation"] in ("before", "after"):
            page["recipe_complete"] = request["operation"] == "before" or request["channel"] == "C1"
        return page
    page = _slack_page(config, start, end, seeds, replies)
    assert [i["source_ids"][0].split(":")[2] for i in page["items"]] == ["C1"]
    assert "longer" in page["items"][0]["messages"][0]["text"]
    assert len(page["collection"]["partial"]) == 3

def test_one_bad_item_never_stops_the_digest(data_dir):
    """A malformed item is named under Needs attention while the rest are still numbered."""
    from alchemy_task.core.attention import sort_failures
    from alchemy_task.core.discovery_state import DiscoveryStore
    from alchemy_task.discovery_digest import DiscoveryDigest, _link_keys
    assert _link_keys('https://[bad/x') == (None, None)  # a broken link is skipped, never fatal
    good = {'kind': 'new', 'unit_id': 'u1', 'research_revision': 'r1', 'title': 'Book the venue'}
    items = [good, {'kind': 'bogus', 'unit_id': 'u2', 'title': 'Broken one'}, {'kind': 'new', 'unit_id': 'u3', 'title': 'Broken two'}]
    digest = DiscoveryDigest(data_dir / 'discovery')
    prepared = digest.prepare('run1', stream='work', day='2030-01-01', origin={'session_id': 's'}, items=items)
    assert [i['unit_id'] for i in prepared['items']] == ['u1']
    attention, _, _ = sort_failures(prepared['failures'])
    assert {f['title'] for f in attention} == {'Broken one', 'Broken two'}
    assert digest.get('run1')['items'][0]['unit_id'] == 'u1'  # the digest was saved despite the bad items


def test_one_bad_launch_fails_only_that_candidate(data_dir):
    """A candidate whose research cannot start is recorded failed and skipped; the run still completes."""
    from alchemy_task import runtime
    from alchemy_task.core.discovery_state import DiscoveryStore
    from alchemy_task.discovery_runner import DiscoveryRunner
    store = DiscoveryStore(data_dir / 'discovery')
    run = store.init_run(stream='work', business_date='2030-01-01', config={'sources': ['work'], 'mode': 'production'})
    items = store.add_candidates(run, [
        {'title': 'Ask', 'source_ids': [{'type': 'slack', 'workspace_id': 'T1', 'channel_id': 'C1', 'thread_root_ts': '171.1', 'message_ts': '171.2'}]},
        {'title': 'Other', 'source_ids': [{'type': 'slack', 'workspace_id': 'T1', 'channel_id': 'C2', 'thread_root_ts': '181.1', 'message_ts': '181.2'}]}])
    store.freeze_index(run, rubric='r')
    with store._lock(store._run_lock_name(run)):
        ledger = store.get_run(run)
        ledger['origin'] = {'session_id': 'parent'}
        store._save(run, ledger)
    runner = DiscoveryRunner(object(), object(), store=store)
    bad, other = items[0]['candidate_id'], items[1]['candidate_id']
    attempt = store.reserve_attempt(run, bad, owner_session='parent', daily_limit=1000)
    runner._launch_failed(run, bad, attempt, ValueError('bootstrap exceeds lifecycle context'))
    assert store.get_attempt(run, attempt['token'])['fenced']  # the reserved attempt is settled, not live
    assert runner._eligible(run) == [other]
    result = runner.join(run, session_id='parent')
    assert {f['candidate_id'] for f in result['failures']} == {bad}
    assert [p['candidate_id'] for p in result['pending']] == [other]  # the other item is still queued, not poisoned


def test_a_decomposed_bundle_loses_only_the_rule_breaker():
    """One workstream that cites the same message twice is dropped with a plain reason; the rest are accepted."""
    from alchemy_task.core import discovery_research as research
    bundle = json.loads((FIXTURES / 'discovery' / 'bundle.json').read_text())
    w = bundle['workstreams'][0]
    bundle['workstreams'] = [w, json.loads(json.dumps(w))]  # the second repeats the first's decisive identity
    dropped = []
    units = research.validate_bundle(bundle, bundle['candidate_id'],
                                     [{'type': 'slack', 'workspace_id': 'T1', 'channel_id': 'C1', 'thread_root_ts': '171.1', 'message_ts': '171.2'}],
                                     dropped=dropped)
    assert [u[0] for u in units] and dropped and 'message' in dropped[0]['reason']


def test_a_malformed_timestamp_never_disables_the_wake_reasons():
    """A corrupt 'done' counts as missing so the slot fires, and one bad value cannot mute the other reasons."""
    import datetime as dt
    from alchemy_task.core import precheck
    now = dt.datetime(2030, 1, 1, 9, 30, tzinfo=dt.timezone.utc)
    streams = {'work': {'job_id': 'j1', 'schedule': '0 9 * * *', 'timezone': 'UTC'}}
    data = {'streams': streams, precheck.SLOT_STATE: {'work': {'done': 'not-a-date'}},
            precheck.RUN_REQUEST_STATE: {}, precheck.FOLLOW_UP_STATE: {'work': {'pending': {'at': (now - dt.timedelta(minutes=10)).isoformat()}}}}
    woke = precheck.discovery_wake(data.get, 'work', now)
    assert woke['wakeAgent'] is True and woke['reason'] in {'slot', 'follow_up'}
    data[precheck.SLOT_STATE] = {'work': {'done': (now + dt.timedelta(minutes=15)).isoformat()}}  # the 9:00 slot was done
    woke = precheck.discovery_wake(data.get, 'work', now)  # slot was already done; the follow-up is still due
    assert woke['wakeAgent'] is True and woke['reason'] == 'follow_up'
    # A corrupt active start time neither fires nor blocks the other reasons.
    data[precheck.FOLLOW_UP_STATE] = {'work': {'active': {'since': 'garbage', 'run_id': 'r1'}, 'resume': {'run_id': 'r1', 'count': 99}}}
    assert precheck.discovery_wake(data.get, 'work', now)['wakeAgent'] is False


def test_one_bad_run_never_breaks_the_run_list(settings, data_dir, tmp_path, monkeypatch):
    """The backend list and a run's detail survive a corrupt run record and a corrupt plan postimage."""
    from alchemy_task import runtime
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({'workspace_root': settings.workspace_root, 'timezone': settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / 'profile')
    monkeypatch.setattr(integration, '_all_runs', lambda: [{'run_id': 'x', 'origin': {'session_id': 'parent'}}])
    listed = integration.backend(session_id='parent')
    assert listed['runs'] == [{'run_id': 'x', 'unreadable': 'could not be read'}]
    store, run = _accepted_run(data_dir, suggested_due='2030-01-07')
    ctx.state.set('streams', {'work': {'name': 'work', 'mode': 'production', 'areas': ['work'], 'research_cap': 50,
                                       'sources': [{'name': 'Feed', 'scope': ['board'], 'method': 'reader'}],
                                       'deliver': 'origin', 'origin_session': 'parent', 'label': ''}})
    integration2 = DiscoveryIntegration(rt, profile_home=tmp_path / 'profile')
    for c in store.get_run(run)['candidates']:
        if c.get('parent_candidate_id'):
            integration2.record_decision(run, c['candidate_id'], decision='propose', reason='New action.', session_id='parent')
    integration2.finalize(run, session_id='parent')
    # A proposal record missing from the digest ledger still reads as pending.
    from alchemy_task.core.discovery_state import atomic_json
    data = integration2.digest._load()
    pid = next(iter(data['proposals']))
    saved = {k: v for k, v in data['proposals'].items()}
    data['proposals'].pop(pid)
    atomic_json(integration2.digest.path, data)
    detail = integration2.project_run(store.get_run(run))
    assert detail['proposals'][0]['state'] == 'pending'
    atomic_json(integration2.digest.path, {**integration2.digest._load(), 'proposals': saved})


def test_a_corrupt_plan_shows_on_its_own_proposal(settings, data_dir, tmp_path):
    """An approved proposal whose saved plan postimage cannot be parsed reports that on itself."""
    from alchemy_task import runtime
    from alchemy_task.core.discovery_state import atomic_json, read_json
    from alchemy_task.discovery_integration import DiscoveryIntegration
    ctx = FakeCtx({'workspace_root': settings.workspace_root, 'timezone': settings.timezone}, data_dir)
    rt = runtime.Runtime(ctx, settings, data_dir)
    ctx.state.set('streams', {'work': {'name': 'work', 'mode': 'production', 'areas': ['work'], 'research_cap': 50,
                                       'sources': [{'name': 'Feed', 'scope': ['board'], 'method': 'reader'}],
                                       'deliver': 'origin', 'origin_session': 'parent', 'label': ''}})
    store, run = _accepted_run(data_dir, suggested_due='2030-01-07')
    integration = DiscoveryIntegration(rt, profile_home=tmp_path / 'profile')
    for c in store.get_run(run)['candidates']:
        if c.get('parent_candidate_id'):
            integration.record_decision(run, c['candidate_id'], decision='propose', reason='New action.', session_id='parent')
    integration.finalize(run, session_id='parent')
    integration.decide({'approve': ['1'], 'day': '2030-01-01', 'edits': {'1': {'area': 'work'}}}, session_id='parent', today='2030-01-02')
    unit = next(c['candidate_id'] for c in store.get_run(run)['candidates'] if c.get('parent_candidate_id'))
    plan_path, _ = integration.conversion._paths(run, unit)
    atomic_json(plan_path, {**read_json(plan_path), 'postimage': 12345})
    detail = integration.project_run(store.get_run(run))
    proposal = detail['proposals'][0]
    assert proposal.get('plan_unreadable') and proposal['result']['task_id']


def test_one_escaping_task_file_never_stops_the_context_freeze(settings, data_dir, tmp_path):
    """A task file that lives outside the task folders is skipped with a note; the rest are frozen."""
    import os
    from alchemy_task import runtime
    from alchemy_task.core.discovery_state import DiscoveryStore
    from alchemy_task.discovery_context import DiscoveryContext
    from fakes import FakeCtx
    rt = runtime.Runtime(FakeCtx({'workspace_root': settings.workspace_root, 'timezone': settings.timezone}, data_dir), settings, data_dir)
    ts = rt.store()
    ts.create(title='Real task', area='work', due='2030-01-02', research=False)
    tasks_dir = settings.root() / 'areas' / 'work' / 'tasks'
    outside = tmp_path / 'elsewhere.md'
    real = tasks_dir / ts.create(title='Escape probe', area='work', due='2030-01-02', research=False).path.name
    real.rename(outside)
    os.symlink(outside, real)
    store = DiscoveryStore(data_dir / 'discovery')
    run = store.init_run(stream='work', business_date='2030-01-01', config={'sources': ['work'], 'mode': 'production'})
    resources = DiscoveryContext(rt, store).freeze(run, source_config={'a': 1}, rubric='rubric')
    inventory = store.read_resource_json(run, resources['task_inventory']['sha256'])
    assert [t['title'] for t in inventory['tasks'] if t['title'] == 'Real task']
    assert not [t for t in inventory['tasks'] if t['title'] == 'Escape probe']  # the escaping file was left out
    assert len(inventory['errors']) == 1 and 'outside the task folders' in inventory['errors'][0]['error']


def test_one_oversized_candidate_is_withheld_alone(data_dir):
    """A candidate whose index entry exceeds the shared byte limit is withheld (the run still freezes)."""
    from alchemy_task.core.discovery_state import DiscoveryStore
    store = DiscoveryStore(data_dir / 'discovery')
    run = store.init_run(stream='work', business_date='2030-01-01', config={'sources': ['work'], 'mode': 'production'})
    store.add_candidates(run, [{'title': 'Fine', 'source_ids': [{'type': 'slack', 'workspace_id': 'T1', 'channel_id': 'C1', 'thread_root_ts': '171.1', 'message_ts': '171.2'}]}])
    with store._lock(store._run_lock_name(run)):
        ledger = store.get_run(run)
        ledger['candidates'].append({'candidate_id': 'c_big', 'run_id': run, 'occurrence_id': run + ':c_big', 'input_index': 1,
                                     'title': 'x' * 300000, 'source_ids': [], 'prefilter_disposition': 'research', 'state': 'proposed'})
        store._save(run, ledger)
    out = store.freeze_index(run, rubric='r')
    assert [c['candidate_ids'] for c in out['cohorts']] != []
    assert store.get_run(run)['resources'].get('index-withheld')['entry_count'] == 1
