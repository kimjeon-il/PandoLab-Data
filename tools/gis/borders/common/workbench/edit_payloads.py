"""Lossless shared payloads for the append-only world edit journal."""
from hashlib import sha256
import zlib


def initialize(db, *, archive=False):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='edit_parts'").fetchone():
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='edit_parts'").fetchone():
            return
        _schema(db)
        # Upgrade existing journals in the same transaction as the schema.
        # Keep rowid (queue order), revision, receipts and all other fields.
        sources = [('changesets','payload')] if archive else [('edits','body'),('pending_edits','body')]
        for table, field in sources:
            for rid, in db.execute(f'SELECT rowid FROM {table} ORDER BY rowid').fetchall():
                text, = db.execute(f'SELECT {field} FROM {table} WHERE rowid=?', (rid,)).fetchone()
                key = store(db, text)
                if read(db, key) != text.encode('utf-8'):
                    raise ValueError('Cannot verify converted edit')
                db.execute(f'UPDATE {table} SET {field}=? WHERE rowid=?', (key, rid))


def _schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS edit_blocks(key BLOB PRIMARY KEY, packed BLOB NOT NULL) WITHOUT ROWID')
    db.execute('''CREATE TABLE IF NOT EXISTS edit_parts(
        body BLOB, ordinal INTEGER, block BLOB NOT NULL REFERENCES edit_blocks(key),
        PRIMARY KEY(body,ordinal)) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS edit_block_users ON edit_parts(block)')


def chunks(data):
    # Anchor to a recurring coordinate suffix so an inserted point only
    # changes nearby blocks. Bound the size for non-coordinate payloads.
    start = 0
    while start < len(data):
        end = data.find(b'99, ', start + 8192, start + 65536)
        stop = end + 4 if end >= 0 else start + 65536
        yield data[start:stop]
        start = stop


def store(db, text):
    if not db.in_transaction:
        raise RuntimeError('Edit blocks must be written in the edit transaction')
    data = text.encode('utf-8')
    key = sha256(data).digest()
    if db.execute('SELECT 1 FROM edit_parts WHERE body=? LIMIT 1', (key,)).fetchone():
        return key
    for i, chunk in enumerate(chunks(data)):
        block = sha256(chunk).digest()
        if not db.execute('SELECT 1 FROM edit_blocks WHERE key=?', (block,)).fetchone():
            db.execute('INSERT INTO edit_blocks VALUES (?,?)', (block, zlib.compress(chunk, 1)))
        db.execute('INSERT INTO edit_parts VALUES (?,?,?)', (key, i, block))
    return key


def read(db, key):
    rows = db.execute('''SELECT packed FROM edit_parts JOIN edit_blocks ON key=block
                         WHERE body=? ORDER BY ordinal''', (key,))
    data = b''.join(zlib.decompress(packed) for packed, in rows)
    if sha256(data).digest() != key:
        raise ValueError('Missing or corrupt world edit payload')
    return data


def release(db, key):
    # Only a queued conflict can lose its last reference during replay.
    if db.execute('SELECT 1 FROM edits WHERE body=? UNION ALL SELECT 1 FROM pending_edits WHERE body=? LIMIT 1',
                  (key, key)).fetchone():
        return
    blocks = db.execute('SELECT block FROM edit_parts WHERE body=?', (key,)).fetchall()
    db.execute('DELETE FROM edit_parts WHERE body=?', (key,))
    db.executemany('DELETE FROM edit_blocks WHERE key=? AND NOT EXISTS (SELECT 1 FROM edit_parts WHERE block=edit_blocks.key)', blocks)


def queue(db, stamp, rev, text, error=None):
    db.execute('BEGIN IMMEDIATE')
    if not db.execute('SELECT 1 FROM pending_edits WHERE stamp=?', (stamp,)).fetchone():
        db.execute('INSERT INTO pending_edits VALUES (?,?,?,?)', (stamp, rev, store(db, text), error))
