"""Profile-local discovery ledger and immutable full research resources.

No host/runtime imports, model calls, task mutations or delivery side effects.
The coordinator owns caller authentication, lifecycle observation and semantics.
"""
from __future__ import annotations
import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator
from .discovery_caps import (CAPS as PROPOSAL_CAPS, SAFETY_BOUND, also_mentioned_line, classify_source_item,
    is_noop, title_of, trim_workstreams)
from .discovery_identity import (UserError, _component, canonical_source_id, candidate_id, freeze_actions,
    is_message_refinement, source_identity_covers)
from .discovery_research import (MAX_CANDIDATES, MAX_INDEX_BYTES, MAX_SOURCE_IDS,
    MAX_BUNDLE_BYTES, MAX_TITLE_CHARS, MAX_REASON_CHARS, _str, _privacy_walk,
    child_schema, extract_json, validate_bundle, validate_shape)
def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()

def atomic_write(path: Path, content: bytes, mode: int = 0o600, *, directory_mode: int | None = None) -> None:
    directory_mode = directory_mode if directory_mode is not None else (0o700 if mode == 0o600 else 0o755)
    path.parent.mkdir(parents=True, exist_ok=True, mode=directory_mode)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path); os.chmod(path, mode)
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)

def atomic_json(path: Path, value: Any) -> None:
    atomic_write(path, _json_bytes(value), 0o600, directory_mode=0o700)

def read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text()) if path.exists() else default

def file_fingerprint(path: Path) -> dict[str, Any]:
    data = path.read_bytes(); st = path.stat()
    return {"sha256": hashlib.sha256(data).hexdigest(), "mtime_ns": st.st_mtime_ns}


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


TERMINAL_BACKLOG = frozenset({'accepted', 'excluded', 'resolved'})
PENDING_BACKLOG = frozenset({'queued', 'deferred', 'selected'})
# Fields that describe the envelope, not the source content.
_ENVELOPE_FIELDS = frozenset({'source_revision', 'source_key', 'agent_source_revision'})


_EPOCH_MIN, _EPOCH_MAX = -62135596800.0, 253402300799.0  # years 1 to 9999


def _epoch_number(value: float) -> float | None:
    """Epoch seconds from a provider number: milliseconds (Gmail internalDate) when above 1e11; odd values are None."""
    if not math.isfinite(value):
        return None
    if abs(value) > 1e11:
        value /= 1000
    return value if _EPOCH_MIN <= value <= _EPOCH_MAX else None


def _message_epoch(value: Any) -> float | None:
    """Provider message time as epoch seconds: ISO 8601 or a numeric timestamp string."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _epoch_number(float(value))
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return _epoch_number(float(text))
    except ValueError:
        pass
    try:
        parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def content_version(item: Any) -> dict[str, Any]:
    """The item's own version: sorted provider message ids plus the latest message time.

    A message without an id is named by a hash of its author, time and text. An item
    without messages is versioned by its content minus envelope fields, so a changed
    agent-supplied revision alone never makes a new version.
    """
    item = item if isinstance(item, dict) else {}
    messages = [m for m in item.get('messages') or [] if isinstance(m, dict)] if isinstance(item.get('messages'), list) else []
    stamped, latest = [], None
    for message in messages:
        mid = message.get('id')
        when = message.get('time', message.get('ts'))
        if mid is None or str(mid) == '':
            mid = 'h:' + _hash(_json_bytes([message.get('author'), when, message.get('text')]))[:24]
        epoch = _message_epoch(when)
        stamped.append([str(mid), epoch])
        if epoch is not None and (latest is None or epoch > latest):
            latest = epoch
    latest_text = dt.datetime.fromtimestamp(latest, dt.timezone.utc).isoformat() if latest is not None else None
    ids = sorted({x[0] for x in stamped})
    if stamped:
        revision = 'content:' + _hash(_json_bytes([ids, latest_text]))
    else:
        revision = 'content:' + _hash(_json_bytes({k: v for k, v in item.items() if k not in _ENVELOPE_FIELDS}))
    return {'revision': revision, 'message_ids': ids, 'latest': latest_text, 'messages': stamped}


def _entry_revisions(entry: dict[str, Any]) -> list[str]:
    return list(entry.get('revisions') or [entry.get('source_revision')])


def _version_time(entry: dict[str, Any]) -> float | None:
    if 'latest_message' in entry or 'latest' in entry:
        return _message_epoch(entry.get('latest_message', entry.get('latest')))
    return _message_epoch(content_version(entry.get('candidate')).get('latest'))


def _has_newer_messages(version: dict[str, Any], researched: list[dict[str, Any]]) -> bool:
    """True when the version has a message id the researched versions lack that is newer
    than their latest message. Without message ids any changed content counts as new."""
    if not version['messages']:
        return True
    known, baseline = set(), None
    for entry in researched:
        ids = entry.get('message_ids')
        known |= set(ids if isinstance(ids, list) else content_version(entry.get('candidate'))['message_ids'])
        when = _version_time(entry)
        if when is not None and (baseline is None or when > baseline):
            baseline = when
    fresh = [(mid, when) for mid, when in version['messages'] if mid not in known]
    if baseline is None:
        return bool(fresh)
    return any(when is None or when > baseline for _, when in fresh)


def _name(value: str) -> str:
    value = _component(value, 'state key')
    if value in {'.', '..'}:
        raise UserError('unsafe state key')
    return value


FENCED = {'launch_unknown', 'execution_unknown', 'admission_timeout', 'execution_timeout', 'cancelled', 'safety_hold'}
TERMINAL = {'SUCCEEDED', 'FAILED', 'CANCELLED', 'INTERRUPTED'}
RETRY_STATES = {'rejected_retryable'}
MAX_CORRECTIONS = 2
ACTION_FIELDS = ('action_key', 'action_anchor', 'action_relation')


class DiscoveryStore:
    """One profile's durable discovery truth. Pass its explicit data directory.

    All RMW operations take short cross-process locks. Never hold these locks
    around a model, network or lifecycle call. Resource contents and accepted
    commit intents are immutable; mutable workflow state lives in ledger.json.
    """

    def __init__(self, state_root: Path):
        self.state_root = Path(state_root)
        for name in ('', 'runs', 'locks', 'sources', 'budgets', 'reviews', 'tombstones', 'hooks', 'hooks/children', 'blobs'):
            path = self.state_root / name
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(path, 0o700)
        self._ensure_hook_index()

    # Hook index: every tool and model call consults it, so lookups must not
    # scan or parse run ledgers. Child keys map to the runs that recorded
    # them; open runs map to their owner sessions. Both are derived data.
    @staticmethod
    def _child_key(key: str) -> tuple[str, str]:
        digest = _hash(key.encode())
        return digest[:2], digest[:40]

    def _index_child(self, run_id: str, *keys: str) -> None:
        """Map child keys to this run. 256 small bucket files keep each lookup tiny."""
        wanted: dict[str, list[str]] = {}
        for key in keys:
            if key.split(':', 1)[1]:
                bucket, digest = self._child_key(key)
                wanted.setdefault(bucket, []).append(digest)
        for bucket, digests in wanted.items():
            path = self.state_root / 'hooks' / 'children' / (bucket + '.json')
            if all(run_id in read_json(path, {}).get(d, []) for d in digests):
                continue
            with self._lock('hook-index:children:' + bucket):
                index = read_json(path, {})
                for digest in digests:
                    if run_id not in index.setdefault(digest, []):
                        index[digest].append(run_id)
                atomic_json(path, index)

    def child_runs(self, session_id: str = '', subagent_id: str = '') -> list[str]:
        """Runs that recorded this child session or subagent ID (index lookup only)."""
        found: list[str] = []
        for key in ('session:' + (session_id or ''), 'subagent:' + (subagent_id or '')):
            if key.split(':', 1)[1]:
                bucket, digest = self._child_key(key)
                runs = read_json(self.state_root / 'hooks' / 'children' / (bucket + '.json'), {}).get(digest, [])
                found += [r for r in runs if r not in found]
        return found

    def _open_index_path(self) -> Path:
        return self.state_root / 'hooks' / 'open-runs.json'

    def _index_open(self, run_id: str, ledger: dict[str, Any], parent: str | None = None) -> None:
        path = self._open_index_path()
        entry = read_json(path, {}).get(run_id)
        want = None
        if ledger['status'] == 'open':
            want = {**(entry or {}), 'origin': ledger['origin'].get('session_id')}
            if parent is not None:
                want['parent'] = parent
        if want == entry:
            return
        with self._lock('hook-index:open'):
            index = read_json(path, {})
            if want is None:
                index.pop(run_id, None)
            else:
                index[run_id] = {**index.get(run_id, {}), **want}
            atomic_json(path, index)

    def set_open_parent(self, run_id: str, session_id: str) -> None:
        self._index_open(run_id, self._load(run_id), parent=session_id)

    def open_runs_for(self, session_id: str) -> list[str]:
        """Open runs whose current owner is this session (index lookup only)."""
        return [run for run, entry in read_json(self._open_index_path(), {}).items()
                if (entry.get('parent') or entry.get('origin')) == session_id]

    def _ensure_hook_index(self) -> None:
        ready = self.state_root / 'hooks' / 'ready'
        if ready.exists():
            return
        # One-time build for state written before the index existed.
        with self._lock('hook-index:build'):
            if ready.exists():
                return
            buckets: dict[str, dict[str, list[str]]] = {}
            opened = read_json(self._open_index_path(), {})
            for path in sorted((self.state_root / 'runs').glob('*/ledger.json')):
                ledger = read_json(path)
                run_id = path.parent.name
                keys = []
                for attempt in ledger.get('attempts', {}).values():
                    keys += ['session:' + (attempt.get('child_session') or ''),
                             'subagent:' + ((attempt.get('handle') or {}).get('subagent_id') or '')]
                for event in ledger.get('start_events', {}).values():
                    keys += ['session:' + event['child_session'], 'subagent:' + event['subagent_id']]
                for key in keys:
                    if key.split(':', 1)[1]:
                        bucket, digest = self._child_key(key)
                        runs = buckets.setdefault(bucket, {}).setdefault(digest, [])
                        if run_id not in runs:
                            runs.append(run_id)
                if ledger['status'] == 'open':
                    parent = read_json(path.parent / 'supervisor.json', {}).get('parent_session')
                    opened[run_id] = {'origin': ledger['origin'].get('session_id'), **({'parent': parent} if parent else {})}
            for bucket, entries in buckets.items():
                path = self.state_root / 'hooks' / 'children' / (bucket + '.json')
                with self._lock('hook-index:children:' + bucket):
                    index = read_json(path, {})
                    for digest, runs in entries.items():
                        index[digest] = [*index.get(digest, []), *[r for r in runs if r not in index.get(digest, [])]]
                    atomic_json(path, index)
            with self._lock('hook-index:open'):
                atomic_json(self._open_index_path(), {**read_json(self._open_index_path(), {}), **opened})
            atomic_write(ready, b'1\n')

    @contextlib.contextmanager
    def _lock(self, name: str) -> Iterator[None]:
        path = self.state_root / 'locks' / (_hash(name.encode()) + '.lock')
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _run_lock_name(self, run_id: str) -> str:
        return 'run:' + _name(run_id)

    @contextlib.contextmanager
    def candidate_lock(self, run_id: str, cid: str) -> Iterator[None]:
        with self._lock('candidate:' + _name(run_id) + ':' + _name(cid)):
            yield

    def run_dir(self, run_id: str) -> Path:
        return self.state_root / 'runs' / _name(run_id)

    def _load(self, run_id: str, *, open_only: bool = False) -> dict[str, Any]:
        value = read_json(self.run_dir(run_id) / 'ledger.json')
        if value is None:
            value = read_json(self.state_root / 'tombstones' / (_name(run_id) + '.json'))
        if value is None:
            raise UserError('unknown run')
        if open_only and value['status'] == 'finalized':
            raise UserError('run is finalized; review is immutable')
        return value

    def _save(self, run_id: str, ledger: dict[str, Any]) -> None:
        if (self.state_root / 'tombstones' / (_name(run_id) + '.json')).exists():
            raise UserError('pruned run cannot be recreated by a late transition')
        ledger['revision'] += 1
        atomic_json(self.run_dir(run_id) / 'ledger.json', ledger)
        self._index_open(run_id, ledger)

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._load(run_id)

    def init_run(self, run_id: str | None = None, *, stream: str = 'default', business_date: str = '', config: dict[str, Any] | None = None, schema_revision: str | None = None, origin: dict[str, Any] | None = None, lineage: dict[str, Any] | None = None) -> str:
        run_id = _name(run_id or uuid.uuid4().hex)
        _name(stream)
        config = copy.deepcopy(config or {})
        if 'pilot_limit' in config and (config.get('mode') not in {'shadow', 'research_only'} or type(config['pilot_limit']) is not int or not 0 <= config['pilot_limit'] <= 200):
            raise UserError('pilot_limit requires shadow/research_only mode and integer 0..200')
        with self._lock(self._run_lock_name(run_id)):
            path = self.run_dir(run_id)
            if (self.state_root / 'tombstones' / (run_id + '.json')).exists():
                raise UserError('run was pruned; its tombstone is immutable')
            if (path / 'ledger.json').exists():
                old = self._load(run_id)
                if old['stream'] != stream or old['config'] != config or old['business_date'] != business_date:
                    raise UserError('run frozen configuration conflict')
                return run_id
            for directory in (path, path / 'spool', path / 'research', path / 'commits', path / 'uploads'):
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(directory, 0o700)
            ledger = {'schema_version': 2, 'run_id': run_id, 'stream': stream, 'business_date': business_date, 'config': config, 'config_revision': _hash(_json_bytes(config)), 'schema_revision': schema_revision or _hash(_json_bytes(child_schema())), 'origin': copy.deepcopy(origin or {}), 'lineage': copy.deepcopy(lineage or {}), 'created': now(), 'status': 'open', 'revision': 1, 'index_revision': None, 'candidates': [], 'cohorts': [], 'attempts': {}, 'resources': {}, 'page_receipts': {}, 'start_events': {}, 'errors': [], 'action_registry': {}}
            atomic_json(path / 'ledger.json', ledger)
            self._index_open(run_id, ledger)
        return run_id

    def add_candidates(self, run_id: str, supplied_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Daily Store.add_candidates normalization, without a whole-run 200 cap.
        if not isinstance(supplied_items, list) or any(not isinstance(x, dict) for x in supplied_items):
            raise UserError('candidates input must be a list of objects')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            if ledger['index_revision']:
                raise UserError('candidate index is frozen')
            items = ledger['candidates']
            seen = {x['candidate_id'] for x in items}
            pending = []
            for supplied in supplied_items:
                unknown = set(supplied) - {'title', 'source_ids', 'prefilter_disposition', 'prefilter_reason', 'summary', 'due', 'priority', 'source_revision', 'source_key'}
                if unknown:
                    raise UserError(f'unknown candidate keys: {sorted(unknown)}')
                raw_sources = supplied.get('source_ids', [])
                if not isinstance(raw_sources, list) or len(raw_sources) > MAX_SOURCE_IDS:
                    raise UserError('source ID count exceeds shared limit')
                sources = sorted(set(canonical_source_id(x) for x in raw_sources))
                cid = candidate_id(sources)
                if cid in seen:
                    continue
                prefilter = supplied.get('prefilter_disposition', 'research')
                if prefilter not in {'research', 'excluded'}:
                    raise UserError('invalid prefilter disposition')
                title = _str(supplied.get('title') or 'Follow-up', 'title', allow_empty=False, limit=MAX_TITLE_CHARS)
                reason = _str(supplied.get('prefilter_reason', ''), 'prefilter_reason', limit=MAX_REASON_CHARS)
                item = {'candidate_id': cid, 'run_id': run_id, 'occurrence_id': f'{run_id}:{cid}', 'input_index': len(items) + len(pending), 'title': title, 'source_ids': sources, 'prefilter_disposition': prefilter, 'prefilter_reason': reason, 'state': 'proposed', 'created': now(), 'updated': now()}
                for key in ('summary', 'due', 'priority', 'source_revision', 'source_key'):
                    if key in supplied:
                        item[key] = _str(supplied[key], key)
                _privacy_walk(item)
                pending.append(item)
                seen.add(cid)
            ledger['candidates'] = [*items, *pending]
            self._save(run_id, ledger)
            return ledger['candidates']

    def candidate_index(self, run_id: str, cohort: int | None = None) -> list[dict[str, Any]]:
        ledger = self._load(run_id)
        items = [x for x in ledger['candidates'] if not x.get('parent_candidate_id')]
        if cohort is not None:
            ids = set(ledger['cohorts'][cohort]['candidate_ids'])
            items = [x for x in items if x['candidate_id'] in ids]
        return [{key: item[key] for key in ('candidate_id', 'title', 'source_ids', 'prefilter_disposition')} for item in items]

    def get_candidate(self, run_id: str, cid: str) -> dict[str, Any]:
        return self._candidate(self._load(run_id), cid)

    @staticmethod
    def _candidate(ledger: dict[str, Any], cid: str) -> dict[str, Any]:
        found = [x for x in ledger['candidates'] if x['candidate_id'] == cid]
        if len(found) != 1:
            raise UserError('unknown or ambiguous candidate occurrence')
        return found[0]

    def _put_resource_locked(self, run_id: str, ledger: dict[str, Any], name: str, content: Any) -> dict[str, Any]:
        name = _name(name)
        data = content.encode('utf-8') if isinstance(content, str) else _json_bytes(content)
        digest = _hash(data)
        old = ledger['resources'].get(name)
        if old and old['sha256'] != digest:
            raise UserError('immutable resource revision conflict')
        info = {'name': name, 'sha256': digest, 'total_bytes': len(data), 'entry_count': len(content) if isinstance(content, (list, dict)) else None}
        self._store_blob(run_id, digest, data)
        ledger['resources'][name] = info
        return info

    # Content store: each distinct resource is kept once under blobs/<aa>/<sha256>
    # and shared by every run whose ledger names that hash. Runs written before
    # the store existed keep their copies under runs/<id>/resources/ until
    # migrate_resources() moves them; reads fall back there.
    def blob_path(self, digest: str) -> Path:
        digest = _name(digest)
        if not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise UserError('invalid resource hash')
        return self.state_root / 'blobs' / digest[:2] / digest

    def resource_path(self, run_id: str, digest: str) -> Path:
        """Where this run's resource with this hash lives: shared store, else legacy per-run copy."""
        shared = self.blob_path(digest)
        if shared.exists():
            return shared
        return self.run_dir(run_id) / 'resources' / _name(digest)

    def read_resource_bytes(self, run_id: str, digest: str) -> bytes:
        return self.resource_path(run_id, digest).read_bytes()

    def read_resource_text(self, run_id: str, digest: str) -> str:
        return self.read_resource_bytes(run_id, digest).decode('utf-8')

    def read_resource_json(self, run_id: str, digest: str) -> Any:
        return json.loads(self.read_resource_bytes(run_id, digest))

    def _store_blob(self, run_id: str, digest: str, data: bytes) -> None:
        path = self.blob_path(digest)
        legacy = self.run_dir(run_id) / 'resources' / digest
        if legacy.exists() and legacy.read_bytes() != data:
            raise UserError('resource hash conflict')
        if path.exists():
            if path.read_bytes() != data:
                raise UserError('resource hash conflict')
            # Fresh mtime: blob GC skips recent blobs, so a run that is about to
            # save a new reference never loses the blob to a concurrent prune.
            with contextlib.suppress(OSError):
                os.utime(path)
            if path.exists():
                return
            # A concurrent prune removed it between the check and the touch: write it again.
        # Identical concurrent writers race harmlessly: same bytes, atomic replace.
        atomic_write(path, data)

    _HASH_RE = re.compile(rb'(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])')
    BLOB_GRACE_SECONDS = 3600

    def _referenced_hashes(self) -> set[str]:
        """Every hash any remaining run can name: its ledger (resources, cohorts,
        attempts, receipts) and its spool receipts. Over-counting only retains."""
        found: set[str] = set()
        for path in (self.state_root / 'runs').glob('*/ledger.json'):
            found.update(x.decode() for x in self._HASH_RE.findall(path.read_bytes()))
            for receipt in (path.parent / 'spool').glob('*.receipt.json'):
                found.update(x.decode() for x in self._HASH_RE.findall(receipt.read_bytes()))
        return found

    def _gc_blobs_locked(self) -> dict[str, int]:
        """Delete shared blobs no remaining run references. Caller holds 'retention'."""
        referenced = self._referenced_hashes()
        cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - self.BLOB_GRACE_SECONDS
        removed = freed = 0
        for shard in sorted((self.state_root / 'blobs').glob('[0-9a-f][0-9a-f]')):
            for blob in shard.iterdir():
                if not re.fullmatch(r'[0-9a-f]{64}', blob.name) or blob.name in referenced:
                    continue
                st = blob.stat()
                if st.st_mtime >= cutoff:
                    continue
                blob.unlink()
                removed += 1; freed += st.st_size
            with contextlib.suppress(OSError):
                shard.rmdir()
        return {'blobs_removed': removed, 'blob_bytes_freed': freed}

    def migrate_resources(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Move legacy runs/<id>/resources/<sha256> copies into the shared store.

        Idempotent and resumable: every file is hash-checked against its name; a
        missing blob is created by hard link (copy when linking fails), an existing
        blob must match byte for byte. A run's legacy copies are removed only after
        every hash its ledger and receipts name resolves to a verified shared blob.
        Ledger bytes are never touched. Holds the retention lock and each run lock.
        """
        totals = {'dry_run': dry_run, 'runs_seen': 0, 'runs_migrated': 0, 'files': 0, 'bytes': 0,
                  'blobs_created': 0, 'blob_bytes_created': 0, 'already_shared': 0,
                  'legacy_files_removed': 0, 'legacy_bytes_removed': 0, 'problems': []}
        planned: set[str] = set()
        with self._lock('retention'):
            for run_path in sorted((self.state_root / 'runs').iterdir()):
                legacy = run_path / 'resources'
                if not run_path.is_dir() or not legacy.is_dir():
                    continue
                totals['runs_seen'] += 1
                with self._lock(self._run_lock_name(run_path.name)):
                    ok, verified = True, []
                    for file in sorted(legacy.iterdir()):
                        if not file.is_file() or not re.fullmatch(r'[0-9a-f]{64}', file.name):
                            if not (file.name.startswith('.') and file.name.endswith('.tmp')):
                                ok = False; totals['problems'].append({'run_id': run_path.name, 'file': file.name, 'problem': 'unexpected file'})
                            continue
                        data = file.read_bytes()
                        totals['files'] += 1; totals['bytes'] += len(data)
                        if _hash(data) != file.name:
                            ok = False; totals['problems'].append({'run_id': run_path.name, 'file': file.name, 'problem': 'content does not match its hash'})
                            continue
                        blob = self.blob_path(file.name)
                        if dry_run and file.name in planned:
                            totals['already_shared'] += 1
                        elif blob.exists():
                            if blob.read_bytes() != data:
                                ok = False; totals['problems'].append({'run_id': run_path.name, 'file': file.name, 'problem': 'shared blob differs'})
                                continue
                            totals['already_shared'] += 1
                        else:
                            totals['blobs_created'] += 1; totals['blob_bytes_created'] += len(data)
                            planned.add(file.name)
                            if not dry_run:
                                self._link_blob(file, blob, data)
                        verified.append((file, len(data)))
                    if not ok:
                        continue
                    shared = {f.name for f, _ in verified}
                    unresolved = sorted(h for h in self._run_resource_hashes(run_path)
                                        if not ((dry_run and h in shared) or self._blob_ok(h)))
                    if unresolved:
                        totals['problems'].append({'run_id': run_path.name, 'problem': 'references not resolvable through the shared store', 'hashes': unresolved[:10], 'count': len(unresolved)})
                        continue
                    for file, size in verified:
                        totals['legacy_files_removed'] += 1; totals['legacy_bytes_removed'] += size
                        if not dry_run:
                            file.unlink()
                    totals['runs_migrated'] += 1
                    if not dry_run:
                        with contextlib.suppress(OSError):
                            legacy.rmdir()
        return totals

    def _run_resource_hashes(self, run_path: Path) -> set[str]:
        ledger = read_json(run_path / 'ledger.json', {}) or {}
        found = {info['sha256'] for info in (ledger.get('resources') or {}).values() if isinstance(info, dict) and info.get('sha256')}
        for receipt in (run_path / 'spool').glob('*.receipt.json'):
            if (value := (read_json(receipt, {}) or {}).get('transport_sha256')):
                found.add(value)
        return found

    def _blob_ok(self, digest: str) -> bool:
        try:
            return _hash(self.blob_path(digest).read_bytes()) == digest
        except OSError:
            return False

    def _link_blob(self, source: Path, blob: Path, data: bytes) -> None:
        blob.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = blob.parent / f'.{blob.name}.{secrets.token_hex(4)}.tmp'
        try:
            os.link(source, temporary)
        except OSError:
            atomic_write(blob, data)
            return
        try:
            os.replace(temporary, blob)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
        dirfd = os.open(blob.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)

    def put_resource(self, run_id: str, name: str, content: Any) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            info = self._put_resource_locked(run_id, ledger, name, content)
            self._save(run_id, ledger)
            return info

    def resource_info(self, run_id: str, name: str) -> dict[str, Any]:
        try:
            return self._load(run_id)['resources'][_name(name)]
        except KeyError:
            raise UserError('unknown resource') from None

    def freeze_index(self, run_id: str, *, rubric: str) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            if ledger['index_revision']:
                return {'index_revision': ledger['index_revision'], 'cohorts': ledger['cohorts']}
            if 'pilot_limit' in ledger['config']:
                survivors = [c for c in ledger['candidates'] if c['prefilter_disposition'] == 'research']
                selected = [c['candidate_id'] for c in survivors[:ledger['config']['pilot_limit']]]
                skipped = [c['candidate_id'] for c in survivors[ledger['config']['pilot_limit']:]]
                for c in survivors: c['research_selection'] = 'selected' if c['candidate_id'] in selected else 'pilot_skipped'
                self._put_resource_locked(run_id, ledger, 'pilot-selection', {'mode': ledger['config']['mode'], 'limit': ledger['config']['pilot_limit'], 'selected': selected, 'pilot_skipped': skipped})
            index = [{key: x[key] for key in ('candidate_id', 'title', 'source_ids', 'prefilter_disposition')} for x in ledger['candidates']]
            chunks, current, oversized = [], [], []
            for item in index:
                if len(_json_bytes([item])) > MAX_INDEX_BYTES:
                    # One oversized candidate is withheld alone: it never enters the index,
                    # is dropped from the run, and the digest names it.
                    oversized.append(item['candidate_id'])
                    continue
                if current and (len(current) >= MAX_CANDIDATES or len(_json_bytes([*current, item])) > MAX_INDEX_BYTES):
                    chunks.append(current)
                    current = []
                current.append(item)
            if current:
                chunks.append(current)
            for number, chunk in enumerate(chunks):
                info = self._put_resource_locked(run_id, ledger, f'index-{number}', chunk)
                ledger['cohorts'].append({'number': number, 'candidate_ids': [x['candidate_id'] for x in chunk], **info})
            manifest = {'config_revision': ledger['config_revision'], 'candidates': index, 'cohorts': ledger['cohorts']}
            ledger['index_revision'] = self._put_resource_locked(run_id, ledger, 'manifest', manifest)['sha256']
            schema_info = self._put_resource_locked(run_id, ledger, 'schema', child_schema())
            if schema_info['sha256'] != ledger['schema_revision']:
                raise UserError('frozen schema revision mismatch')
            self._put_resource_locked(run_id, ledger, 'rubric', rubric)
            self._publish_outcomes_locked(run_id, ledger)
            for cid in oversized:
                next(x for x in ledger['candidates'] if x['candidate_id'] == cid).update(research_selection='pilot_skipped')
            if oversized:
                self._put_resource_locked(run_id, ledger, 'index-withheld', [{'candidate_id': cid, 'reason': 'its index entry was too large to research'} for cid in oversized])
            for item in ledger['candidates']:
                self._put_resource_locked(run_id, ledger, 'assignment-' + item['candidate_id'], {**item, 'config': ledger['config'], 'config_revision': ledger['config_revision'], 'index_revision': ledger['index_revision'], 'schema_revision': ledger['schema_revision']})
            self._save(run_id, ledger)
            return {'index_revision': ledger['index_revision'], 'cohorts': ledger['cohorts']}

    def _publish_outcomes_locked(self, run_id: str, ledger: dict[str, Any]) -> dict[str, Any]:
        outcomes = [{'workstream_id': x['candidate_id'], 'parent_candidate_id': x['parent_candidate_id'], 'action_id': x.get('action_id'), 'source_ids': x['source_ids'], 'disposition': x['research_disposition']} for x in ledger['candidates'] if x.get('parent_candidate_id')]
        digest = _hash(_json_bytes(outcomes))
        info = self._put_resource_locked(run_id, ledger, 'outcomes-' + digest[:24], outcomes)
        ledger['outcome_resource'] = info
        return info

    def fetch_resource(self, run_id: str, name: str, *, revision: str, reader: str, cursor: str | None = None, limit: int = 8192) -> dict[str, Any]:
        if type(limit) is not int or not 4 <= limit <= 16384:
            raise UserError('resource byte limit must be 4..16384')
        _name(reader)
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            info = ledger['resources'].get(_name(name))
            if not info or info['sha256'] != revision:
                raise UserError('stale or unknown resource revision')
            if reader in ledger['attempts']:
                self._live_attempt(ledger, reader)
            offset = 0
            if cursor:
                try:
                    bound, raw_offset = cursor.split(':')
                    offset = int(raw_offset)
                except (ValueError, TypeError):
                    raise UserError('invalid resource cursor') from None
                if bound != _hash(f'{name}:{revision}:{reader}'.encode())[:24]:
                    raise UserError('cursor binding conflict')
            data = self.read_resource_bytes(run_id, revision)
            if _hash(data) != revision or offset < 0 or offset > len(data):
                raise UserError('resource content or offset conflict')
            end = min(offset + limit, len(data))
            while end < len(data) and data[end] & 0xC0 == 0x80:
                end -= 1
            try:
                content = data[offset:end].decode('utf-8')
            except UnicodeDecodeError:
                raise UserError('cursor is not a UTF-8 boundary') from None
            receipts = ledger['page_receipts'].setdefault(reader, {}).setdefault(name, {'revision': revision, 'ranges': []})
            if receipts['revision'] != revision:
                raise UserError('reader revision conflict')
            pair = [offset, end]
            if pair not in receipts['ranges']:
                receipts['ranges'].append(pair)
            self._save(run_id, ledger)
            more = end < len(data)
            next_cursor = _hash(f'{name}:{revision}:{reader}'.encode())[:24] + ':' + str(end) if more else None
            return {**info, 'content': content, 'offset': offset, 'end': end, 'page_sha256': _hash(data[offset:end]), 'next_cursor': next_cursor, 'has_more': more}

    @staticmethod
    def _has_pages(ledger: dict[str, Any], reader: str, name: str) -> bool:
        resource = ledger['resources'].get(name)
        receipt = ledger['page_receipts'].get(reader, {}).get(name)
        if not resource or not receipt or resource['sha256'] != receipt['revision']:
            return False
        boundary = 0
        for start, end in sorted(receipt['ranges']):
            if start > boundary:
                return False
            boundary = max(boundary, end)
        return boundary == resource['total_bytes']

    def _assert_no_accept_intent(self, run_id: str, cid: str) -> None:
        if (self.run_dir(run_id) / 'commits' / (_name(cid) + '.intent.json')).exists():
            raise UserError('accepted bundle intent must settle before another transition')

    def reserve_attempt(self, run_id: str, cid: str, *, owner_session: str, daily_limit: int = 50) -> dict[str, Any]:
        if type(daily_limit) is not int or daily_limit < 0:
            raise UserError('daily limit must be non-negative')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            item = self._candidate(ledger, cid)
            self._assert_no_accept_intent(run_id, cid)
            if not ledger['index_revision'] or item.get('parent_candidate_id') or item.get('research_selection') == 'pilot_skipped' or item['prefilter_disposition'] != 'research' or item.get('decomposition_state') == 'complete':
                raise UserError('candidate is not eligible for a fresh attempt')
            previous = [a for a in ledger['attempts'].values() if a['candidate_id'] == cid]
            if len(previous) >= 2 or previous and previous[-1]['state'] not in RETRY_STATES:
                raise UserError('attempt budget exhausted, active, held or unknown')
            budget_key = f"{ledger['stream']}:{ledger['business_date']}"
            with self._lock('budget:' + budget_key):
                path = self.state_root / 'budgets' / (_hash(budget_key.encode()) + '.json')
                budget = read_json(path, {'charged': []})
                unit = f'{run_id}:{cid}'
                if unit not in budget['charged']:
                    if len(budget['charged']) >= daily_limit:
                        raise UserError('daily research budget deferred')
                    budget['charged'].append(unit)
                    atomic_json(path, budget)
            cohort = next(x for x in ledger['cohorts'] if cid in x['candidate_ids'])
            token = secrets.token_hex(24)
            attempt = {'token': token, 'correlation_id': uuid.uuid4().hex, 'run_id': run_id, 'candidate_id': cid, 'ordinal': len(previous) + 1, 'owner_session': _str(owner_session, 'owner session', allow_empty=False), 'config_revision': ledger['config_revision'], 'index_revision': ledger['index_revision'], 'schema_revision': ledger['schema_revision'], 'source_revision': item.get('source_revision'), 'rubric_revision': ledger['resources']['rubric']['sha256'], 'required_resources': ['manifest', cohort['name'], 'schema', 'rubric', 'assignment-' + cid], 'state': 'launch_intent', 'created': now(), 'fenced': False, 'handle': None, 'child_session': None, 'payload': None, 'terminal': None, 'assessment': None, 'evidence': {'execution': 'intent', 'shape': 'not_checked', 'helper': 'not_checked', 'semantic': 'not_reviewed', 'acceptance': 'not_committed'}}
            attempt['outcome_revision'] = ledger['outcome_resource']['sha256']
            attempt['required_resources'].append(ledger['outcome_resource']['name'])
            registry = ledger['action_registry'].get(cid)
            if registry:
                # The parent-issued values are mechanics the child must copy,
                # not hidden acceptance criteria it should reconstruct.
                name = 'action-registry-' + cid + '-' + _hash(_json_bytes(registry))[:16]
                self._put_resource_locked(run_id, ledger, name, registry)
                attempt['action_registry_resource'] = name
                attempt['required_resources'].append(name)
            templates = []
            for source in item['source_ids']:
                parts = source.split(':')
                if parts[0] == 'source':
                    typed: dict[str, str] = dict(zip(('source_key', 'account_key', 'object_kind', 'object_id'), parts[1:5]))
                    typed['type'] = 'source'
                    if len(parts) == 6:
                        typed['message_id'] = parts[5]
                    rule = ('Preserve this source type and scope. For decisive message evidence, set message_id to the actual ID read in the primary source. Never substitute Gmail or another provider, invent IDs, or use a thread-only identity for decomposed message actions.')
                    if len(parts) == 6 or parts[3] == 'message':
                        rule = 'This assignment already identifies an exact message. Copy its typed identity unchanged for that message; do not invent another message_id or substitute Gmail or another provider.'
                    templates.append({'assigned_source_id': source, 'typed_source': typed,
                                      'decisive_message_rule': rule})
            if templates:
                name = 'identity-templates-' + cid + '-' + _hash(_json_bytes(templates))[:16]
                self._put_resource_locked(run_id, ledger, name, templates)
                attempt['typed_source_templates_resource'] = name
                attempt['required_resources'].append(name)
            if previous and previous[-1].get('payload'):
                # Repair child: it fixes the named problem in the previous bundle, so
                # only that bundle (and, in the runner, the primary source body) must
                # be read in full. Everything else stays fetchable.
                old = previous[-1]
                attempt['repair_of'] = old['token']
                attempt['available_resources'] = list(attempt['required_resources'])
                attempt['required_resources'] = [old['payload']['resource']]
            ledger['attempts'][token] = attempt
            self._save(run_id, ledger)
            return attempt

    # Attempt states that are settled: no child can still read or submit for them.
    CORRECTABLE_STATES = frozenset({'rejected_retryable', 'exhausted'})

    @staticmethod
    def _same_thread(old_ids: list[str], new_ids: list[str]) -> bool:
        """New ids name the same thread: equal canonical ids or one-level message refinements of them."""
        covers = source_identity_covers
        return bool(new_ids) and all(any(covers(o, n) for o in old_ids) for n in new_ids) \
            and all(any(covers(o, n) for n in new_ids) for o in old_ids)

    def correct_source(self, run_id: str, cid: str, item: dict[str, Any], *, reason: str, corrected_by: str) -> dict[str, Any]:
        """Replace ONE frozen candidate's primary source body after freeze.

        Minimal, deliberate version: allowed only before any accepted bundle, once per
        candidate per run, and only when no attempt for it is in flight (none, or every
        attempt settled as rejected/exhausted). Earlier attempts move to the correction
        record for audit, so the candidate gets one fresh attempt with the usual budget.
        The old body stays on disk; the ledger records both hashes.
        """
        reason = _str(reason, 'reason', allow_empty=False, limit=MAX_REASON_CHARS)
        if not isinstance(item, dict):
            raise UserError('item must be one envelope item object')
        raw = item.get('source_ids')
        if not isinstance(raw, list) or not raw or len(raw) > MAX_SOURCE_IDS:
            raise UserError('item needs the source_ids of the same thread')
        new_ids = sorted(set(canonical_source_id(x) for x in raw))
        _privacy_walk(item)
        with self._lock(self._run_lock_name(run_id)):
            self._assert_no_accept_intent(run_id, cid)
            ledger = self._load(run_id, open_only=True)
            if not ledger['index_revision']:
                raise UserError('sources are not frozen yet; collect the item again with discovery_collect instead')
            if ledger.get('review'):
                raise UserError('run already reviewed; a frozen source can no longer be corrected')
            candidate = self._candidate(ledger, cid)
            if candidate.get('parent_candidate_id') or candidate['prefilter_disposition'] != 'research' or candidate.get('research_selection') == 'pilot_skipped':
                raise UserError('only a research candidate can have its source corrected')
            if candidate.get('decomposition_state') == 'complete' or self.accepted_bundle(run_id, cid):
                raise UserError('candidate already has an accepted bundle; its source can no longer be corrected')
            corrections = ledger.setdefault('source_corrections', [])
            if any(c['candidate_id'] == cid for c in corrections):
                raise UserError('this candidate was already corrected once in this run')
            if not self._same_thread(candidate['source_ids'], new_ids):
                raise UserError('item names a different thread than the frozen candidate')
            name = 'source-body-' + cid
            old = ledger['resources'].get(name)
            if not old:
                raise UserError('candidate has no frozen source body')
            previous = [a for a in ledger['attempts'].values() if a['candidate_id'] == cid]
            busy = [a for a in previous if a['state'] not in self.CORRECTABLE_STATES or (a['state'] == 'rejected_retryable' and not a.get('rejection'))]
            if busy:
                raise UserError('research for this candidate is in flight; wait for it to finish or reject it, then correct the source')
            # The new revision holds only the corrected item; the old body stays
            # on disk under an audit name and is never offered to new children.
            body = [{**copy.deepcopy(item), 'source_ids': new_ids, 'source_correction': {'reason': reason}}]
            data = _json_bytes(body)
            digest = _hash(data)
            self._store_blob(run_id, digest, data)
            number = len(corrections) + 1
            audit = 'superseded-source-body-' + cid + '-' + str(number)
            ledger['resources'][audit] = {**old, 'name': audit}
            ledger['resources'][name] = {'name': name, 'sha256': digest, 'total_bytes': len(data), 'entry_count': len(body)}
            # Readers that paged the old revision start over on the new one.
            for receipts in ledger['page_receipts'].values():
                if name in receipts:
                    receipts[audit] = receipts.pop(name)
            superseded = {}
            for a in previous:
                superseded[a['token']] = {**a, 'fenced': True, 'superseded_by_correction': number}
                del ledger['attempts'][a['token']]
            record = {'n': number, 'candidate_id': cid, 'reason': reason, 'at': now(), 'corrected_by': _str(corrected_by, 'caller', allow_empty=False),
                      'old_sha256': old['sha256'], 'new_sha256': digest, 'old_resource': audit,
                      'source_ids': new_ids, 'superseded_attempts': superseded}
            corrections.append(record)
            candidate['updated'] = now()
            self._save(run_id, ledger)
            return {'candidate_id': cid, 'resource': name, 'old_sha256': old['sha256'], 'new_sha256': digest,
                    'superseded_attempts': len(superseded), 'fresh_attempt': True}

    def get_attempt(self, run_id: str, token: str) -> dict[str, Any]:
        ledger = self._load(run_id)
        if token not in ledger['attempts']:
            raise UserError('unknown attempt')
        return ledger['attempts'][token]

    @staticmethod
    def _live_attempt(ledger: dict[str, Any], token: str, *, check_deadline: bool = True) -> dict[str, Any]:
        attempt = ledger['attempts'].get(token)
        if not attempt or attempt['fenced'] or attempt['state'] in FENCED:
            raise UserError('unknown or fenced attempt')
        deadline = attempt.get('deadline_utc')
        if check_deadline and deadline and dt.datetime.now(dt.timezone.utc) >= dt.datetime.fromisoformat(deadline):
            raise UserError('attempt deadline passed')
        return attempt

    @classmethod
    def _writable_attempt(cls, ledger: dict[str, Any], token: str) -> dict[str, Any]:
        # A revoked child capability can never read or write again; the parent
        # can still review and accept what that child already committed.
        attempt = cls._live_attempt(ledger, token)
        if attempt.get('capability_revoked'):
            raise UserError('attempt capability revoked')
        return attempt

    def record_start(self, run_id: str, *, parent_session: str, child_session: str, subagent_id: str, inflight: list[str] | None = None) -> None:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            event = {'parent_session': parent_session, 'child_session': child_session, 'subagent_id': subagent_id}
            if inflight is not None:
                # The discovery launches unresolved when this start arrived. The
                # event belongs to one of them or to an unrelated child; it is
                # never attached by position or title.
                event['inflight'] = list(inflight)
            old = ledger['start_events'].get(subagent_id)
            if old and old != event:
                raise UserError('contradictory start binding')
            ledger['start_events'][subagent_id] = event
            # Complete exact handle/start joins even when start arrives second.
            for attempt in ledger['attempts'].values():
                if attempt['handle'] and attempt['handle'].get('subagent_id') == subagent_id:
                    if attempt['owner_session'] != parent_session:
                        raise UserError('start parent binding conflict')
                    attempt['child_session'] = child_session
            self._index_child(run_id, 'session:' + child_session, 'subagent:' + subagent_id)
            self._save(run_id, ledger)

    def bind_attempt(self, run_id: str, token: str, handle: dict[str, Any], *, owner_session: str) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = self._live_attempt(ledger, token)
            if attempt['owner_session'] != owner_session or not isinstance(handle, dict) or not isinstance(handle.get('subagent_id'), str):
                raise UserError('handle owner binding conflict')
            if attempt['handle'] and attempt['handle'] != handle:
                raise UserError('immutable handle binding conflict')
            if any(x['token'] != token and x['handle'] and x['handle'].get('subagent_id') == handle['subagent_id'] for x in ledger['attempts'].values()):
                raise UserError('handle already bound to another attempt')
            attempt['handle'] = copy.deepcopy(handle)
            event = ledger['start_events'].get(handle['subagent_id'])
            if event:
                if event['parent_session'] != owner_session:
                    raise UserError('start event parent mismatch')
                attempt['child_session'] = event['child_session']
            if attempt['state'] == 'launch_intent':
                attempt['state'] = 'handle_bound'
            self._index_child(run_id, 'subagent:' + handle['subagent_id'], 'session:' + (attempt['child_session'] or ''))
            self._save(run_id, ledger)
            return attempt

    def authorize_attempt(self, run_id: str, token: str, *, child_session: str, subagent_id: str | None = None) -> dict[str, Any]:
        attempt = self._writable_attempt(self._load(run_id), token)
        if not attempt['handle'] or not attempt['child_session'] or child_session != attempt['child_session'] or subagent_id is not None and subagent_id != attempt['handle']['subagent_id']:
            raise UserError('caller identity is not exactly bound; quarantine required')
        return attempt

    def mark_running(self, run_id: str, token: str, *, started_at: str, deadline_utc: str) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = self._live_attempt(ledger, token, check_deadline=False)
            if not attempt['handle']:
                raise UserError('running requires handle')
            if attempt.get('started_at') and (attempt['started_at'] != started_at or attempt['deadline_utc'] != deadline_utc):
                raise UserError('execution start/deadline is immutable')
            if dt.datetime.fromisoformat(started_at).tzinfo is None or dt.datetime.fromisoformat(deadline_utc).tzinfo is None:
                raise UserError('execution dates require timezone')
            attempt.update(started_at=started_at, deadline_utc=deadline_utc)
            if attempt['state'] in {'launch_intent', 'handle_bound', 'RUNNING'} and not attempt['terminal'] and not attempt['payload'] and not attempt.get('rejection'):
                attempt['state'] = 'RUNNING'
            self._save(run_id, ledger)
            return attempt

    def fence_attempt(self, run_id: str, token: str, *, reason: str, cancellation: dict[str, Any] | None = None) -> dict[str, Any]:
        if reason not in FENCED:
            raise UserError('invalid fence reason')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            attempt = ledger['attempts'].get(token)
            if not attempt:
                raise UserError('unknown attempt')
            self._assert_no_accept_intent(run_id, attempt['candidate_id'])
            if attempt['state'] == 'accepted_bundle':
                raise UserError('accepted attempt cannot be fenced')
            attempt.update(fenced=True, state=reason, fence_reason=reason, cancellation=copy.deepcopy(cancellation), fenced_at=now())
            self._save(run_id, ledger)
            return attempt

    def withdraw_launch(self, run_id: str, token: str, *, reason: str) -> dict[str, Any]:
        """Remove an attempt whose launch was refused synchronously, so no child exists.

        Used when the configured research model cannot be used: the candidate keeps its daily unit and
        its attempt budget, and launches fresh once the hold is released. The withdrawal is kept for audit;
        a late submit with the withdrawn token is refused as an unknown attempt.
        """
        reason = _str(reason, 'withdrawal reason', allow_empty=False, limit=500)
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = ledger['attempts'].get(token)
            if not attempt or attempt['terminal'] or attempt['fenced'] or attempt['handle'] or attempt['state'] != 'launch_intent':
                raise UserError('only an unbound launch intent can be withdrawn')
            self._assert_no_accept_intent(run_id, attempt['candidate_id'])
            del ledger['attempts'][token]
            ledger.setdefault('withdrawn_launches', []).append({'token_sha256': _hash(token.encode()), 'candidate_id': attempt['candidate_id'], 'ordinal': attempt['ordinal'], 'reason': reason, 'at': now()})
            self._save(run_id, ledger)
            return attempt

    def recover_owner(self, run_id: str, *, owner_session: str, owner_restarted: bool = False, orphan_seconds: float | None = None) -> list[str]:
        """Adopt a run for a new or restarted owner; returns the fenced tokens.

        The lifecycle hides a handle from every session but the one that
        launched it, so an owner change loses sight of live children. A child
        that already committed a valid full payload to the plugin spool is
        finished as far as research is concerned: that payload stands in for
        the invisible lifecycle terminal and the child's capability is revoked.
        A bound child without one becomes an orphan that keeps its slot until
        its saved deadline (or launch time plus `orphan_seconds`), see
        settle_orphans. A launch without a handle stays fenced as unknown.
        """
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            fenced = []
            for attempt in ledger['attempts'].values():
                if attempt['terminal'] or attempt['fenced'] or attempt['state'] in {'accepted_bundle', 'rejected_retryable', 'exhausted'}:
                    continue
                if owner_restarted or attempt['owner_session'] != owner_session:
                    if self._committed_valid(attempt):
                        self._terminal_from_spool(attempt)
                        continue
                    if attempt['handle'] and not owner_restarted and orphan_seconds is not None:
                        if not attempt.get('deadline_utc'):
                            created = attempt['handle'].get('created_at')
                            start = created if isinstance(created, (int, float)) else dt.datetime.fromisoformat(attempt['created']).timestamp()
                            attempt['deadline_utc'] = dt.datetime.fromtimestamp(start + orphan_seconds, dt.timezone.utc).isoformat()
                        attempt.setdefault('owner_lost', {'from_session': attempt['owner_session'], 'at': now()})
                        continue
                    attempt.update(state='execution_unknown' if attempt['handle'] else 'launch_unknown', fenced=True, fenced_at=now())
                    fenced.append(attempt['token'])
            self._save(run_id, ledger)
            return fenced

    @staticmethod
    def _committed_valid(attempt: dict[str, Any]) -> bool:
        payload = attempt.get('payload')
        return bool(payload and payload.get('parsed') and not attempt.get('validation_error') and attempt.get('child_session'))

    @staticmethod
    def _terminal_from_spool(attempt: dict[str, Any]) -> None:
        # The committed spool is plugin-owned, immutable, bound to this token,
        # binding and child session, and was deadline-checked at submit. The
        # parent still fetches it fully and runs the checklist and helper.
        receipt = {'basis': 'committed_spool_after_owner_change', 'payload_sha256': attempt['payload']['payload_sha256']}
        attempt['terminal'] = {'state': 'SUCCEEDED', 'receipt': receipt, 'sha256': _hash(_json_bytes(receipt))}
        attempt['evidence']['execution'] = 'terminal_observed'
        attempt['state'] = 'terminal_observed'
        attempt['capability_revoked'] = True

    def settle_orphans(self, run_id: str, *, now_epoch: float, margin: float) -> dict[str, str]:
        """Resolve children whose owner changed: {token: recovered|rejected|timed_out|waiting}.

        A committed payload is recovered (or, if invalid, rejected for its one
        repair). Once the saved deadline plus `margin` passes with no payload
        the orphan is a timeout: its capability is revoked and it is closed as
        retryable, so the normal two-attempt rule allows one fresh child on the
        same budget unit.
        """
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            out = {}
            for attempt in ledger['attempts'].values():
                if not attempt.get('owner_lost') or attempt['terminal'] or attempt['fenced'] or attempt['state'] in {'accepted_bundle', 'rejected_retryable', 'exhausted'}:
                    continue
                token = attempt['token']
                retry_state = 'rejected_retryable' if attempt['ordinal'] < 2 else 'exhausted'
                if self._committed_valid(attempt):
                    self._terminal_from_spool(attempt)
                    out[token] = 'recovered'
                elif attempt.get('payload'):
                    self._terminal_from_spool(attempt)
                    attempt.update(state=retry_state, rejection={'reason': (attempt.get('validation_error') or 'malformed committed payload')[:500], 'retryable': True, 'semantic': False})
                    out[token] = 'rejected'
                elif now_epoch >= dt.datetime.fromisoformat(attempt['deadline_utc']).timestamp() + margin:
                    receipt = {'basis': 'orphan_deadline_passed', 'deadline_utc': attempt['deadline_utc']}
                    attempt.update(capability_revoked=True, fenced=True, fence_reason='execution_timeout', fenced_at=now(),
                                   terminal={'state': 'CANCELLED', 'receipt': receipt, 'sha256': _hash(_json_bytes(receipt))})
                    attempt['evidence']['execution'] = 'terminal_observed'
                    attempt.update(state=retry_state, rejection={'reason': 'execution_timeout', 'retryable': True, 'semantic': False})
                    out[token] = 'timed_out'
                else:
                    out[token] = 'waiting'
            if any(v != 'waiting' for v in out.values()):
                self._save(run_id, ledger)
            return out

    def observe_terminal(self, run_id: str, token: str, *, state: str, receipt: dict[str, Any]) -> dict[str, Any]:
        if state not in TERMINAL:
            raise UserError('not a terminal lifecycle state')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            attempt = ledger['attempts'].get(token)
            if not attempt:
                raise UserError('unknown attempt')
            terminal = {'state': state, 'receipt': copy.deepcopy(receipt), 'sha256': _hash(_json_bytes(receipt))}
            if attempt['terminal'] and attempt['terminal'] != terminal:
                raise UserError('terminal evidence conflict')
            attempt['terminal'] = terminal
            attempt['evidence']['execution'] = 'terminal_observed'
            if not attempt['fenced'] and attempt['state'] not in {'accepted_bundle', 'rejected_retryable', 'exhausted'}:
                attempt['state'] = 'terminal_observed'
            self._save(run_id, ledger)
            return attempt

    def reject_attempt(self, run_id: str, token: str, *, reason: str, retryable: bool, semantic: bool = False) -> dict[str, Any]:
        reason = _str(reason, 'rejection reason', allow_empty=False, limit=500)
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = ledger['attempts'].get(token)
            if not attempt or not attempt['terminal'] or attempt['state'] == 'accepted_bundle':
                raise UserError('rejection requires terminal unaccepted attempt')
            self._assert_no_accept_intent(run_id, attempt['candidate_id'])
            attempt.update(state='rejected_retryable' if retryable and attempt['ordinal'] < 2 else 'exhausted', rejection={'reason': reason, 'retryable': bool(retryable), 'semantic': semantic})
            if semantic:
                attempt['evidence']['semantic'] = 'rejected'
            self._save(run_id, ledger)
            return attempt

    def _spool_locked(self, run_id: str, ledger: dict[str, Any], token: str, payload: Any) -> dict[str, Any]:
        attempt = ledger['attempts'].get(token)
        if not attempt or type(payload) not in {dict, str}:
            raise UserError('unknown attempt or invalid payload type')
        transport = payload.encode('utf-8') if isinstance(payload, str) else _json_bytes(payload)
        if len(transport) > MAX_BUNDLE_BYTES:
            raise UserError('serialized research bundle exceeds shared limit')
        parse_error = None
        try:
            parsed = extract_json(payload)
        except UserError as exc:
            parsed = None
            parse_error = str(exc)[:500]
        data = transport if parsed is None else _json_bytes(parsed)
        if len(data) > MAX_BUNDLE_BYTES:
            raise UserError('serialized research bundle exceeds shared limit')
        repairs: list[str] = []
        if parsed is not None:
            parsed, repairs = self._mechanical_repairs(run_id, ledger, attempt, parsed)
            data = _json_bytes(parsed)
        digest = _hash(data)
        committed = read_json(self.run_dir(run_id) / 'spool' / (token + '.receipt.json'))
        if committed:
            saved = (self.run_dir(run_id) / 'spool' / (token + '.json')).read_bytes()
            original_transport = self.read_resource_bytes(run_id, committed['transport_sha256'])
            if committed.get('run_id') != run_id or committed.get('token') != token or committed.get('candidate_id') != attempt['candidate_id'] or _hash(saved) != committed['payload_sha256'] or len(saved) != committed['total_bytes'] or _hash(original_transport) != committed['transport_sha256']:
                raise UserError('committed spool bytes or binding conflict')
            if attempt['payload'] and attempt['payload'] != committed:
                raise UserError('committed receipt and ledger conflict')
            changed = committed['payload_sha256'] != digest or committed['transport_sha256'] != _hash(transport)
            if changed and attempt['payload'] and self.corrections_left(attempt):
                # Same-child correction of an invalid committed payload: archive, then commit anew.
                self._writable_attempt(ledger, token)
                if ledger['status'] == 'finalized':
                    raise UserError('run is finalized; new payloads are forbidden')
                self._archive_payload_locked(run_id, ledger, attempt, committed)
            elif changed:
                raise UserError('committed payload is immutable')
            else:
                return committed
        if attempt['payload']:
            if attempt['payload']['payload_sha256'] != digest or attempt['payload']['transport_sha256'] != _hash(transport):
                raise UserError('committed payload is immutable')
            return attempt['payload']
        self._writable_attempt(ledger, token)
        if ledger['status'] == 'finalized':
            raise UserError('run is finalized; new payloads are forbidden')
        if attempt['state'] in {'rejected_retryable', 'exhausted'} or attempt['terminal'] and attempt['terminal']['state'] != 'SUCCEEDED':
            raise UserError('closed attempt cannot submit new payload')
        if not attempt['child_session']:
            raise UserError('unbound callback must be quarantined')
        if any(not self._has_pages(ledger, token, name) for name in attempt['required_resources']):
            raise UserError('child must fetch all frozen resource pages')
        resource = 'payload-' + token
        self._put_resource_locked(run_id, ledger, resource, payload if parsed is None else parsed)
        self._put_resource_locked(run_id, ledger, 'transport-' + token, transport.decode('utf-8'))
        receipt = {'run_id': run_id, 'candidate_id': attempt['candidate_id'], 'token': token, 'payload_sha256': digest, 'transport_sha256': _hash(transport), 'parsed': parsed is not None, 'resource': resource, 'total_bytes': len(data)}
        atomic_write(self.run_dir(run_id) / 'spool' / (token + '.json'), data)
        attempt['payload'] = receipt
        attempt['auto_repairs'] = repairs
        attempt['state'] = 'submitted' if not attempt['terminal'] else 'terminal_observed'
        # Full invalid payload remains an audit resource, not accepted research.
        try:
            if parse_error:
                raise UserError(parse_error)
            validate_shape(parsed)
        except UserError as exc:
            attempt['validation_error'] = str(exc)[:500]
            attempt['evidence'].update(shape='rejected', helper='not_checked')
        else:
            attempt['evidence']['shape'] = 'valid'
            try:
                self._validate_for_attempt(ledger, attempt, parsed)
            except UserError as exc:
                attempt['validation_error'] = str(exc)[:500]
                attempt['evidence']['helper'] = 'rejected'
            else:
                attempt.pop('validation_error', None)
                attempt['evidence']['helper'] = 'valid'
        atomic_json(self.run_dir(run_id) / 'spool' / (token + '.receipt.json'), receipt)
        self._save(run_id, ledger)
        return receipt

    @staticmethod
    def corrections_left(attempt: dict[str, Any]) -> int:
        """Same-child corrections still allowed for an invalid committed payload, else 0."""
        if (not attempt.get('payload') or not attempt.get('validation_error') or attempt.get('fenced')
                or attempt.get('capability_revoked') or attempt.get('rejection')
                or attempt['state'] in {'accepted_bundle', 'rejected_retryable', 'exhausted'}
                or attempt.get('terminal') and attempt['terminal']['state'] != 'SUCCEEDED'):
            return 0
        return max(0, MAX_CORRECTIONS - len(attempt.get('corrections', [])))

    def _archive_payload_locked(self, run_id: str, ledger: dict[str, Any], attempt: dict[str, Any], committed: dict[str, Any]) -> None:
        """Keep the rejected spool, receipt and resources under archive names."""
        token = attempt['token']
        n = len(attempt.get('corrections', [])) + 1
        spool = self.run_dir(run_id) / 'spool'
        # Archive names never end in .receipt.json, so recover_spools ignores them.
        atomic_write(spool / f'{token}.rejected-{n}.json', (spool / (token + '.json')).read_bytes())
        atomic_json(spool / f'{token}.rejected-{n}.receipt-archive.json', committed)
        for name in (committed['resource'], 'transport-' + token):
            info = ledger['resources'].pop(name, None)
            if info:
                ledger['resources'][f'{name}-rejected-{n}'] = {**info, 'name': f'{name}-rejected-{n}'}
            for receipts in ledger['page_receipts'].values():
                if name in receipts:
                    receipts[f'{name}-rejected-{n}'] = receipts.pop(name)
        (spool / (token + '.receipt.json')).unlink()
        attempt.setdefault('corrections', []).append({'n': n, 'payload_sha256': committed['payload_sha256'], 'transport_sha256': committed['transport_sha256'],
                                                      'validation_error': attempt.get('validation_error'), 'auto_repairs': attempt.get('auto_repairs', []), 'at': now()})
        attempt['payload'] = None
        attempt.pop('validation_error', None)
        attempt.pop('upload', None)
        attempt['evidence'].update(shape='not_checked', helper='not_checked')

    def _source_body_text(self, run_id: str, ledger: dict[str, Any], cid: str) -> str:
        info = ledger['resources'].get('source-body-' + cid)
        if not info:
            return ''
        try:
            return self.read_resource_bytes(run_id, info['sha256']).decode('utf-8', 'replace')
        except OSError:
            return ''

    def _mechanical_repairs(self, run_id: str, ledger: dict[str, Any], attempt: dict[str, Any], parsed: Any) -> tuple[Any, list[str]]:
        """Fix purely mechanical child mistakes before digest and validation.

        Never invents facts: action fields go only when the parent froze no
        registry, and a thread-level exact id is refined only to a message id
        the child itself named that also appears in the frozen source body.
        """
        if not isinstance(parsed, dict) or not isinstance(parsed.get('workstreams'), list):
            return parsed, []
        out = copy.deepcopy(parsed)
        repairs: list[str] = []
        self._drop_filtered_only(run_id, ledger, attempt, out, repairs)
        self._cap_workstreams(run_id, ledger, attempt, out, repairs)
        streams = [w for w in out['workstreams'] if isinstance(w, dict)]
        locators = {}
        for i, w in enumerate(streams):
            anchor = w.get('action_anchor')
            loc = anchor.get('locator') if isinstance(anchor, dict) else None
            if isinstance(loc, str) and loc.startswith('message:'):
                locators[i] = loc.split(':', 1)[1]
        if len(streams) > 1:
            body = self._source_body_text(run_id, ledger, attempt['candidate_id'])
            plans = {}
            for i, w in enumerate(streams):
                plan = self._message_refinement(w, locators.get(i), body)
                if plan:
                    plans[i] = plan
            chosen = [canonical_source_id(p[1]) for p in plans.values()]
            for i, (index, refined, related_index) in plans.items():
                if chosen.count(canonical_source_id(refined)) != 1:
                    continue
                w = streams[i]
                w['exact_source_ids'][index] = refined
                if related_index is not None:
                    w['related_source_ids'].pop(related_index)
                repairs.append(f'workstream {i}: refined thread-level exact source to message-level {canonical_source_id(refined)}')
        auto = self._auto_anchor(ledger, attempt['candidate_id'], streams) if len(streams) > 1 else None
        if auto:
            repairs.append(auto)
        elif not ledger['action_registry'].get(attempt['candidate_id']):
            dropped = 0
            for w in streams:
                if any(k in w for k in ACTION_FIELDS):
                    dropped += 1
                    for k in ACTION_FIELDS:
                        w.pop(k, None)
            if dropped:
                repairs.append(f'dropped action_key/action_anchor/action_relation from {dropped} workstream(s): no frozen action registry')
        return out, repairs

    def _resource_json(self, run_id: str, ledger: dict[str, Any], name: str) -> Any:
        info = ledger['resources'].get(name)
        if not info:
            return None
        try:
            return self.read_resource_json(run_id, info['sha256'])
        except (OSError, ValueError):
            return None

    def source_item_type(self, run_id: str, ledger: dict[str, Any], cid: str) -> tuple[str, bool]:
        """(item type, is email) for a research candidate; see discovery_caps.classify_source_item."""
        versions = self._resource_json(run_id, ledger, 'source-body-' + cid)
        versions = versions if isinstance(versions, list) else []
        keys = {v.get('source_key') for v in versions if isinstance(v, dict) and v.get('source_key')}
        selection = self._resource_json(run_id, ledger, 'backlog-selection')
        keys |= {s.get('source_key') for s in selection or [] if isinstance(s, dict) and s.get('candidate_id') == cid and s.get('source_key')}
        configs = [c for c in (ledger.get('config') or {}).get('sources') or [] if isinstance(c, dict) and c.get('source_key') in keys]
        kind = 'transcript' if any(c.get('kind') == 'transcript' for c in configs) else (configs[0].get('kind') if configs else None)
        try:
            sources = self._candidate(ledger, cid).get('source_ids') or []
        except UserError:
            sources = []
        email = kind == 'mail' or any(str(x).startswith('gmail:') for x in sources)
        return classify_source_item(versions, kind), email

    def _drop_filtered_only(self, run_id: str, ledger: dict[str, Any], attempt: dict[str, Any], out: dict[str, Any], repairs: list[str]) -> None:
        """A workstream whose decisive messages are all ones the user's filters excluded is not proposed.

        Filtered messages are background only. Never rejects: the workstream becomes a
        no-op (kept in the record, never shown as a proposal) and the rest of the bundle stands.
        """
        from .discovery_filters import filtered_message_ids
        versions = self._resource_json(run_id, ledger, 'source-body-' + attempt['candidate_id'])
        filtered = filtered_message_ids(versions)
        if not filtered:
            return
        dropped = 0
        for w in out['workstreams']:
            if not isinstance(w, dict) or is_noop(w):
                continue
            decisive = []
            for x in w.get('exact_source_ids') or []:
                try:
                    cid = canonical_source_id(x)
                except (UserError, TypeError, ValueError):
                    continue
                if is_message_refinement(cid):
                    decisive.append(cid.rsplit(':', 1)[1])
            anchor = w.get('action_anchor')
            locator = anchor.get('locator') if isinstance(anchor, dict) else None
            if not decisive and isinstance(locator, str) and locator.startswith('message:'):
                decisive.append(locator.split(':', 1)[1])
            if decisive and all(m in filtered for m in decisive):
                w['disposition'] = 'exclude_resolved'
                dropped += 1
        if dropped:
            repairs.append(f'not proposed: {dropped} workstream(s) rest only on messages your filters exclude (background only)')

    def _cap_workstreams(self, run_id: str, ledger: dict[str, Any], attempt: dict[str, Any], out: dict[str, Any], repairs: list[str]) -> None:
        """Keep the top proposals for the source item's cap; list the rest by title. Never rejects."""
        out.pop('not_proposed', None)
        attempt.pop('not_proposed', None)
        streams = out['workstreams']
        dicts = [w for w in streams if isinstance(w, dict)]
        proposed = [w for w in dicts if not is_noop(w)]
        try:
            item_type, email = self.source_item_type(run_id, ledger, attempt['candidate_id'])
        except (UserError, KeyError, TypeError):
            item_type, email = 'single', False
        cap = PROPOSAL_CAPS[item_type]
        if len(proposed) <= cap and len(streams) <= SAFETY_BOUND:
            return
        kept, dropped = trim_workstreams(dicts, cap)
        out['workstreams'] = kept
        titles = [title_of(w) for w in dropped]
        if titles:
            attempt['not_proposed'] = {'item_type': item_type, 'email': email, 'titles': titles,
                                       'line': also_mentioned_line(item_type, titles, email=email)}
        repairs.append(f'kept {len([w for w in kept if not is_noop(w)])} of {len(proposed)} proposed workstream(s) '
                       f'(cap {cap} for a {item_type} item); listed {len(titles)} as also mentioned')

    def _auto_anchor(self, ledger: dict[str, Any], cid: str, streams: list[dict[str, Any]]) -> str | None:
        """Freeze one action anchor per workstream when separate actions share a decisive message.

        Several genuine actions in one email (or one chat message) cannot each cite their own
        message, so the plugin freezes an anchor per workstream from the bundle itself
        (locator ``section:<title slug>``, outcome = the workstream title) and records it in the
        action registry. Anchors the parent already froze are kept as they are. Never rejects:
        anything it cannot interpret is left for normal validation.
        """
        registry = [e for e in (ledger['action_registry'].get(cid) or []) if isinstance(e, dict)]
        try:
            canonical = [[canonical_source_id(x) for x in w.get('exact_source_ids')] for w in streams]
        except (UserError, TypeError, ValueError, AttributeError):
            return None
        if any(not ids for ids in canonical):
            return None
        overlap = any(source_identity_covers(a, b) or source_identity_covers(b, a)
                      for i in range(len(canonical)) for j in range(i + 1, len(canonical))
                      for a in canonical[i] for b in canonical[j])
        if not overlap and all(any(is_message_refinement(x) for x in ids) for ids in canonical):
            return None

        def norm(text: str) -> str:
            return ' '.join(text.casefold().split())

        def verified(w: dict[str, Any]) -> bool:
            a = w.get('action_anchor')
            return (isinstance(a, dict) and isinstance(w.get('action_key'), str) and w.get('action_relation') == 'independent'
                    and any(e.get('locator') == a.get('locator') and e.get('outcome') == a.get('outcome') for e in registry))

        kept = [w for w in streams if verified(w)]
        taken = {norm(w['action_anchor']['outcome']) for w in kept}
        keys = {w['action_key'] for w in kept}
        by_outcome = {norm(e['outcome']): e for e in registry if isinstance(e.get('outcome'), str)}
        locators = {e.get('locator') for e in registry}
        new, plan = [], []
        for i, w in enumerate(streams):
            if verified(w):
                continue
            title = ' '.join(str(w.get('title') or w.get('digest_next_action') or f'Action {i + 1}').split())[:480] or f'Action {i + 1}'
            outcome, n = title, 2
            while norm(outcome) in taken:
                outcome, n = f'{title} ({n})', n + 1
            taken.add(norm(outcome))
            entry = by_outcome.get(norm(outcome))
            if entry:
                anchor = {'locator': entry['locator'], 'outcome': entry['outcome']}
            else:
                slug = re.sub(r'[^a-z0-9]+', '-', title.casefold()).strip('-')[:80].strip('-') or f'action-{i + 1}'
                locator, n = 'section:' + slug, 2
                while locator in locators:
                    locator, n = f'section:{slug}-{n}', n + 1
                locators.add(locator)
                anchor = {'locator': locator, 'outcome': outcome}
                new.append(anchor)
            key, n = 'auto-' + anchor['locator'].split(':', 1)[1].replace('/', '-')[:200], 2
            while key in keys:
                key, n = f'{key}-{n}', n + 1
            keys.add(key)
            plan.append((w, key, anchor))
        if not plan:
            return None
        if new:
            item = self._candidate(ledger, cid)
            try:
                frozen = freeze_actions(cid, item['source_ids'], new, existing=registry)
            except UserError:
                return None
            fresh = {a['locator'] for a in new}
            for e in frozen:
                if e['locator'] in fresh:
                    e['provenance'] = 'auto from research bundle'
            ledger['action_registry'][cid] = frozen
        for w, key, anchor in plan:
            w['action_key'], w['action_anchor'], w['action_relation'] = key, dict(anchor), 'independent'
        return (f'auto-anchored {len(plan)} workstream(s) that share a decisive message: '
                f'froze {len(new)} action anchor(s) from the research bundle')

    @staticmethod
    def _message_refinement(w: dict[str, Any], locator: str | None, body: str) -> tuple[int, dict[str, Any], int | None] | None:
        exact = w.get('exact_source_ids')
        if not body or not isinstance(exact, list) or not all(isinstance(x, dict) for x in exact):
            return None
        try:
            canonical = [canonical_source_id(x) for x in exact]
        except UserError:
            return None
        if any(is_message_refinement(x) for x in canonical) or len(exact) != 1:
            return None
        field = {'slack': 'message_ts', 'gmail': 'message_id', 'source': 'message_id'}.get(exact[0].get('type'))
        if not field:
            return None
        options: dict[str, int | None] = {}
        if locator:
            options[locator] = None
        for j, rel in enumerate(w.get('related_source_ids') or []):
            try:
                rc = canonical_source_id(rel) if isinstance(rel, dict) else None
            except UserError:
                continue
            if rc and is_message_refinement(rc) and source_identity_covers(canonical[0], rc):
                options[rc.rsplit(':', 1)[1]] = j
        options = {m: j for m, j in options.items() if m and m in body}
        if len(options) != 1:
            return None
        message, related_index = next(iter(options.items()))
        refined = {**exact[0], field: message}
        try:
            if not source_identity_covers(canonical[0], canonical_source_id(refined)):
                return None
        except UserError:
            return None
        return 0, refined, related_index

    def spool_payload(self, run_id: str, token: str, payload: Any) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            return self._spool_locked(run_id, self._load(run_id), token, payload)

    def recover_spools(self, run_id: str) -> list[dict[str, Any]]:
        """Recover full committed callbacks, never infer terminal execution.

        Bytes without a committed receipt remain unaccepted audit orphans. A
        fenced callback can be recovered as evidence but cannot become accepted.
        """
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            recovered = []
            changed = False
            for path in sorted((self.run_dir(run_id) / 'spool').glob('*.receipt.json')):
                receipt = read_json(path)
                token = receipt['token']
                attempt = ledger['attempts'].get(token)
                if not attempt or receipt['run_id'] != run_id or receipt['candidate_id'] != attempt['candidate_id'] or not attempt['child_session'] or path.name != token + '.receipt.json':
                    raise UserError('spool receipt binding conflict')
                data = (self.run_dir(run_id) / 'spool' / (token + '.json')).read_bytes()
                transport = self.read_resource_bytes(run_id, receipt['transport_sha256'])
                if len(data) > MAX_BUNDLE_BYTES or len(transport) > MAX_BUNDLE_BYTES or _hash(data) != receipt['payload_sha256'] or _hash(transport) != receipt['transport_sha256'] or len(data) != receipt['total_bytes']:
                    raise UserError('committed spool bytes/hash mismatch')
                if attempt['payload']:
                    if attempt['payload'] != receipt:
                        raise UserError('spool receipt and ledger disagree')
                    recovered.append(receipt)
                    continue
                text = data.decode('utf-8')
                payload = extract_json(text) if receipt['parsed'] else text
                info = self._put_resource_locked(run_id, ledger, receipt['resource'], payload)
                if info['sha256'] != receipt['payload_sha256']:
                    raise UserError('reconstructed spool hash mismatch')
                self._put_resource_locked(run_id, ledger, 'transport-' + token, transport.decode('utf-8'))
                attempt['payload'] = receipt
                if not attempt['fenced']:
                    attempt['state'] = 'terminal_observed' if attempt['terminal'] else 'submitted'
                try:
                    if not receipt['parsed']:
                        raise UserError('malformed committed JSON text')
                    validate_shape(payload)
                except UserError as exc:
                    attempt['validation_error'] = str(exc)[:500]
                    attempt['evidence'].update(shape='rejected', helper='not_checked')
                else:
                    attempt['evidence']['shape'] = 'valid'
                    try:
                        self._validate_for_attempt(ledger, attempt, payload)
                    except UserError as exc:
                        attempt['validation_error'] = str(exc)[:500]
                        attempt['evidence']['helper'] = 'rejected'
                    else:
                        attempt['evidence']['helper'] = 'valid'
                recovered.append(receipt)
                changed = True
            if changed:
                self._save(run_id, ledger)
            return recovered

    @staticmethod
    def _validate_for_attempt(ledger: dict[str, Any], attempt: dict[str, Any], payload: Any) -> list[tuple[str, dict[str, Any], list[str]]]:
        cid = attempt['candidate_id']
        item = DiscoveryStore._candidate(ledger, cid)
        selected = {parent for cohort in ledger['cohorts'] for parent in cohort['candidate_ids']}
        others = {x['candidate_id']: x['source_ids'] for x in ledger['candidates']
                  if x['candidate_id'] in selected and x['candidate_id'] != cid
                  and not x.get('parent_candidate_id') and x['prefilter_disposition'] == 'research'}
        return validate_bundle(payload, cid, item['source_ids'], other_sources=others, action_registry=ledger['action_registry'].get(cid))

    def freeze_action_registry(self, run_id: str, cid: str, anchors: list[dict[str, str]]) -> list[dict[str, Any]]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            item = self._candidate(ledger, cid)
            registry = freeze_actions(cid, item['source_ids'], anchors, existing=ledger['action_registry'].get(cid))
            ledger['action_registry'][cid] = registry
            self._save(run_id, ledger)
            return registry

    def begin_upload(self, run_id: str, token: str, *, total_bytes: int, sha256: str, part_count: int) -> dict[str, Any]:
        if type(total_bytes) is not int or not 1 <= total_bytes <= MAX_BUNDLE_BYTES or type(part_count) is not int or not 1 <= part_count <= 1024 or not re.fullmatch(r'[a-f0-9]{64}', sha256):
            raise UserError('invalid upload declaration')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = self._writable_attempt(ledger, token)
            upload = {'total_bytes': total_bytes, 'sha256': sha256, 'part_count': part_count, 'parts': {}}
            if attempt.get('upload') and not (self.corrections_left(attempt) and any(attempt['upload'][k] != upload[k] for k in ('total_bytes', 'sha256', 'part_count'))):
                if any(attempt['upload'][k] != upload[k] for k in ('total_bytes', 'sha256', 'part_count')):
                    raise UserError('upload declaration conflict')
                return attempt['upload']
            attempt['upload'] = upload
            self._save(run_id, ledger)
            return upload

    def upload_part(self, run_id: str, token: str, *, index: int, content: str) -> dict[str, Any]:
        if type(index) is not int or type(content) is not str or len(content.encode('utf-8')) > 16384:
            raise UserError('upload part must be indexed text up to 16 KiB')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = self._writable_attempt(ledger, token)
            upload = attempt.get('upload')
            if not upload or not 0 <= index < upload['part_count']:
                raise UserError('upload part outside declaration')
            data = content.encode('utf-8')
            info = {'sha256': _hash(data), 'bytes': len(data)}
            key = str(index)
            if key in upload['parts'] and upload['parts'][key] != info:
                raise UserError('immutable upload part conflict')
            prospective = {**upload['parts'], key: info}
            if sum(x['bytes'] for x in prospective.values()) > upload['total_bytes']:
                raise UserError('upload exceeds declared bound')
            atomic_write(self.run_dir(run_id) / 'uploads' / (token + '-' + key), data)
            upload['parts'] = prospective
            self._save(run_id, ledger)
            return info

    def commit_upload(self, run_id: str, token: str) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = self._writable_attempt(ledger, token)
            upload = attempt.get('upload')
            if not upload or set(upload['parts']) != {str(i) for i in range(upload['part_count'])}:
                raise UserError('incomplete upload parts')
            chunks = []
            for index in range(upload['part_count']):
                data = (self.run_dir(run_id) / 'uploads' / (token + '-' + str(index))).read_bytes()
                if _hash(data) != upload['parts'][str(index)]['sha256']:
                    raise UserError('upload part hash mismatch')
                chunks.append(data)
            data = b''.join(chunks)
            if len(data) != upload['total_bytes'] or _hash(data) != upload['sha256']:
                raise UserError('upload total/hash mismatch')
            return self._spool_locked(run_id, ledger, token, data.decode('utf-8'))

    def accept_attempt(self, run_id: str, token: str, *, payload_sha256: str, assessment: dict[str, Any], reader: str) -> dict[str, Any]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            attempt = self._live_attempt(ledger, token, check_deadline=False)
            if attempt['state'] in {'rejected_retryable', 'exhausted'} or attempt.get('rejection') or attempt['evidence'].get('semantic') == 'rejected':
                raise UserError('rejected attempt requires a fresh child, not changed acceptance')
            if not attempt['terminal'] or attempt['terminal']['state'] != 'SUCCEEDED' or not attempt['payload']:
                raise UserError('acceptance requires completed successful execution and saved full payload')
            if not attempt['payload']['parsed']:
                raise UserError('malformed full payload is audit evidence, not acceptable research')
            if payload_sha256 != attempt['payload']['payload_sha256']:
                raise UserError('semantic assessment payload binding conflict')
            if not self._has_pages(ledger, reader, attempt['payload']['resource']):
                raise UserError('parent must fetch all payload pages')
            if not isinstance(assessment, dict) or assessment.get('accepted') is not True or not isinstance(assessment.get('reason'), str) or not assessment['reason'].strip() or len(assessment['reason']) > 500:
                raise UserError('substantive parent semantic assessment required')
            payload = read_json(self.run_dir(run_id) / 'spool' / (token + '.json'))
            if _hash(_json_bytes(payload)) != payload_sha256:
                raise UserError('spool hash conflict')
            units = self._validate_for_attempt(ledger, attempt, payload)
            intent = {'run_id': run_id, 'candidate_id': attempt['candidate_id'], 'token': token, 'bundle_sha256': payload_sha256, 'units': units, 'assessment': copy.deepcopy(assessment)}
            path = self.run_dir(run_id) / 'commits' / (attempt['candidate_id'] + '.intent.json')
            old = read_json(path)
            if old and old != json.loads(json.dumps(intent)):
                raise UserError('accepted bundle intent is immutable')
            if not old:
                atomic_json(path, intent)
            return self._materialize_bundle_locked(run_id, ledger, intent)

    def _materialize_bundle_locked(self, run_id: str, ledger: dict[str, Any], intent: dict[str, Any]) -> dict[str, Any]:
        cid = intent['candidate_id']
        parent = self._candidate(ledger, cid)
        marker_path = self.run_dir(run_id) / 'research' / (cid + '.bundle.json')
        marker = {'candidate_id': cid, 'bundle_sha256': intent['bundle_sha256'], 'workstream_ids': [x[0] for x in intent['units']]}
        old = read_json(marker_path)
        if old and old != marker:
            raise UserError('accepted research bundle is immutable')
        if old:
            if parent.get('workstream_ids') != marker['workstream_ids'] or ledger['attempts'][intent['token']]['state'] != 'accepted_bundle':
                raise UserError('commit marker and ledger disagree')
            for wid, payload, _ in intent['units']:
                if read_json(self.run_dir(run_id) / 'research' / (wid + '.json')) != payload:
                    raise UserError('committed research unit content conflict')
            return old
        # Validate every collision before writing the first unit (daily parity).
        for wid, payload, canonical in intent['units']:
            matches = [x for x in ledger['candidates'] if x['candidate_id'] == wid]
            previous = read_json(self.run_dir(run_id) / 'research' / (wid + '.json'))
            if matches and matches[0].get('parent_candidate_id') != cid:
                raise UserError('workstream identity collision')
            if previous is not None and previous != payload:
                raise UserError('partially recorded workstream is immutable')
        for wid, payload, canonical in intent['units']:
            atomic_json(self.run_dir(run_id) / 'research' / (wid + '.json'), payload)
            if not any(x['candidate_id'] == wid for x in ledger['candidates']):
                ledger['candidates'].append({'candidate_id': wid, 'run_id': run_id, 'occurrence_id': f'{run_id}:{wid}', 'input_index': len(ledger['candidates']), 'title': payload['title'], 'source_ids': canonical, 'parent_candidate_id': cid, 'prefilter_disposition': 'research', 'state': 'proposed', 'research_status': payload['status'], 'research_disposition': payload['disposition'], 'eligible_research': payload['status'] == 'complete' and payload['disposition'] in {'retain', 'uncertain'}, 'action_id': payload.get('action_id')})
        parent.update(decomposition_state='complete', workstream_ids=marker['workstream_ids'])
        attempt = ledger['attempts'][intent['token']]
        attempt.update(state='accepted_bundle', assessment=intent['assessment'])
        attempt['evidence'].update(shape='valid', helper='valid', semantic='accepted', acceptance='committed')
        self._publish_outcomes_locked(run_id, ledger)
        self._save(run_id, ledger)
        atomic_json(marker_path, marker)
        return marker

    def recover_bundles(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            return [self._materialize_bundle_locked(run_id, ledger, read_json(path)) for path in sorted((self.run_dir(run_id) / 'commits').glob('*.intent.json'))]

    def not_proposed_for(self, run_id: str, unit_id: str) -> dict[str, Any] | None:
        """Titles the cap left out of a unit's source item, from its accepted research attempt."""
        ledger = self._load(run_id)
        try:
            unit = self._candidate(ledger, unit_id)
        except UserError:
            return None
        parent = unit.get('parent_candidate_id') or unit_id
        for attempt in ledger['attempts'].values():
            if attempt.get('candidate_id') == parent and attempt.get('state') == 'accepted_bundle' and attempt.get('not_proposed'):
                return {'parent_candidate_id': parent, **copy.deepcopy(attempt['not_proposed'])}
        return None

    def accepted_bundle(self, run_id: str, cid: str) -> dict[str, Any] | None:
        return read_json(self.run_dir(run_id) / 'research' / (_name(cid) + '.bundle.json'))

    def research_for(self, run_id: str, wid: str) -> dict[str, Any]:
        item = self.get_candidate(run_id, wid)
        if not item.get('parent_candidate_id') or not self.accepted_bundle(run_id, item['parent_candidate_id']):
            raise UserError('research bundle not committed')
        return read_json(self.run_dir(run_id) / 'research' / (_name(wid) + '.json'))

    def record_failure(self, run_id: str, cid: str, operation: str, reason: str, *, attempt_count: int | None = None, failure_category: str = 'unknown') -> dict[str, Any]:
        reason = _str(reason, 'failure reason', allow_empty=False, limit=500).replace('\n', ' ')
        _privacy_walk({'reason': reason})
        if attempt_count is not None and (type(attempt_count) is not int or not 1 <= attempt_count <= 2):
            raise UserError('attempt count must be 1 or 2')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            item = self._candidate(ledger, cid)
            error = {'occurrence_id': item['occurrence_id'], 'operation': _name(operation), 'reason': reason, 'attempt_count': attempt_count, 'failure_category': _name(failure_category), 'at': now()}
            ledger['errors'].append(error)
            item.update(state='recoverable_failure', last_completed_state=item.get('last_completed_state', item['state']), failed_operation=operation)
            self._save(run_id, ledger)
            return error

    def _source_path(self, stream: str, source: str) -> Path:
        return self.state_root / 'sources' / (_hash((_name(stream) + ':' + _name(source)).encode()) + '.json')

    def source_state(self, stream: str, source: str) -> dict[str, Any]:
        return read_json(self._source_path(stream, source), {'backlog': [], 'coverage': []})

    def enqueue_backlog(self, stream: str, source: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """Queue source items by their own content, not by an agent-supplied revision.

        The version of an item is its sorted message ids plus its latest message time
        (see content_version). A thread that was already researched is queued again only
        for messages newer than the researched version; a still-pending version is
        replaced in place, so one thread never waits twice.
        """
        with self._lock('source:' + _name(stream) + ':' + _name(source)):
            state = self.source_state(stream, source)
            skipped = []
            for supplied in entries:
                # One unusable entry is skipped and returned under 'skipped'; the others are still saved.
                try:
                    sources = sorted(set(canonical_source_id(x) for x in supplied['source_ids']))
                    if not sources or not isinstance(supplied.get('source_revision'), str):
                        raise UserError('backlog requires stable sources and revision')
                    version = content_version(supplied.get('candidate', supplied))
                except Exception as exc:  # noqa: BLE001 - fail open per item
                    candidate = supplied.get('candidate') if isinstance(supplied, dict) else None
                    title = candidate.get('title') if isinstance(candidate, dict) else None
                    skipped.append({'title': str(title or 'untitled item'), 'reason': str(exc) or type(exc).__name__})
                    continue
                revision = version['revision']
                thread = [x for x in state['backlog'] if x['source_ids'] == sources]
                if any(revision in _entry_revisions(x) for x in thread):
                    continue
                record = {**copy.deepcopy(supplied), 'source_ids': sources, 'source_revision': revision,
                          'agent_source_revision': supplied['source_revision'],
                          'message_ids': version['message_ids'], 'latest_message': version['latest']}
                terminal = [x for x in thread if x['status'] in TERMINAL_BACKLOG]
                if terminal and not _has_newer_messages(version, terminal):
                    # Older context or nothing new: keep the fuller text for audit, no new research.
                    target = terminal[-1]
                    target['candidate'] = copy.deepcopy(supplied.get('candidate', target.get('candidate')))
                    target.setdefault('revisions', [target['source_revision']]).append(revision)
                    target.setdefault('audit_updates', []).append({'revision': revision, 'agent_source_revision': supplied['source_revision'], 'at': now()})
                    continue
                pending = [x for x in thread if x['status'] in PENDING_BACKLOG]
                if pending:
                    target = pending[-1]
                    if _version_time(version) is not None and _version_time(target) is not None and _version_time(version) < _version_time(target):
                        target.setdefault('revisions', [target['source_revision']]).append(revision)
                        continue
                    # Same backlog identity, newer content: a run that selected it still settles it.
                    revisions = _entry_revisions(target) + [revision]
                    target.update({k: v for k, v in record.items() if k != 'status'}, revisions=revisions)
                    continue
                bid = _hash(_json_bytes([sources, revision]))
                if any(x['backlog_id'] == bid for x in state['backlog']):
                    continue
                state['backlog'].append({**record, 'backlog_id': bid, 'status': 'queued', 'revisions': [revision]})
            atomic_json(self._source_path(stream, source), state)
            return {**state, 'skipped': skipped} if skipped else state

    def drop_stale_pending(self, stream: str, source: str) -> list[str]:
        """Resolve waiting items whose thread was already researched with no newer messages.

        Items queued before a newer version of the same thread was researched (or before the
        new-messages rule existed) would otherwise be researched again. Cheap: compares saved
        message ids and times only. Returns the resolved backlog ids.
        """
        dropped: list[str] = []
        with self._lock('source:' + _name(stream) + ':' + _name(source)):
            state = self.source_state(stream, source)
            for entry in state['backlog']:
                if entry['status'] not in {'queued', 'deferred', 'blocked'}:
                    continue
                researched = [x for x in state['backlog'] if x is not entry and x['source_ids'] == entry['source_ids']
                              and x['status'] in TERMINAL_BACKLOG]
                if not researched:
                    continue
                if _has_newer_messages(content_version(entry.get('candidate')), researched):
                    continue
                entry['status'] = 'resolved'
                entry['lineage'] = {'stale': True, 'reason': 'already researched; no newer messages', 'at': now()}
                dropped.append(entry['backlog_id'])
            if dropped:
                atomic_json(self._source_path(stream, source), state)
        return dropped

    def refilter_pending(self, stream: str, source: str, apply: Callable[[dict[str, Any]], tuple[dict[str, Any], list, bool]]) -> dict[str, Any]:
        """Re-check waiting items against the user's current filters.

        ``apply(candidate)`` returns (marked candidate, matched messages, all excluded). An item whose
        messages are all excluded is resolved; otherwise its stored message marks are refreshed.
        Returns {'resolved': [backlog ids], 'updated': [backlog ids], 'messages': excluded count}.
        """
        out: dict[str, Any] = {'resolved': [], 'updated': [], 'messages': 0}
        with self._lock('source:' + _name(stream) + ':' + _name(source)):
            state = self.source_state(stream, source)
            changed = False
            for entry in state['backlog']:
                if entry['status'] not in {'queued', 'deferred', 'blocked'} or not isinstance(entry.get('candidate'), dict):
                    continue
                try:
                    marked, matched, all_out = apply(entry['candidate'])
                except Exception:  # noqa: BLE001 - a broken rule never drops an item
                    continue
                if all_out:
                    entry['status'] = 'resolved'
                    entry['lineage'] = {'filtered': True, 'reason': 'filtered by your rules',
                                        'rules': sorted({str(m.get('name') or m.get('rule')) for m in matched if isinstance(m, dict)}), 'at': now()}
                    entry['candidate'] = marked
                    out['resolved'].append(entry['backlog_id'])
                    out['messages'] += len(matched)
                    changed = True
                elif marked != entry['candidate']:
                    entry['candidate'] = marked
                    out['updated'].append(entry['backlog_id'])
                    out['messages'] += len(matched)
                    changed = True
            if changed:
                atomic_json(self._source_path(stream, source), state)
        return out

    def settle_backlog(self, stream: str, source: str, backlog_id: str, *, status: str, lineage: dict[str, Any]) -> dict[str, Any] | None:
        """Record a run's outcome for a backlog item, unless the item was closed outside that run.

        Filters and the stale-queue check resolve waiting items between runs (their lineage names no run).
        Replaying an older run's outcome must leave such an item closed instead of failing the whole stream.
        """
        with self._lock('source:' + _name(stream) + ':' + _name(source)):
            current = next((x for x in self.source_state(stream, source)['backlog'] if x['backlog_id'] == backlog_id), None)
        if current and current['status'] in TERMINAL_BACKLOG and (current.get('lineage') or {}).get('run_id') != lineage.get('run_id'):
            return None
        return self.update_backlog(stream, source, backlog_id, status=status, lineage=lineage)

    def update_backlog(self, stream: str, source: str, backlog_id: str, *, status: str, lineage: dict[str, Any]) -> dict[str, Any]:
        if status not in {'queued', 'selected', 'deferred', 'blocked', 'accepted', 'excluded', 'resolved', 'pilot_skipped'} or not isinstance(lineage, dict):
            raise UserError('invalid backlog status or lineage')
        with self._lock('source:' + _name(stream) + ':' + _name(source)):
            state = self.source_state(stream, source)
            found = [x for x in state['backlog'] if x['backlog_id'] == backlog_id]
            if len(found) != 1:
                raise UserError('unknown backlog identity')
            item = found[0]
            if item['status'] == status and item.get('lineage') == lineage:
                return item
            # Closed items stay closed (reopening would research the same thread again; new messages arrive
            # as a new entry). A conflicting update is a quiet no-op, never an error that stops a run.
            if item['status'] in TERMINAL_BACKLOG:
                ignored = item.setdefault('ignored_updates', [])
                ignored.append({'status': status, 'run_id': lineage.get('run_id'), 'at': now()})
                del ignored[:-5]
                atomic_json(self._source_path(stream, source), state)
                return item
            if item['status'] == 'blocked' and status == 'selected':
                item['retries'] = int(item.get('retries') or 0) + 1
            item.update(status=status, lineage=copy.deepcopy(lineage))
            atomic_json(self._source_path(stream, source), state)
            return item

    def record_coverage(self, stream: str, source: str, receipt: dict[str, Any]) -> dict[str, Any]:
        if receipt.get('status') not in {'complete', 'partial', 'failed', 'unsupported'} or receipt.get('verification') not in {'agent_attested', 'adapter_verified'}:
            raise UserError('explicit coverage status and verification required')
        with self._lock('source:' + _name(stream) + ':' + _name(source)):
            state = self.source_state(stream, source)
            state['coverage'].append(copy.deepcopy(receipt))
            # Adapter validates account/window/contiguity. Never promote attestation.
            # A partial receipt whose seed pages were all exhausted and whose only
            # gap is per-thread primary context still advances (source reads one
            # page per thread per window); an unexhausted list page never does.
            seeds_acquired = receipt['status'] == 'complete' or (receipt['status'] == 'partial' and bool(receipt.get('primary_partial')))
            if seeds_acquired and receipt['verification'] == 'adapter_verified' and receipt.get('pagination_exhausted') is True:
                ids = {x['backlog_id'] for x in state['backlog']}
                if not isinstance(receipt.get('backlog_ids'), list) or not set(receipt['backlog_ids']) <= ids or not isinstance(receipt.get('end'), str):
                    raise UserError('coverage requires durable backlog identity receipt')
                state['watermark'] = receipt['end']
            # An agent-attested read is never verified coverage, so it keeps its own
            # read-up-to marker: the next run starts there (less an overlap) instead of
            # re-reading a growing window. It moves only when the agent read to the end.
            read_to_end = (receipt.get('pagination_exhausted') is True or receipt['status'] == 'complete') and not receipt.get('gaps')
            if receipt['verification'] == 'agent_attested' and receipt['status'] in {'complete', 'partial'} and read_to_end and isinstance(receipt.get('end'), str):
                old = state.get('attested_watermark')
                if not old or (_message_epoch(receipt['end']) or 0) > (_message_epoch(old) or 0):
                    state['attested_watermark'] = receipt['end']
            atomic_json(self._source_path(stream, source), state)
            return state

    def save_review(self, run_id: str, review: dict[str, Any]) -> dict[str, Any]:
        """Freeze caller-built review. Coordinator must enforce its full join."""
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            if 'review' in ledger:
                if ledger['review'] != review:
                    raise UserError('review is immutable')
                path = self.state_root / 'reviews' / (run_id + '.json')
                if not path.exists():
                    atomic_json(path, review)
                elif read_json(path) != review:
                    raise UserError('review projection conflict')
                return copy.deepcopy(review)
            ledger['review'] = copy.deepcopy(review)
            ledger['status'] = 'finalized'
            self._save(run_id, ledger)
            atomic_json(self.state_root / 'reviews' / (run_id + '.json'), review)
            return review

    @staticmethod
    def _process_incarnation(pid=None):
        """OS liveness evidence for this plugin process, not host-manager internals."""
        pid = os.getpid() if pid is None else pid
        try:
            stat_text = Path(f'/proc/{pid}/stat').read_text()
            return {'pid': pid, 'start_ticks': stat_text.rsplit(')', 1)[1].split()[19],
                    'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                    'pid_namespace': os.stat(f'/proc/{os.getpid()}/ns/pid').st_ino}
        except (OSError, IndexError, ValueError):
            return None  # unsupported/unknown never proves an invocation dead

    @classmethod
    def _lease_process_proof(cls, incarnation):
        here = cls._process_incarnation()
        if not incarnation or not here or any(incarnation.get(k) != here.get(k) for k in ('boot_id', 'pid_namespace')):
            return {'state': 'unknown', 'reason': 'no comparable process incarnation evidence'}
        pid = incarnation.get('pid')
        if type(pid) is not int or pid < 1: return {'state': 'unknown'}
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return {'state': 'dead', 'reason': 'OS reports recorded process absent', 'incarnation': incarnation}
        except (OSError, PermissionError):
            return {'state': 'unknown'}
        actual = cls._process_incarnation(pid)
        if actual and actual['start_ticks'] != incarnation.get('start_ticks'):
            return {'state': 'dead', 'reason': 'PID reused; recorded process incarnation has exited', 'incarnation': incarnation}
        return {'state': 'live' if actual else 'unknown'}

    def claim_lease(self, run_id: str, *, owner: str, expires_at: str) -> dict[str, Any]:
        """Short supervisor claim; an expired claim does not release attempts."""
        expiry = dt.datetime.fromisoformat(expires_at)
        if expiry.tzinfo is None or expiry <= dt.datetime.now(dt.timezone.utc):
            raise UserError('lease expiry must be in the future with timezone')
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            lease = ledger.get('lease')
            if lease and lease['owner'] != owner:
                proof = self._lease_process_proof(lease.get('process_incarnation'))
                if proof['state'] == 'dead':
                    ledger.setdefault('lease_recoveries', []).append({'previous': lease, 'new_owner': owner, 'proof': proof, 'at': now()})
                elif proof['state'] == 'live' or dt.datetime.fromisoformat(lease['expires_at']) > dt.datetime.now(dt.timezone.utc):
                    raise UserError('supervisor already claimed')
            lease = {'owner': owner, 'expires_at': expires_at, 'process_incarnation': self._process_incarnation()}
            ledger['lease'] = lease
            self._save(run_id, ledger)
            return lease

    def release_lease(self, run_id: str, *, owner: str) -> None:
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id)
            lease = ledger.get('lease')
            if not lease:
                return
            if lease['owner'] != owner:
                raise UserError('only the current supervisor may release its lease')
            ledger.pop('lease')
            self._save(run_id, ledger)

    def prune(self, *, days: int = 60) -> dict[str, Any]:
        """Age-prune resolved artifacts, retaining readable review/run tombstones.

        Pending, never-approved proposals expire from storage after ``days`` (sixty by default).
        Open/resumable runs, errors, attempts, selected backlog, approved plans,
        conversions and unverified explicit sends remain protected.
        """
        if type(days) is not int or days < 0:
            raise UserError('retention days must be non-negative')
        cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - days * 86400
        retained, deleted = [], []
        with self._lock('retention'), self._lock('digest-ledger'):
            digest_path = self.state_root / 'digest-ledger.json'
            digest_data = read_json(digest_path, {'digests': {}, 'proposals': {}, 'delivery': {}})
            referenced_originals = {read_json(p, {}).get('lineage', {}).get('original_run_id') for p in (self.state_root / 'runs').glob('*/ledger.json')}
            # Backlog lives under sources/ and is never pruned; only a run that
            # still has backlog selected for it in progress is kept for it.
            selected_by = {x.get('lineage', {}).get('run_id') for p in (self.state_root / 'sources').glob('*.json') for x in read_json(p, {}).get('backlog', []) if x.get('status') == 'selected'}
            for path in sorted((self.state_root / 'runs').iterdir()):
                # A folder without a ledger (a late writer after the run was archived) is not a run.
                if not path.is_dir() or not (path / 'ledger.json').is_file():
                    continue
                with self._lock(self._run_lock_name(path.name)):
                    ledger = self._load(path.name)
                    # Pending review choices alone must not retain obsolete research forever.
                    # Never infer this exemption from candidate state alone: require the exact
                    # pending proposal and no saved conversion plan for that unit.
                    old_pending = set()
                    age = dt.datetime.now(dt.timezone.utc).timestamp() - (path / 'ledger.json').stat().st_mtime
                    if age > days * 86400:
                        old_pending = {p['binding']['unit_id'] for p in digest_data['proposals'].values()
                                       if p['binding']['run_id'] == path.name and p['state'] == 'pending'
                                       and not (path / 'conversions' / (p['binding']['unit_id'] + '.plan.json')).exists()}
                    unsettled = any(not x.get('parent_candidate_id') and x.get('prefilter_disposition') != 'excluded' and x.get('research_selection') != 'pilot_skipped' and x.get('decomposition_state') != 'complete' for x in ledger['candidates'])
                    unsettled = unsettled or any(x.get('parent_candidate_id') and x['candidate_id'] not in old_pending and not x.get('research_disposition', '').startswith('exclude_') and x.get('state') != 'complete' for x in ledger['candidates'])
                    attempts_pending = any(x['state'] != 'accepted_bundle' or x['fenced'] for x in ledger['attempts'].values())
                    young = (path / 'ledger.json').stat().st_mtime >= cutoff
                    pending = [op for op in ledger.get('pending_operations', []) if op not in {'candidate:' + wid for wid in old_pending}]
                    conversion_pending = any(not read_json(plan.with_name(plan.name.replace('.plan.json', '.receipt.json')), {}).get('state') == 'complete'
                                             for plan in (path / 'conversions').glob('*.plan.json'))
                    if path.name in referenced_originals or young or ledger['status'] != 'finalized' or path.name in selected_by or ledger['errors'] or unsettled or attempts_pending or pending or conversion_pending:
                        retained.append({'run_id': path.name, 'reason': 'unresolved_or_not_expired', 'status': ledger['status']})
                        continue
                    tombstone = {**ledger, 'pruned_at': now()}
                    # The link audit takes the latest (task, dossier) occurrence; keep the pruned
                    # run's occurrences so an older surviving run is not compared instead.
                    links = []
                    for receipt_path in sorted((path / 'conversions').glob('*.receipt.json')):
                        receipt = read_json(receipt_path, {})
                        plan = read_json(receipt_path.with_name(str(receipt.get('unit_id')) + '.plan.json'), {})
                        if receipt.get('task_id') and plan.get('dossier_id'):
                            links.append({'run_id': path.name, 'unit_id': receipt['unit_id'], 'task_id': receipt['task_id'],
                                          'dossier_id': plan['dossier_id'], 'dossier_revision': plan['dossier_revision']})
                    if links:
                        tombstone['dossier_links'] = links
                    atomic_json(self.state_root / 'tombstones' / (path.name + '.json'), tombstone)
                    shutil.rmtree(path)
                    dirfd = os.open(self.state_root / 'runs', os.O_RDONLY)
                    try:
                        os.fsync(dirfd)
                    finally:
                        os.close(dirfd)
                    deleted.append(path.name)
            if deleted and digest_path.exists():
                digest_data['proposals'] = {pid: p for pid, p in digest_data['proposals'].items() if p['binding']['run_id'] not in deleted}
                for run_id in deleted:
                    digest_data['digests'].pop(run_id, None)
                    digest_data['delivery'].pop(run_id, None)
                atomic_json(digest_path, digest_data)
            blobs = self._gc_blobs_locked() if deleted else {'blobs_removed': 0, 'blob_bytes_freed': 0}
        return {'deleted_runs': deleted, 'retained_runs': retained, 'days': days, **blobs}

    def retire_stream(self, stream_name: str, *, storage_streams: list[str] | None = None, source_keys: list[str] | None = None) -> dict[str, Any]:
        """Retire every run, pending proposal, backlog and budget of one removed stream.

        Runs become readable tombstones (``pruned_reason`` 'stream removed') and leave the
        run list; pending proposals are dismissed with reason 'stream removed' and stay in the
        digest ledger for audit. Only runs whose ``config.stream_name`` (or, for runs without
        one, storage stream) equals ``stream_name`` are touched. Source backlog and budget
        files are cleared only for storage names no remaining run of another stream uses.
        """
        name = _str(stream_name, 'stream name', allow_empty=False, limit=200)
        removed, storages, dates, keys = [], set(storage_streams or []), set(), set(source_keys or [])
        kept_storages = set()
        with self._lock('retention'), self._lock('digest-ledger'):
            for path in sorted((self.state_root / 'runs').iterdir()):
                if not path.is_dir() or not (path / 'ledger.json').is_file():
                    continue
                with self._lock(self._run_lock_name(path.name)):
                    try:
                        ledger = self._load(path.name)
                    except (UserError, OSError, ValueError):
                        continue
                    if (ledger.get('config') or {}).get('stream_name', ledger.get('stream')) != name:
                        kept_storages.add(ledger.get('stream'))
                        continue
                    storages.add(ledger.get('stream'))
                    dates.add(ledger.get('business_date'))
                    keys.update(c['source_key'] for c in (ledger.get('config') or {}).get('sources', [])
                                if isinstance(c, dict) and isinstance(c.get('source_key'), str))
                    tombstone = {**ledger, 'pruned_at': now(), 'pruned_reason': 'stream removed', 'removed_stream': name}
                    atomic_json(self.state_root / 'tombstones' / (path.name + '.json'), tombstone)
                    shutil.rmtree(path)
                    removed.append(path.name)
            if removed:
                dirfd = os.open(self.state_root / 'runs', os.O_RDONLY)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)
                with self._lock('hook-index:open'):
                    index = read_json(self._open_index_path(), {})
                    if any(r in index for r in removed):
                        atomic_json(self._open_index_path(), {k: v for k, v in index.items() if k not in removed})
            digest_path = self.state_root / 'digest-ledger.json'
            dismissed = []
            if digest_path.exists():
                data = read_json(digest_path, {})
                for pid, proposal in (data.get('proposals') or {}).items():
                    binding = proposal.get('binding') or {}
                    if proposal.get('state') == 'pending' and (binding.get('run_id') in removed or binding.get('stream') == name):
                        proposal['state'] = 'dismissed'
                        proposal['dismissed_reason'] = 'stream removed'
                        dismissed.append(pid)
                if dismissed:
                    atomic_json(digest_path, data)
            if removed:
                self._gc_blobs_locked()
        cleared = []
        for storage in sorted(s for s in storages - kept_storages if isinstance(s, str) and s):
            files = [self._source_path(storage, key) for key in sorted(keys)]
            files += [self.state_root / 'budgets' / (_hash(f'{storage}:{day}'.encode()) + '.json') for day in sorted(d for d in dates if d)]
            for file in files:
                if file.is_file():
                    file.unlink()
                    cleared.append(file.name)
        return {'removed_runs': removed, 'dismissed_proposals': dismissed, 'cleared_files': cleared}

    def quarantine(self, run_id: str, token: str, *, caller: dict[str, Any], payload: Any) -> dict[str, Any]:
        """Save early callback audit, never silently associate or accept it."""
        with self._lock(self._run_lock_name(run_id)):
            ledger = self._load(run_id, open_only=True)
            if token not in ledger['attempts']:
                raise UserError('unknown capability')
            parsed = extract_json(payload)
            resource = 'quarantine-' + token + '-' + _hash(_json_bytes(parsed))[:16]
            info = self._put_resource_locked(run_id, ledger, resource, parsed)
            ledger['attempts'][token].setdefault('quarantine', []).append({'caller': copy.deepcopy(caller), 'resource': resource, 'sha256': info['sha256']})
            self._save(run_id, ledger)
            return {'quarantined': True, 'resource': resource}
