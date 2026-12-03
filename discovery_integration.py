"""Profile-local discovery backend using the supported public lifecycle runner.

No private collectors, credential lookup, host registry discovery or model-created
coverage claims. Approved reader bindings map actual tool arguments and returns.
"""
from __future__ import annotations
import copy
import datetime as dt
import json
import os
import re
import hashlib
import sqlite3
import time
from zoneinfo import ZoneInfo
from pathlib import Path
from .runtime import Runtime
from .core.discovery_state import DiscoveryStore, atomic_json, read_json
from .core.discovery_identity import UserError, _component, candidate_id
from .core.reader_policy import check_binding
from .core.discovery_dossiers import content_revision
from .core import taskfile as tf
from .core.discovery_research import child_schema, CANARY, SECRET_VALUE, MAX_TITLE_CHARS, MAX_REASON_CHARS, MAX_STRING_CHARS
from .discovery_context import DiscoveryContext, resolve_identity
from .discovery_sources import (SourceAdapter, collect_attested, inline_primary, has_primary_content, PRIMARY_POINTER_KEYS, validate_source_config, DEFAULT_TRANSCRIPT_SENDERS,
                                DEFAULT_TRANSCRIPT_KEYWORDS, transcript_keywords, transcript_senders)
from .discovery_runner import DiscoveryRunner, RunnerPolicy, make_tool_handlers, make_hooks, CHECKLIST, BINDING_KEYS
from .discovery_conversion import DiscoveryConversion, order_semantic_targets
from .discovery_digest import DiscoveryDigest, coverage_degraded
from .core import attention as _attention
from .core import run_summaries as _summaries
from .core import task_index


def _pick_or_none(value, path):
    """An optional item field: missing reads as None, so one sparse item keeps its other fields."""
    try:
        return _pick(value, path)
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _fallback_title(mapped, item):
    """A short title for a reader item without one: the first line of its text, else 'Untitled message'."""
    for source in (mapped, item if isinstance(item, dict) else {}):
        for key in ('text', 'body', 'snippet', 'content'):
            value = source.get(key) if isinstance(source, dict) else None
            if isinstance(value, str) and value.strip():
                line = ' '.join(value.strip().splitlines()[0].split())
                return (line[:77] + '...') if len(line) > 80 else line
    return 'Untitled message'


def _pick(value, path):
    if not isinstance(path, str): raise UserError('response mapping path must be text')
    for part in path.split('.') if path else []:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


WITHHELD_TITLE = 'Follow-up (title withheld; see source)'
# A run that leaves research queued records one pending follow-up run of the same stream, at most this many a
# local day. The stream's own job (every 30 minutes behind a free wake check) runs it; no job is created.
FOLLOW_UPS_PER_DAY = 2
FOLLOW_UP_STATE = 'discovery_follow_ups'
FINALIZATION_PROJECTION = 'finalization_projection'
RUN_RETENTION_DAYS = 60
# approvals.owner_only is a planned follow-up (per-platform enrollment). v1 refuses to turn it
# on; the gated enrollment/authorization code below stays for that follow-up.
OWNER_ONLY_AVAILABLE = False
OWNER_ONLY_UNAVAILABLE = ('approvals.owner_only is not available in this version; discovery approvals stay open to '
                          "this profile's chats (the gateway controls who may talk to the agent). It is a planned follow-up.")



def resolve_target_reply(proposal, edit):
    """Map a reply like "M29, update" or "M29, update 2" onto the proposal's frozen target list.

    The digest numbers targets in the order stored with the proposal binding, so a position
    always names the same task. "update" alone takes the recommended target when there is one;
    otherwise target_task_id stays unset and the caller must ask which task."""
    targets = proposal.get('targets') or []
    choice = edit.get('choice')
    position = edit.pop('target_position', None)
    if isinstance(choice, str):
        found = re.fullmatch(r'\s*update\s+(\d+)\s*', choice, re.I)
        if found:
            position, edit['choice'] = int(found[1]), 'update'
        elif choice.strip().casefold() == 'update':
            edit['choice'] = 'update'
    if position is not None:
        if isinstance(position, bool) or not isinstance(position, (int, str)) or not str(position).strip().isdigit():
            raise UserError('target position must be the number of a listed existing task')
        position = int(position)
        if not 1 <= position <= len(targets):
            raise UserError(f'target position {position} is not one of the {len(targets)} listed existing tasks')
        chosen = targets[position - 1]['task_id']
        if edit.get('target_task_id') and edit['target_task_id'] != chosen:
            raise UserError('target position and target_task_id name different tasks')
        edit['target_task_id'] = chosen
        edit.setdefault('choice', 'update')
    elif edit.get('choice') == 'update' and not edit.get('target_task_id') and proposal.get('kind') == 'selection':
        recommended = [t for t in targets if t.get('recommended')]
        if len(recommended) == 1: edit['target_task_id'] = recommended[0]['task_id']
    return edit

class FeatureUnavailable(UserError):
    """A refused, not-yet-available setting. Nothing was written."""
_METADATA_LIMITS = {'title': MAX_TITLE_CHARS, 'prefilter_reason': MAX_REASON_CHARS, 'summary': MAX_STRING_CHARS,
                    'due': MAX_STRING_CHARS, 'priority': MAX_STRING_CHARS}


def _text(value):
    """Source _text projection: drop control characters and DEL."""
    return ''.join(ch for ch in str(value) if ch >= ' ' and ch != '\x7f').strip()


def _withheld_title(value):
    title = _text(value or '')[:MAX_TITLE_CHARS]
    return WITHHELD_TITLE if not title or CANARY.search(title) or SECRET_VALUE.search(title) else title


def _project_metadata(item):
    """COL-043 compact metadata projection; the lossless body resource is unchanged."""
    item = dict(item)
    item['title'] = _withheld_title(item.get('title'))
    for key in ('prefilter_reason', 'summary', 'due', 'priority'):
        if key not in item: continue
        value = _text(item[key])[:_METADATA_LIMITS[key]] if isinstance(item[key], str) else ''
        if not value or CANARY.search(value) or SECRET_VALUE.search(value): item.pop(key)
        else: item[key] = value
    return item


def _profile_home():
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()).resolve()


def host_origin(home, session_id, profile):
    """Chat of an ACTUAL host session id from the installing profile's public SessionDB."""
    path = Path(home) / 'state.db'
    if not session_id or not path.is_file(): return None
    try:
        from hermes_state import SessionDB
        db = SessionDB(db_path=path, read_only=True)
        try: row = db.get_session(session_id)
        finally: db.close()
        if not row or not row.get('chat_id') or not row.get('source') or row['source'] in {'cli', 'cron', 'subagent', 'tool', 'api_server'}:
            return None
        try: recorded = json.loads(row.get('origin_json') or '{}')
        except ValueError: recorded = {}
        if not isinstance(recorded, dict): recorded = {}
        return {'profile': profile, 'source': row['source'], 'chat_id': str(row['chat_id']),
                'thread_id': str(row.get('thread_id') or ''), 'parent_chat_id': str(recorded.get('parent_chat_id') or ''),
                # The chat as recorded when the host created the session: for a cron-seeded thread
                # these are the delivering job's captured origin chat name and workspace/guild.
                'chat_name': str(recorded.get('chat_name') or ''), 'scope_id': str(recorded.get('scope_id') or '')}
    except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error):
        return None


def host_conversation(home, session_id):
    """Read active transcript lineage through the host store, never model-supplied rows."""
    path = Path(home) / 'state.db'
    if not session_id or not path.is_file(): return [], None
    try:
        from hermes_state import SessionDB
        db = SessionDB(db_path=path, read_only=True)
        try:
            row = db.get_session(session_id)
            messages = db.get_messages(session_id, include_compacted=True, include_ancestors=True) if row else []
        finally: db.close()
        return messages, row
    except (ImportError, OSError, ValueError, RuntimeError, TypeError, sqlite3.Error):
        return [], None


def _mail_admission_declared(config):
    """Source admission is internal-sender mail minus service senders.

    An empty domain list admits every sender, so it must be explicit.
    """
    if config.get('kind') != 'mail':
        return True
    domains = config.get('sender_domains')
    has_domains = isinstance(domains, list) and domains and all(isinstance(d, str) and d.strip() for d in domains)
    return bool(has_domains) or config.get('admit_all') is True



_MAILBOX_READ_FIELDS = ('account_key', 'scope', 'read_method', 'binding', 'thread_binding')


def _same_mailbox(a, b):
    return a.get('account_key') == b.get('account_key') and a.get('scope') == b.get('scope')


def _sync_skip_lists(configs):
    """Each mail source skips the senders of every transcript source on the same account and scope.

    Derived from the transcript sources themselves, so reconfiguring either
    side never leaves a note-taker email admitted by both.
    """
    for c in configs.values():
        if c.get('kind') != 'mail':
            continue
        skip = []
        for t in configs.values():
            if t.get('kind') == 'transcript' and _same_mailbox(c, t):
                try: skip += transcript_senders(t)
                except UserError: continue
        if skip: c['transcript_senders'] = list(dict.fromkeys(skip))
        else: c.pop('transcript_senders', None)
    return configs


def _check_reader_bindings(config, approved_source):
    """Every reader in a source config (read_method, binding, thread/replies/primary bindings) must be a
    read-only tool, and neither the config nor the approved stream source may add a banned toolset."""
    check_binding(config.get('read_method'), [*(config.get('toolsets') or []), *(approved_source.get('toolsets') or [])])
    bindings = [config.get('binding'), config.get('thread_binding'), config.get('replies_binding'),
                *((config.get('primary_bindings') or {}).values() if isinstance(config.get('primary_bindings'), dict) else [])]
    for binding in bindings:
        if binding is None: continue
        if not isinstance(binding, dict):
            raise UserError('reader binding needs actual tool and response-field mapping')
        check_binding(binding.get('tool'), binding.get('toolsets') or [])
        probe = binding.get('capability')
        if probe is not None:
            check_binding(probe.get('tool') if isinstance(probe, dict) else None)


def _run_sources(configs):
    """Frozen run view: current skip lists, and mailbox_source only while that mailbox reads the same way."""
    out = _sync_skip_lists(copy.deepcopy(configs))
    for c in out.values():
        if c.get('kind') == 'transcript' and c.get('mailbox_source'):
            mail = out.get(c['mailbox_source']) or {}
            if mail.get('kind') != 'mail' or any(mail.get(f) != c.get(f) for f in _MAILBOX_READ_FIELDS):
                c.pop('mailbox_source')
            else:
                # The mailbox keeps whole threads it admits (forwarded notes included): one email, one candidate.
                c['mailbox_admission'] = {f: copy.deepcopy(mail[f]) for f in MAILBOX_ADMISSION_FIELDS if f in mail}
    return out


MAILBOX_ADMISSION_FIELDS = ('sender_domains', 'excluded_senders', 'transcript_senders', 'owner_email', 'owner_report_pattern', 'admit_all')


def _transcript_name(mail, key, taken):
    """Stream source name for a mailbox's transcript source, at most 80 chars and unique."""
    base = ' '.join(str(mail.get('name') or key).split()) + ' meeting transcripts'
    if len(base) <= 80 and base not in taken:
        return base
    suffix = ' ' + hashlib.sha256(key.encode()).hexdigest()[:8]
    return base[:80 - len(suffix)].rstrip() + suffix

TIME_BOX_REASON = "not finished within this run's research time"
TIME_BOX_DEFERRED_PREFIX = 'Research time ran out'
# Attested sources re-read this much before their read-up-to marker, for late edits and clock skew.
ATTESTED_OVERLAP = dt.timedelta(hours=2)


def _iso_time(value):
    parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _accepts(function, name):
    """True when the callable takes the named keyword (another module may add it later)."""
    import inspect
    try:
        return name in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


class DiscoveryIntegration:
    def __init__(self, rt, *, profile_home=None):
        self.rt = rt
        self.utcnow = lambda: dt.datetime.now(dt.timezone.utc)
        self.home = Path(profile_home).resolve() if profile_home else _profile_home()
        self.store = DiscoveryStore(rt.data_dir / 'discovery')
        self.digest = DiscoveryDigest(rt.data_dir / 'discovery')
        self.conversion = DiscoveryConversion(rt, self.store)
        self.summaries = _summaries.RunSummaries(self.store)
        # Research runs as short bounded calls inside the default host tool
        # deadline; no operator timeout configuration or receipt is needed.
        self.runner = DiscoveryRunner(rt.ctx, rt, store=self.store, recovery_authorizer=self._authorize_recovery)

    def _scheduled_identity(self, stream):
        """Only the public host execution identity can grant scheduled authority."""
        method = getattr(self.rt.ctx, 'current_cron_execution', None)
        execution = method() if callable(method) else None
        if execution is None: return None
        from .discovery_runner import normalize
        # normalize supports host Records/dataclasses, not arbitrary model args.
        receipt = normalize(execution)
        if not isinstance(receipt, dict): return None
        binding = stream.get('job_binding') or {}
        if (binding.get('verified') is not True or binding.get('job_id') != stream.get('job_id')
                or binding.get('origin_session') != stream.get('origin_session')
                or binding.get('profile') != getattr(self.rt.ctx, 'profile_name', None)
                or receipt.get('profile') != binding.get('profile')
                or (receipt.get('job_id') != binding.get('job_id')
                    and receipt.get('job_id') not in self._follow_up_job_ids(stream.get('name')))
                or not receipt.get('execution_id')):
            return None
        if not receipt.get('scheduled_instant'):
            # A manual "run now" of the bound job (host source 'direct') has no scheduled occurrence; it is
            # still this stream's own job, started by the user, so it counts from its start time.
            if receipt.get('source') != 'direct' or not receipt.get('started_at'):
                return None
            receipt = {**receipt, 'scheduled_instant': receipt['started_at']}
        return receipt

    def _follow_up_job_ids(self, name):
        """Legacy one-shot follow-up jobs an earlier version created for the stream. One still waiting to fire
        after an update acts as the stream's own job once; new follow-ups never create jobs."""
        record = (self.rt.ctx.state.get(FOLLOW_UP_STATE, default={}) or {}).get(name) or {}
        return [j for j in record.get('job_ids') or [] if isinstance(j, str) and j]

    def _queued_count(self, ledger):
        """Research items still waiting after this run: queued or deferred, or blocked with their one retry left."""
        count = 0
        for config in ledger['config'].get('sources', []):
            if not isinstance(config, dict) or not config.get('source_key'): continue
            self.store.drop_stale_pending(ledger['stream'], config['source_key'])
            self.refilter_waiting(ledger, config)
            for entry in self.store.source_state(ledger['stream'], config['source_key'])['backlog']:
                retry = entry['status'] == 'blocked' and int(entry.get('retries') or 0) < 1
                if entry['status'] in {'queued', 'deferred'} or retry:
                    count += 1
        return count

    def _queued_reason(self, run_id, join, queued):
        """Why items still wait: 'daily_cap' (the stream's research cap was reached), 'time' (the time box), else ''."""
        if not queued: return ''
        with self.runner._state(run_id) as state:
            budget, timed = set(state.get('budget_deferred') or []), set(state.get('time_deferred') or [])
        if budget - timed: return 'daily_cap'
        if timed or any(str(d.get('reason') or '').startswith(TIME_BOX_DEFERRED_PREFIX) for d in join.get('deferred') or [] if isinstance(d, dict)):
            return 'time'
        return ''

    def _start_follow_up(self, run_id, ledger, stream, queued):
        """Record one pending follow-up run of the same stream, at most FOLLOW_UPS_PER_DAY a local day per stream.
        The stream's own job runs it at its next 30-minute tick (its wake check reads this record); nothing is
        scheduled here, so a scheduled run never creates jobs. True when a follow-up is pending for this run."""
        binding = stream.get('job_binding') or {}
        if (not queued or ledger.get('lineage', {}).get('operation') or not stream.get('job_id')
                or binding.get('verified') is not True or ledger['config'].get('mode') != stream.get('mode', 'production')):
            return False
        name = stream['name']
        now = self.utcnow()
        today = now.astimezone(ZoneInfo(stream.get('timezone') or ledger['config'].get('timezone') or 'UTC')).date().isoformat()
        with self.store._lock('follow-up:' + name):
            records = copy.deepcopy(self.rt.ctx.state.get(FOLLOW_UP_STATE, default={}) or {})
            record = records.get(name) or {}
            if run_id in (record.get('runs') or []):
                return (record.get('pending') or {}).get('run_id') == run_id
            if record.get('date') != today:
                record = {**record, 'date': today, 'count': 0}
            if int(record.get('count') or 0) >= FOLLOW_UPS_PER_DAY:
                return False
            record.update(count=int(record.get('count') or 0) + 1, runs=((record.get('runs') or []) + [run_id])[-20:],
                          pending={'run_id': run_id, 'at': now.isoformat(), 'date': today})
            records[name] = record
            self.rt.ctx.state.set(FOLLOW_UP_STATE, records)
        return True

    def _mark_scheduled_start(self, stream, execution):
        """A start by the stream's own job: work out why it woke (the same check its pre-run script made) and
        record what this run consumes, so the same slot, request or follow-up never runs twice.
        Returns 'slot', 'run_now', 'follow_up', 'resume' or '' (woken with nothing recorded: an ordinary run)."""
        from .core import precheck
        name = stream['name']
        state = self.rt.ctx.state
        if execution.get('job_id') != stream.get('job_id'):
            return 'follow_up'  # a legacy one-shot follow-up job
        wake = precheck.discovery_wake(lambda key: state.get(key, default=None), name, self.utcnow())
        reason = wake.get('reason') or ''
        if execution.get('source') == 'direct' and reason != 'slot':
            reason = 'run_now'  # a manual run of the job is a full run
        with self.store._lock('follow-up:' + name):
            if reason == 'slot':
                slots = copy.deepcopy(state.get(precheck.SLOT_STATE, default={}) or {})
                slots[name] = {**(slots.get(name) or {}), 'done': wake['slot'], 'schedule': stream.get('schedule')}
                state.set(precheck.SLOT_STATE, slots)
            if reason in {'slot', 'run_now'}:
                requests = copy.deepcopy(state.get(precheck.RUN_REQUEST_STATE, default={}) or {})
                if requests.pop(name, None) is not None:
                    state.set(precheck.RUN_REQUEST_STATE, requests)
            if reason:
                # Any run of the stream researches the queue first, so a pending follow-up is consumed too.
                records = copy.deepcopy(state.get(FOLLOW_UP_STATE, default={}) or {})
                record = records.get(name) or {}
                changed = record.pop('pending', None) is not None
                if reason == 'resume':
                    # Count automatic resumes of this stopped run so a run that keeps stopping cannot loop.
                    earlier = record.get('resume') or {}
                    count = int(earlier.get('count') or 0) if earlier.get('run_id') == wake.get('run_id') else 0
                    record['resume'] = {'run_id': wake.get('run_id'), 'count': count + 1, 'at': self.utcnow().isoformat()}
                    changed = True
                if changed:
                    records[name] = record
                    state.set(FOLLOW_UP_STATE, records)
        return reason

    def _mark_active(self, name, run_id, *, done=False):
        """A production run of the stream is in progress (blocks a follow-up wake) until finalize."""
        with self.store._lock('follow-up:' + name):
            records = copy.deepcopy(self.rt.ctx.state.get(FOLLOW_UP_STATE, default={}) or {})
            record = records.get(name) or {}
            if done:
                if (record.get('active') or {}).get('run_id') != run_id:
                    return
                record.pop('active')
            else:
                record['active'] = {'run_id': run_id, 'since': self.utcnow().isoformat()}
            records[name] = record
            self.rt.ctx.state.set(FOLLOW_UP_STATE, records)

    def _authorize_recovery(self, run_id, old_parent, session_id):
        """A new session adopts a saved run when the actor may act: any chat of this profile, or the
        stream's own bound job. The run keeps its frozen window, children and charges."""
        run = self.store.get_run(run_id)
        stream = self._stream(run['config'].get('stream_name', run['stream']))
        if self._actor_refusal(session_id, stream):
            return False
        execution = self._scheduled_identity(stream)
        frozen = run['origin'].get('job_binding')
        if execution and (not frozen or frozen != stream.get('job_binding')
                          or run['origin'].get('stream_origin_session') != stream['origin_session']):
            return False
        with self.runner._state(run_id) as state:
            state.setdefault('adoptions', []).append({'from_session': old_parent, 'to_session': session_id,
                                                      'execution': execution, 'job_binding': frozen})
        return True

    def _in_cron(self):
        method = getattr(self.rt.ctx, 'current_cron_execution', None)
        from gateway.session_context import get_session_env
        return bool((callable(method) and method() is not None) or get_session_env('HERMES_CRON_SESSION'))

    def _profile_session(self, session_id):
        """True/False when this profile's own SessionDB can tell whether the session is its own, else None."""
        path = self.home / 'state.db'
        if not session_id or not path.is_file(): return None
        try:
            from hermes_state import SessionDB
            db = SessionDB(db_path=path, read_only=True)
            try: row = db.get_session(session_id)
            finally: db.close()
        except (ImportError, OSError, ValueError, RuntimeError, TypeError, sqlite3.Error):
            return None
        return bool(row)

    def _actor_refusal(self, session_id, stream=None, *, read=False):
        """Authority by who acts, not where: any chat or session of this profile may act.

        Refused: no host session, a research/discovery child, and a scheduled run other than the stream's own
        bound job
        (when acting; an unattended unrelated job never spends research or sends). Delivery
        DESTINATION is not decided here: it stays the stream's saved origin or approved target.
        """
        if not session_id: return 'actual host session required'
        if self.runner._child_for(session_id, ''): return 'research child cannot act for the parent'
        if stream is not None and self._scheduled_identity(stream): return None
        if not read and self._in_cron(): return 'only the stream\'s own bound scheduled job may act from a scheduled run'
        return None

    def _actor_allowed(self, session_id, stream=None, *, read=False):
        return not self._actor_refusal(session_id, stream, read=read)

    def _host_origin(self, session_id):
        """Read the installing profile's public SessionDB by ACTUAL host id."""
        return host_origin(self.home, session_id, self.rt.ctx.profile_name)

    def origin_authorized(self, stream, session_id):
        """Display only: is this session the stream's origin chat? Never an authority gate."""
        return bool(self._origin_relation(stream, session_id))

    def _origin_relation(self, stream, session_id):
        """Which chat is the origin (display); authority is _actor_refusal."""
        if session_id == stream.get('origin_session'): return 'exact'
        original = self._host_origin(stream.get('origin_session'))
        reply = self._host_origin(session_id)
        if not original or not reply or original['profile'] != reply['profile'] or original['source'] != reply['source']:
            return None
        if (original['chat_id'], original['thread_id']) == (reply['chat_id'], reply['thread_id']):
            return 'exact'
        return None

    def approval_settings(self):
        saved = self.rt.ctx.state.get('discovery_approvals', default={}) or {}
        return {'owner_only': saved.get('owner_only', False), 'owners': copy.deepcopy(saved.get('owners', {}))}

    def _sender(self, session_id):
        # The current gateway turn wins over a shared session's original creator.
        from gateway.session_context import get_session_env
        if get_session_env('HERMES_SESSION_ID') == session_id:
            platform = get_session_env('HERMES_SESSION_PLATFORM')
            ids = [get_session_env('HERMES_SESSION_USER_ID'), get_session_env('HERMES_SESSION_USER_ID_ALT')]
        else:
            _, row = host_conversation(self.home, session_id)
            row = row or {}
            try: origin = json.loads(row.get('origin_json') or '{}')
            except ValueError: origin = {}
            platform = row.get('source', '')
            ids = [row.get('user_id'), origin.get('user_id_alt')]
        return platform, list(dict.fromkeys(str(x) for x in ids if x and not str(x).startswith('system:')))

    def authorize_approval(self, session_id):
        if not session_id or self.runner._child_for(session_id, ''):
            raise UserError('research child cannot approve discovery changes')
        method = getattr(self.rt.ctx, 'current_cron_execution', None)
        from gateway.session_context import get_session_env
        if (callable(method) and method() is not None) or get_session_env('HERMES_CRON_SESSION'):
            raise UserError('scheduled run cannot approve discovery changes')
        settings = self.approval_settings()
        if settings['owner_only']:
            platform, ids = self._sender(session_id)
            owners = settings['owners'].get(platform, [])
            if not set(ids).intersection(owners):
                raise UserError('approvals.owner_only is on; only the confirmed owner for this platform may approve, dismiss, revise or cancel')

    def configure_approvals(self, config, *, session_id='', user_approved=False, dashboard=False):
        if set(config) != {'owner_only'} or type(config['owner_only']) is not bool:
            raise UserError('approvals accepts only owner_only: boolean')
        if user_approved is not True:
            raise UserError('confirm approvals.owner_only with the user first')
        if config['owner_only'] and not OWNER_ONLY_AVAILABLE:
            raise FeatureUnavailable(OWNER_ONLY_UNAVAILABLE)
        settings = self.approval_settings()
        if not dashboard:
            # An unregistered platform can be enrolled only by this explicit confirmed
            # setting action. It cannot approve anything until it has been enrolled.
            platform, ids = self._sender(session_id)
            if settings['owner_only'] and platform in settings['owners']:
                self.authorize_approval(session_id)
            elif settings['owner_only'] and not config['owner_only']:
                self.authorize_approval(session_id)
            else:
                method = getattr(self.rt.ctx, 'current_cron_execution', None)
                from gateway.session_context import get_session_env
                if (callable(method) and method() is not None) or get_session_env('HERMES_CRON_SESSION') or self.runner._child_for(session_id, ''):
                    raise UserError('scheduled run or child cannot configure approvals')
            if config['owner_only']:
                if not platform or not ids: raise UserError('host sender user ID unavailable; turn owner_only on from your own chat')
                settings['owners'][platform] = ids
        elif config['owner_only'] and not settings['owners']:
            raise UserError('confirm owner identity from your own chat with discovery_config action=approvals first')
        settings['owner_only'] = config['owner_only']
        self.rt.ctx.state.set('discovery_approvals', settings)
        return settings

    def _stream(self, stream):
        from .discovery import _get
        return _get(self.rt, stream)

    def _stream_or_frozen(self, name, origin_session):
        """Saved stream, or a removed stream's frozen origin: its digests/runs keep their origin binding."""
        from .discovery import DiscoveryError
        try:
            return self._stream(name)
        except DiscoveryError:
            return {'name': name, 'origin_session': origin_session, 'removed': True}

    def confirm_identity(self, account_key, identity, *, user_confirmed=False):
        _component(account_key, 'account key')
        if user_confirmed is not True:
            raise UserError('confirm explicit account identity mapping with user first')
        metadata = {**identity, 'account_key': account_key, 'confirmed': True}
        if set(identity) - {'name', 'aliases', 'user_id'}:
            raise UserError('identity mapping accepts only name, aliases and user_id')
        if not any(identity.get(k) for k in ('name', 'aliases', 'user_id')):
            raise UserError('explicit required identity fields missing; never infer name from email')
        if identity.get('name'):
            resolved = resolve_identity(metadata, [])
            if resolved['status'] != 'ready': raise UserError('missing or ambiguous account identity')
        if 'aliases' in identity and (not isinstance(identity['aliases'], list) or any(not isinstance(a, str) or not a for a in identity['aliases'])):
            raise UserError('aliases must be explicit nonempty strings')
        accounts = self.rt.ctx.state.get('discovery_identity_accounts', default={}) or {}
        previous = accounts.get(account_key)
        accounts[account_key] = metadata
        self.rt.ctx.state.set('discovery_identity_accounts', accounts)
        if previous is not None and previous != metadata:
            # Saved sources copied the old mapping and may carry its literals in
            # approved queries. They need visible review, not silent reuse.
            configs = self.rt.ctx.state.get('discovery_sources', default={}) or {}
            changed = False
            for stream_configs in configs.values():
                for saved in stream_configs.values():
                    if saved.get('account_key') == account_key and (saved.get('relevance') or {}).get('identity_requirements'):
                        saved['needs_reconfigure'] = {'status': 'needs_input', 'reason': 'confirmed account identity changed; review seed queries and relevance, then run discovery_config action=source again'}
                        changed = True
            if changed: self.rt.ctx.state.set('discovery_sources', configs)
        return accounts[account_key]

    def configure(self, stream, config, *, user_approved=False):
        configured = copy.deepcopy(config)
        configured.pop('needs_reconfigure', None)
        current = self._stream(stream)
        if user_approved is not True:
            raise UserError('approve source/account/scope/reader mapping before configuration')
        _component(configured.get('source_key'), 'source key')
        _component(configured.get('account_key'), 'account key')
        approved = [s for s in current['sources'] if s['name'] == configured.get('name')]
        if len(approved) != 1 or approved[0]['scope'] != configured.get('scope'):
            raise UserError('source scope differs from approved stream; update approved stream first')
        relevance = configured.get('relevance')
        if not isinstance(relevance, dict) or 'identity_requirements' not in relevance or not relevance.get('rules'):
            raise UserError('declare relevance rules and their actual identity requirements')
        if relevance['identity_requirements']:
            account = (self.rt.ctx.state.get('discovery_identity_accounts', default={}) or {}).get(configured['account_key'])
            if account: configured['identity'] = account
        validate_source_config(configured)
        if not _mail_admission_declared(configured):
            raise UserError('mail source needs approved sender_domains (internal sender domains) or explicit admit_all: true')
        binding = configured.get('binding')
        if binding:
            if not isinstance(binding, dict) or not binding.get('tool') or not isinstance(binding.get('response_fields'), dict):
                raise UserError('reader binding needs actual tool and response-field mapping')
            if binding['tool'] != configured['read_method']:
                raise UserError('binding tool must equal approved read_method')
        _check_reader_bindings(configured, approved[0])
        configured['approved'] = True
        configs = self.rt.ctx.state.get('discovery_sources', default={}) or {}
        mine = configs.setdefault(current['name'], {})
        if configured.get('kind') == 'transcript':
            others = sorted(k for k, c in mine.items() if k != configured['source_key'] and c.get('kind') == 'transcript' and _same_mailbox(c, configured))
            if others:
                raise UserError('transcript source(s) %s already cover this account and scope; update that source instead, so one email is never admitted twice' % ', '.join(others))
        mine[configured['source_key']] = configured
        # Skip lists follow the transcript sources, so re-saving a mail source
        # never drops its transcript_senders.
        _sync_skip_lists(mine)
        configured = copy.deepcopy(mine[configured['source_key']])
        self.rt.ctx.state.set('discovery_sources', configs)
        from .jobs import reconcile_discovery_job
        reconcile_discovery_job(self.rt, current)
        return configured

    def configure_transcripts(self, stream, *, exclude=None, senders=None, keywords=None, admit_all=False, remove=False, user_approved=False):
        """One opt-in: a meeting-transcript source for every configured mailbox not excluded.

        Each transcript source reuses its mailbox's account_key, scope and reader,
        so the mailbox snapshot is read once. The mail source then skips the
        transcript senders, so one email never yields two candidates. Re-running
        never resets a saved transcript source: it is kept, and only fields the
        caller passes (service_senders, keywords, admit_all) change it.
        """
        if user_approved is not True:
            raise UserError('ask the user once (naming each mailbox, the default note-takers and keywords) before adding transcript sources')
        from .discovery import _lock
        current = self._stream(stream)
        with _lock:
            all_configs = self.rt.ctx.state.get('discovery_sources', default={}) or {}
            configs = copy.deepcopy(all_configs.get(current['name'], {}))
            exclude = [str(x) for x in (exclude or [])]
            mails = {k: c for k, c in configs.items() if c.get('kind') == 'mail'}
            unknown = [k for k in exclude if k not in mails]
            if unknown:
                raise UserError('exclude names unknown mail source(s) %s; mail sources: %s' % (', '.join(unknown), ', '.join(sorted(mails)) or 'none'))
            chosen = {k: c for k, c in mails.items() if k not in exclude}
            excluded_existing = sorted(k + '-transcripts' for k in exclude if (configs.get(k + '-transcripts') or {}).get('kind') == 'transcript')
            if not chosen and not (remove is True and excluded_existing):
                raise UserError('needs_input: meeting transcripts need an email source; configure one first')
            for key, mail in sorted(chosen.items()):
                legacy = sorted(k for k, c in configs.items() if c.get('kind') == 'transcript' and k != key + '-transcripts' and _same_mailbox(c, mail))
                if legacy:
                    raise UserError('mail source %s already has transcript source(s) %s on the same account and scope; update or remove that source with action=source instead of adding a second one, so one email is never admitted twice' % (key, ', '.join(legacy)))
            shape = {'kind': 'transcript', 'service_senders': list(DEFAULT_TRANSCRIPT_SENDERS) if senders is None else list(senders),
                     'keywords': list(DEFAULT_TRANSCRIPT_KEYWORDS) if keywords is None else list(keywords)}
            if admit_all is True: shape['admit_all'] = True
            shape['service_senders'], shape['keywords'] = transcript_senders(shape), transcript_keywords(shape)
            explicit = {}
            if senders is not None: explicit['service_senders'] = shape['service_senders']
            if keywords is not None: explicit['keywords'] = shape['keywords']
            if admit_all is True: explicit['admit_all'] = True
            streams = copy.deepcopy(self.rt.ctx.state.get('streams', default={}) or {})
            entry = streams[current['name']]
            created, kept, updated, removed = [], [], [], []
            for key, mail in sorted(chosen.items()):
                approved = [s for s in entry['sources'] if s['name'] == mail.get('name') and s['scope'] == mail.get('scope')]
                if len(approved) != 1:
                    raise UserError('mail source %s no longer matches the approved stream; reconfigure it first' % key)
                tkey = key + '-transcripts'
                existing = configs.get(tkey)
                if existing is not None and existing.get('kind') != 'transcript':
                    raise UserError('source key %s is already used by a %s source' % (tkey, existing.get('kind') or 'generic'))
                if existing is not None:
                    config = copy.deepcopy(existing)
                    config.update(copy.deepcopy(explicit))
                    if 'service_senders' in explicit: config.pop('service_sender', None)
                    config['mailbox_source'] = key
                    validate_source_config(config)
                    transcript_senders(config), transcript_keywords(config)
                    changed = any(existing.get(f) != v for f, v in explicit.items()) or ('service_senders' in explicit and 'service_sender' in existing)
                    (updated if changed else kept).append(tkey)
                    name = config.get('name')
                else:
                    others = {c.get('name') for k, c in configs.items() if k != tkey}
                    name = _transcript_name(mail, key, others)
                    config = {k: copy.deepcopy(v) for k, v in mail.items() if k not in {
                        'sender_domains', 'excluded_senders', 'owner_email', 'owner_report_pattern', 'admit_all', 'transcript_senders', 'needs_reconfigure'}}
                    config.update(copy.deepcopy(shape), source_key=tkey, name=name, approved=True, mailbox_source=key)
                    validate_source_config(config)
                    created.append(tkey)
                configs[tkey] = config
                if not any(s['name'] == name and s['scope'] == config.get('scope') for s in entry['sources']):
                    source = {**copy.deepcopy(approved[0]), 'name': name, 'type': 'transcript'}
                    entry['sources'] = [s for s in entry['sources'] if s['name'] != name] + [source]
            if remove is True:
                for tkey in excluded_existing:
                    gone = configs.pop(tkey)
                    entry['sources'] = [s for s in entry['sources'] if not (s['name'] == gone.get('name') and s['scope'] == gone.get('scope'))]
                    removed.append(tkey)
            _sync_skip_lists(configs)
            all_configs[current['name']] = configs
            self.rt.ctx.state.set('discovery_sources', all_configs)
            self.rt.ctx.state.set('streams', streams)
        from .jobs import reconcile_discovery_job
        reconcile_discovery_job(self.rt, entry)
        from . import jobs
        jobs.reverify_sweep(self.rt)  # research workers' readers follow the streams
        out = {'created': created, 'kept': kept, 'updated': updated, 'excluded': exclude,
               'excluded_existing': [k for k in excluded_existing if k not in removed], 'removed': removed,
               'service_senders': shape['service_senders'], 'keywords': shape['keywords'],
               'sources': {k: {'service_senders': transcript_senders(configs[k]), 'keywords': transcript_keywords(configs[k])}
                           for k in created + kept + updated}}
        if out['excluded_existing']:
            out['note'] = ('excluded mailbox(es) still have transcript source(s) %s; to remove them, re-run with config remove: true after the user approves'
                           % ', '.join(out['excluded_existing']))
        return out

    def _follow_up_start(self, run_id, config):
        """A follow-up run researches what earlier runs left queued; it never reads the sources again."""
        if not config.get('follow_up_run'): return {}
        waiting = sum(1 for c in config.get('sources', []) if isinstance(c, dict) and c.get('source_key')
                      for e in self.store.source_state(self.store.get_run(run_id)['stream'], c['source_key'])['backlog']
                      if e['status'] in {'queued', 'deferred'} or (e['status'] == 'blocked' and int(e.get('retries') or 0) < 1))
        return {'follow_up_run': True, 'skip_collection': True,
                'next_action': ('This is a follow-up run: do not collect. Call discovery_context with run_id %s now; '
                                'it freezes the %d item(s) still waiting from earlier runs, then research them.' % (run_id, waiting))}

    def _all_runs(self):
        runs = []
        for p in sorted((self.store.state_root / 'runs').glob('*/ledger.json')):
            try:
                runs.append(self.store.get_run(p.parent.name))
            except (UserError, OSError, ValueError):
                continue  # a run removed or unreadable mid-listing is gone, never a reason to fail
        return runs

    def start(self, stream, *, session_id, mode=None, pilot_limit=None, _distinct=False, _lineage=None):
        current = self._stream(stream)
        mode = mode or current.get('mode')
        if mode not in {'production', 'shadow', 'research_only'}:
            raise UserError('choose explicit production, shadow or research_only mode before run')
        if pilot_limit is not None and (mode == 'production' or type(pilot_limit) is not int or not 0 <= pilot_limit <= 200):
            raise UserError('pilot_limit requires shadow/research_only mode and an integer 0..200')
        storage_stream = current['name'] if ' ' not in current['name'] else 'stream-' + content_revision(current['name']).split(':')[-1][:24]
        if mode != 'production': storage_stream += '-' + mode
        if not session_id: raise UserError('actual parent session required')
        refusal = self._actor_refusal(session_id, current)
        if refusal: raise UserError(refusal + '; any chat of this profile or the stream\'s own scheduled job can start/resume a stream')
        self._retain_legacy(current['name'])
        cutoff = time.time() - RUN_RETENTION_DAYS * 86400
        for old in self._all_runs():
            if old['config'].get('stream_name', old['stream']) != current['name'] or not old.get('review'):
                continue
            run_id = old['run_id']
            pending = old.get('pending_operations') or ()
            if FINALIZATION_PROJECTION in pending:
                self.reconcile_endstate(run_id)
            elif pending:
                # Receipts and reply windows can change since finalization. Refresh
                # only age-eligible retention metadata, never the old source queue.
                try:
                    old_enough = (self.store.run_dir(run_id) / 'ledger.json').stat().st_mtime < cutoff
                except FileNotFoundError:
                    continue  # another stream's retention pass removed it
                if old_enough:
                    self.reconcile_endstate(run_id, retention_only=True)
        # Production retention: closed runs older than 60 days (well past the
        # seven-day reply window) become readable tombstones. prune() itself
        # keeps open, unresolved, referenced and pending-delivery runs.
        self.store.prune(days=RUN_RETENTION_DAYS)
        with self.store._lock('start:' + current['name']):
            execution = self._scheduled_identity(current)
            woke = self._mark_scheduled_start(current, execution) if execution and _lineage is None else ''
            # A finalized digest is distinct from unresolved conversion/delivery.
            # Resume unfinished scan/research on its ORIGINAL window and config.
            # A missing, pruned or abandoned run is gone: start fresh (the backlog stays) rather than fail.
            pending = [r for r in self._all_runs() if r['config'].get('stream_name', r['stream']) == current['name'] and r['config'].get('mode') == mode
                       and not r.get('review') and r.get('status') != 'abandoned']
            if pending and not _distinct:
                run = pending[0]
                if mode == 'production': self._mark_active(current['name'], run['run_id'])
                if pilot_limit != run['config'].get('pilot_limit'):
                    raise UserError('pilot selection is frozen; resume with original pilot_limit')
                try:
                    self.runner._parent(run['run_id'], session_id)
                except UserError:
                    self.runner.recover(run['run_id'], session_id=session_id, adopt=True)
                out = {'run_id': run['run_id'], 'resumed': True, 'stream': current['name'],
                       'sources': run['config']['sources'], 'windows': run['config']['windows'],
                       'index_revision': run.get('index_revision'), 'recovery_required': True}
                return self._with_screening({**out, **(self._follow_up_start(run['run_id'], run['config']) if not run.get('index_revision') else {})}, current['name'])
            configs = (self.rt.ctx.state.get('discovery_sources', default={}) or {}).get(current['name'], {})

            if len(configs) != len(current['sources']):
                raise UserError('configure approved source/account/read-method bindings and relevance before starting')
            stale = sorted(key for key, c in configs.items() if c.get('needs_reconfigure'))
            if stale:
                raise UserError('needs_input: reconfigure source(s) %s: %s' % (', '.join(stale), configs[stale[0]]['needs_reconfigure']['reason']))
            undeclared = sorted(key for key, c in configs.items() if not _mail_admission_declared(c))
            if undeclared:
                # A mail source saved before the setup gate never runs with implicit admit-all.
                raise UserError('needs_input: reconfigure mail source(s) %s with approved sender_domains or explicit admit_all: true' % ', '.join(undeclared))
            approved = [(s['name'], s['scope']) for s in current['sources']]
            configured = [(s.get('name'), s.get('scope')) for s in configs.values()]
            if any(configured.count(pair) != 1 for pair in approved) or any(pair not in approved for pair in configured):
                raise UserError('source configuration membership/scope no longer matches approved stream; reconfigure before NEW scan')
            configs = _run_sources(configs)
            now = self.utcnow()
            windows = {}
            for key, config in configs.items():
                validate_source_config(config)
                source_state = self.store.source_state(storage_stream, key)
                watermark = source_state.get('watermark')
                coverage = source_state.get('coverage', [])
                if not watermark and coverage and coverage[-1].get('verification') == 'agent_attested':
                    # Read with the agent's own tools: start at the read-up-to marker less an
                    # overlap, so each run reads only what is new (first run: the last day).
                    marker = source_state.get('attested_watermark')
                    start = _iso_time(marker) - ATTESTED_OVERLAP if marker else now - dt.timedelta(days=1)
                    start = min(start, now - ATTESTED_OVERLAP)
                    windows[key] = {'start': start.isoformat(), 'end': now.isoformat()}
                    continue
                if not watermark:
                    # No committed coverage yet: a failed or partial first run's
                    # interval is retained, so start at its earliest attempted
                    # start instead of silently sliding to now-24h.
                    attempted = [r['start'] for r in coverage
                                 if r.get('verification') == 'adapter_verified' and isinstance(r.get('start'), str)]
                    watermark = min(attempted, key=lambda s: dt.datetime.fromisoformat(s.replace('Z', '+00:00'))) if attempted else None
                windows[key] = {'start': watermark or (now - dt.timedelta(days=1)).isoformat(), 'end': now.isoformat()}
            config = {'stream_name': current['name'], 'mode': mode, 'sources': list(configs.values()), 'windows': windows, 'areas': current['areas'],
                      'research_cap': current['research_cap'], 'timezone': current.get('timezone', self.rt.settings.timezone)}
            if pilot_limit is not None: config['pilot_limit'] = pilot_limit
            if woke == 'follow_up': config['follow_up_run'] = True
            business_date = now.astimezone(ZoneInfo(config['timezone'])).date().isoformat()
            run = self.store.init_run(stream=storage_stream, business_date=business_date, config=config,
                                      origin={'session_id': session_id, 'deliver': current.get('deliver', 'origin'),
                                              'stream_origin_session': current['origin_session'],
                                              'job_binding': copy.deepcopy(current.get('job_binding')),
                                              'cron_execution': execution}, lineage=_lineage)
            if mode == 'production' and _lineage is None: self._mark_active(current['name'], run)
            self.refresh_run_summaries((run,))
            out = {'run_id': run, 'resumed': False, 'stream': current['name'], 'sources': config['sources'],
                   'windows': windows, 'research_remaining_today': current['research_cap']}
            return self._with_screening({**out, **self._follow_up_start(run, config)}, current['name'])

    def _with_screening(self, out, stream_name):
        """Add the user's own screening preferences for the parent's keep/drop step (soft guidance)."""
        guidance = self.screening_guidance(stream_name)
        if guidance:
            out['user_screening_preferences'] = {
                'text': guidance,
                'how_to_use': ("The user's screening preferences for this stream, in their own words. Apply them when you give "
                               "each envelope item its research/exclude disposition: lean toward excluding what they describe as "
                               "unwanted and toward researching what they ask to keep. They are soft guidance: when unsure, keep "
                               "the item. Message filters the user saved are applied by the plugin itself at collect.")}
        return out

    def replay(self, run_id, *, operation, mode, session_id, user_approved=False, candidate_ids=None):
        """Three explicit operations; never relabel a current query as old input."""
        if operation not in {'saved_input', 'fresh_validation', 'targeted_supplement'}:
            raise UserError('unknown replay operation')
        if mode not in {'shadow', 'research_only'}:
            raise UserError('historical operations require explicit shadow/research_only mode; no automatic old task mutations')
        old = self.store.get_run(run_id)
        stream = self._stream(old['config'].get('stream_name', old['stream']))
        if user_approved is not True or self._actor_refusal(session_id):
            raise UserError('explicit user approval from a chat of this profile required for historical operation')
        if not old.get('review') or not old.get('index_revision'):
            raise UserError('historical operation requires finalized frozen original input')
        parents = [c for c in old['candidates'] if not c.get('parent_candidate_id')]
        ids = [c['candidate_id'] for c in parents]
        if operation == 'targeted_supplement':
            if not isinstance(candidate_ids, list) or not candidate_ids or len(set(candidate_ids)) != len(candidate_ids) or any(c not in ids for c in candidate_ids):
                raise UserError('targeted supplement requires distinct retained original candidate_ids')
        elif candidate_ids is not None:
            raise UserError('candidate_ids only supported for targeted_supplement')
        lineage = {'operation': operation, 'original_run_id': run_id,
                   'original_index_revision': old['index_revision'], 'original_business_date': old['business_date'],
                   'expected_candidates': [{'candidate_id': c['candidate_id'], 'source_ids': c['source_ids'], 'title': c['title']} for c in parents if candidate_ids is None or c['candidate_id'] in candidate_ids]}
        if operation != 'saved_input':
            return {**self.start(stream['name'], session_id=session_id, mode=mode, _distinct=True, _lineage=lineage),
                    'operation': operation, 'faithful_replay': False}
        # Verify every saved input before creating a distinct run. No old writes.
        from .core.discovery_research import child_schema
        from .core.discovery_state import _json_bytes
        if old.get('schema_version') != 2 or old.get('schema_revision') != hashlib.sha256(_json_bytes(child_schema())).hexdigest():
            raise UserError('saved replay schema compatibility failed')
        inputs = {}
        for name, info in old['resources'].items():
            raw = self.store.read_resource_bytes(run_id, info['sha256'])
            if hashlib.sha256(raw).hexdigest() != info['sha256'] or len(raw) != info['total_bytes']:
                raise UserError('saved replay resource integrity failed')
            inputs[name] = raw.decode('utf-8')
        if 'source-material' not in inputs or any('source-body-' + c['candidate_id'] not in inputs for c in parents):
            raise UserError('saved replay primary resources unavailable; choose current validation/supplement explicitly')
        config = {**copy.deepcopy(old['config']), 'mode': mode, 'replay_operation': 'saved_input'}
        storage = old['stream'] + '-replay'
        # Stream identifiers have a bounded shared format; avoid length expansion.
        storage = 'replay-' + content_revision(storage).split(':')[-1][:24]
        new = self.store.init_run(stream=storage, business_date=old['business_date'], config=config,
            origin={'session_id': session_id, 'stream_origin_session': stream['origin_session'], 'deliver': 'local'}, lineage=lineage)
        fields = {'title', 'source_ids', 'prefilter_disposition', 'prefilter_reason', 'summary', 'due', 'priority', 'source_revision', 'source_key'}
        self.store.add_candidates(new, [{k: v for k, v in c.items() if k in fields} for c in parents])
        prefixes = ('source-body-', 'collection-', 'task-body-', 'installed-skill-', 'skill-')
        names = {'source-material', 'task_inventory', 'skill-inventory', 'source_config', 'context-rubric', 'context-bootstrap'}
        for name, raw in inputs.items():
            if name in names or name.startswith(prefixes): self.store.put_resource(new, name, json.loads(raw) if old['resources'][name].get('entry_count') is not None else raw)
        self.store.put_resource(new, 'replay-inputs', lineage)
        context = json.loads(inputs.get('context-bootstrap', '{}'))
        context['source-material'] = self.store.resource_info(new, 'source-material')
        with self.runner._state(new) as state: state['context_resources'] = context
        self.store.freeze_index(new, rubric=inputs['rubric'])
        return {'run_id': new, 'operation': operation, 'faithful_replay': True,
                'original_run_id': run_id, 'business_date': old['business_date'], 'windows': config['windows']}

    def _source(self, run_id, source_key, session_id):
        ledger = self.runner._parent(run_id, session_id)
        hits = [s for s in ledger['config']['sources'] if s['source_key'] == source_key]
        if len(hits) != 1: raise UserError('source not approved for this frozen run')
        return ledger, hits[0]

    def _read_page(self, config, start, end, cursor, *, binding=None):
        binding = binding or config.get('binding')
        if not binding:
            raise UserError('no verified structured reader binding; use explicitly partial attestation')
        # Saved before this check existed? Still never dispatch a write-like reader.
        check_binding(binding.get('tool'))
        if binding.get('capability'): check_binding(binding['capability'].get('tool'))
        args = copy.deepcopy(binding.get('arguments') or {})
        values = {**config, 'start': start, 'end': end, 'cursor': cursor}
        for parameter, field in binding.get('request_fields', {}).items():
            args[parameter] = _pick(values, field)
        capability = None
        if binding.get('capability'):
            probe = binding['capability']
            capability = self.rt.ctx.dispatch_tool(probe['tool'], copy.deepcopy(probe.get('arguments') or {}))
            capability = json.loads(capability) if isinstance(capability, str) else capability
            if not isinstance(capability, dict) or capability.get('error') or capability.get('available') is False:
                raise UserError('approved live capability probe failed')
        returned = self.rt.ctx.dispatch_tool(binding['tool'], args)
        raw = json.loads(returned) if isinstance(returned, str) else returned
        if binding.get('response_root'):
            raw = _pick(raw, binding['response_root'])
            raw = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(raw, dict) and raw.get('error') and binding.get('error_fields'):
            fields = {k: _pick(raw, path) for k, path in binding['error_fields'].items()}
            if type(fields.get('status')) is not int or not isinstance(fields.get('headers'), dict):
                raise UserError('reader structured-error mapping lacks actual numeric status/headers')
            class Response(dict):
                pass
            response = Response(fields['headers']); response.status = fields['status']
            failure = UserError('approved reader structured HTTP error')
            failure.resp = response
            content = fields.get('content')
            failure.content = json.dumps(content).encode() if isinstance(content, dict) else content
            raise failure
        if not isinstance(raw, dict):
            raise UserError('approved reader returned failure/nonstructured response')
        if raw.get('error') or raw.get('ok') is False or raw.get('success') is False:
            # A structured provider-reported failure (for example Slack's
            # thread_not_found). Callers that skip one thread can name it.
            code = raw.get('error') if isinstance(raw.get('error'), str) else 'failure'
            raise UserError('approved reader returned failure/nonstructured response',
                            details={'provider_error': re.sub(r'[^A-Za-z0-9_.-]', '', code)[:60] or 'failure'})
        # Missing fields remain missing. Never echo request account/window into a
        # provider receipt or invent pagination_exhausted from a short page.
        result = {name: _pick(raw, path) for name, path in binding['response_fields'].items()}
        if raw.get('truncated'): result['truncated'] = raw['truncated']
        if binding.get('item_fields') or binding.get('item_identity'):
            from .core.discovery_identity import canonical_source_id
            items = result.get('items')
            if not isinstance(items, list): raise UserError('reader item mapping requires structured array')
            identity = binding.get('item_identity')
            # Selector shape and authority are binding configuration: checked once, strictly.
            for key, selector in (identity or {}).items():
                if not isinstance(selector, dict) or len(selector) != 1:
                    raise UserError('identity selector requires exactly path, config or literal')
                kind, value = next(iter(selector.items()))
                if not (kind == 'path' or (kind == 'config' and value in {'account_key', 'source_key'})
                        or (kind == 'literal' and key in {'type', 'object_kind'})):
                    raise UserError('identity authority must come from actual item or scoped config')
            normalized, skipped = [], []
            for n, item in enumerate(items, 1):
                # One item whose identity cannot be built is left out and named; the rest of the page is kept.
                try:
                    mapped = {k: _pick_or_none(item, path) for k, path in binding.get('item_fields', {}).items()}
                    if identity:
                        fields = {}
                        for key, selector in identity.items():
                            kind, value = next(iter(selector.items()))
                            fields[key] = _pick(item, value) if kind == 'path' else config[value] if kind == 'config' else value
                        mapped['source_ids'] = [canonical_source_id(fields)]
                    if not mapped.get('source_revision'):
                        mapped['source_revision'] = content_revision(item)
                    if not mapped.get('title'):
                        mapped['title'] = _fallback_title(mapped, item)
                    mapped['reader_item'] = copy.deepcopy(item)
                except Exception as exc:  # noqa: BLE001 - fail open per item
                    reason = ('missing field ' if isinstance(exc, KeyError) else '') + ' '.join(str(exc).split())[:100]
                    skipped.append('item %d skipped: %s' % (n, reason or type(exc).__name__))
                    continue
                normalized.append(mapped)
            result['items'] = normalized
            if skipped:
                collection = result.get('collection') if isinstance(result.get('collection'), dict) else {}
                result['collection'] = {**collection, 'partial': list(collection.get('partial') or []) + skipped}
        result['reader_evidence'] = {'tool': binding['tool'], 'arguments': args, 'response': raw, 'capability': capability}
        proof = content_revision(result['reader_evidence']).split(':')[-1]
        atomic_json(self.store.state_root / 'source-evidence' / (proof + '.json'), result['reader_evidence'])
        return result

    def _collector_reader(self, run_id, config):
        from .discovery_collectors import make_daily_reader
        def thread(actual, start, end, identity):
            binding = actual.get('thread_binding')
            if not binding: raise UserError('approved full-thread reader binding required')
            return self._read_page({**actual, 'collector_request': {'operation': 'thread', 'thread_id': identity}}, start, end, None, binding=binding)
        def replies(actual, start, end, request):
            binding = (actual.get('primary_bindings') or {}).get(request['operation']) or actual.get('replies_binding')
            if not binding: raise UserError('approved Slack primary operation binding required: ' + request['operation'])
            return self._read_page({**actual, 'collector_request': request}, start, end, None, binding=binding)
        return make_daily_reader(config, self._read_page, snapshot_root=self.store.run_dir(run_id) / 'source-snapshots',
                                 read_thread=thread, read_replies=replies)

    def collect(self, run_id, source_key, *, session_id, envelope=None, max_pages=None):
        ledger, config = self._source(run_id, source_key, session_id)
        if ledger.get('index_revision'): raise UserError('source inventory already frozen')
        resource = 'collection-' + source_key
        prior = self._collection_receipts(ledger).get(source_key)
        if prior and prior['status'] == 'complete': return prior
        window = ledger['config']['windows'][source_key]
        filters = self.source_filters(ledger['config'].get('stream_name', ledger['stream']), config)
        me = self.source_me(config)
        if envelope is None:
            receipt = SourceAdapter(self.store, config, read_page=self._collector_reader(run_id, config)).collect(ledger['stream'], **window, max_pages=max_pages, previous_receipt=prior if prior and prior.get('verification') == 'adapter_verified' else None, filters=filters, me=me)
        else:
            # Missing window/account fields default to the saved ones; a different window is still refused.
            envelope = {**{k: v for k, v in window.items() if k in ('start', 'end')}, 'account_key': config.get('account_key'), **envelope}
            if any(envelope.get(k) != v for k, v in window.items()):
                raise UserError('attestation must use SAME saved source window')
            # Fail open but never silently: when nothing usable arrives after the reader failed (or a saved page
            # could not be read), the digest says so and the unread window is read again next run.
            # An agent read that went to the end and found nothing is a real empty window, not a gap.
            empty_gap = ('the reader failed, so this window is read again next run'
                         if envelope.get('path') or (prior and prior.get('status') == 'failed'
                                                     and envelope.get('pagination_exhausted') is not True) else None)
            receipt = collect_attested(self.store, ledger['stream'], config, envelope, filters=filters, me=me, empty_gap=empty_gap)
            receipt['status'] = 'partial'  # agent assertion never exhaustive
        receipt['source_key'] = source_key
        receipt['pass'] = (prior or {}).get('pass', 0) + 1
        if prior: resource += '-pass-' + str(receipt['pass'])
        self.store.put_resource(run_id, resource, receipt)
        return receipt

    # ------------------------------------------------------------ user filters

    def _filter_data(self):
        from .core import discovery_filters as F
        return F.load(lambda key, default=None: self.rt.ctx.state.get(key, default=default))

    def source_me(self, config):
        """Who the user is on one source, so screening never drops a message they sent."""
        from .core import discovery_filters as F
        try:
            accounts = self.rt.ctx.state.get('discovery_identity_accounts', default={}) or {}
            return F.me_identity(config, accounts)
        except Exception:  # noqa: BLE001 - identity is a hint; screening falls back to its rules
            return None

    def source_filters(self, stream_name, config):
        """The enabled message rules for one stream and source, plus who 'me' is there."""
        from .core import discovery_filters as F
        try:
            rules = F.rules_for(self._filter_data(), stream_name)
        except Exception:  # noqa: BLE001 - filters never stop collection
            return None
        if not rules:
            return None
        accounts = self.rt.ctx.state.get('discovery_identity_accounts', default={}) or {}
        return {'rules': rules, 'me': F.me_identity(config, accounts)}

    def refilter_waiting(self, ledger, config):
        """Apply the stream's current filters to its waiting items (queued, deferred, blocked)."""
        empty = {'resolved': [], 'updated': [], 'messages': 0}
        filters = self.source_filters(ledger['config'].get('stream_name', ledger['stream']), config)
        if not filters:
            return empty
        from .core import discovery_filters as F
        rules, me = filters['rules'], filters['me']
        try:
            return self.store.refilter_pending(ledger['stream'], config['source_key'],
                                               lambda item: F.apply_to_item(item, rules, config=config, me=me))
        except UserError:
            return empty

    def screening_guidance(self, stream_name):
        from .core import discovery_filters as F
        try:
            return F.guidance_for(self._filter_data(), stream_name)
        except Exception:  # noqa: BLE001
            return ''

    def filters(self, action, *, stream=None, rule=None, rule_id=None, guidance=None, user_approved=False, now=None):
        """Chat and dashboard path for message filters and screening guidance.

        Actions: filter_list, filter_add, filter_update, filter_remove, filter_test, guidance_set.
        ``stream`` is a stream name or '*' for all streams. Saving needs user_approved=true;
        filter_add/filter_update without it return the normalized rule and its plain description
        to show back. filter_test reads only already-collected data (last 7 days).
        """
        from .core import discovery_filters as F
        scope = (stream or '').strip()
        if scope in ('', 'all', 'all streams', 'all_streams'):
            scope = F.ALL_STREAMS if action != 'filter_list' or scope else ''
        if scope and scope != F.ALL_STREAMS:
            scope = self._stream(scope)['name']
        data = copy.deepcopy(self._filter_data())
        def save():
            self.rt.ctx.state.set(F.STATE_KEY, data)
        if action == 'filter_list':
            scopes = [scope] if scope else sorted(k for k in data if isinstance(data.get(k), dict))
            out = {}
            for key in scopes:
                entry = F.scope_settings(data, key)
                out[key] = {'rules': [{**r, 'description': F.describe_rule(r)} for r in entry['rules']], 'guidance': entry['guidance']}
            return {'scopes': out, 'all_streams_key': F.ALL_STREAMS}
        if not scope:
            raise UserError("name the stream, or '*' for all streams")
        entry = data.setdefault(scope, {'rules': [], 'guidance': ''})
        entry.setdefault('rules', [])
        try:
            if action == 'guidance_set':
                text = F.clean_guidance(guidance)
                if user_approved is not True:
                    return {'saved': False, 'stream': scope, 'guidance': text, 'needs': 'confirm',
                            'message': 'Show this guidance to the user and save it with user_approved=true after they confirm.'}
                entry['guidance'] = text
                save()
                return {'saved': True, 'stream': scope, 'guidance': text}
            if action in ('filter_add', 'filter_update'):
                existing = None
                if action == 'filter_update':
                    existing = next((r for r in entry['rules'] if r.get('id') == (rule_id or (rule or {}).get('id'))), None)
                    if existing is None:
                        raise UserError('no rule with that id on this stream; run filter_list first')
                normalized = F.normalize_rule(rule or {}, existing=existing)
                if action == 'filter_add':
                    if len(entry['rules']) >= F.MAX_RULES:
                        raise UserError(f'at most {F.MAX_RULES} rules per stream')
                    taken = {r.get('id') for r in entry['rules']}
                    base, n = normalized['id'], 2
                    while normalized['id'] in taken:
                        normalized['id'] = f'{base}-{n}'; n += 1
                shown = {'stream': scope, 'rule': normalized, 'description': F.describe_rule(normalized)}
                if user_approved is not True:
                    return {**shown, 'saved': False, 'needs': 'confirm',
                            'message': 'Show the description to the user (optionally run filter_test with this rule) and save with user_approved=true after they confirm.'}
                if existing is not None:
                    entry['rules'] = [normalized if r.get('id') == existing.get('id') else r for r in entry['rules']]
                else:
                    entry['rules'].append(normalized)
                save()
                return {**shown, 'saved': True}
            if action == 'filter_remove':
                target = rule_id or (rule or {}).get('id')
                if not any(r.get('id') == target for r in entry['rules']):
                    raise UserError('no rule with that id on this stream; run filter_list first')
                if user_approved is not True:
                    return {'saved': False, 'needs': 'confirm', 'stream': scope, 'rule_id': target}
                entry['rules'] = [r for r in entry['rules'] if r.get('id') != target]
                save()
                return {'saved': True, 'removed': target, 'stream': scope}
            if action == 'filter_test':
                if rule:
                    rules = [F.normalize_rule(rule)]
                elif rule_id:
                    rules = [r for r in entry['rules'] if r.get('id') == rule_id]
                    if not rules: raise UserError('no rule with that id on this stream; run filter_list first')
                    rules = [{**rules[0], 'enabled': True}]
                else:
                    rules = F.rules_for(data, scope) if scope != F.ALL_STREAMS else [r for r in entry['rules'] if r.get('enabled', True)]
                return {'stream': scope, 'rules': [F.describe_rule(r) for r in rules], **self._filter_preview(scope, rules, now=now)}
        except F.FilterError as exc:
            raise UserError(str(exc)) from exc
        raise UserError('unknown filter action')

    def _filter_preview(self, scope, rules, *, now=None):
        from .core import discovery_filters as F
        from .discovery import _streams
        import time as _time
        configs = self.rt.ctx.state.get('discovery_sources', default={}) or {}
        accounts = self.rt.ctx.state.get('discovery_identity_accounts', default={}) or {}
        names = sorted(_streams(self.rt)) if scope == F.ALL_STREAMS else [scope]
        sources = []
        for name in names:
            for key, config in sorted((configs.get(name) or {}).items()):
                if not isinstance(config, dict):
                    continue
                config = {**config, 'source_key': config.get('source_key', key)}
                storage = name if ' ' not in name else 'stream-' + content_revision(name).split(':')[-1][:24]
                items = [e.get('candidate') for e in self.store.source_state(storage, config['source_key']).get('backlog', [])
                         if isinstance(e, dict) and isinstance(e.get('candidate'), dict)]
                sources.append((config, F.me_identity(config, accounts), items))
        return F.preview(rules, sources, now=_time.time() if now is None else now)

    def _with_refiltered(self, ledger, coverage):
        """Count messages the pre-research filter re-check excluded in the digest's filtered line."""
        extra = {}
        for name, info in ledger['resources'].items():
            if name.startswith('refiltered-'):
                found = read_json(self.store.resource_path(ledger['run_id'], info['sha256']), {})
                extra[name[len('refiltered-'):]] = int(found.get('messages') or 0)
        if not extra:
            return coverage
        out = []
        for r in coverage:
            n = extra.pop(r.get('source_key'), 0) if isinstance(r, dict) else 0
            if n:
                f = dict(r.get('filtered') or {})
                f['messages'] = int(f.get('messages') or 0) + n
                r = {**r, 'filtered': f}
            out.append(r)
        return out

    def _collection_receipts(self, ledger):
        current = {}
        for name, info in ledger['resources'].items():
            if name.startswith('collection-'):
                receipt = self.store.read_resource_json(ledger['run_id'], info['sha256'])
                key = receipt['source_key']
                if key not in current or receipt.get('pass', 1) > current[key].get('pass', 1): current[key] = receipt
        return current

    def freeze(self, run_id, *, session_id, context=None):
        ledger = self.runner._parent(run_id, session_id)
        if ledger.get('index_revision'):
            return {'run_id': run_id, 'index_revision': ledger['index_revision']}
        for config in ledger['config']['sources']:
            if 'collection-' + config['source_key'] not in ledger['resources']:
                if ledger['config'].get('follow_up_run'):
                    # A follow-up run only researches queued items: record that collection was skipped.
                    window = ledger['config']['windows'].get(config['source_key'], {})
                    self.store.put_resource(run_id, 'collection-' + config['source_key'], {
                        'source_key': config['source_key'], 'status': 'complete', 'verification': 'skipped',
                        'skipped': 'follow-up run', 'error': 'skipped: follow-up run', 'start': window.get('start'), 'end': window.get('end'),
                        'covered_intervals': [], 'pagination_exhausted': False, 'continuation': None, 'pass': 1,
                        'backlog_ids': [x['backlog_id'] for x in self.store.source_state(ledger['stream'], config['source_key'])['backlog']]})
                    continue
                raise UserError('collect every approved source or record failed/partial coverage first')
        candidates, selection = [], []
        for config in ledger['config']['sources']:
            # Waiting items whose thread was already researched with nothing newer are not researched again.
            self.store.drop_stale_pending(ledger['stream'], config['source_key'])
            # Filters added after an item was queued apply before it is researched.
            refiltered = self.refilter_waiting(ledger, config)
            if refiltered['messages'] and 'refiltered-' + config['source_key'] not in ledger['resources']:
                self.store.put_resource(run_id, 'refiltered-' + config['source_key'], refiltered)
            for entry in self.store.source_state(ledger['stream'], config['source_key'])['backlog']:
                # A blocked item (research cut off by a time box or an interrupted run) gets one more run.
                retry = entry['status'] == 'blocked' and int(entry.get('retries') or 0) < 1
                if entry['status'] in {'queued', 'deferred', 'pilot_skipped'} or retry or (entry['status'] == 'selected' and entry.get('lineage', {}).get('run_id') == run_id):
                    candidates.append(entry['candidate'])
                    selection.append({'source_key': config['source_key'], 'backlog_id': entry['backlog_id'], 'candidate_id': candidate_id(entry['source_ids'])})
        if ledger.get('lineage', {}).get('operation') == 'targeted_supplement':
            expected = ledger['lineage']['expected_candidates']
            wanted = {x['candidate_id'] for x in expected}
            present = {candidate_id(c['source_ids']) for c in candidates}
            self.store.put_resource(run_id, 'supplement-selection', {'expected': expected,
                'present': sorted(wanted & present), 'missing_current': sorted(wanted - present),
                'outside_target': sorted(present - wanted)})
            candidates = [c for c in candidates if candidate_id(c['source_ids']) in wanted]
            selection = [s for s in selection if s['candidate_id'] in wanted]
        # Full primary bodies stay lossless and pageable, separate from the
        # helper's intentionally compact, strictly typed candidate metadata.
        grouped = {}
        for candidate in candidates:
            grouped.setdefault(candidate_id(candidate['source_ids']), []).append(candidate)
        source_index, compact = [], []
        allowed = {'title', 'source_ids', 'prefilter_disposition', 'prefilter_reason', 'summary', 'due', 'priority', 'source_revision', 'source_key'}
        # One unindexable item must never wedge the stream: withhold it with a
        # visible reason and block its backlog entry; the body stays saved.
        withheld = []
        for cid, versions in grouped.items():
            # Items saved before collect inlined file pointers: inline them
            # now so children read the full primary text from the run.
            inlined, missing = [], ''
            for version in versions:
                # Only items that point at a file instead of carrying text are inlined here; verified
                # structured readers supply complete items of their own shape.
                if has_primary_content(version) or not any(k in version for k in PRIMARY_POINTER_KEYS):
                    inlined.append(version)
                    continue
                try:
                    inlined.append(inline_primary(version, self.store))
                except UserError as exc:
                    inlined.append(version)
                    missing = str(exc)
            versions = inlined
            body = self.store.put_resource(run_id, 'source-body-' + cid, versions)
            source_index.append({'candidate_id': cid, 'body': body, 'versions': len(versions)})
            item = _project_metadata({k: v for k, v in versions[-1].items() if k in allowed})
            if missing and not any(has_primary_content(v) for v in versions):
                withheld.append({'candidate_id': cid, 'title': _withheld_title(item.get('title')), 'reason': missing[:300]})
                continue
            compact.append((cid, item))
        primary_index = self.store.put_resource(run_id, 'source-material', source_index)
        for cid, item in compact:
            try:
                self.store.add_candidates(run_id, [item])
            except UserError as exc:
                withheld.append({'candidate_id': cid, 'title': _withheld_title(item.get('title')),
                                 'reason': 'Source item could not be indexed (%s); full source is saved for review' % str(exc)[:200]})
        if withheld:
            gone = {w['candidate_id'] for w in withheld}
            for entry in [s for s in selection if s['candidate_id'] in gone]:
                self.store.update_backlog(ledger['stream'], entry['source_key'], entry['backlog_id'], status='blocked',
                                          lineage={'run_id': run_id, 'candidate_id': entry['candidate_id']})
            selection = [s for s in selection if s['candidate_id'] not in gone]
            self.store.put_resource(run_id, 'freeze-withheld', withheld)
        self.store.put_resource(run_id, 'backlog-selection', selection)
        rubric = (Path(__file__).parent / 'skills' / 'discovery' / 'SKILL.md').read_text()
        approved_context = {'parent_supplied': context or {}, 'profile_documents': {}, 'unavailable': []}
        for relative in ('SOUL.md', 'memories/MEMORY.md', 'memories/USER.md'):
            document = (self.home / relative).resolve()
            if not document.is_relative_to(self.home):
                approved_context['unavailable'].append(relative + ': outside installing profile')
            elif document.is_file():
                approved_context['profile_documents'][relative] = document.read_text(encoding='utf-8')
        resources = DiscoveryContext(self.rt, self.store, installed_skills_root=self.home / 'skills').freeze(
            run_id, source_config={'config': ledger['config'], 'available_context': approved_context,
                                   'capability_evidence': 'Approved reader bindings; live failures are retained. Context supplied by parent is not a complete tool catalog.'}, rubric=rubric)
        resources['source-material'] = primary_index
        with self.runner._state(run_id) as state:
            state['context_resources'] = resources
        index = self.store.freeze_index(run_id, rubric=rubric)
        self._settle_backlog(run_id)
        return {'run_id': run_id, 'index_revision': self.store.get_run(run_id)['index_revision'], 'context': resources, 'index': index}

    def _run_created(self, run_id):
        try:
            return str(self.store.get_run(run_id).get('created') or '')
        except Exception:  # noqa: BLE001 - a pruned run owns nothing
            return ''

    def _context_task_errors(self, run_id):
        """Task files the frozen inventory skipped (escaping path, unreadable text), as digest failures."""
        info = self.store.get_run(run_id)['resources'].get('task_inventory')
        if not info:
            return []
        try:
            inventory = self.store.read_resource_json(run_id, info['sha256'])
        except (UserError, OSError, ValueError, KeyError, TypeError):
            return []
        out = []
        for error in inventory.get('errors') or []:
            path = str((error or {}).get('path') or 'a task file')
            problem = str((error or {}).get('error') or 'could not be read')
            out.append({'title': path, 'reason': 'Its task file ' + problem + ', so this run could not see it; every other task was indexed.'})
        return out

    def _with_retry(self, failures, ledger):
        """Mark each failure with whether a later run researches it again (from the source backlog)."""
        run_id = ledger['run_id']
        info = ledger['resources'].get('backlog-selection')
        selection = {}
        if info:
            try:
                selection = {e['candidate_id']: e for e in self.store.read_resource_json(run_id, info['sha256'])}
            except (OSError, ValueError, KeyError, TypeError):
                selection = {}
        occurrences = {c.get('occurrence_id'): c for c in ledger['candidates'] if c.get('occurrence_id')}
        states, out = {}, []
        for f in failures:
            f = dict(f)
            if not f.get('title') and f.get('occurrence_id') in occurrences:
                f['title'] = occurrences[f['occurrence_id']].get('title', '')
            cid = f.get('candidate_id') or f.get('cid') or (occurrences.get(f.get('occurrence_id')) or {}).get('candidate_id')
            entry = selection.get(cid)
            if entry and 'retry_pending' not in f:
                key = entry['source_key']
                if key not in states:
                    try:
                        states[key] = {x['backlog_id']: x for x in self.store.source_state(ledger['stream'], key)['backlog']}
                    except (UserError, OSError, ValueError, KeyError, TypeError):
                        states[key] = {}
                current = states[key].get(entry['backlog_id'])
                if current:
                    owner = (current.get('lineage') or {}).get('run_id')
                    status = current.get('status')
                    f['retry_pending'] = (status in {'queued', 'selected', 'deferred'}
                                          or (status == 'blocked' and int(current.get('retries') or 0) < 1)
                                          or (bool(owner) and owner != run_id and status == 'accepted'))
            out.append(f)
        return out

    def _settle_backlog(self, run_id, join=None):
        ledger = self.store.get_run(run_id)
        info = ledger['resources'].get('backlog-selection')
        if not info: return
        selection = self.store.read_resource_json(run_id, info['sha256'])
        for entry in selection:
            cid = entry['candidate_id']
            candidate = self.store.get_candidate(run_id, cid)
            lineage = {'run_id': run_id, 'candidate_id': cid}
            if candidate['prefilter_disposition'] == 'excluded': state = 'excluded'
            elif candidate.get('research_selection') == 'pilot_skipped': state = 'pilot_skipped'
            elif join and cid in join['accepted']: state = 'accepted'
            elif join:
                attempts = sorted((a for a in ledger['attempts'].values() if a['candidate_id'] == cid), key=lambda a: a['ordinal'])
                # Cut off by the research time box is not a failure: it always goes to the next run.
                last_reason = str((attempts[-1].get('rejection') or {}).get('reason') or '') if attempts else ''
                timed_out = last_reason.startswith(TIME_BOX_REASON)
                state = 'deferred' if (not attempts or timed_out) else 'blocked'
                # Sent back only because it repeats another item: researching it again cannot help.
                if attempts and _attention.classify({'reason': last_reason[len(TIME_BOX_REASON):] if timed_out else last_reason})['group'] == _attention.NOT_PROPOSED:
                    state = 'resolved'
            else: state = 'selected'
            # A later run may already own this backlog item (it retried a deferred or blocked item);
            # replaying an older run must never take it back. An earlier run's claim never blocks this one.
            current = next((x for x in self.store.source_state(ledger['stream'], entry['source_key'])['backlog']
                            if x['backlog_id'] == entry['backlog_id']), None)
            owner = (current or {}).get('lineage', {}).get('run_id')
            if current and owner and owner != run_id and self._run_created(owner) > str(ledger.get('created') or ''):
                continue
            # Items closed between runs (filtered, already researched) stay closed; one odd item never stops a start.
            try:
                self.store.settle_backlog(ledger['stream'], entry['source_key'], entry['backlog_id'], status=state, lineage=lineage)
            except UserError:
                continue

    # Per-unit problems that are not a caller mistake: they land under Needs attention, never stop the run.
    UNIT_PROBLEMS = ('malformed', 'inventory is incomplete', 'parse', 'conflicting approved workspace',
                     'nomination is missing', 'exact nomination must be', 'task cannot be edited', 'outside canonical task')

    @classmethod
    def _unit_problem(cls, exc):
        text = str(exc).lower()
        return any(marker in text for marker in cls.UNIT_PROBLEMS)

    def _record_unit_failure(self, run_id, unit_id, reason, *, request=None):
        """Save one unit's failure as its decision record. No task write happens."""
        path = self._decision_path(run_id, unit_id)
        with self.store._lock('decision:' + run_id + ':' + unit_id):
            old = read_json(path)
            if old and old.get('kind') != 'failed':
                return old
            candidate = self.store.get_candidate(run_id, unit_id)
            record = {'run_id': run_id, 'unit_id': unit_id, 'kind': 'failed', 'failure': reason[:500],
                      'request': request or {'decision': 'failed'}, 'targets': [], 'title': candidate.get('title', 'Research follow-up')}
            atomic_json(path, record)
            return record

    def _record_covered(self, run_id, unit_id, *, reason, covered_by=''):
        """A unit that repeats another item (in this run or a still-open proposal): not proposed, nothing written."""
        path = self._decision_path(run_id, unit_id)
        with self.store._lock('decision:' + run_id + ':' + unit_id):
            old = read_json(path)
            if old and old.get('kind') not in {'failed', 'covered'}:
                raise UserError('post-join decision is immutable')
            self.conversion.joined(run_id, unit_id)  # a wrong run or unit is the caller's mistake and is refused
            candidate = self.store.get_candidate(run_id, unit_id)
            record = {'run_id': run_id, 'unit_id': unit_id, 'kind': 'covered', 'targets': [],
                      'request': {'decision': 'covered', 'reason': str(reason)[:500], 'covered_by': str(covered_by or '')[:200]},
                      'title': candidate.get('title', 'Research follow-up')}
            atomic_json(path, record)
            return record

    def _not_yours(self, run_id, unit_id):
        """Research says another person owns this action and the user has no part in it, or None."""
        try:
            research = self.store.research_for(run_id, unit_id)
        except (UserError, OSError, ValueError):
            return None
        return research if _attention.user_has_no_part(research) else None

    def _record_not_yours_locked(self, run_id, unit_id, research, path, decision='not_yours'):
        """Someone else's action: not proposed, never written, listed quietly in run details."""
        record = {'run_id': run_id, 'unit_id': unit_id, 'kind': _attention.NOT_YOURS, 'targets': [],
                  'request': {'decision': 'not_yours', 'parent_decision': decision, 'reason': _attention.not_yours_text(research)},
                  'title': research.get('title') or 'Research follow-up', 'user_role': research.get('user_role') or 'none',
                  'next_action': 'Not proposed: research says someone else owns this and the user has no part in it. Continue with the next unit.'}
        atomic_json(path, record)
        return record

    def _failed_match(self, run_id, unit_id, exc):
        reason = 'could not be matched to your tasks: ' + str(exc)[:300]
        self._record_unit_failure(run_id, unit_id, reason)
        return {'unit_id': unit_id, 'failed': True, 'reason': reason,
                'next_action': ('Nothing is written for this unit; it appears under Needs attention in the digest. '
                                'Continue with the next unit, then prepare the digest.')}

    def match(self, run_id, unit_id, *, session_id):
        self.runner._parent(run_id, session_id)
        self.conversion.joined(run_id, unit_id)  # a wrong run or unit is the caller's mistake and is refused
        try:
            result = self.conversion.match(run_id, unit_id)
            # Supply complete destination content for semantic judgment/CAS.
            for target in result['targets']:
                doc = self.rt.store().resolve(target['task_id'])
                info = self.store.put_resource(run_id, 'match-body-' + content_revision(doc.raw.decode()).split(':')[-1], doc.raw.decode())
                target['full_body_resource'] = info
        except (UserError, OSError, ValueError) as exc:
            if isinstance(exc, UserError) and not self._unit_problem(exc):
                raise
            return self._failed_match(run_id, unit_id, exc)
        return result


    def _delivery_record(self, run, updates):
        """Trusted transport observation only, not an agent-attested public tool."""
        with self.store._lock('digest-ledger'):
            data = self.digest._load()
            old = data['delivery'][run]
            if old['state'] == 'delivered': return old
            old.update(updates)
            atomic_json(self.digest.path, data)
            return old

    def configure_delivery(self, stream, binding, *, user_approved=False):
        current = self._stream(stream)
        if user_approved is not True or binding.get('origin_session') != current['origin_session']:
            raise UserError('approve exact origin-chat delivery mapping before enabling sends')
        owner = binding.get('delivery_owner', 'verified_sender')
        if owner not in {'native_origin', 'verified_sender'}:
            raise UserError('delivery_owner must be native_origin or verified_sender')
        if owner == 'native_origin':
            if any(d.get('stream') == current['name'] and self.digest.delivery(r)['state'] in {'inflight', 'unknown', 'pending'} for r, d in self.digest._load()['digests'].items()):
                raise UserError('reconcile pending explicit sends before switching delivery owner')
            from .jobs import activate_discovery_job
            current = activate_discovery_job(self.rt, {**current, 'delivery_owner': owner})
            return {'configured': True, 'stream': current['name'], 'delivery_owner': owner, 'job_id': current['job_id'], 'activation_state': current['activation_state']}
        required = {'target', 'send_tool', 'read_tool', 'send_fields', 'send_id_path', 'read_fields', 'read_response'}
        if not required <= set(binding) or not all(binding[k] for k in required):
            raise UserError('delivery binding requires actual send AND exact readback tools/mappings')
        if set(binding['read_response']) != {'message_id', 'target', 'text'}:
            raise UserError('readback must verify message_id, origin target and full text')
        if binding.get('scheduled_approved') is not True or not isinstance(binding.get('toolsets'), list) or not binding['toolsets'] or any(not isinstance(t, str) or not t for t in binding['toolsets']):
            raise UserError('approve scheduled origin delivery and actual sender/reader toolsets before activation')
        check_binding(binding['read_tool'], binding['toolsets'])
        check_binding(binding['send_tool'], binding['toolsets'], sender=True)
        # Verify existing origin content without sending a test message.
        values = {'target': binding['target'], 'message_id': binding.get('verification_message_id')}
        if not values['message_id'] or not isinstance(binding.get('verification_text'), str):
            raise UserError('setup readback requires an existing origin message id and exact full text')
        args = copy.deepcopy(binding.get('read_arguments') or {})
        for parameter, field in binding['read_fields'].items(): args[parameter] = values[field]
        observed = self.rt.ctx.dispatch_tool(binding['read_tool'], args)
        observed = json.loads(observed) if isinstance(observed, str) else observed
        actual = {key: _pick(observed, path) for key, path in binding['read_response'].items()}
        if actual != {**values, 'text': binding['verification_text']}:
            raise UserError('setup readback does not match exact origin message/target/full text')
        if current.get('activation_state') or current.get('job_id'):
            from .jobs import activate_discovery_job
            current = activate_discovery_job(self.rt, {**current, 'delivery_owner': owner}, binding)
        else:
            from .discovery import _streams, _save_streams
            current = {**current, 'delivery_owner': owner}
            streams = _streams(self.rt); streams[current['name']] = current; _save_streams(self.rt, streams)
        configs = self.rt.ctx.state.get('discovery_delivery', default={}) or {}
        configs[current['name']] = copy.deepcopy(binding)
        self.rt.ctx.state.set('discovery_delivery', configs)
        return {'configured': True, 'stream': current['name'], 'origin_session': current['origin_session'],
                'delivery_owner': owner,
                'activation_state': current.get('activation_state', 'ACTIVE'), 'job_id': current.get('job_id')}

    def deliver(self, run_id, *, session_id):
        with self.store._lock('delivery-send:' + run_id):
            return self._deliver(run_id, session_id=session_id)

    def _deliver(self, run_id, *, session_id):
        digest = self.digest.get(run_id)
        receipt = self.digest.delivery(run_id)
        binding = receipt.get('binding') or (self.rt.ctx.state.get('discovery_delivery', default={}) or {}).get(digest['stream'])
        stream = self._stream(digest['stream'])
        scheduled = self._scheduled_identity(stream)
        if stream.get('delivery_owner', 'native_origin') == 'native_origin':
            refusal = self._actor_refusal(session_id, stream)
            if refusal: raise UserError(refusal + '; delivery still goes to the saved destination')
            return self.delivery_status(run_id)
        # Sends go only to the approved binding target. A user chat of this profile may send; a
        # scheduled run only when it is the bound job and the binding approved scheduled sends.
        if self._actor_refusal(session_id) and not (scheduled and binding and binding.get('scheduled_approved') is True):
            raise UserError('only a chat of this profile or an explicitly approved bound scheduled occurrence may deliver')
        if receipt['state'] == 'delivered': return receipt
        if not binding:
            return {**receipt, 'reason': 'No approved origin sender/readback binding. Scheduler delivery is local-only; no alternate send is authorized.'}
        if binding['origin_session'] != digest['origin']['session_id']:
            raise UserError('delivery mapping origin mismatch')
        if stream.get('job_id'):
            from .jobs import read_discovery_job
            if read_discovery_job(self.rt, stream).get('deliver') != 'local':
                raise UserError('explicit send blocked: scheduler final delivery must be local-only')
        values = {'target': binding['target'], 'text': digest['text']}
        try:
            if receipt['state'] == 'prepared':
                self.digest.begin_delivery(run_id)
                self._delivery_record(run_id, {'binding': binding})
                args = copy.deepcopy(binding.get('send_arguments') or {})
                for parameter, field in binding['send_fields'].items(): args[parameter] = values[field]
                response = self.rt.ctx.dispatch_tool(binding['send_tool'], args)
                response = json.loads(response) if isinstance(response, str) else response
                if not isinstance(response, dict) or response.get('error') or response.get('ok') is False:
                    raise UserError('sender did not return an authoritative receipt')
                message_id = _pick(response, binding['send_id_path'])
                if not isinstance(message_id, str) or not message_id:
                    raise UserError('sender receipt lacks exact message identity')
                receipt = self._delivery_record(run_id, {'message_id': message_id, 'send_receipt': response})
            if not receipt.get('message_id'):
                if receipt['state'] in {'pending', 'inflight'}:
                    return self._delivery_record(run_id, {'state': 'unknown', 'reason': 'Unfinished persisted send intent without exact message receipt; never blindly resend'})
                return receipt  # unknown never authorizes blind resend
            values['message_id'] = receipt['message_id']
            args = copy.deepcopy(binding.get('read_arguments') or {})
            for parameter, field in binding['read_fields'].items(): args[parameter] = values[field]
            observed = self.rt.ctx.dispatch_tool(binding['read_tool'], args)
            observed = json.loads(observed) if isinstance(observed, str) else observed
            actual = {key: _pick(observed, path) for key, path in binding['read_response'].items()}
            if any(actual[k] != values[k] for k in ('message_id', 'target', 'text')):
                raise UserError('message readback differs from exact digest identity/origin/full text')
            return self._delivery_record(run_id, {'state': 'delivered', 'verified_sha256': digest['sha256'],
                                                 'readback': {'message_id': actual['message_id'], 'target': actual['target']}})
        except Exception as exc:
            return self._delivery_record(run_id, {'state': 'unknown', 'reason': str(exc)[:500]})

    def delivery_status(self, run_id, data=None):
        # ``data``: an already loaded digest ledger, so one projection parses it once.
        if data is None:
            digest, receipt = self.digest.get(run_id), self.digest.delivery(run_id)
        else:
            if run_id not in data['digests']: raise UserError('no immutable digest for this run')
            digest, receipt = data['digests'][run_id], data['delivery'][run_id]
        stream = self._stream_or_frozen(digest['stream'], digest['origin']['session_id'])
        owner = stream.get('delivery_owner', 'native_origin')
        if stream.get('removed'):
            # Removed stream: the owner frozen with the digest, else the plugin sender's own receipt evidence.
            owner = digest['origin'].get('delivery_owner') or ('verified_sender' if receipt.get('binding') or receipt.get('message_id') else 'native_origin')
        if owner != 'native_origin': return receipt
        # Native cron owns posting/retries. Preparation and final return supply no
        # host transport evidence, even when an origin exists in SessionDB.
        return {**receipt, 'state': 'host_pending', 'delivery_owner': 'native_origin',
                'delivered': False, 'verification': 'awaiting_host',
                'native_target_status': 'configured' if self._host_origin(stream['origin_session']) else 'unconfigured',
                'deliver': stream.get('deliver', 'origin'), 'job_id': stream.get('job_id'),
                'final_text': digest['text'], 'digest_sha256': digest['sha256'],
                'instruction': 'Return final_text exactly to the host. Do not send an alternate post; native host owns delivery and retries.'}

    def reconcile_endstate(self, run_id, *, retention_only=False):
        """Replay downstream projections from durable facts, never receipt claims."""
        ledger = self.store.get_run(run_id)
        if not ledger.get('review'): return {'state': 'open'}
        if not retention_only:
            self._settle_backlog(run_id, ledger['review']['joined'])
        data = self.digest._load()
        delivery = data['delivery'].get(run_id, {})
        pending = [] if delivery.get('state') == 'delivered' and delivery.get('verified_sha256') == data['digests'][run_id]['sha256'] and delivery.get('readback') else ['digest_delivery']
        if pending and self._native_delivery_closed(run_id, ledger, data, delivery):
            pending = []
        decisions = {}
        for candidate in ledger['candidates']:
            if not candidate.get('parent_candidate_id'): continue
            wid = candidate['candidate_id']
            record = read_json(self._decision_path(run_id, wid), {})
            action = record.get('request', {}).get('decision')
            complete = action in {'noop', 'failed', 'not_yours'} or candidate.get('research_disposition', '').startswith('exclude_')
            if action == 'auto':
                receipt = read_json(self.conversion._paths(run_id, wid)[1], {})
                complete = receipt.get('state') == 'complete'
            elif action == 'propose':
                proposal = next((p for p in data['proposals'].values() if p['binding']['run_id'] == run_id and p['binding']['unit_id'] == wid), None)
                complete = bool(proposal and proposal['state'] in {'complete', 'dismissed'})
            if not complete: pending.append('candidate:' + wid)
            decisions[wid] = 'complete' if complete else 'proposed'
        with self.store._lock(self.store._run_lock_name(run_id)):
            current = self.store.get_run(run_id)
            changed = current.get('pending_operations') != pending
            for candidate in current['candidates']:
                if candidate['candidate_id'] in decisions and candidate.get('state') != decisions[candidate['candidate_id']]:
                    candidate['state'] = decisions[candidate['candidate_id']]; changed = True
            current['pending_operations'] = pending
            # An unchanged ledger is not rewritten: its mtime is the retention age.
            if changed:
                if retention_only:
                    path = self.store.run_dir(run_id) / 'ledger.json'
                    times = path.stat()
                    self.store._save(run_id, current)
                    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
                else:
                    self.store._save(run_id, current)
        return {'state': 'pending' if pending else 'resolved', 'pending_operations': pending}

    def _native_delivery_closed(self, run_id, ledger, data, delivery):
        """Native host delivery holds no plugin receipt to verify. Once the
        seven-day reply window is over, an untouched native digest is no longer
        a pending operation (an attempted explicit send still is)."""
        digest = data['digests'][run_id]
        if delivery.get('state') != 'prepared' or not digest.get('day'): return False
        # The owner frozen with the digest (N4); only digests from before N4 use the current stream's.
        owner = digest['origin'].get('delivery_owner')
        if not owner:
            owner = self._stream_or_frozen(digest['stream'], digest['origin']['session_id']).get('delivery_owner', 'native_origin')
        if owner != 'native_origin': return False
        zone = ZoneInfo(ledger['config'].get('timezone') or self.rt.settings.timezone)
        expires = (dt.date.fromisoformat(digest['day']) + dt.timedelta(days=7)).isoformat()
        return expires < self.utcnow().astimezone(zone).date().isoformat()

    def _retain_legacy(self, stream):
        legacy = self.rt.ctx.state.get('proposals:' + stream, default={}) or {}
        if not legacy.get('items'): return []
        key = 'discovery_legacy:' + stream
        old = self.rt.ctx.state.get(key, default={}) or {}
        for identity, value in legacy['items'].items():
            old.setdefault(identity, {'status': 'legacy_unresearched', 'original': copy.deepcopy(value)})
        self.rt.ctx.state.set(key, old)
        return list(old.values())

    def _decision_path(self, run_id, unit_id):
        self.store.get_candidate(run_id, unit_id)
        return self.store.run_dir(run_id) / 'decisions' / (unit_id + '.json')

    def record_decision(self, run_id, unit_id, *, decision, reason, session_id, target_task_id='', expected_revision='', useful_delta=False,
                        covered_by=''):
        self.runner._parent(run_id, session_id)
        if not reason or decision not in {'propose', 'auto', 'noop', 'conflict', 'covered'}:
            raise UserError('substantive post-join decision required')
        path = self._decision_path(run_id, unit_id)
        if decision == 'covered':
            return self._record_covered(run_id, unit_id, reason=reason, covered_by=covered_by)
        with self.store._lock('decision:' + run_id + ':' + unit_id):
            old = read_json(path)
            request = {'decision': decision, 'reason': reason, 'target_task_id': target_task_id,
                       'expected_revision': expected_revision, 'useful_delta': useful_delta}
            if old and old.get('kind') == _attention.NOT_YOURS:
                return old
            if old and old.get('kind') != 'failed':
                if old['request'] != request: raise UserError('post-join decision is immutable')
                # A saved auto plan is safe to resume by exact full postimage.
                if decision == 'auto' and not old.get('shadow'): self.conversion.deliver_git(run_id, unit_id)
                return old
            self.conversion.joined(run_id, unit_id)  # a wrong run or unit is the caller's mistake and is refused
            # Another person's action with no part for the user is never proposed or written, whatever was decided.
            others = self._not_yours(run_id, unit_id)
            if others is not None:
                return self._record_not_yours_locked(run_id, unit_id, others, path, decision)
            try:
                outcome = self.conversion.match(run_id, unit_id)
            except (UserError, OSError, ValueError) as exc:
                if isinstance(exc, UserError) and not self._unit_problem(exc):
                    raise
                failed = self._failed_match_locked(run_id, unit_id, exc, path)
                return failed
            if outcome['kind'] == 'exact' and decision not in {'auto', 'noop'}:
                raise UserError('unique exact target requires useful-delta enrichment or true noop decision')
            if outcome['kind'] == 'conflict' and decision not in {'propose', 'conflict'}:
                raise UserError('several existing tasks match exactly; record decision propose so the user picks one by number '
                                '(or creates a separate task); never write automatically')
            if decision == 'conflict' and outcome['kind'] != 'conflict':
                raise UserError('no verified multiple-exact conflict')
            # A shadow (or research-only) run records exact decisions but never writes a task.
            shadow = self.store.get_run(run_id)['config'].get('mode') != 'production'
            if decision in {'auto', 'noop'} and not shadow:
                try:
                    prepared = self.conversion.prepare(run_id, unit_id, choice=decision, reason=reason,
                                 target_task_id=target_task_id, expected_revision=expected_revision, useful_delta=useful_delta)
                except UserError as exc:
                    if not self._unit_problem(exc):
                        raise
                    return self._failed_match_locked(run_id, unit_id, exc, path)
                if decision == 'auto': self.conversion.deliver_git(run_id, unit_id)
            kind, targets = outcome['kind'], outcome['targets']
            if kind == 'conflict' and decision == 'propose':
                # Several exact matches become a numbered choice ordered by research confidence.
                kind, targets = 'selection', order_semantic_targets(targets, outcome['research'])
            record = {'run_id': run_id, 'unit_id': unit_id, 'request': request, 'kind': kind,
                      'targets': targets, 'title': outcome['research']['title'],
                      **{k: outcome['research'].get(k) for k in ('current_understanding', 'substantive_next_action', 'source_links', 'related_context_links', 'new_information', 'sources_unavailable')},
                      # Authored short digest text and the nothing-new flag are optional research fields.
                      **{k: outcome['research'][k] for k in ('digest_current_state', 'digest_next_action', 'digest_addition', 'existing_task_already_current', 'suggested_due', 'user_role') if k in outcome['research']},
                      'research_disposition': outcome['research']['disposition'],
                      'uncertainty': outcome['research']['decisions_and_open_questions']['open_questions'],
                      'research_revision': content_revision(outcome['research'])}
            # Titles the per-source cap left out; the digest shows them once under the source's first proposal.
            not_proposed = self.store.not_proposed_for(run_id, unit_id)
            if not_proposed: record['not_proposed'] = not_proposed
            if shadow and decision == 'auto': record['shadow'] = True
            if kind == 'selection' and outcome['kind'] == 'conflict': record['multiple_exact'] = True
            atomic_json(path, record)
            return record

    def _failed_match_locked(self, run_id, unit_id, exc, path):
        """Failure record written while the caller already holds the unit's decision lock."""
        reason = 'could not be matched to your tasks: ' + str(exc)[:300]
        candidate = self.store.get_candidate(run_id, unit_id)
        record = {'run_id': run_id, 'unit_id': unit_id, 'kind': 'failed', 'failure': reason, 'request': {'decision': 'failed'},
                  'targets': [], 'title': candidate.get('title', 'Research follow-up'), 'failed': True,
                  'next_action': ('Nothing is written for this unit; it appears under Needs attention in the digest. '
                                  'Continue with the next unit, then prepare the digest.')}
        atomic_json(path, record)
        return record

    def finalize(self, run_id, *, session_id):
        ledger = self.runner._parent(run_id, session_id)
        if ledger.get('review'):
            self.reconcile_endstate(run_id)
            return self.digest.get(run_id)
        info = ledger['resources'].get('join-record')
        unfinished = ('; call discovery_research_run with run_id %s until it returns status complete, then discovery_join' % run_id)
        if not info: raise UserError('global join required before review decisions/digest' + unfinished)
        join = self.store.read_resource_json(run_id, info['sha256'])
        if not join.get('joined'): raise UserError('global join incomplete' + unfinished)
        items, conflicts, outcomes, unit_failures = [], [], [], []
        for candidate in ledger['candidates']:
            if not candidate.get('parent_candidate_id') or candidate['parent_candidate_id'] not in join['accepted'] or not candidate.get('eligible_research'): continue
            decision = read_json(self._decision_path(run_id, candidate['candidate_id']))
            if not decision and self._not_yours(run_id, candidate['candidate_id']) is not None:
                path = self._decision_path(run_id, candidate['candidate_id'])
                with self.store._lock('decision:' + run_id + ':' + candidate['candidate_id']):
                    decision = read_json(path) or self._record_not_yours_locked(
                        run_id, candidate['candidate_id'], self._not_yours(run_id, candidate['candidate_id']), path, 'undecided')
            if not decision:
                # One unreviewed unit never blocks the digest: it goes under Needs attention, nothing is written.
                decision = self._record_unit_failure(run_id, candidate['candidate_id'], 'not reviewed in this run')
            if decision.get('kind') == _attention.NOT_YOURS:
                unit_failures.append({'unit_id': candidate['candidate_id'], 'title': decision.get('title') or candidate['title'],
                                      'kind': _attention.NOT_YOURS, 'reason': decision['request'].get('reason') or ''})
                continue
            if decision.get('kind') == 'covered':
                unit_failures.append({'unit_id': candidate['candidate_id'], 'title': decision.get('title') or candidate['title'],
                                      'kind': 'covered', 'reason': decision['request'].get('reason') or 'covered by another item'})
                continue
            if decision.get('kind') == 'failed':
                unit_failures.append({'unit_id': candidate['candidate_id'], 'title': decision.get('title') or candidate['title'],
                                      'reason': decision.get('failure') or 'could not be matched to your tasks'})
                continue
            if decision['request']['decision'] == 'propose': items.append(decision)
            elif decision['kind'] == 'conflict': conflicts.append({'unit_id': candidate['candidate_id'], 'title': decision['title'], 'reason': 'Multiple exact task destinations conflict', 'targets': decision['targets']})
            elif decision['request']['decision'] == 'noop':
                continue  # true noops are omitted from the digest (source: not reported as updates)
            elif decision['request']['decision'] == 'auto' and decision.get('shadow'):
                outcomes.append({'unit_id': candidate['candidate_id'], 'title': decision['title'], 'task_id': decision['request']['target_task_id'],
                                 'status': 'not written (shadow run)', 'resume_action': None})
            elif decision['request']['decision'] == 'auto':
                _, receipt_path = self.conversion._paths(run_id, candidate['candidate_id'])
                receipt = read_json(receipt_path, {})
                outcomes.append({'unit_id': candidate['candidate_id'], 'title': decision['title'],
                                 'task_id': receipt.get('task_id', decision['request']['target_task_id']),
                                 'status': receipt.get('state', 'noop' if decision['request']['decision'] == 'noop' else 'unknown'),
                                 'git': receipt.get('git'), 'phone': receipt.get('phone'),
                                 'resume_action': {'tool': 'discovery_conversion_recover', 'run_id': run_id, 'unit_id': candidate['candidate_id']} if receipt.get('state') != 'complete' and decision['request']['decision'] == 'auto' else None})
        names = {c['source_key']: c['name'] for c in ledger['config'].get('sources', []) if isinstance(c, dict) and c.get('source_key') and c.get('name')}
        coverage = [{**r, 'name': names[r['source_key']]} if r.get('source_key') in names and not r.get('name') else r
                    for r in self._collection_receipts(ledger).values()]
        coverage = self._with_refiltered(ledger, coverage)
        supplement_failures = []
        if 'supplement-selection' in ledger['resources']:
            info = ledger['resources']['supplement-selection']
            selection = read_json(self.store.resource_path(run_id, info['sha256']))
            supplement_failures = [{'title': x['title'], 'reason': 'Retained candidate not found in current approved window; original input remains saved'} for x in selection['expected'] if x['candidate_id'] in selection['missing_current']]
        if 'freeze-withheld' in ledger['resources']:
            info = ledger['resources']['freeze-withheld']
            supplement_failures += [{'title': x['title'], 'reason': x['reason']} for x in read_json(self.store.resource_path(run_id, info['sha256']))]
        if 'index-withheld' in ledger['resources']:
            info = ledger['resources']['index-withheld']
            titles = {c['candidate_id']: c['title'] for c in ledger['candidates']}
            supplement_failures += [{'title': titles.get(x['candidate_id']) or 'A source item',
                                     'reason': x['reason']} for x in read_json(self.store.resource_path(run_id, info['sha256']))]
        for skipped in self._context_task_errors(run_id):
            supplement_failures.append({'title': skipped['title'], 'reason': skipped['reason']})
        stream = self._stream(ledger['config'].get('stream_name', ledger['stream']))
        # The delivery owner is frozen with the digest so a later stream removal keeps the run's real delivery state.
        origin = {**ledger['origin'], 'session_id': ledger['origin'].get('stream_origin_session', ledger['origin']['session_id']),
                  'delivery_owner': stream.get('delivery_owner', 'native_origin')}
        # Settle the backlog now (the same idempotent projection reconcile_endstate replays) so the queued count is
        # exact, then record the pending follow-up before the digest so the digest can say one is queued.
        self._settle_backlog(run_id, join)
        queued = self._queued_count(ledger)
        why = self._queued_reason(run_id, join, queued)
        self._mark_active(stream['name'], run_id, done=True)
        # A follow-up today cannot research past the daily cap; those items wait for tomorrow's run.
        follow_up = self._start_follow_up(run_id, ledger, stream, queued) if why != 'daily_cap' else False
        reason = {'queued_reason': why} if _accepts(type(self.digest).prepare, 'queued_reason') else {}
        if stream.get('relist_repeats') and _accepts(type(self.digest).prepare, 'relist'): reason['relist'] = True
        digest = self.digest.prepare(run_id, stream=ledger['config'].get('stream_name', ledger['stream']), day=ledger['business_date'], origin=origin,
                                     items=items, failures=self._with_retry([{**f, 'title': next((c['title'] for c in ledger['candidates'] if c['candidate_id'] == f.get('candidate_id', f.get('cid', f.get('unit_id')))), f.get('title', 'Research follow-up'))} for f in join['failures'] + unit_failures + supplement_failures], ledger), coverage=coverage, outcomes=outcomes,
                                     blocked=conflicts, label=stream.get('label', ''), review_namespace=run_id if ledger.get('lineage', {}).get('operation') else '', deferred=join.get('deferred', []),
                                     queued_count=queued, follow_up_started=follow_up, **reason)
        with self.store._lock(self.store._run_lock_name(run_id)):
            pending = self.store.get_run(run_id); pending['pending_operations'] = [FINALIZATION_PROJECTION]; self.store._save(run_id, pending)
        self.store.save_review(run_id, {'digest': digest, 'conflicts': conflicts, 'joined': join})
        self.reconcile_endstate(run_id)
        # The backlog just settled, which can change what earlier runs of this stream still need.
        self.refresh_run_summaries((run_id,), stream=ledger['config'].get('stream_name', ledger['stream']))
        return digest

    def decide(self, args, *, session_id, today=None):
        self.authorize_approval(session_id)
        args = copy.deepcopy(args)
        data = self.digest._load()
        streams = self.rt.ctx.state.get('streams', default={}) or {}
        value = ' '.join(str(args.get('stream') or '').casefold().split())
        value = re.sub(r'\b(?:task discovery|discovery)\b', '', value).strip()
        if value in {'task', 'tasks'}: value = ''
        if value:
            names = {d['stream'] for d in data['digests'].values()} | set(streams)
            matched = [n for n in names if value == n.casefold() or value == str(streams.get(n, {}).get('label') or '\0').casefold()]
            if len(matched) != 1: raise UserError('unknown or ambiguous stream; valid streams: ' + ', '.join(sorted(names)))
            value = matched[0]
        args['stream'] = value
        review = args.get('review')
        reviewed = None
        refs = [*(args.get('approve') or []), *(args.get('dismiss') or [])]
        explicit = bool(refs) and (bool(args.get('day')) or all(str(ref).startswith('p_') for ref in refs))
        if review is not None and not explicit:
            if not isinstance(review, str) or not re.fullmatch(r'[0-9a-fA-F]{12}', review):
                raise UserError('Review code must be exactly 12 hex characters')
            reviewed = {r for r in data['digests'] if hashlib.sha256(r.encode()).hexdigest()[:12] == review.lower()}
            if len(reviewed) != 1: raise UserError('unknown Review code in this profile; paste a stored digest or supply its exact proposal ID')
        messages, _ = host_conversation(self.home, session_id)
        def present(text):
            codes = {m.group(1).lower(): m.start() for m in re.finditer(r'\bReview:(?:\*\*)?\s*`?([0-9a-fA-F]{12})\b', text)}
            positions = {}
            for run, digest in data['digests'].items():
                position = codes.get(hashlib.sha256(run.encode()).hexdigest()[:12], -1)
                if digest['text'].strip(): position = max(position, text.rfind(digest['text'].strip()))
                if position >= 0: positions[run] = position
            return sorted(positions, key=lambda run: positions[run], reverse=True)
        # The latest user's reply-to pointer wins over any digest elsewhere in history.
        transcript_runs = None
        quoted = False
        users = [m for m in reversed(messages) if m.get('role') == 'user' and isinstance(m.get('content'), str)]
        if users:
            quote = re.search(r'\[Replying to(?: your previous message)?: "(.*?)"\]', users[0]['content'], re.S)
            if quote: transcript_runs = set(present(quote[1])) or None
            quoted = transcript_runs is not None
        if transcript_runs is None:
            # Different streams anywhere in the active conversation need disambiguation;
            # for one stream take only its most recently mentioned digest.
            latest = {}
            ordered = [m for m in reversed(messages) if m.get('role') in {'user', 'assistant'} and isinstance(m.get('content'), str)]
            for message in ordered:
                for run in present(message['content']):
                    name = data['digests'][run]['stream']
                    if name not in latest: latest[name] = run
            transcript_runs = set(latest.values()) or None
        if value and transcript_runs is not None:
            transcript_runs = {r for r in transcript_runs if data['digests'][r]['stream'] == value} or None
        selected = reviewed if reviewed is not None else transcript_runs
        if today is None:
            exact_runs = {data['proposals'][str(ref)]['binding']['run_id'] for ref in refs if str(ref) in data['proposals']}
            relevant = exact_runs if refs and all(str(ref).startswith('p_') for ref in refs) else None
            if not explicit: relevant = selected
            candidates = [d for d in data['digests'].values() if (not value or d['stream'] == value)
                          and (relevant is None or d['run_id'] in relevant)
                          and (not args.get('day') or args['day'] == 'yesterday' or d['day'] == args['day'])]
            zones = {self.store.get_run(d['run_id'])['config'].get('timezone', self.rt.settings.timezone) for d in candidates}
            if len(zones) > 1 and not value:
                raise UserError('streams have different frozen local days; specify stream for reply')
            today = self.utcnow().astimezone(ZoneInfo(next(iter(zones), self.rt.settings.timezone))).date().isoformat()
        # A review code or reply-to quote binds that exact digest. An unquoted digest in
        # the conversation selects its stream's local day, so same-day reruns keep numbers.
        exact = reviewed if reviewed is not None else (transcript_runs if quoted else None)
        days = None if exact is not None or transcript_runs is None else {data['digests'][r]['stream']: data['digests'][r]['day'] for r in transcript_runs}
        def resolve(ref):
            return self.digest.resolve(str(ref), session_id=session_id, today=today, day=args.get('day', ''), stream=value, runs=exact, days=days)
        # Resolve every ref first; one unknown, ambiguous or expired ref fails only itself.
        resolved = {}
        for ref in refs:
            try:
                resolved[str(ref)] = resolve(ref)
            except UserError as exc:
                resolved[str(ref)] = exc
        def lookup(ref):
            hit = resolved.get(str(ref))
            if hit is None: hit = resolve(ref)
            if isinstance(hit, Exception): raise hit
            return hit
        return self._decide_resolved(args, resolve=lookup)

    @staticmethod
    def _approval_failure(exc):
        """One ref's failure in plain words."""
        if isinstance(exc, tf.ConcurrentEditError):
            return 'the task changed since the digest (' + str(exc) + '); read the task again and approve again'
        if isinstance(exc, (UserError, ValueError, OSError)) and str(exc):
            return str(exc)
        return 'could not be approved (' + type(exc).__name__ + (': ' + str(exc) if str(exc) else '') + ')'

    def _prepare_approval(self, ref, proposal, edits):
        """Prepare (or reuse, or revise while still unwritten) one approved proposal's conversion plan."""
        run_id, unit_id = proposal['run_id'], proposal['unit_id']
        proposal_state = self.digest._load()['proposals'][proposal['proposal_id']]['state']
        if proposal_state == 'dismissed':
            raise UserError('proposal was dismissed; do not prepare or mutate it')
        if proposal_state == 'complete':
            return True
        edit = copy.deepcopy(edits.get(str(ref), {}))
        if 'title' in edit and (not isinstance(edit['title'], str) or not edit['title'].strip() or len(edit['title']) > 200):
            raise UserError('approval title edit requires 1..200 characters')
        edit = resolve_target_reply(proposal, edit)
        plan_path, _ = self.conversion._paths(run_id, unit_id)
        plan = read_json(plan_path)
        if plan and any(key not in plan['request'] or plan['request'][key] != value for key, value in edit.items()):
            immutable = ('approval edits differ from the immutable saved conversion; revise or cancel the unwritten plan with discovery_conversion_recover (action=revise or action=cancel), or edit the existing task; corrections are never silently ignored')
            if plan.get('state') == 'cancelled': raise UserError(immutable)
            # A plan from an earlier reply that stopped before writing takes the corrected edits.
            # revise refuses (and the plan stays as saved) once anything was written for it.
            try:
                self.conversion.revise(run_id, unit_id, expected_plan_revision=content_revision(plan), edits=edit,
                                       reason='User resent approval with corrections for proposal ' + proposal['proposal_id'])
            except UserError as exc:
                raise UserError(immutable + ' (' + str(exc) + ')') from exc
            return False
        if not plan:
            kind = proposal['kind']
            choice = edit.pop('choice', 'create' if kind == 'new' else '')
            if choice not in {'create', 'update'}:
                raise UserError('semantic proposal requires explicit update or create choice')
            if kind == 'selection' and choice == 'update' and not edit.get('target_task_id'):
                raise UserError('this proposal lists several existing tasks and none is recommended; ask which task by number ("update 1", "update 2") and pass that position or target_task_id')
            # A new task with no date from the user takes the date research found in the source.
            if choice == 'create' and not edit.get('due') and not edit.get('undated') and proposal.get('suggested_due'):
                edit['due'] = proposal['suggested_due']
            allowed = {'target_task_id', 'expected_revision', 'area', 'title', 'due', 'undated', 'scope_notes', 'priority', 'scheduled', 'execution_method', 'notes', 'plan', 'checklist', 'active_goal', 'correction_overlay', 'summary', 'subtasks', 'subtasks_skipped_reason'}
            if set(edit) - allowed: raise UserError('unsupported approval edits: ' + ', '.join(sorted(set(edit) - allowed)))
            self.conversion.prepare(run_id, unit_id, choice=choice, reason='User approved exact immutable proposal ' + proposal['proposal_id'],
                                    user_approved=True, **edit)
        return False

    def _decide_resolved(self, args, *, resolve):
        """Shared immutable prepare/preflight/apply path after caller resolution.

        Each ref is resolved, prepared and applied on its own: one bad ref (expired, dismissed,
        unknown, a bad edit, a missing due date, a task the user changed) fails only itself and
        is named in failures; the others still proceed. Bindings that share a task file or a
        merge group are preflighted and fail together."""
        results, dismissed, failures, errors = [], [], [], []
        def fail(ref, exc):
            failures.append({'ref': str(ref), 'reason': self._approval_failure(exc)})
            errors.append(exc)
        for ref in args.get('dismiss') or []:
            try:
                proposal = resolve(ref)
                self.digest.decide(proposal['proposal_id'], 'dismissed')
                dismissed.append(proposal['proposal_id'])
            except Exception as exc:  # noqa: BLE001 - one bad ref never blocks the others
                fail(ref, exc)
        prepared = []  # (ref, proposal, run_id, unit_id, completed)
        for ref in dict.fromkeys(args.get('approve') or []):
            try:
                proposal = resolve(ref)
                completed = self._prepare_approval(ref, proposal, args.get('edits') or {})
                prepared.append((ref, proposal, proposal['run_id'], proposal['unit_id'], completed))
            except Exception as exc:  # noqa: BLE001
                fail(ref, exc)
        for group in args.get('merge') or []:
            members = []
            try:
                if not isinstance(group, list) or len(group) < 2: raise UserError('merge requires groups of at least two approved references')
                selected = []
                for ref in group:
                    proposal = resolve(ref)
                    hits = [item for item in prepared if item[1]['proposal_id'] == proposal['proposal_id'] and not item[4]]
                    if len(hits) != 1: raise UserError('every merge member must be explicitly approved in this batch')
                    members += hits
                    selected.append((hits[0][2], hits[0][3]))
                self.conversion.merge_prepared(selected, reason='User explicitly merged approved proposals: ' + ', '.join(map(str, group)))
            except Exception as exc:  # noqa: BLE001
                # The user asked for one combined task: never write the members separately.
                names = [str(r) for r in group] if isinstance(group, list) else [str(group)]
                prepared = [item for item in prepared if item not in members and str(item[0]) not in names]
                for name in dict.fromkeys(names):
                    if not any(f['ref'] == name for f in failures): fail(name, exc)
        # Bindings sharing a task file or merge group are checked and fail together; others alone.
        buckets = []  # (keys, items); keys of different buckets never overlap
        for item in prepared:
            if item[4]:
                try:
                    # A complete proposal is already done: report its saved receipt, never re-CAS it.
                    results.append({**read_json(self.conversion._paths(item[2], item[3])[1], {}), 'already_complete': True})
                except Exception as exc:  # noqa: BLE001
                    fail(item[0], exc)
                continue
            try:
                plan = read_json(self.conversion._paths(item[2], item[3])[0], {}) or {}
            except Exception:  # noqa: BLE001 - preflight reports the unreadable plan for this ref
                plan = {}
            keys = {k for k in (('path', plan.get('path')), ('merge', plan.get('merge_group'))) if k[1]} or {('unit', item[2], item[3])}
            items, rest = [item], []
            for bucket in buckets:
                if bucket[0] & keys:
                    keys |= bucket[0]
                    items = bucket[1] + items
                else:
                    rest.append(bucket)
            buckets = rest + [(keys, items)]
        for _, items in sorted(buckets, key=lambda b: min(map(prepared.index, b[1]))):
            items = sorted(items, key=prepared.index)
            try:
                self.conversion.preflight([(r, w) for _, _, r, w, _ in items])
            except Exception as exc:  # noqa: BLE001
                for item in items: fail(item[0], exc)
                continue
            for ref, proposal, run_id, unit_id, _ in items:
                try:
                    self.digest.decide(proposal['proposal_id'], 'approved')
                    receipt = self.conversion.deliver_git(run_id, unit_id) if hasattr(self.rt, 'git') else self.conversion.apply(run_id, unit_id)
                    if receipt['state'] == 'complete': self.digest.decide(proposal['proposal_id'], 'complete')
                    results.append(receipt)
                except Exception as exc:  # noqa: BLE001
                    fail(ref, exc)
        if failures and not results and not dismissed:
            # Nothing went through: the caller sees the error (one ref keeps its own error type).
            if len(errors) == 1: raise errors[0]
            raise UserError('; '.join(f"{f['ref']}: {f['reason']}" for f in failures))
        return {'results': results, 'dismissed': dismissed, 'failures': failures}

    def link_audit(self, *, session_id, legacy_roots=()):
        """Read-only HLP-061 audit over the runs this caller may see."""
        if not isinstance(legacy_roots, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in legacy_roots):
            raise UserError('legacy_roots must be workspace-relative folder names')
        visible = {r['run_id'] for r in self._all_runs() if session_id in {r['origin'].get('session_id'), r['origin'].get('stream_origin_session')}
                   or self._actor_allowed(session_id, read=True)}
        return self.conversion.audit_links(run_ids=visible, legacy_roots=legacy_roots)

    def backend(self, run_id='', *, session_id):
        def project(ledger):
            run = ledger['run_id']
            if session_id not in {ledger['origin'].get('session_id'), ledger['origin'].get('stream_origin_session')} and not self._actor_allowed(session_id, read=True):
                self.runner._parent(run, session_id)
            return self.project_run(ledger)
        if run_id: return project(self.store.get_run(run_id))
        runs = []
        for ledger in self._all_runs():
            if session_id not in {ledger['origin'].get('session_id'), ledger['origin'].get('stream_origin_session')} and not self._actor_allowed(session_id, read=True):
                continue
            try:
                runs.append(project(ledger))
            except (UserError, OSError, ValueError, KeyError, TypeError):
                # One unreadable run never hides the others; the dashboard names it.
                runs.append({'run_id': ledger.get('run_id', ''), 'unreadable': 'could not be read'})
        return {'runs': runs}

    def _run_failures(self, ledger, data):
        """The run's failure records (ledger errors, join and digest failures), each once, with retry state."""
        join = (ledger.get('review') or {}).get('joined') or {}
        failures = copy.deepcopy(ledger['errors'] + join.get('failures', []))
        for failure in data['digests'].get(ledger['run_id'], {}).get('failures', []):
            # Finalization adds a display title to join failures. Count that
            # same failure once while preserving its original diagnostic fields.
            extra = {'title', 'retry_pending'}
            key = {k: v for k, v in failure.items() if k not in extra}
            prior = next((f for f in failures if {k: v for k, v in f.items() if k not in extra} == key), None)
            if prior is None:
                failures.append(copy.deepcopy(failure))
            else:
                for k in extra:
                    if k not in prior and k in failure: prior[k] = failure[k]
        return self._with_retry(failures, ledger)

    def project_run(self, ledger, *, reconcile=False):
        """Project durable state after the entrypoint has checked its caller."""
        run = ledger['run_id']
        if reconcile and ledger.get('review'):
            self.reconcile_endstate(run)
            ledger = self.store.get_run(run)
        # One parse of the shared digest ledger per projection (it is large).
        data = self.digest._load()
        # UI sees full records; child capability tokens/launch capabilities remain internal.
        attempts = [{k: v for k, v in a.items() if k not in {'token', 'handle'}} for a in ledger['attempts'].values()]
        decisions = [read_json(p) for p in sorted((self.store.run_dir(run) / 'decisions').glob('*.json'))]
        conversions = [read_json(p) for p in sorted((self.store.run_dir(run) / 'conversions').glob('*.receipt.json'))]
        digest = data['digests'].get(run)
        coverage = list(self._collection_receipts(ledger).values())
        join = (ledger.get('review') or {}).get('joined') or {}
        result = {'run_id': run, 'time': ledger['created'], 'day': ledger['business_date'], 'stream': ledger['config'].get('stream_name', ledger['stream']),
                  'status': ledger['status'], 'sources_checked': ledger['config'].get('sources', []),
                  'coverage': coverage, 'research': attempts, 'candidates': ledger['candidates'],
                  'mode': ledger['config'].get('mode'), 'timezone': ledger['config'].get('timezone'),
                  'lineage': ledger.get('lineage', {}), 'pilot_skipped': join.get('pilot_skipped', []),
                  'legacy_proposals': list((self.rt.ctx.state.get('discovery_legacy:' + ledger['config'].get('stream_name', ledger['stream']), default={}) or {}).values()),
                  'proposals': digest['items'] if digest else [], 'decisions': decisions, 'conversions': conversions,
                  'conflicts': (ledger.get('review') or {}).get('conflicts', []), 'failures': [], 'deferred': join.get('deferred', []),
                  'recovery': read_json(self.store.run_dir(run) / 'supervisor.json', {}),
                  'delivery': self.delivery_status(run, data) if digest else {'state': 'not_prepared'}}
        # Only what is lost unless the user acts is an alarm; the rest is quiet run detail.
        result['failures'] = self._run_failures(ledger, data)
        attention, moved, not_proposed = _attention.sort_failures(result['failures'])
        for d in result['deferred']:
            cap = 'cap' in str(d.get('reason') or '').lower()
            moved.append({**d, 'group': _attention.MOVED, 'text': 'Waiting for the daily research limit. It continues in the next run.' if cap
                          else 'Not started before research time ran out. It continues in the next run.'})
        result['attention'], result['moved'], result['not_proposed'] = attention, moved, not_proposed
        receipts = {r['unit_id']: r for r in result['conversions']}
        proposals = []
        today = self.utcnow().astimezone(ZoneInfo(result['timezone'] or self.rt.settings.timezone)).date().isoformat()
        for frozen in result['proposals']:
            # A proposal record missing from the ledger reads as pending for display;
            # the approval path itself still refuses an unknown binding.
            state = data['proposals'].get(frozen['proposal_id'], {}).get('state') or 'pending'
            item = {**copy.deepcopy(frozen), 'state': state, 'expired': frozen['expires'] < today}
            if state in {'approved', 'complete'}:
                plan_path, _ = self.conversion._paths(result['run_id'], frozen['unit_id'])
                plan = read_json(plan_path, {})
                receipt = receipts.get(frozen['unit_id'], {})
                try:
                    fm = tf.split_text(plan['postimage'], rt=True)[0] if plan else {}
                except Exception:
                    fm = {}
                    item['plan_unreadable'] = 'The saved plan for this proposal could not be read'
                item['result'] = {'task_id': receipt.get('task_id', plan.get('task_id')),
                                  'title': fm.get('title', frozen['title']),
                                  'operation': 'created' if plan.get('request', {}).get('choice') == 'create' else 'updated',
                                  'state': receipt.get('state', 'prepared'), 'receipt': receipt}
            proposals.append(item)
        # Target revisions were frozen at match time. Another approval (often a sibling proposal
        # for the same task) changes the task, so a waiting proposal shows each target's CURRENT
        # revision; the update's compare-and-swap then guards only against edits after display.
        if any(p['state'] == 'pending' and p.get('targets') for p in proposals):
            try:
                index = task_index.refresh(self.rt.store(), self.rt.data_dir)
                by_id = {e['task_id']: e['revision'] for _, e in index.tasks() if e.get('task_id') and e.get('revision')}
                by_path = {e['rel']: e['revision'] for _, e in index.tasks() if e.get('revision')}
            except Exception:
                by_id, by_path = {}, {}  # display-only refresh; a stale revision still fails safely at approval
            for p in proposals:
                if p['state'] == 'pending':
                    for t in p.get('targets') or []:
                        now = by_id.get(t.get('task_id')) or by_path.get(t.get('path'))
                        if now: t['revision'] = now
        result['proposals'] = proposals
        result['outcomes'] = copy.deepcopy(data['digests'].get(result['run_id'], {}).get('outcomes', []))
        for outcome in result['outcomes']:
            receipt = receipts.get(outcome['unit_id'], {})
            if receipt:
                outcome.update(status=receipt['state'], task_id=receipt['task_id'], git=receipt.get('git'), phone=receipt.get('phone'))
                if receipt['state'] == 'complete': outcome['resume_action'] = None
                if receipt.get('applied_at'): outcome['applied_at'] = receipt['applied_at']
        result['summary'] = {state: sum(p['state'] == state for p in proposals) for state in ('pending', 'approved', 'complete', 'dismissed')}
        result['summary'].update(auto_updated=sum(o['status'] in {'local_verified', 'git_pending', 'phone_pending', 'complete'} for o in result['outcomes']),
                                 conflicts=len(result['conflicts']), failures=len(result['attention']), deferred=len(result['deferred']))
        result['degraded'] = bool(result['attention'] or any(coverage_degraded(c) for c in result['coverage']))
        return result

    # ---- saved run summaries (dashboard badge and Discovery list)

    def run_summary(self, ledger, data=None):
        """The small saved summary of one run, from its detailed records. Read-only."""
        data = self.digest._load() if data is None else data
        run = ledger['run_id']
        attention = _attention.sort_failures(self._run_failures(ledger, data))[0]
        digest = data['digests'].get(run) or {}
        receipts = {}
        for path in sorted((self.store.run_dir(run) / 'conversions').glob('*.receipt.json')):
            receipt = read_json(path, {}) or {}
            if receipt.get('unit_id'): receipts[receipt['unit_id']] = receipt
        unfinished_outcomes = 0
        for outcome in digest.get('outcomes') or []:
            status = (receipts.get(outcome.get('unit_id')) or {}).get('state', outcome.get('status'))
            if outcome.get('resume_action') and status != 'complete': unfinished_outcomes += 1
        coverage = list(self._collection_receipts(ledger).values())
        return {'run_id': run, 'stream': ledger['config'].get('stream_name', ledger['stream']), 'day': ledger['business_date'],
                'time': ledger['created'], 'mode': ledger['config'].get('mode'), 'status': ledger['status'],
                'timezone': ledger['config'].get('timezone'),
                **_summaries.proposal_fields(run, data),
                'attention': len(attention), 'conflicts': len((ledger.get('review') or {}).get('conflicts', [])),
                'unfinished_outcomes': unfinished_outcomes,
                'sources': {'checked': sum(c.get('status') == 'complete' for c in coverage), 'total': len(coverage)},
                'degraded': bool(attention or any(coverage_degraded(c) for c in coverage))}

    def _summaries_for(self, ledgers, data):
        out = {}
        for ledger in ledgers:
            try:
                out[ledger['run_id']] = self.run_summary(ledger, data)
            except (UserError, OSError, ValueError, KeyError, TypeError):
                continue  # one unreadable run never hides the others
        return out

    def rebuild_run_summaries(self, *, if_missing=False):
        """Regenerate the summary index from the detailed run records (read-only on those records)."""
        return self.summaries.replace(lambda: self._summaries_for(self._all_runs(), self.digest._load()), if_missing=if_missing)

    def summary_index(self):
        """The saved summary index, rebuilt first when it is missing or unreadable."""
        return self.summaries.load() or self.rebuild_run_summaries(if_missing=True)

    def refresh_run_summaries(self, run_ids=(), *, stream=''):
        """After a write: recompute the named runs (or every run of ``stream``). Never fails the caller."""
        try:
            def compute():
                data = self.digest._load()
                if stream:
                    ledgers = [r for r in self._all_runs() if r['config'].get('stream_name', r['stream']) == stream or r['run_id'] in run_ids]
                else:
                    ledgers = []
                    for run_id in run_ids:
                        try:
                            ledgers.append(self.store.get_run(run_id))
                        except UserError:
                            continue
                return self._summaries_for([r for r in ledgers if not r.get('pruned_at')], data)
            index = self.summaries.load()
            gone = tuple(k for k in (index or {}).get('runs', {}) if not (self.store.run_dir(k) / 'ledger.json').exists())
            self.summaries.update(compute, drop=gone)
        except (UserError, OSError, ValueError, KeyError, TypeError):
            self.summaries.invalidate()

    def summary_views(self, index=None):
        """Every saved summary as clients see it today, newest first (runs pruned since are left out)."""
        index = index or self.summary_index()
        days, out = {}, []
        for summary in index['runs'].values():
            zone = summary.get('timezone') or self.rt.settings.timezone
            if zone not in days: days[zone] = _summaries.today_in(zone, self.rt.settings.timezone, self.utcnow())
            out.append(_summaries.view(summary, days[zone]))
        out = [s for s in out if (self.store.run_dir(s['run_id']) / 'ledger.json').exists()]
        return sorted(out, key=lambda r: (r['time'], r['run_id']), reverse=True)

    def badge(self):
        index = self.summary_index()
        views = self.summary_views(index)
        streams = self.rt.ctx.state.get('streams', default={}) or {}
        return {'version': index['version'], 'day': self.summary_day(), 'pending': sum(v['pending'] for v in views),
                'has_runs': bool(views), 'streams_configured': bool(streams)}

    def summary_day(self):
        # Sent with a version: a client's copy is current only for the same version AND day (expiry is by date).
        return _summaries.today_in(None, self.rt.settings.timezone, self.utcnow())


STR = {'type': 'string'}
OBJ = {'type': 'object'}
BOOL = {'type': 'boolean'}
RUN = {'run_id': STR}
BINDING = {'type': 'object', 'properties': {k: STR for k in BINDING_KEYS}, 'required': list(BINDING_KEYS), 'additionalProperties': False}


def _schema(name, description, properties, required=()):
    return {'name': name, 'description': description, 'parameters': {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}}


SCHEMAS = {
 'discovery_research_run': _schema('discovery_research_run', 'Run/resume saved source-first research in one short bounded call (at most 300 s). Children keep running between calls; call again with the same run_id while status is running, then join. No proposals before full join. finish_now: true starts no new research, lets running children finish and defers never-started items to the next run (also automatic after 50 minutes of research).', {**RUN, 'expected_revision': STR, 'finish_now': BOOL}, ['run_id']),
 'discovery_research_fetch': _schema('discovery_research_fetch', 'Read full lossless frozen context/research pages with exact revision; continue until has_more=false.', {**RUN, 'resource': STR, 'revision': STR, 'token': STR, 'binding': BINDING, 'cursor': STR, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 16384}}, ['run_id', 'resource', 'revision']),
 'discovery_research_submit': _schema('discovery_research_submit', 'Child full callback only. Direct payload or multipart begin/part/commit. Continue until committed, then stop.', {**RUN, 'token': STR, 'binding': BINDING, 'payload': OBJ, 'upload': {'type': 'object', 'properties': {'action': {'type': 'string', 'enum': ['begin', 'part', 'commit']}, 'total_bytes': {'type': 'integer'}, 'sha256': STR, 'part_count': {'type': 'integer'}, 'index': {'type': 'integer'}, 'content': STR}, 'required': ['action']}}, ['run_id', 'token', 'binding']),
 'discovery_research_accept': _schema('discovery_research_accept', 'Parent semantic review of FULL fetched immutable payload. Never rewrite child facts. All checklist observations required.', {**RUN, 'token': STR, 'payload_sha256': STR, 'assessment': {'type': 'object', 'properties': {'accepted': BOOL, 'reason': STR, 'retryable': BOOL, 'checklist': {'type': 'object', 'properties': {k: STR for k in CHECKLIST}, 'required': list(CHECKLIST)}}, 'required': ['accepted', 'reason', 'checklist']}}, ['run_id', 'token', 'payload_sha256', 'assessment']),
 'discovery_actions': _schema('discovery_actions', 'Optional, advanced: freeze your own verified independent ask locators/outcomes. Not needed when one message holds several separate actions: the plugin anchors those automatically from the research bundle. Locator: kind:value with kind message, bullet, section, paragraph, line or item (e.g. bullet:3, section:all-products-quiz); outcome: one short sentence per action.', {**RUN, 'cid': STR, 'anchors': {'type': 'array', 'items': {'type': 'object', 'properties': {'locator': STR, 'outcome': STR}, 'required': ['locator', 'outcome']}}}, ['run_id', 'cid', 'anchors']),
 'discovery_reconcile': _schema('discovery_reconcile', 'Reconcile later cohorts against current accepted action outcomes before global join.', {**RUN, 'cid': STR, 'record': {'type': 'object', 'properties': {'decision': {'type': 'string', 'enum': ['distinct', 'represented', 'ambiguous']}, 'reason': STR, 'accepted_unit_ids': {'type': 'array', 'items': STR}}, 'required': ['decision', 'reason', 'accepted_unit_ids']}}, ['run_id', 'cid', 'record']),
 'discovery_join': _schema('discovery_join', 'Global barrier: every selected parent accepted, exhausted or explicitly degraded; live attempts never join.', {**RUN, 'degraded': {'type': 'object', 'additionalProperties': STR}}, ['run_id']),
 'discovery_recover': _schema('discovery_recover', 'Recover SAME saved run without blind relaunch/refund. New parent adoption requires out-of-band authorization. action=correct_source (run parent only, after freeze): replace ONE frozen item whose saved text is incomplete with its full thread (candidate_id, item in the discovery_collect envelope item shape {title, source_ids, source_revision, messages: [{id, author, time, text}]}, reason). Same thread only, before that item is accepted, once per item per run, and not while its research is running (reject that bundle first). Only that item is researched again, with a fresh attempt; the run continues.', {**RUN, 'action': {'type': 'string', 'enum': ['recover', 'correct_source']}, 'owner_restarted': BOOL, 'adopt': BOOL, 'candidate_id': STR, 'item': OBJ, 'reason': STR}, ['run_id']),
 'discovery_release_hold': _schema('discovery_release_hold', 'Deliberately release safety hold without refunding unknown attempts.', {**RUN, 'reason': STR}, ['run_id', 'reason']),
 'discovery_replay': _schema('discovery_replay', 'Explicit saved_input replay of finalized frozen inputs, or current fresh_validation / targeted_supplement. Distinct lineage/review; no old task mutation.', {**RUN, 'operation': {'type': 'string', 'enum': ['saved_input', 'fresh_validation', 'targeted_supplement']}, 'mode': {'type': 'string', 'enum': ['shadow', 'research_only']}, 'candidate_ids': {'type': 'array', 'items': STR}, 'user_approved': BOOL}, ['run_id', 'operation', 'mode', 'user_approved']),
 'discovery_config': _schema('discovery_config', 'Configure approved source/delivery, confirm identity, or approvals. Message filters (see the alchemy-task:discovery skill): filter_list, filter_add, filter_update, filter_remove, filter_test and guidance_set with stream (a stream name, or \'*\' for all streams). rule: {name, from, to, subject, body, where, mode: all|any, enabled}; from/to accept \'me\', a name, an address or @domain. filter_add/filter_update/filter_remove/guidance_set without user_approved=true only return what would be saved: show it to the user and save after they confirm. filter_test previews what a rule (rule or rule_id, else the saved ones) would skip in the last 7 days of already-collected messages, without reading anything new. guidance: free-text screening preferences for that stream. transcripts: one opt-in adds a meeting-transcript source per configured mail source (config: exclude [mail source keys], optional service_senders [addresses or @domains], keywords, admit_all, remove: true to delete the transcript sources of excluded mailboxes after the user approves); it reuses each mailbox read. Re-running keeps saved transcript sources and changes only the fields passed. approvals.owner_only is not available in this version (turning it on is refused with needs=not_available; planned follow-up). status shows current approvals. No approver list or credentials.', {'action': {'type': 'string', 'enum': ['source', 'transcripts', 'identity', 'delivery', 'approvals', 'status', 'filter_list', 'filter_add', 'filter_update', 'filter_remove', 'filter_test', 'guidance_set']}, 'stream': STR, 'config': OBJ, 'account_key': STR, 'identity': OBJ, 'rule': OBJ, 'rule_id': STR, 'guidance': STR, 'user_approved': BOOL}, ['action']),
 'discovery_collect': _schema('discovery_collect', 'Collect approved source with actual configured reader, or explicitly partial attested envelope. SAME saved window. Each envelope item carries its full text in one provider-neutral shape: {title, source_ids, source_revision, messages: [{id, author, time, text}], subject?, url?}; never a file path. A refused item names itself: read its text and call again with the same run.', {**RUN, 'source_key': STR, 'envelope': OBJ, 'max_pages': {'type': 'integer', 'minimum': 1}}, ['run_id', 'source_key']),
 'discovery_context': _schema('discovery_context', 'Freeze collected source inventory, ALL-status task bodies, installed full skills, full rubric and approved context before research.', {**RUN, 'context': OBJ}, ['run_id']),
 'discovery_match': _schema('discovery_match', 'Post-join typed exact matching and all semantic target options; returns full body resources, no mutation.', {**RUN, 'unit_id': STR}, ['run_id', 'unit_id']),
 'discovery_digest': _schema('discovery_digest', 'Prepare/read immutable review digest after all match decisions. Preparation is not delivery proof.', {**RUN, 'action': {'type': 'string', 'enum': ['prepare', 'get', 'delivery', 'send']}}, ['run_id']),
 'discovery_decision': _schema('discovery_decision', 'Parent post-join disposition. Unique exact requires useful delta auto or byte-preserving noop; semantic/new remains proposal; several exact matches are a propose (numbered choice for the user), never auto/noop. covered: the unit only repeats another item (an accepted unit in this run, or a still-open proposal); name it in covered_by. It is not proposed and is listed quietly in run details. conflict is accepted only for compatibility.', {**RUN, 'unit_id': STR, 'decision': {'type': 'string', 'enum': ['propose', 'auto', 'noop', 'conflict', 'covered']}, 'reason': STR, 'target_task_id': STR, 'expected_revision': STR, 'useful_delta': BOOL, 'covered_by': STR}, ['run_id', 'unit_id', 'decision', 'reason']),
 'discovery_conversion_recover': _schema('discovery_conversion_recover', 'Inspect/resume exact conversion, or explicitly revise/cancel/bind_manual an unwritten plan with CAS and user approval. Any chat of this profile; approvals.owner_only applies when enabled.', {**RUN, 'unit_id': STR, 'action': {'type': 'string', 'enum': ['resume', 'inspect', 'revise', 'cancel', 'bind_manual']}, 'expected_plan_revision': STR, 'target_task_id': STR, 'expected_revision': STR, 'edits': OBJ, 'reason': STR, 'user_approved': BOOL}, ['run_id', 'unit_id']),
 'discovery_link_audit': _schema('discovery_link_audit', 'Read-only dry-run audit of task links written by discovery conversions visible to this chat: latest occurrence per task/dossier, one marker pair and the expected revision line; optional workspace-relative legacy dossier folders are listed. Never writes or repairs.', {'legacy_roots': {'type': 'array', 'items': STR}}),
 'discovery_runs': _schema('discovery_runs', 'Backend API: list full run records or get exact run including research, proposals, conflicts, recovery and delivery.', {'run_id': STR}),
}

# Expose the actual structured callback contract to the model/provider. Keeping
# only payload:object hid all twenty required fields from the called tool.
# References resolve at the tool parameters root, not the nested payload root.
_child_contract = child_schema()
_submit_parameters = SCHEMAS['discovery_research_submit']['parameters']
_submit_parameters['$defs'] = copy.deepcopy(_child_contract['$defs'])
_submit_parameters['properties']['payload'] = {
    key: copy.deepcopy(value) for key, value in _child_contract.items()
    if key not in {'$schema', '$defs', '$id'}
}

_services = {}


def get_service(rt=None):
    rt = rt or Runtime()
    key = (id(rt.ctx), str(rt.data_dir))
    if key not in _services: _services[key] = DiscoveryIntegration(rt)
    service = _services[key]
    service.rt = rt
    service.conversion.rt = rt
    service.runner.rt = rt
    return service


def register(ctx, *, integration=None):
    # Catalog capability probes intentionally have no runtime state facade.
    # Register signatures now; resolve profile state only during an actual call.
    class DeferredRunner:
        def __getattr__(self, name):
            def invoke(*args, **kwargs):
                return getattr(get_service(Runtime(ctx)).runner, name)(*args, **kwargs)
            return invoke
    class DeferredIntegration:
        runner = DeferredRunner()
        def __getattr__(self, name):
            return getattr(get_service(Runtime(ctx)), name)
    service = integration or DeferredIntegration()
    handlers = make_tool_handlers(service.runner)
    def config_call(a, session_id='', **_):
        action = a['action']
        if action == 'approvals':
            return service.configure_approvals(a['config'], session_id=session_id, user_approved=a.get('user_approved', False))
        if action in ('filter_list', 'filter_test'):
            return service.filters(action, stream=a.get('stream'), rule=a.get('rule'), rule_id=a.get('rule_id'))
        if action != 'status': service.authorize_approval(session_id)
        if action in ('filter_add', 'filter_update', 'filter_remove', 'guidance_set'):
            return service.filters(action, stream=a.get('stream'), rule=a.get('rule'), rule_id=a.get('rule_id'),
                                   guidance=a.get('guidance'), user_approved=a.get('user_approved', False))
        if action == 'source':
            return service.configure(a['stream'], a['config'], user_approved=a.get('user_approved', False))
        if action == 'transcripts':
            opts = a.get('config') or {}
            return service.configure_transcripts(a['stream'], exclude=opts.get('exclude'), senders=opts.get('service_senders'),
                                                 keywords=opts.get('keywords'), admit_all=opts.get('admit_all') is True,
                                                 remove=opts.get('remove') is True,
                                                 user_approved=a.get('user_approved', False))
        if action == 'delivery':
            return service.configure_delivery(a['stream'], a['config'], user_approved=a.get('user_approved', False))
        if action == 'identity':
            return service.confirm_identity(a['account_key'], a['identity'], user_confirmed=a.get('user_approved', False))
        if action == 'status':
            return {'sources': ctx.state.get('discovery_sources', default={}), 'identities': ctx.state.get('discovery_identity_accounts', default={}), 'streams': ctx.state.get('streams', default={}), 'delivery': ctx.state.get('discovery_delivery', default={}), 'approvals': service.approval_settings(), 'filters': ctx.state.get('discovery_filters', default={})}
        raise UserError('unknown configuration action')
    def digest_call(a, session_id='', **_):
        ledger = service.store.get_run(a['run_id'])
        if session_id not in {ledger['origin'].get('session_id'), ledger['origin'].get('stream_origin_session')} and not service._actor_allowed(session_id, service._stream(ledger['config'].get('stream_name', ledger['stream']))):
            service.runner._parent(a['run_id'], session_id)
        action = a.get('action', 'prepare')
        if action == 'prepare': return service.finalize(a['run_id'], session_id=session_id)
        if action == 'get': return service.digest.get(a['run_id'])
        if action == 'delivery': return service.delivery_status(a['run_id'])
        if action == 'send':
            if ledger['config'].get('mode') != 'production': raise UserError('non-production run cannot send digest')
            return service.deliver(a['run_id'], session_id=session_id)
        raise UserError('unknown digest action')
    def conversion_recover(a, session_id='', **_):
        service.authorize_approval(session_id)
        action = a.get('action', 'resume')
        if action == 'inspect':
            plan = read_json(service.conversion._paths(a['run_id'], a['unit_id'])[0])
            return {'plan': plan, 'plan_revision': content_revision(plan) if plan else None}
        if action != 'resume':
            if a.get('user_approved') is not True:
                raise UserError('pending-plan changes require explicit user approval')
            params = {k: a[k] for k in ('expected_plan_revision', 'reason')}
            if action == 'revise': return service.conversion.revise(a['run_id'], a['unit_id'], edits=a.get('edits', {}), **params)
            if action == 'cancel': return service.conversion.cancel(a['run_id'], a['unit_id'], **params)
            if action == 'bind_manual': return service.conversion.bind_manual(a['run_id'], a['unit_id'], target_task_id=a['target_task_id'], expected_revision=a['expected_revision'], **params)
            raise UserError('unknown plan action')
        receipt = service.conversion.deliver_git(a['run_id'], a['unit_id'])
        service.refresh_run_summaries((a['run_id'],))
        return receipt
    handlers.update({
        'discovery_replay': lambda a, session_id='', **_: service.replay(**a, session_id=session_id),
        'discovery_config': config_call,
        'discovery_digest': digest_call,
        'discovery_runs': lambda a, session_id='', **_: service.backend(**a, session_id=session_id),
        'discovery_link_audit': lambda a, session_id='', **_: service.link_audit(**a, session_id=session_id),
        'discovery_decision': lambda a, session_id='', **_: service.record_decision(**a, session_id=session_id),
        'discovery_conversion_recover': conversion_recover,
        'discovery_collect': lambda a, session_id='', **_: service.collect(**a, session_id=session_id),
        'discovery_context': lambda a, session_id='', **_: service.freeze(**a, session_id=session_id),
        'discovery_match': lambda a, session_id='', **_: service.match(**a, session_id=session_id),
    })
    def wrap(name, handler):
        def call(args, session_id='', task_id='', **kwargs):
            try:
                if any(k in args for k in ('session_id', 'task_id', 'owner_session', 'parent_session_id', 'child_session_id')):
                    raise UserError('caller identity is host supplied, not model arguments')
                if not session_id: raise UserError('actual caller session unavailable')
                if name in make_tool_handlers(service.runner):
                    return handler(args, session_id=session_id, task_id=task_id, **kwargs)
                if service.runner._child_for(session_id, task_id):
                    raise UserError('research child cannot use parent mutation/integration tools')
                return json.dumps({'ok': True, 'result': handler(args, session_id=session_id, task_id=task_id, **kwargs)}, default=str)
            except tf.ConcurrentEditError as exc:
                # Same stable code the dashboard uses; the parent re-reads with discovery_match and retries.
                return json.dumps({'ok': False, 'error': {'code': 'stale_revision', 'message': str(exc)[:1000] + '. The task changed; re-read it with discovery_match and decide again with the current revision.'}})
            except FeatureUnavailable as exc:
                return json.dumps({'ok': False, 'needs': 'not_available', 'message': str(exc), 'error': str(exc)})
            except (UserError, ValueError, KeyError, TypeError, OSError) as exc:
                return json.dumps({'ok': False, 'error': str(exc)[:1000]})
        return call
    for name, schema in SCHEMAS.items():
        handler = handlers[name]
        ctx.register_tool(name=name, toolset='alchemy-task-discovery-child' if name in {'discovery_research_fetch', 'discovery_research_submit'} else 'alchemy-task-discovery',
                          schema=schema, handler=wrap(name, handler), description=schema['description'], emoji='🜍')
    for name, hook in make_hooks(service.runner).items():
        ctx.register_hook(name, hook)
