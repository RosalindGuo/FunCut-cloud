"""Local, append-only evidence for Zhuque calls; no MQ or price assumptions."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import uuid
from urllib.parse import urlsplit

_context = ContextVar('zhuque_call_record', default=None)
_lock = threading.RLock()
FILENAME = 'zhuque_calls.jsonl'
FIELDS = frozenset({
    'task_no', 'task_id', 'request_id', 'client_request_id', 'status', 'status_code',
    'model', 'provider', 'finish_reason', 'input_tokens', 'output_tokens',
    'prompt_tokens', 'completion_tokens', 'total_tokens', 'used_tokens',
    'cached_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens',
    'estimate_price', 'estimated_price', 'actual_price', 'price', 'cost',
    'fee', 'amount', 'currency', 'unit', 'duration', 'audio_duration',
    'characters', 'character_count', 'billable_seconds', 'billable_duration',
    'system', 'system_character', 'system_id',
})


@contextmanager
def stage_context(job_id, stage, jdir):
    token = _context.set((job_id, stage, Path(jdir)))
    try:
        yield
    finally:
        _context.reset(token)


def _metadata(value, path=''):
    """Keep structured billing/trace fields, never prompts, media URLs or credentials."""
    out = {}
    if isinstance(value, dict):
        for key, child in value.items():
            location = f'{path}.{key}' if path else key
            if key in FIELDS and isinstance(child, (str, int, float, bool)):
                out[location] = child
            elif isinstance(child, (dict, list)):
                out.update(_metadata(child, location))
    elif isinstance(value, list):
        for i, child in enumerate(value):
            out.update(_metadata(child, f'{path}[{i}]'))
    return out


def _append(event):
    job_id, stage, jdir = _context.get()
    event = {'job_id': job_id, 'stage': stage,
             'recorded_at': datetime.now(timezone.utc).isoformat(), **event}
    # Durable response recording precedes caller parsing and stage completion.
    with _lock:
        jdir.mkdir(parents=True, exist_ok=True)
        with (jdir / FILENAME).open('a', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')
            f.flush()
            os.fsync(f.fileno())


def post(session, url, **kwargs):
    if _context.get() is None:
        return session.post(url, **kwargs)
    payload = kwargs.get('json') or {}
    endpoint = urlsplit(url).path
    headers = {str(k).lower(): v for k, v in (kwargs.get('headers') or {}).items()}
    is_poll = endpoint.endswith('/queryTask')
    if not is_poll:
        payload.setdefault('client_request_id', 'funcut-' + uuid.uuid4().hex)
        extra = payload.get('extra_json')
        if extra is None or isinstance(extra, dict):
            payload['extra_json'] = {**(extra or {}),
                'funcut_job_id': _context.get()[0], 'funcut_stage': _context.get()[1],
                'funcut_request_id': payload['client_request_id']}
    attempt_id = uuid.uuid4().hex
    base = {'attempt_id': attempt_id, 'endpoint': endpoint,
            'kind': 'poll' if is_poll else 'submit',
            'client_request_id': payload.get('client_request_id'),
            'queried_task_id': payload.get('task_no'),
            'task_code': payload.get('code'), 'system': payload.get('system'),
            'gateway_host': urlsplit(url).hostname,
            'gateway_system_id': headers.get('x-system-id'),
            'gateway_identity_complete': all(bool(str(headers.get(k) or '').strip())
                for k in ('x-system-id', 'x-stream-id', 'auth-id'))}
    _append({**base, 'event': 'request'})
    try:
        response = session.post(url, **kwargs)
    except Exception as exc:
        # Transport failure does not prove that the gateway did not accept a call.
        _append({**base, 'event': 'transport_error', 'error_type': type(exc).__name__,
                 'acceptance': 'unknown'})
        raise
    try:
        body = response.json()
    except (ValueError, TypeError):
        body = None
    fields = _metadata(body)
    ids = sorted({v for k, v in fields.items()
                  if k.rsplit('.', 1)[-1] in {'task_id', 'task_no'} and isinstance(v, str)})
    _append({**base, 'event': 'response', 'http_status': response.status_code,
             'response_is_json': body is not None, 'task_ids': ids,
             'pgg_status': 'recorded' if any(v.startswith('PGG-') for v in ids)
                           or str(payload.get('task_no', '')).startswith('PGG-')
                           else 'not_returned',
             'fields': fields})
    return response


def read(jdir):
    path = Path(jdir) / FILENAME
    if not path.exists():
        return {'tracking_status': 'not_recorded', 'task_ids': [], 'events': [],
                'unresolved_submissions': []}
    events = []
    incomplete = False
    with _lock:
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                incomplete = True
    ids = sorted({task_id for e in events for task_id in
                  [*e.get('task_ids', []), e.get('queried_task_id')]
                  if isinstance(task_id, str) and task_id.startswith('PGG-')})
    resolved = {e.get('attempt_id') for e in events
                if e.get('event') == 'response' and e.get('pgg_status') == 'recorded'}
    unresolved = [{'client_request_id': e.get('client_request_id'),
                   'attempt_id': e['attempt_id'], 'stage': e['stage']}
                  for e in events if e.get('event') == 'request'
                  and e.get('kind') == 'submit' and e['attempt_id'] not in resolved]
    return {'tracking_status': 'incomplete' if incomplete else 'recorded',
            'task_ids': ids, 'events': events,
            'unresolved_submissions': unresolved,
            'price_note': 'Only gateway-returned fields; missing prices are unknown, not zero.'}
