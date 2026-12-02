"""Code run by scheduled-job stubs under Hermes's Python (no plugin context).

- ``research_wake``: free pre-check for the research sweep (``wakeAgent``).
- ``maintenance``: validator (assign missing IDs) plus push retry. Prints only
  when a problem appears or clears; routine successes (IDs assigned, a waiting
  push that went through) stay silent.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from . import research as rs
from . import validator
from .config import Settings
from .gitops import GitDelivery
from .store import TaskStore


def _settings() -> Settings:
    from hermes_cli.config import load_config_readonly  # public Hermes module
    cfg = load_config_readonly() or {}
    entry = ((cfg.get("plugins") or {}).get("entries") or {}).get("alchemy-task") or {}
    settings = entry.get("settings") or {}

    def get(key: str, default: Any = None) -> Any:
        return settings.get(key, default)

    return Settings.load(get, str(cfg.get("timezone") or ""))


def research_wake(settings: Settings | None = None, data_dir: str = "") -> dict[str, Any]:
    """``{"wakeAgent": false}`` unless some task is waiting for research."""
    try:
        s = settings or _settings()
        if not s.configured:
            return {"wakeAgent": False}
        store = TaskStore(s, Path(data_dir or "/nonexistent-precheck"))  # read-only scan
        waiting = [t.title for t in store.scan().tasks if rs.eligibility(t.fm, rs.model_key(s)) == "eligible"]
        # with the current model setting, so a task blocked by an earlier setting wakes the sweep
    except Exception:  # noqa: BLE001 - a broken pre-check must not wake the model every tick
        return {"wakeAgent": False}
    if not waiting:
        return {"wakeAgent": False}
    return {"wakeAgent": True, "waiting": len(waiting), "examples": waiting[:3]}


def maintenance(data_dir: str, settings: Settings | None = None) -> str:
    """Assign missing IDs, retry unpushed commits. Returns text to deliver, or "" when there is nothing to report.

    Routine successes are silent: users found an hourly "pushed task changes" message noise. A waiting
    push is announced only when an earlier run reported it failing.

    Every reportable condition (file problems, push state, errors) goes into one digest; a message is
    sent only when that digest changes, so a lasting problem is reported once, and again when it clears.
    """
    data = Path(data_dir)
    marker = data / "maintenance-state.sha"
    saved = marker.read_text().split() if marker.exists() else []
    previous = saved[0] if saved else ""
    push_failed_before = "push-failed" in saved[1:]  # only a push that failed earlier is worth announcing
    lines: list[str] = []
    condition: dict[str, Any] = {}
    try:
        s = settings or _settings()
        if not s.configured:
            return ""
        store = TaskStore(s, data)
        report = validator.validate(store, apply=True)
        git = GitDelivery(s, data)
        if report["changed_paths"]:
            git.deliver(report["changed_paths"], "task: assign missing task IDs")
        push_state = "ok"
        if s.git_transport != "none" and git.status().get("needs_push"):
            r = git.retry()
            if r.get("pushed"):
                if push_failed_before:
                    lines.append("Pushed task changes that were waiting.")
            else:
                err = str(r.get("error") or r.get("state") or "")
                import re
                push_state = re.split(r":| \(", err)[0].strip()[:80] or "not pushed"
        condition["push"] = push_state
        condition["problems"] = {k: report[k] for k in ("unsupported", "malformed", "unknown_status",
                                                         "done_without_completed", "area_mismatch",
                                                         "duplicate_task_ids")}
        summary = validator.summarize(report) if report["problems"] else ""
    except Exception as exc:  # noqa: BLE001 - report once, never fail every hour
        condition = {"error": f"{exc.__class__.__name__}: {str(exc)[:120]}"}
        summary = ""
    digest = hashlib.sha256(json.dumps(condition, sort_keys=True, default=str).encode()).hexdigest()
    (data / "maintenance-problems.sha").unlink(missing_ok=True)  # pre-0.1 marker name
    # a failed hourly check says nothing about the push, so keep the earlier push state
    push_failed = push_failed_before if "error" in condition else condition.get("push", "ok") != "ok"
    if digest != previous or push_failed != push_failed_before:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(digest + (" push-failed" if push_failed else ""))
    if digest != previous:
        if "error" in condition:
            lines.append(f"The hourly check failed: {condition['error']}. Run /task status.")
        else:
            push_ok = condition["push"] == "ok"
            if not push_ok:
                lines.append(f"Task changes are committed but not pushed ({condition['push']}). Retrying hourly; "
                             "run /task push after fixing it.")
            if summary:
                lines.append("Task file check: " + summary + " Run /task validate for details.")
            if previous and push_ok and not summary and not lines:
                lines.append("Earlier problems are resolved.")
    if lines:
        return "Alchemy Task: " + " ".join(lines)
    return ""


# ------------------------------------------------------------------ discovery stream wake check
#
# Each discovery stream's job ticks every 30 minutes behind this free check. It wakes the agent only when
# the stream's own slot (the user's frequency and time, in the stream's timezone) has come and not run yet,
# a "run now" was asked for from a chat or the dashboard, or a follow-up is pending (a run left research
# queued). The check only reads plugin state; the run itself records what it consumed.

STREAM_TICK = "*/30 * * * *"
SLOT_STATE = "discovery_slots"
FOLLOW_UP_STATE = "discovery_follow_ups"
RUN_REQUEST_STATE = "discovery_run_requests"
SLOT_LOOKBACK = 12 * 60          # minutes: a slot missed for longer than this waits for the next one
RUN_REQUEST_TTL = 45 * 60        # seconds a "run now" request stays valid
FOLLOW_UP_TTL = 20 * 3600        # seconds a pending follow-up stays valid
ACTIVE_STALE = 6 * 3600          # seconds after which an unfinished run no longer blocks a follow-up
RESUME_AFTER = 60 * 60           # seconds after its last start that a run still open (it stopped before its digest) is resumed
MAX_RESUMES = 2                  # automatic resumes per stopped run
RESUME_QUIET = 20 * 60           # seconds a stopped run's saved state must be untouched before it is resumed


def _cron_field(spec: str, value: int, low: int, high: int) -> bool:
    for part in str(spec).split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            start, end = (int(x) for x in part.split("-", 1))
        else:
            start = end = int(part)
        if start <= value <= end and (value - start) % step == 0:
            return True
    return False


def _cron_matches(schedule: str, local: Any) -> bool:
    minute, hour, dom, month, dow = str(schedule).split()
    cron_dow = (local.weekday() + 1) % 7
    return (_cron_field(minute, local.minute, 0, 59) and _cron_field(hour, local.hour, 0, 23)
            and _cron_field(dom, local.day, 1, 31) and _cron_field(month, local.month, 1, 12)
            and (_cron_field(dow, cron_dow, 0, 7) or (cron_dow == 0 and _cron_field(dow, 7, 0, 7))))


def _now(now: Any = None) -> Any:
    import datetime as dt
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).replace(second=0, microsecond=0)


def _zone(name: str) -> Any:
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name or "UTC")
    except Exception:  # noqa: BLE001 - unknown zone: UTC
        return ZoneInfo("UTC")


def latest_slot(schedule: str, timezone: str, now: Any = None, lookback: int = SLOT_LOOKBACK) -> Any:
    """The most recent instant (UTC) at or before now that the stream's own schedule names, within lookback."""
    import datetime as dt
    if len(str(schedule or "").split()) != 5:
        return None
    cur, zone = _now(now), _zone(timezone)
    for _ in range(lookback + 1):
        if _cron_matches(schedule, cur.astimezone(zone)):
            return cur
        cur -= dt.timedelta(minutes=1)
    return None


def next_slot(schedule: str, timezone: str, now: Any = None, horizon_days: int = 8) -> Any:
    """The next instant (UTC) after now that the stream's own schedule names (for display)."""
    import datetime as dt
    if len(str(schedule or "").split()) != 5:
        return None
    cur, zone = _now(now) + dt.timedelta(minutes=1), _zone(timezone)
    for _ in range(horizon_days * 24 * 60):
        if _cron_matches(schedule, cur.astimezone(zone)):
            return cur
        cur += dt.timedelta(minutes=1)
    return None


def _when(value: Any) -> Any:
    import datetime as dt
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def discovery_wake(get: Any, name: str, now: Any = None, touched: Any = None) -> dict[str, Any]:
    """Why the stream's job should run now: ``{"wakeAgent": true, "reason": "slot"|"run_now"|"follow_up"}``,
    else ``{"wakeAgent": false}``. ``get(key)`` reads one plugin state key; nothing is written."""
    import datetime as dt
    try:
        moment = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        stream = (get("streams") or {}).get(name) or {}
        if not stream.get("job_id"):
            return {"wakeAgent": False}
    except Exception:  # noqa: BLE001 - a broken check must not wake the model every 30 minutes
        return {"wakeAgent": False}

    def done_before(slot: Any) -> bool:
        # An unreadable 'done' counts as missing, so the slot still fires.
        try:
            done = ((get(SLOT_STATE) or {}).get(name) or {}).get("done")
            return bool(done) and slot <= _when(done)
        except Exception:  # noqa: BLE001
            return False

    def slot_reason() -> Any:
        slot = latest_slot(stream.get("schedule") or "", stream.get("timezone") or "UTC", moment)
        if slot is not None and not done_before(slot):
            return {"wakeAgent": True, "reason": "slot", "stream": name, "slot": slot.isoformat()}
        return None

    def run_now_reason() -> Any:
        request = (get(RUN_REQUEST_STATE) or {}).get(name) or {}
        if request.get("at") and 0 <= (moment - _when(request["at"])).total_seconds() <= RUN_REQUEST_TTL:
            return {"wakeAgent": True, "reason": "run_now", "stream": name}
        return None

    def record() -> dict[str, Any]:
        value = (get(FOLLOW_UP_STATE) or {}).get(name) or {}
        return value if isinstance(value, dict) else {}

    def busy(active: dict[str, Any]) -> bool:
        try:
            return bool(active.get("since")) and (moment - _when(active["since"])).total_seconds() < ACTIVE_STALE
        except Exception:  # noqa: BLE001 - an unreadable start time does not block a follow-up
            return False

    def follow_up_reason() -> Any:
        rec = record()
        pending, active = rec.get("pending") or {}, rec.get("active") or {}
        if pending.get("at") and not busy(active) and (moment - _when(pending["at"])).total_seconds() <= FOLLOW_UP_TTL:
            return {"wakeAgent": True, "reason": "follow_up", "stream": name}
        return None

    def resume_reason() -> Any:
        # A run marked active long after it started has stopped before preparing its digest (no follow-up was
        # recorded because only the digest records one). The host never overlaps a job with itself, so a run
        # that is really still going just skips this tick. Resume the same run a bounded number of times.
        rec = record()
        active = rec.get("active") or {}
        if active.get("since") and active.get("run_id"):
            age = (moment - _when(active["since"])).total_seconds()
            resumed = rec.get("resume") or {}
            count = int(resumed.get("count") or 0) if resumed.get("run_id") == active["run_id"] else 0
            # Someone else may be finishing it (a chat resume runs outside this job): leave a run written recently.
            last = touched(active["run_id"]) if touched else None
            quiet = last is None or (moment - last).total_seconds() >= RESUME_QUIET
            if RESUME_AFTER <= age < ACTIVE_STALE and count < MAX_RESUMES and quiet:
                return {"wakeAgent": True, "reason": "resume", "stream": name, "run_id": active["run_id"]}
        return None

    # Each reason is checked on its own: one malformed value never disables the others.
    for check in (slot_reason, run_now_reason, follow_up_reason, resume_reason):
        try:
            found = check()
        except Exception:  # noqa: BLE001 - a broken check must not wake the model every 30 minutes
            continue
        if found:
            return found
    return {"wakeAgent": False}


def discovery_wake_file(data_dir: str, name: str) -> dict[str, Any]:
    """Stub entry point: read the plugin's state.json (read-only) and decide."""
    try:
        data = json.loads((Path(data_dir) / "state.json").read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - no state yet or unreadable: nothing to do
        return {"wakeAgent": False}
    if not isinstance(data, dict):
        return {"wakeAgent": False}

    def touched(run_id: str) -> Any:
        import datetime as dt
        run_dir = Path(data_dir) / "discovery" / "runs" / str(run_id)
        times = [p.stat().st_mtime for p in (run_dir / "ledger.json", run_dir / "supervisor.json") if p.exists()]
        return dt.datetime.fromtimestamp(max(times), dt.timezone.utc) if times else None
    return discovery_wake(data.get, name, touched=touched)
