"""Independent map sessions. Only the application transport owns retries and bytes."""
import json
import os
import re
import sqlite3
import subprocess
import threading
from contextlib import closing
from pathlib import Path

from editing import APP


WORK = None if os.environ.get('PANDO_REVIEW_TEST_BRANCH') else os.environ.get('PANDO_MAP_WORK')
if WORK and (not re.fullmatch('[a-z0-9][a-z0-9_-]{0,79}', WORK) or WORK.startswith(('probe-', 'transition-'))):
    raise ValueError('Invalid map work name')


def path():
    name = 'map-work-' + WORK if WORK else 'world-face-edits'
    return Path(__file__).resolve().parents[5] / '.pando-store' / (name + '.sqlite')


def command(action, **args):
    if not WORK:
        raise ValueError('No independent map work selected')
    invocation = subprocess.run(['node', 'tools/data/map-work-client.mjs', action],
        input=json.dumps(args, ensure_ascii=False, allow_nan=False).encode(),
        cwd=APP, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        env=dict(os.environ, PANDO_MAP_WORK=WORK))
    if invocation.returncode:
        raise RuntimeError(invocation.stderr.decode(errors='replace')[-1200:])
    return json.loads(invocation.stdout)


_lock = threading.Lock()
_timer = None
_error = None
_sending = set()
_related = []
_ranges = []
_warning = None
_confirmed = 0


def remember(db, record, rev, generation, error=None):
    # This small reference commits with the original. A crash before Node
    # admits the transfer must not strand a saved change in the journal.
    if not WORK:
        return
    if not db.in_transaction:
        raise RuntimeError('Transfer intent outside edit transaction')
    key = ('held-' if error else '') + record['operationId']
    body = db.execute('SELECT body FROM pending_edits WHERE stamp=?',(record['stamp'],)).fetchone()[0]
    db.execute('INSERT INTO transfer_intent VALUES (?,?,?,?,?) ON CONFLICT(edit) DO NOTHING',
               (key, body, rev, generation, error))


def recover(db):
    from workbench import edit_payloads
    rows = db.execute('SELECT * FROM transfer_intent ORDER BY rowid').fetchall()
    for key, body, rev, generation, error in rows:
        record = json.loads(edit_payloads.read(db,body))
        if key != ('held-' if error else '') + record['operationId']:
            raise ValueError('Transfer intent does not match the saved edit')
        result = saved(record,rev,generation,error,db=db)
        if result.get('remote') == 'failed':
            raise RuntimeError(result['transferError'])


def resume(delay=0):
    global _timer
    if not WORK:
        return
    with _lock:
        if _timer is not None:
            return
        _timer = threading.Timer(delay, _sync)
        # Short-lived command clients must complete the initial send attempt.
        _timer.daemon = delay > 0
        _timer.start()


# A workbench can restart with verified local commits still in the outbox.
# The application reads the queue, so no journal or geometry is copied here.
_world_timer = None
_world_error = None


def world_error():
    return _world_error


def resume_world(delay=0):
    global _world_timer
    with _lock:
        if _world_timer is not None:
            return
        _world_timer = threading.Timer(delay, _sync_world)
        _world_timer.daemon = True
        _world_timer.start()


def _sync_world():
    global _world_error, _world_timer
    try:
        result = subprocess.run(['node', 'tools/data/world-workspace.mjs', 'sync'],
                                cwd=APP, capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        _world_error = result.stderr.decode(errors='replace')[-1200:] if result.returncode else None
    except OSError as exc:
        _world_error = str(exc)
    finally:
        with _lock:
            _world_timer = None
    if _world_error:
        resume_world(30)


def _sync():
    global _timer, _error, _related, _warning, _confirmed
    try:
        if path().exists():
            with closing(sqlite3.connect(path().as_uri()+'?mode=rw',uri=True,timeout=15)) as db:
                recover(db)
        completed = command('sync')
        with _lock:
            _sending.difference_update(row['edit'] for row in completed)
            _confirmed += len(completed)
            ranges = list(_ranges)
        _error = None
        if ranges:
            try:
                _related = command('related', ranges=ranges)
                _warning = None
            except (OSError, RuntimeError, ValueError) as error:
                _warning = str(error)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        _error = str(error)
    finally:
        with _lock:
            _timer = None
    try:
        if _error or _sending or command('pending'):
            resume(30 if _error else 1)
    except (OSError, RuntimeError, ValueError) as error:
        _error = str(error)
        resume(30)


def saved(record, rev, generation, error=None, *, db=None):
    if not WORK:
        return {}
    # The local append already committed. Never hide it if transfer admission fails.
    try:
        request = record['request']
        boundary = request.get('boundary')
        edge = boundary.get('edge') if isinstance(boundary, dict) else None
        ranges = [dict(row, field='territory', **({'edge': int(edge)} if edge else {}))
                  for row in record['ranges']]
        # Keep the rejected submission independently of a later successful
        # revalidation of the same reviewed edit. Neither receipt is replaced.
        item = dict(record, operationId='held-' + record['operationId']) if error else record
        result = command('queue', edit=item['operationId'], domain='territory', base=rev,
                         ranges=ranges, body=dict(record=item, generation=generation, error=error))
        if db is not None:
            with db:
                db.execute('DELETE FROM transfer_intent WHERE edit=?',(result['edit'],))
        with _lock:
            _sending.add(result['edit'])
            _ranges[:] = ranges
        resume()
        return dict(remote='pending', work=WORK, edit=result['edit'])
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        resume(30)
        return dict(remote='failed', work=WORK, transferError=str(exc))


def status():
    with _lock:
        return dict(work=WORK, pending=len(_sending), error=_error, confirmed=_confirmed,
                    related=_related, warning=_warning) if WORK else {}
