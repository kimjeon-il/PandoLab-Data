"""Compile dated federation membership into the workbench shared boundary graph."""
from contextlib import closing
from datetime import timedelta
import json
import re

from boundary_graph import Compiler, Graph, digest_geometry, interval_dates, schema
from boundary_migration import GRAPH, catalog, review_reader
from history_sources import database
from federation_boundary import edition_for, installed, USSR

REPUBLICS = frozenset({
    'ARM', 'AZE', 'BLR', 'EST', 'GEO', 'KAZ', 'KGZ', 'LTU', 'LVA',
    'MDA', 'RUS', 'TJK', 'TKM', 'UKR', 'UZB',
    'state:soviet-union-karelo-finnish-ssr', 'state:soviet-union-transcaucasian-sfsr',
})


def periods(records, bindings, parent, included):
    """Resolve by runtime object identity. Child membership may end inside a shape binding."""
    relations = [(row['objectRef']['id'], *interval_dates(row.get('validFrom'), row.get('validTo')))
                 for row in records['parentRelations'] if row['parentId'] == parent
                 and row['objectRef']['id'] in included]
    by_owner = {}
    for b in bindings:
        if b.owner == parent or any(k == b.owner for k, _, _ in relations):
            by_owner.setdefault(b.owner, []).append((*interval_dates(b.start, b.end), b))
    spans = []
    for owner, begin, end in relations:
        for lo, hi, b in by_owner.get(owner, []):
            if lo <= end and hi >= begin:
                spans.append((max(begin, lo), min(end, hi), b))
    if not spans or parent not in by_owner:
        raise ValueError('Missing federation scope')
    previous = None
    day = timedelta(days=1)
    for first, last, outer in sorted(by_owner[parent], key=lambda x: x[0]):
        if previous is not None and previous >= first:
            raise ValueError('Overlapping federation periods')
        previous = last
        stops = {first, last + day}
        for lo, hi, _ in spans:
            if first < lo <= last:
                stops.add(lo)
            if first <= hi < last:
                stops.add(hi + day)
        for _, lo, hi in relations:
            if first < lo <= last:
                stops.add(lo)
            if first <= hi < last:
                stops.add(hi + day)
        cuts = sorted(stops)
        for start, next_start in zip(cuts, cuts[1:]):
            expected = [k for k, lo, hi in relations if lo <= start <= hi]
            members = [b for lo, hi, b in spans if lo <= start <= hi]
            if not members or sorted(expected) != sorted(b.owner for b in members) or len(set(expected)) != len(expected):
                raise ValueError(f'Incomplete or ambiguous membership at {start}: {expected}')
            yield start.isoformat(), (next_start-day).isoformat(), outer, members


def compile_scope(revision, *, progress=None):
    parent = USSR
    import sys
    from pathlib import Path
    workbench = str(Path(__file__).resolve().parent / 'workbench')
    if workbench not in sys.path:
        sys.path.insert(0, workbench)
    from workbench import review
    if not re.fullmatch('[0-9a-f]{40}', revision):
        raise ValueError('Expected immutable data revision')
    edition = edition_for(revision, parent)
    with review_reader(review, revision) as reader, closing(database(GRAPH)) as db:
        from face_archive import INDEX, restore
        if INDEX in review.stored_objects(revision):
            reader.prefetch([], paths=[INDEX])
            manifest = json.loads(reader.blob(INDEX))
            from face_archive import ROOT
            if manifest['variants']:
                reader.prefetch([], paths=[ROOT+'variants.json'])
            reader.prefetch([], paths=[ROOT + item['file'] for group in manifest['chunks'].values()
                                       for item in group])
            return restore(db, revision, reader.blob)
        schema(db)
        reader.prefetch([], paths=['index.json'])
        records = json.loads(reader.blob('index.json'))['readIndex']['records']
        assets = dict(catalog(reader))
        timeline = list(periods(records, assets, parent, REPUBLICS))
        # An unrelated map commit does not invalidate this topology.
        db.execute("CREATE TABLE IF NOT EXISTS face_alias(revision TEXT,parent TEXT,edition TEXT,PRIMARY KEY(revision,parent)) WITHOUT ROWID")
        if installed(db):
            for (candidate,) in db.execute("SELECT edition FROM face_scope ORDER BY edition"):
                if not candidate.startswith('federation:'+parent+':'):
                    continue
                expected={(s,e,o.content,b.owner,b.content) for s,e,o,ms in timeline for b in ms}
                actual=set(db.execute("SELECT start,end,output,owner,content FROM federation_member WHERE edition=? AND parent=?",(candidate,parent)))
                if actual==expected:
                    with db:
                        db.execute("INSERT OR IGNORE INTO face_alias VALUES(?,?,?)",(revision,parent,candidate))
                    return candidate
        children = list(dict.fromkeys(b for _, _, _, members in timeline for b in members))
        parents = list(dict.fromkeys(b for _, _, b, _ in timeline))
        graph = Graph(db)
        compiler = Compiler(graph)
        ordered = children + parents
        existing = {b.content for b in ordered if db.execute(
            'SELECT 1 FROM boundary_shape WHERE content=?', (b.content,)).fetchone()}
        missing = {b.content: assets[b] for b in ordered if b.content not in existing}
        if missing:
            compiler.resume(edition, existing)
        reader.prefetch([p for a in missing.values() for p in [a, *a.get('arcPacks', [])]])
        if progress:
            progress('Periods, members, outputs, new resources:', len(timeline), len(children), len(parents), len(missing))
        db.execute('PRAGMA wal_autocheckpoint=65536')
        for i, b in enumerate(ordered):
            if b.content not in missing:
                continue
            asset = missing.pop(b.content)
            reader.packs.update({p['sha256']: p for p in asset.get('arcPacks', [])})
            shape = review.restore(asset)
            with db:
                db.execute('BEGIN IMMEDIATE')
                if not db.execute('SELECT 1 FROM boundary_shape WHERE content=?', (b.content,)).fetchone():
                    compiler.convert(b.content, shape, revision + ':' + b.content)
                elif digest_geometry(graph.compose(b.content)) != digest_geometry(shape):
                    raise ValueError('Concurrent recipe mismatch')
            if progress and i % 20 == 0:
                progress('Converted', i+1)
        return install(db, edition, parent, timeline, ordered)


def install(db, edition, parent, timeline, ordered):
    graph = Graph(db)
    from face_ownership import build, tables
    tables(db)
    if db.execute('SELECT 1 FROM face_scope WHERE edition=?',(edition,)).fetchone():
        return edition
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""CREATE TABLE IF NOT EXISTS federation_member(
            edition TEXT, parent TEXT, start TEXT, end TEXT, output TEXT,
            owner TEXT, content TEXT, PRIMARY KEY(edition,parent,start,owner)) WITHOUT ROWID""")
        db.execute('CREATE INDEX IF NOT EXISTS federation_output ON federation_member(output)')
        db.execute('CREATE INDEX IF NOT EXISTS federation_input ON federation_member(content)')
        db.execute('DELETE FROM federation_member WHERE edition=?', (edition,))
        db.execute('DELETE FROM boundary_binding WHERE edition=?', (edition,))
        for binding in ordered:
            graph.bind(edition, binding)
        db.executemany('INSERT INTO federation_member VALUES (?,?,?,?,?,?,?)',
            ((edition, parent, start, end, outer.content, child.owner, child.content)
             for start, end, outer, members in timeline for child in members))
    build(db, edition)
    return edition


def refresh_after_save(db, revision, targets):
    """Update only when a saved input belongs to a converted federation."""
    if not installed(db):
        return
    for (owner, start, end), content in targets.items():
        if owner != USSR and owner not in REPUBLICS:
            continue
        if db.execute("""SELECT 1 FROM federation_member
            WHERE parent=? AND ((owner=? AND content=?) OR (parent=? AND output=?)) LIMIT 1""",
            (USSR, owner, content, owner, content)).fetchone():
            compile_scope(revision)
            return


if __name__ == '__main__':
    import sys
    print(compile_scope(sys.argv[1], progress=print))

