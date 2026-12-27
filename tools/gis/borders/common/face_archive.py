"""Immutable, independently readable territorial face editions."""
from base64 import b64encode, b64decode
import json
import re

from face_ownership import tables, decode, bounds, refresh_bounds, check_approval, change_stamp
from federation_boundary import USSR, edition_for
from history_sources import sha

ROOT = 'faces/soviet-union/'
INDEX = ROOT + 'manifest.json'
FIELDS = {'period': 'day,until,parent,members', 'owner': 'face,day,until,owners',
          'arc': 'arc,lhs,rhs,path'}


def pack(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def snapshot(db, revision):
    """Read one SQLite snapshot. Evidence stays in the private review journal."""
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('Expected immutable revision')
    with db:
        db.execute('BEGIN')
        edition = edition_for(revision, USSR, db)
        version = db.execute('SELECT generation,fingerprint FROM face_scope WHERE edition=?',
                             (edition,)).fetchone()
        if not version:
            raise ValueError('No prepared face edition')
        generation, fingerprint = version
        receipts = list(db.execute('SELECT generation,receipt FROM face_change WHERE edition=? ORDER BY generation',
                                   (edition,)))
        previous = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='face_origin'").fetchone():
            row = db.execute('SELECT approvals FROM face_origin WHERE edition=?', (edition,)).fetchone()
            if row:
                previous = json.loads(row[0])
        if [n for n, _ in receipts] != list(range(len(previous)+1, generation + 1)):
            raise ValueError('Incomplete face journal')
        for n, receipt in receipts:
            entry=json.loads(receipt)
            # Historical receipts remain bound to the edition that issued them.
            stamp=(change_stamp(entry['change'],entry['boundary']) if 'boundary' in entry else
                   sha(json.dumps([edition,n-1,entry['change']],sort_keys=True).encode()))
            check_approval(entry['request'],stamp)
        files = {}
        chunks = {}
        for name, fields in FIELDS.items():
            cursor = db.execute(f'SELECT {fields} FROM face_{name} WHERE edition=? ORDER BY 1,2', (edition,))
            while rows := cursor.fetchmany(4096):
                if name == 'arc':
                    rows = [[i, l, r, b64encode(path).decode('ascii')] for i, l, r, path in rows]
                data = pack(rows)
                key = f'{name}/{len(chunks.get(name, [])):05}.json'
                files[ROOT + key] = data
                chunks.setdefault(name, []).append(dict(file=key, sha256=sha(data), count=len(rows)))
        if chunks.keys() != FIELDS.keys():
            raise ValueError('Incomplete face edition')
        variants = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='face_variant'").fetchone():
            variants = [[i,s,e,b64encode(p).decode('ascii')] for i,s,e,p in db.execute(
                'SELECT arc,day,until,path FROM face_variant WHERE edition=? ORDER BY arc,day',(edition,))]
        if variants:
            files[ROOT+'variants.json'] = pack(variants)
        files[INDEX] = pack(dict(schemaVersion=1, parent=USSR, generation=generation,
                                 variants=sha(pack(variants)) if variants else None,
                                 fingerprint=fingerprint, chunks=chunks,
                                 approvals=previous + [sha(r.encode()) for _, r in receipts]))
        return files


def restore(db, revision, read):
    """Install only after all chunks of a pinned revision pass integrity checks."""
    raw = read(INDEX)
    meta = json.loads(raw)
    if (meta['schemaVersion'] != 1 or meta['parent'] != USSR or
            meta['chunks'].keys() != FIELDS.keys() or
            meta['generation'] != len(meta['approvals']) or
            not all(re.fullmatch('[a-f0-9]{64}', h) for h in [meta['fingerprint'], *meta['approvals']])):
        raise ValueError('Invalid territorial manifest')
    edition = 'faces:' + sha(raw)
    tables(db)
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS face_origin(edition TEXT PRIMARY KEY, approvals TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS face_alias(revision TEXT,parent TEXT,edition TEXT,PRIMARY KEY(revision,parent)) WITHOUT ROWID')
        existing = db.execute('SELECT edition FROM face_alias WHERE revision=? AND parent=?',
                              (revision, USSR)).fetchone()
        if existing and existing[0] != edition:
            raise ValueError('Existing local face edition conflicts with published revision')
        if not existing:
            db.execute('INSERT INTO face_alias VALUES (?,?,?)', (revision, USSR, edition))
        if db.execute('SELECT 1 FROM face_origin WHERE edition=?', (edition,)).fetchone():
            return edition
        for name in FIELDS:
            if not meta['chunks'][name]:
                raise ValueError('Missing face data')
            for i, item in enumerate(meta['chunks'][name]):
                key = f'{name}/{i:05}.json'
                if item['file'] != key:
                    raise ValueError('Unexpected face chunk')
                data = read(ROOT + key)
                if sha(data) != item['sha256']:
                    raise ValueError('Corrupt face chunk: ' + key)
                rows = json.loads(data)
                if not rows or len(rows) != item['count']:
                    raise ValueError('Invalid chunk size')
                if name == 'arc':
                    arcs = []
                    for arc, left, right, encoded in rows:
                        path = b64decode(encoded, validate=True)
                        arcs.append((edition, arc, left, right, path, *bounds(decode(path))))
                    db.executemany('INSERT INTO face_arc VALUES (?,?,?,?,?,?,?,?,?)', arcs)
                else:
                    db.executemany(f'INSERT INTO face_{name} VALUES (?,?,?,?,?)',
                                   ((edition, *row) for row in rows))
        if meta['variants']:
            data=read(ROOT+'variants.json')
            if sha(data)!=meta['variants']:
                raise ValueError('Corrupt dated boundaries')
            ends={}
            for arc,s,e,p in json.loads(data):
                if s>e or s<=ends.get(arc,''):
                    raise ValueError('Overlapping dated boundaries')
                ends[arc]=e
                db.execute('INSERT INTO face_variant VALUES(?,?,?,?,?)',(edition,arc,s,e,b64decode(p,validate=True)))
            for arc in ends:
                refresh_bounds(db,edition,arc)
        db.execute('INSERT INTO face_scope VALUES (?,?,?)', (edition, meta['generation'], meta['fingerprint']))
        db.execute('INSERT INTO face_origin VALUES (?,?)', (edition, json.dumps(meta['approvals'])))
    return edition


def verify_edition(revision, expected):
    """Check actual archive bytes and reconstruct with no recipe or country tables."""
    import sqlite3
    from contextlib import closing
    from workbench import review
    with review.Reader(revision) as reader, closing(sqlite3.connect(':memory:')) as empty:
        reader.prefetch([], paths=list(expected))
        if reader.blob(INDEX) != expected[INDEX]:
            raise ValueError('Unexpected territorial manifest')
        restore(empty, revision, reader.blob)
        if snapshot(empty, revision) != expected:
            raise ValueError('Restored territorial data differs')


def check_publishable(revision):
    """Do not release a graph across another workbench writer's outstanding edits."""
    from contextlib import closing
    import sqlite3
    from workbench import review
    from federation import REPUBLICS
    from workbench.editing import pending, queue_path
    from workbench import edit_payloads
    head,state=review.heads()
    if head!=revision or state['remote']!=revision or pending(review.git):
        raise ValueError('작업판 또는 원격 판이 달라졌습니다. 동기화 상태를 확인하세요.')
    path=queue_path(review.git)
    if path.exists():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as journal:
            for record,payload in journal.execute('SELECT record,payload FROM changesets WHERE revision IS NULL'):
                if any(c['id'] in REPUBLICS or c['id']==USSR for c in json.loads(edit_payloads.read(journal,payload))['changes']):
                    raise ValueError('소련 관련 검수 변경이 대기 중입니다. '+record)


def store(db, revision, *, publish=False):
    """Prepare an immutable candidate and optionally publish that exact snapshot."""
    import subprocess
    from workbench.editing import APP

    def run(**request):
        result = subprocess.run(['node', 'tools/data/face-edition.mjs'], cwd=APP,
                                input=pack(dict(base=revision, **request)), stdout=subprocess.PIPE, check=True)
        # The runtime publisher emits remote verification progress first.
        return json.loads(result.stdout.splitlines()[-1])

    if publish:
        check_publishable(revision)
    files = snapshot(db, revision)
    candidate = run(action='prepare', files={k:b64encode(v).decode('ascii') for k,v in files.items()})
    verify_edition(candidate['revision'], files)
    if not publish or candidate['revision']==revision:
        return candidate
    with db:
        db.execute('BEGIN')
        edition = edition_for(revision, USSR, db)
        current = db.execute('SELECT generation,fingerprint FROM face_scope WHERE edition=?',
                             (edition,)).fetchone()
        meta = json.loads(files[INDEX])
        if current != (meta['generation'],meta['fingerprint']):
            raise ValueError('Face edition changed during preparation')
    check_publishable(revision)
    result = run(action='publish', source=candidate['revision'])
    verify_edition(result['revision'], files)
    return result
