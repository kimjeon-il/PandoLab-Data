"""Prepare an immutable workbench edition by exact remote revision.

The runtime stays pinned. A single SQLite transaction switches readers only
after the modern cohort is complete. Historical cohorts can then be appended.
"""
import argparse
import json
from contextlib import closing, contextmanager
from functools import lru_cache
import sqlite3
import subprocess
import re
import time

from boundary_graph import Binding, Compiler, Graph, interval_dates, schema
from history_sources import ROOT, database, remote

STORE = ROOT/'.pando-store'
GRAPH = STORE/'boundary-recipes.sqlite'
FREEZE = STORE/'modern-boundary-freeze.json'


def catalog(reader, selected=None):
    index = json.loads(reader.blob('index.json'))
    assets = {(a['id'],a['version']):a for a in index['geometryAssets']}
    result = []
    for row in index['readIndex']['records']['geometryBindings']:
        key = (row['objectRef']['id'], row.get('validFrom') or '', row.get('validTo') or '')
        if selected is not None and key not in selected:
            continue
        ref = row['geometryRef']
        a = assets[ref['id'],ref['version']]
        result.append((Binding(*key,a['contentSha256']),a))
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
        first, last = interval_dates(start, end)
        parts = sorted(k for k in additions if k[0] == owner
                       and first <= interval_dates(k[1], k[2])[0] <= last)
        cursor = first.toordinal()
        for _, left, right in parts:
            left_date, right_date = interval_dates(left, right)
            if left_date.toordinal() != cursor or not left_date <= right_date <= last:
                raise ValueError('Invalid split coverage')
            cursor = right_date.toordinal() + 1
        if len(parts) < 2 or cursor != last.toordinal() + 1:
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
    tip=remote('head')
    if reader.rev!=tip:
        raise ValueError('Select the current fetched work tip')
    prior=db.execute("SELECT v FROM state WHERE k='source'").fetchone()
    origin=prior[0] if prior else edition
    remote('ancestor',record=origin,revision=reader.rev)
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
    hit=graph.locate(chosen[0]['hash'],old)
    if hit is None:
        return {}
    version,lo,hi,direction=hit
    intervals=[interval_dates(t['start'],t['end']) for t in chosen]
    start=min(a for a,_ in intervals).isoformat()
    end=max(b for _,b in intervals).isoformat()
    requested={Binding(t['id'],t['start'],t['end'],t['hash']) for t in chosen}
    uses=[(b,min(i,j),max(i,j)) for b,i,j in graph.uses(current[0],version,start,end)
          if min(i,j)<hi and max(i,j)>lo]
    if any(i>lo or j<hi for _,i,j in uses):
        return {}
    actual={b for b,_,_ in uses}
    if not requested.issubset(actual):
        return {}
    for other in actual-requested:
        first,last=interval_dates(other.start,other.end)
        if any(first<=b_end and b_start<=last for b_start,b_end in intervals):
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
        selected=catalog(reader,targets)
        if len(selected)!=len(targets):
            raise ValueError('Review interval changed')
        after={(b.owner,b.start,b.end):b.content for b,_ in selected}
        schema(db)
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT v FROM state WHERE k='active'").fetchone()!=row:
                raise ValueError('Active edition changed during save')
            previous={key:record[0] for key in targets
                      if (record:=db.execute('SELECT content FROM boundary_binding WHERE edition=? AND owner=? AND start=? AND end=?',
                                             (edition,*key)).fetchone())}
            stale={key for key,content in previous.items()
                   if content!=targets[key] and content!=after[key]}
            if stale:
                origin=db.execute("SELECT v FROM state WHERE k='source'").fetchone()
                origin=origin[0] if origin else edition
                parent=remote('parent',revision=revision)
                remote('ancestor',record=origin,revision=parent)
                with source.Reader(origin) as prior_reader,source.Reader(parent) as parent_reader:
                    inherited={(b.owner,b.start,b.end):b.content for b,_ in catalog(prior_reader,stale)}
                    preimage={(b.owner,b.start,b.end):b.content for b,_ in catalog(parent_reader,stale)}
                for key in stale:
                    if preimage.get(key)!=targets[key]:
                        raise ValueError('Stale boundary recipe for '+key[0])
                    if inherited.get(key)==previous[key]:
                        continue
                    # Earlier approved reviews can also be the cache source.
                    # Reconcile only a provenance revision on the true parent
                    # history whose immutable binding proves the cached hash.
                    evidence=db.execute('SELECT DISTINCT evidence FROM boundary_decision WHERE owner=? AND start=? AND end=? AND content=?',
                                        (*key,previous[key])).fetchall()
                    verified=False
                    for (candidate,) in evidence:
                        if not re.fullmatch('[a-f0-9]{40}',candidate):
                            continue
                        try:
                            remote('ancestor',record=candidate,revision=parent)
                        except (ValueError,subprocess.CalledProcessError):
                            continue
                        with source.Reader(candidate) as accepted_reader:
                            versions={(b.owner,b.start,b.end):b.content for b,_ in catalog(accepted_reader,{key})}
                        if versions.get(key)==previous[key]:
                            verified=True
                            break
                    if not verified:
                        raise ValueError('Stale boundary recipe for '+key[0])
            compiler=Compiler(Graph(db))
            compiler.resume(edition,set(targets.values()) | set(previous.values()))
            for binding,asset in selected:
                key=(binding.owner,binding.start,binding.end)
                if key not in previous or previous[key]==binding.content:
                    continue
                if not db.execute('SELECT 1 FROM boundary_shape WHERE content=?',(binding.content,)).fetchone():
                    reader.packs.update({p['sha256']:p for p in asset.get('arcPacks',[])})
                    compiler.convert(binding.content,source.restore(asset),revision+':'+binding.content)
                db.execute('UPDATE boundary_binding SET content=? WHERE edition=? AND owner=? AND start=? AND end=?',
                           (binding.content,edition,*key))
                proof=proofs[key]
                if proof.get('comparison',{}).get('arcSha256') and 'parameters' in proof:
                    compiler.graph.decision(binding,proof,revision)
        from federation import refresh_after_save
        refresh_after_save(db, revision, targets)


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
        db.execute('PRAGMA journal_size_limit=8388608')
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
