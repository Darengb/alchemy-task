"""Run a scheduled job from a dashboard request, which has no chat of its own.

When Hermes runs a job by hand it looks for the caller's chat. If it finds one, it runs the job in the
background and later posts a "finished" notice to that chat. A dashboard click has no chat, so any chat
Hermes finds here belongs to someone else: nobody owns the notice, Hermes can never deliver it, and a
graceful restart waits on it.

Hermes looks in two places. The first is the calling context, which ``Context().run`` leaves empty. The
second is the server's own environment, which holds a chat only when the server was started from inside a
chat session; nothing on this thread can hide that, so the job is not started here at all and the caller
leaves it to the job's schedule.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

ROUTE_ENV = "HERMES_SESSION_KEY"
LEAK_STATE = "detached_run_leaks"


def process_chat_route() -> str:
    """The chat this server process itself carries, as Hermes would read it outside any chat turn ('' normally)."""
    def read() -> str:
        try:
            from gateway.session_context import get_session_env
        except Exception:  # noqa: BLE001 - Hermes's reader is unavailable: read the same variable directly
            return os.environ.get(ROUTE_ENV, "")
        return get_session_env(ROUTE_ENV, "") or ""
    try:
        return str(contextvars.Context().run(read) or "").strip()
    except Exception:  # noqa: BLE001
        return str(os.environ.get(ROUTE_ENV, "") or "").strip()


def _background_handle(raw: Any) -> str:
    """The handle Hermes returns when it ran the job in the background for a chat, else ''."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        job = (data or {}).get("job") or {}
        if job.get("delegation_id") or job.get("execution_mode") == "background":
            return str(job.get("delegation_id") or "background")
    except Exception:  # noqa: BLE001 - an unreadable answer is not a background handle
        pass
    return ""


def run_job(rt: Any, job_id: str) -> dict[str, Any]:
    """Run ``job_id`` on this thread with no chat attached; returns when the job has finished.

    ``{'state': 'deferred'}``: the server carries a chat of its own, so nothing was started.
    ``{'state': 'ran', 'result': raw}``: Hermes ran the job here, with no notice to deliver.
    ``{'state': 'leaked', 'handle': id}``: Hermes still tied the run to a chat (it answers at once then).
    """
    if process_chat_route():
        return {"state": "deferred"}
    raw = contextvars.Context().run(rt.ctx.dispatch_tool, "cronjob_manage", {"action": "run", "job_id": job_id})
    handle = _background_handle(raw)
    if not handle:
        return {"state": "ran", "result": raw}
    logger.warning("Hermes tied dashboard run of job %s to a chat (handle %s); its completion notice has no "
                   "owner and may hold a graceful restart.", job_id, handle)
    try:
        import datetime as dt
        leaks = list(rt.ctx.state.get(LEAK_STATE, default=[]) or [])[-4:]
        leaks.append({"at": dt.datetime.now(dt.timezone.utc).isoformat(), "job_id": job_id, "handle": handle})
        rt.ctx.state.set(LEAK_STATE, leaks)
    except Exception:  # noqa: BLE001 - the log line above already records it
        pass
    return {"state": "leaked", "handle": handle}
