"""Advanced settings routes: discovery stream schedules (and run now) plus a few task defaults.

Stream changes go through ``discovery.update_stream`` so the cron job is updated in place, exactly as when
the user asks in chat. The request comes from the profile owner's authenticated UI, which is the approval.
Sources, accounts and areas stay chat-only because they need a conversation to set up safely.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request

from .ui_common import PLUGIN, UIError, handle, runtime

router = APIRouter()

FREQUENCIES = ("daily", "weekdays", "hourly", "every 2 hours", "every 3 hours", "every 4 hours")
# A saved run counts as in progress while it is open and was written to within this window; an open run
# left unfinished (it resumes on the next run) goes quiet and stops showing as running.
ACTIVE_SECONDS = 15 * 60
_FIRED: dict[str, float] = {}  # stream -> time a dashboard Run now started and has not returned yet
RUN_ANSWER_WAIT = 1.5  # seconds Run now waits to learn whether Hermes tied the run to a chat


def _iso(ts: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).replace(microsecond=0).isoformat()


def _ts(value: Any) -> float | None:
    import datetime as dt
    if isinstance(value, (int, float)) and value > 0:
        return float(value) / (1000 if value > 1e12 else 1)
    if isinstance(value, str) and value:
        try:
            d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp()
    return None


def _run_progress(ledger_path: Any, data: dict[str, Any]) -> dict[str, Any]:
    """Where an open run stands, for the dashboard's progress card: {stage, done, total, started_at}.

    stage is "sources" (sources not frozen yet), "research" (done of total parent candidates finished)
    or "digest" (research finished, run not finalized). Never raises; odd files read as "sources".
    """
    from pathlib import Path
    out: dict[str, Any] = {"stage": "sources", "done": 0, "total": 0, "started_at": None}
    try:
        run_dir = Path(ledger_path).parent
        attempts = [a for a in (data.get("attempts") or {}).values() if isinstance(a, dict)] \
            if isinstance(data.get("attempts"), dict) else []
        start = _ts(data.get("created")) or _ts(data.get("created_at"))
        if start is None:
            starts = [t for t in (_ts(a.get("created")) for a in attempts) if t]
            start = min(starts) if starts else None
        if start is None:
            try:
                start = Path(ledger_path).stat().st_ctime
            except OSError:
                start = None
        out["started_at"] = _iso(start) if start else None
        if not data.get("index_revision"):
            return out
        try:
            sup = json.loads((run_dir / "supervisor.json").read_text())
            sup = sup if isinstance(sup, dict) else {}
        except (OSError, ValueError):
            sup = {}
        deferred = {str(x) for key in ("budget_deferred", "time_deferred") for x in (sup.get(key) or [])
                    if isinstance(x, (str, int))}
        done = total = 0
        for c in data.get("candidates") or []:
            if not isinstance(c, dict) or c.get("parent_candidate_id") or c.get("prefilter_disposition") != "research" \
                    or c.get("research_selection") == "pilot_skipped":
                continue
            cid = str(c.get("candidate_id") or "")
            total += 1
            mine = sorted((a for a in attempts if str(a.get("candidate_id")) == cid),
                          key=lambda a: a.get("ordinal") if isinstance(a.get("ordinal"), int) else 0)
            accepted = any(a.get("state") == "accepted_bundle" for a in mine) \
                or (cid and "/" not in cid and (run_dir / "research" / (cid + ".bundle.json")).exists())
            failed = bool(mine) and mine[-1].get("state") in {"exhausted", "failed"}
            if accepted or failed or cid in deferred or c.get("decomposition_state") == "complete":
                done += 1
        out.update(done=done, total=total, stage="digest" if done >= total else "research")
    except Exception:  # noqa: BLE001 - progress is display only
        pass
    return out


def _running_streams(rt: Any) -> dict[str, dict[str, Any]]:
    """{stream name: progress} for streams with a discovery run in progress (see _run_progress)."""
    import time
    from pathlib import Path
    out: dict[str, dict[str, Any]] = {}
    try:
        from ..discovery_integration import get_service
        root = Path(get_service(rt).store.state_root) / "runs"
        now = time.time()
        for ledger in root.glob("*/ledger.json"):
            try:
                if now - ledger.stat().st_mtime > ACTIVE_SECONDS:
                    continue
                data = json.loads(ledger.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("status") == "open" and data.get("stream") \
                    and str(data["stream"]) not in out:
                out[str(data["stream"])] = _run_progress(ledger, data)
    except Exception:  # noqa: BLE001 - the indicator is display only
        pass
    for name, at in list(_FIRED.items()):
        out.setdefault(name, {"stage": "sources", "done": 0, "total": 0, "started_at": _iso(at) if at else None})
    return out


def _next_runs(rt: Any) -> dict[str, str]:
    """Each job's next run time from the public cron list ({} when it cannot be read)."""
    try:
        raw = rt.ctx.dispatch_tool("cronjob_manage", {"action": "list", "include_disabled": True})
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
        return {str(j.get("job_id") or j.get("id")): j.get("next_run_at") for j in data.get("jobs", [])
                if j.get("next_run_at") and j.get("enabled", True) is not False and j.get("state") != "paused"}
    except Exception:  # noqa: BLE001 - next run is display only
        return {}


def _streams(rt: Any) -> list[dict[str, Any]]:
    from .. import discovery
    out = []
    streams = sorted(discovery._streams(rt).items())
    nexts = _next_runs(rt) if any(s.get("job_id") for _, s in streams) else {}
    running = _running_streams(rt) if streams else {}
    for name, s in streams:
        pub = discovery._public(s)
        pub["frequency"] = s.get("frequency") or "daily"
        pub["time"] = s.get("time") or ""
        pub["sources"] = [{"name": x.get("name"), "type": x.get("type"), "scope": x.get("scope")} for x in s.get("sources") or []]
        if s.get("job_id") and str(s.get("job_id")) in nexts:
            from ..jobs import next_stream_run
            pub["next_run_at"] = next_stream_run(s) or nexts.get(str(s.get("job_id")))  # the user's slot, not the 30-min tick
        else:
            pub["next_run_at"] = None
        pub["running"] = name in running
        pub["progress"] = running.get(name)
        out.append(pub)
    return out


def _git_status(rt: Any) -> str:
    try:
        g = rt.git()
        if not g.is_repo():
            return "Not a Git repository"
        return f"Git, pushing to {rt.settings.git_remote}" if rt.settings.git_transport != "none" else "Git, local only"
    except Exception:  # noqa: BLE001
        return "Unknown"


@router.get("/settings")
async def settings(request: Request):
    def run() -> dict[str, Any]:
        rt = runtime()
        s = rt.settings
        try:
            streams = _streams(rt)
        except Exception:  # noqa: BLE001 - discovery is optional
            streams = []
        return {"ok": True, "streams": streams,
                "tasks": {"default_area": s.default_area or None, "research_by_default": bool(s.research_by_default),
                          "research_model": s.research_model or None,
                          "research_provider": s.research_provider or None,
                          "timezone": s.timezone or None, "workspace_root": s.workspace_root or None,
                          "areas": s.known_areas() if s.configured else []},
                "sync": {"git": _git_status(rt)}}
    return await handle(request, run)


@router.patch("/settings/streams/{name}")
async def patch_stream(request: Request, name: str):
    def run(body: dict[str, Any]) -> dict[str, Any]:
        freq = str(body.get("frequency") or "").strip().lower()
        if freq and freq not in FREQUENCIES:
            raise UIError("invalid_request", "Unknown frequency")
        args: dict[str, Any] = {"name": name, "user_approved": True}
        if freq:
            args["frequency"] = freq
        if body.get("time"):
            args["time"] = str(body["time"]).strip()
        if len(args) == 2:
            raise UIError("invalid_request", "Nothing to change")
        rt = runtime()
        from .. import discovery
        try:
            out = discovery.update_stream(rt, args, "")
        except discovery.DiscoveryError as exc:
            raise UIError("invalid_request", str(exc)) from exc
        return {"ok": True, "stream": out.get("stream"), "message": out.get("message")}
    return await handle(request, run, {"frequency", "time"})


@router.post("/settings/streams/{name}/run")
async def run_stream(request: Request, name: str):
    def run(_: dict[str, Any]) -> dict[str, Any]:
        rt = runtime()
        from .. import discovery
        try:
            stream = discovery._get(rt, name)
        except discovery.DiscoveryError as exc:
            raise UIError("not_found", str(exc), 404) from exc
        if not stream.get("job_id"):
            raise UIError("invalid_request", "This stream has no scheduled job yet. Finish its setup in chat.")
        from .tasks_api import _background, _sweep_job_state
        state = _sweep_job_state(rt, stream["job_id"])
        if state == "missing":
            raise UIError("invalid_request", "This stream's scheduled job is missing. Ask Hermes in chat to repair the stream.")
        job_id = stream["job_id"]

        import threading
        import time
        from . import detached_run
        from ..jobs import request_run_now
        stream_name = stream["name"]
        request_run_now(rt, stream_name)  # the stream job's wake check runs the agent only when asked
        if detached_run.process_chat_route():
            # This server was started from inside a chat session, so a run started here would be tied to
            # that chat. The request is saved; the stream's own schedule check starts the run.
            return {"ok": True, "queued": True,
                    "message": f"The {stream_name} discovery run is queued and starts within 30 minutes. This "
                               "Hermes server was started from a chat session; restart it from a terminal or its "
                               "service to start runs at once."}
        answered = threading.Event()
        outcome: dict[str, Any] = {}

        def fire() -> None:
            # From a dashboard request the host runs the job inline for minutes, so fire it off the request.
            _FIRED[stream_name] = time.time()
            try:
                outcome.update(detached_run.run_job(rt, job_id))
            except Exception:  # noqa: BLE001 - the run's own result posts to the stream's chat
                pass
            finally:
                _FIRED.pop(stream_name, None)
                answered.set()
        _background(fire)
        # A run Hermes tied to a chat answers at once; a run executing here answers when the job ends.
        if answered.wait(RUN_ANSWER_WAIT) and outcome.get("state") == "leaked":
            return {"ok": True, "message": f"The {stream_name} discovery run has started, but Hermes tied it to a "
                                           "chat this page does not own. If a later restart waits on it, restart "
                                           "Hermes from a terminal or its service."}
        return {"ok": True, "message": f"The {stream['name']} discovery run has started. Its digest will post to the "
                                       "stream's chat, and its proposals will appear here."}
    return await handle(request, run, set())


@router.patch("/settings/tasks")
async def patch_tasks(request: Request):
    def run(body: dict[str, Any]) -> dict[str, Any]:
        rt = runtime()
        if "default_area" in body:
            area = str(body["default_area"] or "").strip().lower()
            if area and area not in rt.settings.known_areas():
                raise UIError("area", f"{area!r} is not a known area.")
            rt.ctx.set_config("default_area", area)
        if "research_by_default" in body:
            if not isinstance(body["research_by_default"], bool):
                raise UIError("invalid_request", "research_by_default must be true or false")
            rt.ctx.set_config("research_by_default", body["research_by_default"])
        for key in ("research_model", "research_provider"):
            if key in body:
                value = body[key] if body[key] is not None else ""
                limit = 64 if key == "research_provider" else 200  # Hermes rejects a longer launch provider
                if not isinstance(value, str) or len(value.strip()) > limit:
                    raise UIError("invalid_request", f"{key} must be text of at most {limit} characters")
                rt.ctx.set_config(key, value.strip())  # empty: research uses the main model
        return {"ok": True, "plugin": PLUGIN}
    return await handle(request, run, {"default_area", "research_by_default", "research_model", "research_provider"})


# ---------------------------------------------------------------- message filters

_FILTER_ACTIONS = {"add": "filter_add", "update": "filter_update", "remove": "filter_remove", "test": "filter_test",
                   "guidance": "guidance_set"}


def _filters_service(rt: Any):
    from ..discovery_integration import get_service
    return get_service(rt)


@router.get("/settings/filters/{scope}")
async def get_filters(request: Request, scope: str):
    """A stream's message filters and screening guidance, plus the all-streams ones ('*')."""
    def run() -> dict[str, Any]:
        rt = runtime()
        service = _filters_service(rt)
        out = {}
        for key in dict.fromkeys([scope, "*"]):
            try:
                out.update(service.filters("filter_list", stream=key)["scopes"])
            except Exception as exc:  # noqa: BLE001 - an unknown stream name
                raise UIError("not_found", str(exc), 404) from exc
        return {"ok": True, "scopes": out}
    return await handle(request, run)


@router.post("/settings/filters/{scope}")
async def post_filters(request: Request, scope: str):
    """Add, update, remove or test a rule, or set guidance. The signed-in owner's UI is the approval."""
    def run(body: dict[str, Any]) -> dict[str, Any]:
        action = _FILTER_ACTIONS.get(str(body.get("action") or ""))
        if not action:
            raise UIError("invalid_request", "Unknown filter action")
        rt = runtime()
        service = _filters_service(rt)
        from ..core.discovery_identity import UserError
        try:
            out = service.filters(action, stream=scope, rule=body.get("rule"), rule_id=body.get("rule_id"),
                                  guidance=body.get("guidance"), user_approved=action != "filter_test")
        except UserError as exc:
            raise UIError("invalid_request", str(exc)) from exc
        return {"ok": True, **out}
    return await handle(request, run, {"action", "rule", "rule_id", "guidance"})

