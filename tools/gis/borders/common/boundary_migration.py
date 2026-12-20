"""Prepare an immutable workbench edition by exact Git revision.

The runtime stays pinned. A single SQLite transaction switches readers only
after the modern cohort is complete. Historical cohorts can then be appended.
"""
import argparse
from datetime import date, timedelta
import json
from contextlib import closing, contextmanager
from functools import lru_cache
import sqlite3
import re
import time

from boundary_graph import Binding, Compiler, Graph, schema
from history_sources import ROOT, database, git

STORE = ROOT/'.pando-store'
GRAPH = STORE/'boundary-recipes.sqlite'
FREEZE = STORE/'modern-boundary-freeze.json'


def catalog(reader):
    index = json.loads(reader.blob('index.json'))
    assets = {(a['id'],a['version']):a for a in index['geometryAssets']}
    result = []
    for row in index['readIndex']['records']['geometryBindings']:
        ref = row['geometryRef']
        a = assets[ref['id'],ref['version']]
        result.append((Binding(row['objectRef']['id'],row.get('validFrom') or '',
                              row.get('validTo') or '',a['contentSha256']),a))
    return result


def modern(rows):
    pairs = [(b.owner,b.content) for b,_ in rows if not b.end]
    if not pairs or len(dict(pairs)) != len(pairs):
        raise ValueError('Expected one modern binding per object')
    return dict(pairs)


def staged(db, edition):
    return dict(db.execute("SELECT owner,content FROM boundary_binding WHERE edition=? AND end=''",(edition,)))


def stage(reader, source, db, edition, rows, cohort):
    """Only materialize missing geometry. Keep completed scopes on retry."""
    graph = Graph(db)
    compiler = Compiler(graph)
    source.db = reader
    source.packs = {}
    ready = {h for h, in db.execute('SELECT content FROM boundary_shape')}
    versions = {Binding(*row) for row in db.execute(
        'SELECT owner,start,end,content FROM boundary_binding WHERE edition=?',(edition,))}
    missing = [(b,a) for b,a in rows if b not in versions]
    if any(b.content not in ready for b,_ in missing):
        compiler.resume(edition)
        inherited={b.content for b,_ in missing if b.content in ready}
        if inherited:
            compiler.resume(edition,inherited)
    count = 0
    for n in range(0,len(missing),12):
        batch = missing[n:n+12]
        reader.prefetch([spec for b,a in batch if b.content not in ready
                         for spec in [a,*a.get('arcPacks',[])]])
        with db:
            db.execute('BEGIN IMMEDIATE')
            if cohort=='history' and db.execute("SELECT v FROM state WHERE k='active'").fetchone()!=(edition,):
                raise ValueError('Active edition changed during historical import')
            for b,a in batch:
                if b.content not in ready:
                    source.packs.update({p['sha256']:p for p in a.get('arcPacks',[])})
                    shape = source.restore(a)
                    compiler.convert(b.content,shape,reader.rev+':'+b.content)
                    ready.add(b.content)
                    count += 1
                graph.bind(edition,b)
        if n%120==0:
            print(cohort,n+len(batch),len(missing),flush=True)
    return dict(cohort=cohort,added=len(missing),converted=count,edges=len(compiler.segments))


def set_active(db, edition, expected, previous):
    if staged(db,edition) != expected:
        raise ValueError('Incomplete or stale modern cohort')
    current = db.execute("SELECT v FROM state WHERE k='active'").fetchone()
    if (current[0] if current else None) != previous:
        raise ValueError('Active edition changed')
    db.execute("INSERT OR REPLACE INTO state VALUES ('active',?)",(edition,))
    db.execute("INSERT OR REPLACE INTO state VALUES ('source',?)",(edition,))


def historical_splits(existing, incoming, owners):
    """Allow only explicit, gapless subdivisions of a closed interval."""
    splits = {}
    additions = incoming.keys() - existing.keys()
    for key in existing.keys() - incoming.keys():
        owner, start, end = key
        if owner not in owners or not start or not end:
            raise ValueError('Changed scope or time window requires explicit re-binding')
        parts = sorted(k for k in additions if k[0] == owner and start <= k[1] <= end)
        cursor = start
        for _, left, right in parts:
            if left != cursor or not left <= right <= end:
                raise ValueError('Invalid split coverage')
            cursor = (date.fromisoformat(right) + timedelta(days=1)).isoformat()
        if len(parts) < 2 or parts[-1][2] != end:
            raise ValueError('Incomplete split coverage')
        splits[key] = parts
    return splits


def check_modern_delta(before, after, approvals):
    """An inherited Git revision alone does not approve a new coastline."""
    if before.keys()!=after.keys():
        raise ValueError('Modern scope changed')
    required={f'{owner}={before[owner]}:{value}' for owner,value in after.items()
              if before[owner]!=value}
    if set(approvals)!=required:
        changed=sorted(k for k in before if before[k]!=after[k])
        raise ValueError('Modern geometry requires reviewed old and new hashes: '+', '.join(changed))


def sync(reader, source, db, edition, rows, owners=(), approvals=()):
    """Reconcile a newer work tip by identity. Never remove an unselected period."""
    if FREEZE.exists() or not edition:
        raise ValueError('Finish modern transition first')
    tip=git('rev-parse','refs/remotes/origin/work/active').decode().strip()
    if reader.rev!=tip:
        raise ValueError('Select the current fetched work tip')
    prior=db.execute("SELECT v FROM state WHERE k='source'").fetchone()
    origin=prior[0] if prior else edition
    git('merge-base','--is-ancestor',origin,reader.rev)
    existing={(owner,start,end):h for owner,start,end,h in db.execute(
        'SELECT owner,start,end,content FROM boundary_binding WHERE edition=?',(edition,))}
    incoming={(b.owner,b.start,b.end):(b,a) for b,a in rows}
    check_modern_delta(staged(db,edition),modern(rows),approvals)
    if len(incoming)!=len(rows):
        raise ValueError('Changed scope or time window requires explicit re-binding')
    splits=historical_splits(existing,incoming,owners)
    changes=[incoming[k] for k,h in existing.items() if k in incoming and incoming[k][0].content!=h]
    changes.extend(incoming[k] for parts in splits.values() for k in parts)
    compiler=Compiler(Graph(db))
    if changes:
        compiler.resume(edition)
    source.db=reader
    source.packs={}
    reader.prefetch([p for _,a in changes for p in [a,*a.get('arcPacks',[])]])
    with db:
        db.execute('BEGIN IMMEDIATE')
        current=db.execute("SELECT v FROM state WHERE k='active'").fetchone()
        if current!=(edition,) or prior!=db.execute("SELECT v FROM state WHERE k='source'").fetchone():
            raise ValueError('Work edition changed')
        for key in splits:
            removed=db.execute('DELETE FROM boundary_binding WHERE edition=? AND owner=? AND start=? AND end=? AND content=?',
                               (edition,*key,existing[key]))
            if removed.rowcount!=1:
                raise ValueError('Review changed during split')
        for binding,asset in changes:
            if not db.execute('SELECT 1 FROM boundary_shape WHERE content=?',(binding.content,)).fetchone():
                source.packs.update({p['sha256']:p for p in asset.get('arcPacks',[])})
                compiler.convert(binding.content,source.restore(asset),reader.rev+':'+binding.content)
            key=(binding.owner,binding.start,binding.end)
            if key not in existing:
                compiler.graph.bind(edition,binding)
                continue
            result=db.execute('UPDATE boundary_binding SET content=? WHERE edition=? AND owner=? AND start=? AND end=? AND content=?',
                              (binding.content,edition,*key,existing[key]))
            if result.rowcount!=1:
                raise ValueError('Review changed during sync')
        db.execute("INSERT OR REPLACE INTO state VALUES ('source',?)",(reader.rev,))
    return [b.owner for b,_ in changes]


@lru_cache(1)
def _connection(path):
    return sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,check_same_thread=False)


@lru_cache(1)
def _reader(path):
    # The bounded line cache is keyed by immutable coordinate versions.
    # Always resolve the current edition and dated uses again on a new draft.
    return Graph(_connection(path))


def active_geometry(content, path=GRAPH):
    """Read the exact WGS84 coordinates of converted shapes by immutable identity."""
    if not path.exists():
        return None
    db = _connection(path)
    found = db.execute("""SELECT 1 FROM boundary_binding
        WHERE edition=(SELECT v FROM state WHERE k='active') AND content=? LIMIT 1""",
        (content,)).fetchone()
    return _reader(path).compose(content) if found else None


def modern_reference(reader, owner, content, path=GRAPH):
    """Never turn a comparison edition into an approved modern donor."""
    if getattr(reader,'LIB',None)!=str(ROOT) or not path.exists():
        return content
    db=_connection(path)
    result=db.execute("""SELECT b.content FROM state s LEFT JOIN boundary_binding b
         ON b.edition=s.v AND b.owner=? AND b.end='' WHERE s.k='active'""",(owner,)).fetchone()
    if not result:
        return content
    if not result[0]:
        raise ValueError('승인된 현대 경계가 없습니다: '+owner)
    return result[0]


def require_reference(reader,owner,content):
    if modern_reference(reader,owner,content)!=content:
        raise ValueError('기준판과 다른 현대선입니다. 최신 작업판과 대조하세요: '+owner)


def project_shared_draft(chosen,old,new,path=GRAPH):
    """Use the stored seam when the edit fits one span with fixed endpoints.

    Ring origins and inserted anchors may split the source across several
    spans. Those cases use the workbench's existing geometric junction edit.
    """
    if not chosen or not path.exists() or tuple(old[0])!=tuple(new[0]) or tuple(old[-1])!=tuple(new[-1]):
        return {}
    db=_connection(path)
    current=db.execute("SELECT v FROM state WHERE k='active'").fetchone()
    if not current:
        return {}
    graph=_reader(path)
    hits={}
    for target in chosen:
        h=target['hash']
        if h not in hits:
            hits[h]=graph.locate(h,old)
    if len(set(hits.values()))!=1 or None in hits.values():
        return {}
    version,lo,hi,direction=next(iter(hits.values()))
    start=min(t['start'] for t in chosen)
    end=max((t['end'] or '9999-12-31') for t in chosen)
    end='' if end=='9999-12-31' else end
    requested={Binding(t['id'],t['start'],t['end'],t['hash']) for t in chosen}
    actual={b for b,i,j in graph.uses(current[0],version,start,end)
            if min(i,j)<hi and max(i,j)>lo}
    if not requested.issubset(actual):
        return {}
    for other in actual-requested:
        if any(other.start<=(b.end or '9999-12-31') and b.start<=(other.end or '9999-12-31')
               for b in requested):
            raise ValueError('같은 기간에 연결된 경계가 누락되었습니다: '+other.owner)
    if actual!=requested:
        return {}
    edits=graph.propose(current[0],version,lo,hi,new[::direction],start,end,
                        {b.owner for b in requested})
    return {b.content:shape for b,shape in edits.items()}


@contextmanager
def review_reader(source, revision):
    """Do not replace the active workbench reader during a queued save."""
    previous = getattr(source.display, 'reader', None)
    with source.Reader(revision) as reader:
        reader.packs = {}
        source.display.reader = reader
        try:
            yield reader
        finally:
            if previous is None:
                del source.display.reader
            else:
                source.display.reader = previous


def update_review(command, revision, payload):
    """Re-index only reviewed intervals after the storage commit, before dequeue."""
    if not GRAPH.exists() or str(ROOT)!=command[2]:
        return
    from workbench import review as source
    with closing(database(GRAPH)) as db,review_reader(source,revision) as reader:
        row=db.execute("SELECT v FROM state WHERE k='active'").fetchone()
        if not row:
            return
        edition=row[0]
        targets={(c['id'],c['start'],c['end']):c['hash'] for c in payload['changes']}
        proofs={(c['id'],c['start'],c['end']):payload['evidence'][c['key']] for c in payload['changes']}
        selected=[(b,a) for b,a in catalog(reader) if (b.owner,b.start,b.end) in targets]
        if len(selected)!=len(targets):
            raise ValueError('Review interval changed')
        schema(db)
        compiler=Compiler(Graph(db))
        compiler.resume(edition,targets.values())
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT v FROM state WHERE k='active'").fetchone()!=row:
                raise ValueError('Active edition changed during save')
            for binding,asset in selected:
                key=(binding.owner,binding.start,binding.end)
                previous=db.execute('SELECT content FROM boundary_binding WHERE edition=? AND owner=? AND start=? AND end=?',
                                    (edition,*key)).fetchone()
                if not previous or previous[0]==binding.content:
                    continue
                if previous[0]!=targets[key]:
                    raise ValueError('Stale boundary recipe for '+binding.owner)
                if not db.execute('SELECT 1 FROM boundary_shape WHERE content=?',(binding.content,)).fetchone():
                    reader.packs.update({p['sha256']:p for p in asset.get('arcPacks',[])})
                    compiler.convert(binding.content,source.restore(asset),revision+':'+binding.content)
                db.execute('UPDATE boundary_binding SET content=? WHERE edition=? AND owner=? AND start=? AND end=?',
                           (binding.content,edition,*key))
                proof=proofs[key]
                if proof.get('comparison',{}).get('arcSha256') and 'parameters' in proof:
                    compiler.graph.decision(binding,proof,revision)


def migrate(args):
    from workbench import review as source
    if not re.fullmatch('[0-9a-f]{40}',args.revision):
        raise ValueError('An explicit immutable work revision is required')
    started = time.monotonic()
    with source.Reader(args.revision) as reader:
        rows = catalog(reader)
        expected = modern(rows)
        db = database(GRAPH)
        schema(db)
        db.execute('PRAGMA journal_mode=WAL')
        previous = db.execute("SELECT v FROM state WHERE k='active'").fetchone()
        previous = previous[0] if previous else None
        if args.scope=='sync':
            print('Updated bindings:',sync(reader,source,db,previous,rows,args.owner or (),args.approved_modern or ()))
            db.close()
            return
        if args.scope in ('activate','rollback'):
            with db:
                db.execute('BEGIN IMMEDIATE')
                if args.scope=='activate':
                    frozen=json.loads(FREEZE.read_text(encoding='utf8'))
                    if frozen['revision']!=args.revision or frozen['modern']!=expected:
                        raise ValueError('Wrong frozen edition')
                    if previous!=args.revision:
                        db.execute("INSERT OR REPLACE INTO state VALUES ('rollback',?)",(previous or '',))
                    set_active(db,args.revision,expected,previous)
                else:
                    if previous!=args.revision:
                        raise ValueError('Active edition changed')
                    target=db.execute("SELECT v FROM state WHERE k='rollback'").fetchone()
                    db.execute("DELETE FROM state WHERE k='active'")
                    if target and target[0]:
                        db.execute("INSERT INTO state VALUES ('active',?)",target)
            db.close()
            return
        if args.scope=='modern':
            if previous==args.revision:
                raise ValueError('This edition is already active')
            freeze = json.loads(FREEZE.read_text(encoding='utf8'))
            if freeze['revision']!=args.revision or freeze['modern']!=expected:
                raise ValueError('Modern transition no longer matches approved source')
            edition = args.revision
            chosen = [(b,a) for b,a in rows if not b.end]
        else:
            tip=db.execute("SELECT v FROM state WHERE k='source'").fetchone()
            if not previous or tip!=(args.revision,) or staged(db,previous)!=expected:
                raise ValueError('Activate the matching modern cohort first')
            edition = previous
            chosen = [(b,a) for b,a in rows if b.end and (not args.owner or b.owner in args.owner)]
            if not chosen:
                raise ValueError('Empty historical cohort')
        stats = stage(reader,source,db,edition,chosen,args.scope)
        print(json.dumps(dict(**stats,edition=edition,elapsed=round(time.monotonic()-started,2),
                              bytes=db.execute('PRAGMA page_count').fetchone()[0]*db.execute('PRAGMA page_size').fetchone()[0])))
        db.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('scope',choices=['modern','history','activate','rollback','sync'])
    parser.add_argument('revision')
    parser.add_argument('--owner',action='append')
    parser.add_argument('--approved-modern',action='append',metavar='OWNER=OLD_SHA256:NEW_SHA256',
                        help='For sync only, accept this reviewed modern geometry change')
    migrate(parser.parse_args())
