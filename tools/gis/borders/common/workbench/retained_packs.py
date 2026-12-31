"""Deduplicate sealed retry bytes without re-encoding them or publishing drafts."""
import gzip
import hashlib
import json


def _has(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _schema(db):
    # The caller owns the candidate's transaction. executescript would commit it.
    db.execute('''CREATE TABLE IF NOT EXISTS retained_pack_piece(
        digest TEXT PRIMARY KEY, body BLOB, source TEXT, object TEXT, offset INTEGER, length INTEGER,
        CHECK(body IS NOT NULL OR (source IS NOT NULL AND object IS NOT NULL
                                  AND offset IS NOT NULL AND length IS NOT NULL)))''')
    db.execute('''CREATE TABLE IF NOT EXISTS retained_pack_span(
        edition INTEGER, object TEXT, ordinal INTEGER, digest TEXT NOT NULL REFERENCES retained_pack_piece,
        PRIMARY KEY(edition,object,ordinal),
        FOREIGN KEY(edition,object) REFERENCES prepared_pack ON DELETE CASCADE) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS retained_pack_refs ON retained_pack_span(digest)')
    db.execute('''CREATE TRIGGER IF NOT EXISTS retained_pack_gc AFTER DELETE ON retained_pack_span BEGIN
        DELETE FROM retained_pack_piece WHERE digest=OLD.digest AND NOT EXISTS
          (SELECT 1 FROM retained_pack_span WHERE digest=OLD.digest);
        END''')


def _lengths(db, edition):
    # A pack can contain bytes outside the world. Neither these bytes nor the
    # descriptor go to the network. Exact stored offsets only set cut points.
    packed, = db.execute('SELECT packed FROM prepared_edition WHERE edition=?', (edition,)).fetchone()
    entries = json.loads(gzip.decompress(packed))['locations']
    omitted = {(obj, offset) for obj, offset in db.execute(
        'SELECT object,offset FROM prepared_slice WHERE edition=?', (edition,))}
    by_pack = {}
    for entry in entries.values():
        if entry.get('edition'):
            continue
        for part in entry.get('blocks', (entry,)):
            if part.get('original') or part.get('origin'):
                continue
            obj, offset = part['object'], part['offset']
            if (obj, offset) not in omitted:
                by_pack.setdefault(obj, {})[offset] = part['length']
    return by_pack


def compress_packs(source, target, protected):
    """Copy all prepared payloads. Do not change the source or prepared_slice."""
    _schema(target)
    prior = bool(_has(source, 'retained_pack_span'))
    # Freeze exact remote locations. A future receipt for the same plaintext
    # may correspond to a different gzip stream and must not replace this one.
    remote = {}
    if _has(source, 'encoded_restore'):
        remote = {digest: (None, origin, obj, offset, length)
                  for digest, origin, obj, offset, length in source.execute('''
                      SELECT encoded,source,object,offset,length
                      FROM encoded_restore JOIN block_restore USING(sha) WHERE verified>0''')}
    seen = set()
    current = None
    put = 'INSERT INTO prepared_pack VALUES (?,?,?)'
    for edition, obj, body in source.execute('SELECT edition,object,body FROM prepared_pack ORDER BY edition,object'):
        key = edition, obj
        old = []
        if prior and not body:
            old = [r[0] for r in source.execute('''SELECT digest FROM retained_pack_span
                       WHERE edition=? AND object=? ORDER BY ordinal''', key)]
        if not old and (edition in protected or not body):
            target.execute(put, (*key, body))
            continue
        if old:
            digests = old
            for digest in old:
                if digest not in seen:
                    piece = source.execute('SELECT * FROM retained_pack_piece WHERE digest=?', (digest,)).fetchone()
                    if not piece:
                        raise ValueError('Missing prepared pack piece')
                    target.execute('INSERT INTO retained_pack_piece VALUES (?,?,?,?,?,?)', piece)
                    seen.add(digest)
        else:
            if current != edition:
                lengths = _lengths(source, edition)
                current = edition
            spans = sorted(lengths.get(obj, {}).items())
            if sum(n for _, n in spans) != len(body) or any(n < 1 for _, n in spans):
                # Unrecognized layout: retain the entire sealed remainder.
                target.execute(put, (*key, body))
                continue
            digests = []
            offset = 0
            view = memoryview(body)
            for _, size in spans:
                piece = view[offset:offset+size]
                offset += size
                digest = hashlib.sha256(piece).hexdigest()
                digests.append(digest)
                if digest not in seen:
                    location = remote.get(digest)
                    value = location if location and location[-1] == size else (piece, None, None, None, None)
                    target.execute('INSERT INTO retained_pack_piece VALUES (?,?,?,?,?,?)', (digest, *value))
                    seen.add(digest)
        target.execute(put, (*key, b''))
        target.executemany('INSERT INTO retained_pack_span VALUES (?,?,?,?)',
                           ((*key, i, digest) for i, digest in enumerate(digests)))
