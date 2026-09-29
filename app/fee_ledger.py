"""Store fee copies; only locally recorded PGG IDs can attribute costs to a job."""
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
import sqlite3
import time

from . import call_records
from .config import settings


@contextmanager
def database():
    settings.storage_root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.storage_root / 'zhuque_fees.sqlite3', timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript('''
        CREATE TABLE IF NOT EXISTS links (
            task_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, stage TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS fees (
            task_id TEXT PRIMARY KEY, amount TEXT NOT NULL, currency TEXT NOT NULL,
            unit TEXT NOT NULL, received REAL NOT NULL, conflict INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS stats (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS revisions (
            task_id TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
            unit TEXT NOT NULL, received REAL NOT NULL,
            UNIQUE(task_id,amount,currency,unit));
        CREATE TABLE IF NOT EXISTS health (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS links_job ON links(job_id);
        ''')
        with conn:
            yield conn
    finally:
        conn.close()


def _count(conn, name, n=1):
    conn.execute('INSERT INTO stats VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=value+excluded.value', (name,n))


def health(state):
    with database() as conn:
        for key, value in [('state', state), ('updated_at', str(time.time()))]:
            conn.execute('INSERT OR REPLACE INTO health VALUES (?,?)', (key,value))


def sync_links():
    """Refresh after startup and while running, including messages arriving before logs."""
    links = []
    for path in settings.jobs_root.glob('*/' + call_records.FILENAME):
        trace = call_records.read(path.parent)
        for event in trace['events']:
            if event.get('job_id') != path.parent.name:
                continue
            for task_id in [*event.get('task_ids', []), event.get('queried_task_id')]:
                if isinstance(task_id, str) and task_id.startswith('PGG-'):
                    links.append((task_id, path.parent.name, event.get('stage', 'unknown')))
    with database() as conn:
        conn.executemany('INSERT OR IGNORE INTO links VALUES (?,?,?)', links)
        # Unmatched copies contain only ID/amount/units, never another business's payload.
        expired = conn.execute('DELETE FROM fees WHERE task_id NOT IN (SELECT task_id FROM links) AND received<?',
                               (time.time()-7*86400,)).rowcount
        _count(conn, 'expired_unmatched', expired)
        excess = conn.execute('DELETE FROM fees WHERE task_id IN (SELECT task_id FROM fees '
                              'WHERE task_id NOT IN (SELECT task_id FROM links) '
                              'ORDER BY received DESC LIMIT -1 OFFSET 10000)').rowcount
        _count(conn, 'evicted_unmatched', excess)
        conn.execute('DELETE FROM revisions WHERE task_id NOT IN (SELECT task_id FROM fees)')


def ingest(body):
    try:
        if len(body) > 1024*1024:
            raise ValueError('oversized')
        data = json.loads(body, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError('object required')
        task_id = data.get('task_id')
        if not isinstance(task_id, str) or not task_id.startswith('PGG-') or len(task_id)>160:
            raise ValueError('invalid task ID')
        value = data.get('estimate_price')
        if value is None or isinstance(value, bool) or len(str(value))>100:
            raise ValueError('invalid amount')
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or abs(amount.as_tuple().exponent)>30 or len(amount.as_tuple().digits)>30:
            raise ValueError('invalid amount')
        currency = data.get('currency') or ''
        unit = data.get('price_unit') or data.get('unit') or ''
        if not isinstance(currency,str) or not isinstance(unit,str) or len(currency)>16 or len(unit)>32:
            raise ValueError('invalid units')
    except (ValueError, TypeError, InvalidOperation, UnicodeError):
        with database() as conn:
            _count(conn, 'rejected')
            # Persist evidence of rejection without retaining foreign payload contents.
            conn.execute('INSERT OR REPLACE INTO health VALUES (?,?)',
                         ('last_rejected_sha256', hashlib.sha256(body).hexdigest()))
        return 'rejected'
    with database() as conn:
        old = conn.execute('SELECT * FROM fees WHERE task_id=?', (task_id,)).fetchone()
        if old:
            if Decimal(old['amount']) != amount or old['currency'] != currency or old['unit'] != unit:
                conn.execute('UPDATE fees SET conflict=1 WHERE task_id=?', (task_id,))
                conn.execute('INSERT OR IGNORE INTO revisions VALUES (?,?,?,?,?)',
                             (task_id,str(amount),currency,unit,time.time()))
                _count(conn, 'conflicts')
                return 'conflict'
            _count(conn, 'duplicates')
            return 'duplicate'
        conn.execute('INSERT INTO fees VALUES (?,?,?,?,?,0)',
                     (task_id,str(amount),currency,unit,time.time()))
        _count(conn, 'received')
    return 'stored'


def summary(job_id):
    sync_links()
    trace = call_records.read(settings.jobs_root / job_id)
    with database() as conn:
        rows = conn.execute('SELECT f.*, l.stage FROM fees f JOIN links l USING(task_id) WHERE l.job_id=?',
                            (job_id,)).fetchall()
    expected = set(trace['task_ids'])
    received = {r['task_id'] for r in rows}
    conflicts = any(r['conflict'] for r in rows)
    totals = {}
    for r in rows:
        if not r['conflict']:
            key = (r['currency'], r['unit'])
            with localcontext() as ctx:
                ctx.prec = 100
                totals[key] = totals.get(key, Decimal(0)) + Decimal(r['amount'])
    return {'job_id':job_id, 'status': 'conflict' if conflicts else
            'untracked' if not expected else 'partial' if expected-received or trace['unresolved_submissions']
            or trace['tracking_status']=='incomplete' else 'received_for_known_ids',
            'expected_pgg_count':len(expected), 'received_pgg_count':len(received),
            'missing_task_ids':sorted(expected-received),
            'unresolved_submissions':trace['unresolved_submissions'],
            'totals':[{'raw_amount':str(v),'currency':k[0] or None,'unit':k[1] or None} for k,v in totals.items()],
            'items':[dict(r) for r in rows],
            'coverage':'received_messages_only; not a final provider invoice'}


def status():
    with database() as conn:
        state = dict(conn.execute('SELECT key,value FROM health'))
        counts = dict(conn.execute('SELECT name,value FROM stats'))
        unmatched = conn.execute('SELECT COUNT(*) FROM fees WHERE task_id NOT IN (SELECT task_id FROM links)').fetchone()[0]
    return {'health':state, 'stale':time.time()-float(state.get('updated_at',0))>90,
            'counts':counts, 'unmatched_count':unmatched}
