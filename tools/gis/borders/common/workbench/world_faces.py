"""World topology workbench: immutable reads and approved edit journal."""
import base64
from functools import lru_cache
import hashlib
import json
import os
import sqlite3
import zlib
import subprocess
import threading
import uuid
from queue import LifoQueue
from contextlib import closing
from datetime import date,timedelta
from pathlib import Path

import numpy as np
import shapely as sh
from pyproj.enums import TransformDirection

from editing import APP
from storage_limits import cache_bytes, opening_journal
from workbench.source_cut import source_tokens
from workbench.boundary_restore import display_coordinates
from workbench import edit_payloads, map_sync


def check_approval(q,stamp):
    import re
    proof=q['approval']
    if (not q['reason'].strip() or proof.get('confirmed') is not True or
        proof.get('stamp')!=stamp or q.get('stamp')!=stamp or not proof.get('sources')):
        raise ValueError('A current approved preview and sources are required')
    for item in [*proof['sources'],proof['reference'],proof['visual']]:
        if not item.get('reference') or not re.fullmatch('[0-9a-f]{64}',item.get('sha256','')):
            raise ValueError('Missing source, comparison or visual evidence')

JOURNAL=map_sync.path()
class FaceWorker:
    def __init__(self):
        self.process=None
        self.sent={}

    def request(self,rev,action,params):
        if self.process is None or self.process.poll() is not None:
            self.process=subprocess.Popen(['node','--max-old-space-size=7000','tools/data/face-service.mjs'],
                cwd=APP,stdin=subprocess.PIPE,stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
            self.sent.clear()
        packet=dict(revision=rev,action=action,**params)
        if 'edits' in params and action!='prepare':
            stamps=tuple(e.get('journalBody',e['stamp']) for e in params['edits'])
            prior=self.sent.get(rev,())
            offset=0
            for a,b in zip(prior,stamps):
                if a!=b:break
                offset+=1
            if offset:
                packet.update(offset=offset,previous=stamps[offset-1],edits=params['edits'][offset:])
        for attempt in range(2):
            self.process.stdin.write(json.dumps(packet,allow_nan=False).encode()+b'\n')
            self.process.stdin.flush()
            data=self.process.stdout.readline()
            if not data:raise RuntimeError('Territorial projection stopped')
            response=json.loads(data)
            if 'error' not in response:
                if 'edits' in params and action!='prepare':
                    self.sent.pop(rev,None)
                    self.sent[rev]=stamps
                    if len(self.sent)>3:self.sent.pop(next(iter(self.sent)))
                return response['result']
            self.sent.pop(rev,None)
            if attempt or response['error']!='Missing edit prefix':raise ValueError(response['error'])
            packet=dict(revision=rev,action=action,**params)


# A pipe and its incremental edit prefix belong to the same worker. Reuse
# the warm worker first, starting the second only on concurrent requests.
_workers=LifoQueue(maxsize=2)
for _ in range(_workers.maxsize):
    _workers.put(FaceWorker())
_publisher=FaceWorker()
_publisher_lock=threading.Lock()
# Stored outlines never need the mutable topology. Keep the display pipe
# available while comparison and inspection occupy both workspace workers.
_outlines=FaceWorker()
_outline_lock=threading.Lock()


def call(rev,action,**params):
    if action=='geometry':
        with _outline_lock:
            return _outlines.request(rev,action,params)
    if action=='prepare':
        # Keep the immutable reader warm. Always send a complete, explicit
        # selection and build a fresh mutable overlay outside the UI pool.
        with _publisher_lock:
            return _publisher.request(rev,action,params)
    worker=_workers.get()
    try:
        return worker.request(rev,action,params)
    finally:
        _workers.put(worker)


_initialized=set()
_schema_lock=threading.Lock()


def journal(*,check_same_thread=True):
    JOURNAL.parent.mkdir(exist_ok=True,parents=True)
    with opening_journal(JOURNAL):
        db=sqlite3.connect(JOURNAL,timeout=15,check_same_thread=check_same_thread)
    try:
        db.execute('PRAGMA journal_size_limit=8388608')
        if not db.execute('PRAGMA page_count').fetchone()[0]:
            db.execute('PRAGMA auto_vacuum=INCREMENTAL')
        # A concurrent candidate can exceed SQLite's default 1000-page
        # trigger. Let its publisher checkpoint after the durable response
        # instead of making the next small interactive save do that work.
        db.execute('PRAGMA wal_autocheckpoint=8192')
        identity=(str(JOURNAL),JOURNAL.stat().st_ino)
        with _schema_lock:
            if identity not in _initialized:
                # Do not hold up readers while a different editor appends a large repair.
                # A busy live journal can switch modes on the next open.
                try:
                    db.execute('PRAGMA busy_timeout=250')
                    mode=db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):raise
                    mode=None
                finally:
                    db.execute('PRAGMA busy_timeout=15000')
                db.execute('CREATE TABLE IF NOT EXISTS edits(rev TEXT, generation INTEGER, body BLOB, PRIMARY KEY(rev,generation))')
                db.execute("CREATE TABLE IF NOT EXISTS pending_edits(stamp TEXT PRIMARY KEY, rev TEXT, body BLOB, error TEXT)")
                db.execute("""CREATE TABLE IF NOT EXISTS pending_viewer(
                    stamp TEXT PRIMARY KEY,body BLOB NOT NULL,edition TEXT NOT NULL) WITHOUT ROWID""")
                db.execute("""CREATE TABLE IF NOT EXISTS resolved_conflicts(
                    stamp TEXT,rev TEXT,body BLOB,error TEXT NOT NULL,edition TEXT,review TEXT NOT NULL,
                    PRIMARY KEY(body,edition)) WITHOUT ROWID""")
                import review_storage
                review_storage.payloads(db,'edit_ranges')
                db.execute("CREATE TABLE IF NOT EXISTS edition_catalog(root TEXT,rev TEXT,body TEXT NOT NULL,checksum TEXT NOT NULL,PRIMARY KEY(root,rev)) WITHOUT ROWID")
                db.execute('CREATE INDEX IF NOT EXISTS pending_ready ON pending_edits(stamp,rev) WHERE error IS NULL')
                db.execute('CREATE TABLE IF NOT EXISTS edit_dependencies(body BLOB PRIMARY KEY, scope TEXT NOT NULL) WITHOUT ROWID')
                db.execute("""CREATE TABLE IF NOT EXISTS draft_paths(
                    cache_key TEXT,first TEXT,last TEXT,body BLOB NOT NULL,checksum BLOB NOT NULL,
                    size INTEGER NOT NULL,PRIMARY KEY(cache_key,first))""")
                db.execute("""CREATE TABLE IF NOT EXISTS draft_topology(
                    cache_key TEXT PRIMARY KEY,checksum TEXT NOT NULL,body BLOB NOT NULL,size INTEGER NOT NULL)""")
                edit_payloads.initialize(db)
                if map_sync.WORK:
                    db.execute("""CREATE TABLE IF NOT EXISTS work_previews(
                        stamp TEXT PRIMARY KEY,rev TEXT NOT NULL,generation INTEGER NOT NULL,
                        subject BLOB NOT NULL) WITHOUT ROWID""")
                    db.execute('CREATE INDEX IF NOT EXISTS preview_origin ON work_previews(rev,generation)')
                    db.execute("""CREATE TABLE IF NOT EXISTS transfer_intent(
                        edit TEXT PRIMARY KEY,body BLOB NOT NULL,rev TEXT NOT NULL,generation INTEGER NOT NULL,error TEXT)""")
                    db.execute('CREATE TABLE IF NOT EXISTS restored_work(name TEXT PRIMARY KEY) WITHOUT ROWID')
                    map_sync.resume()
                if mode=='wal':_initialized.add(identity)
        return db
    except BaseException:
        db.close()
        raise

# Edits are append-only by (revision, generation). Never share a mutable
# list with rebase/approval code, which appends to its local snapshot.
_record_cache={}
_record_lock=threading.RLock()

def generation(db,rev):
    return db.execute('SELECT coalesce(max(generation),0) FROM edits WHERE rev=?',(rev,)).fetchone()[0]


def restore_needed():
    if not map_sync.WORK:return False
    # A local work session may be created offline. Remote restoration remains
    # explicit when a resident world is available.
    if remote('local-status'):return False
    with closing(journal()) as db:
        return db.execute('SELECT 1 FROM restored_work WHERE name=?',(map_sync.WORK,)).fetchone() is None


def restore_work(current):
    """Rehydrate the selected work only. Never approve or publish on restore."""
    if not map_sync.WORK:raise ValueError('작업을 먼저 선택하세요.')
    items=map_sync.command('restore')
    accepted={item['edit']:item['body']['record'] for item in items if not item['body'].get('error')}
    published=dict(call(current,'publishedOperations')) if items else {}
    result=dict(restored=0,existing=0,published=0,held=0)
    with closing(journal()) as db:
        for item in items:
            rev=item['base']
            saved=item['body']
            record=saved['record']
            key=record['stamp']
            check_approval(record,key)
            if item['work']!=map_sync.WORK or record['operationId']!=item['edit']:
                raise ValueError('작업과 편집 번호가 일치하지 않습니다.')
            if saved.get('error') and item['edit'].startswith('held-'):
                operation=item['edit'][5:]
                record=dict(record,operationId=operation)
                if operation in accepted:
                    if any(record.get(k)!=accepted[operation].get(k) for k in
                           ('stamp','approvedScope','approval','reason','origin')):
                        raise ValueError('Conflicting submission does not match its approved edit')
                    continue
            if item['edit'] in published:
                if published[item['edit']]!=key:raise ValueError('게시한 편집과 승인 기록이 다릅니다.')
                result['published']+=1
                continue
            prior=db.execute('SELECT body FROM pending_edits WHERE stamp=?',(key,)).fetchone()
            if prior:
                if json.loads(edit_payloads.read(db,prior[0]))['operationId']!=record['operationId']:
                    raise ValueError('같은 승인에 다른 수정안이 있습니다. 두 원문을 대조하세요.')
                result['existing']+=1
                continue
            if saved.get('error'):
                with db:edit_payloads.queue(db,key,rev,json.dumps(record,ensure_ascii=False),saved['error'])
                result['held']+=1
                continue
            count=generation(db,rev)
            if not append_record(db,rev,count,record):raise ValueError('복원 중 작업이 변경되었습니다.')
            result['restored']+=1
        with db:
            db.execute('INSERT OR IGNORE INTO restored_work VALUES (?)',(map_sync.WORK,))
    return result

def records(db,rev):
    end=generation(db,rev)
    key=(str(JOURNAL),rev)
    with _record_lock:
        existing=_record_cache.get(key,())
    if end<=len(existing):return list(existing[:end])
    tail=db.execute('SELECT body FROM edits WHERE rev=? AND generation>? AND generation<=? ORDER BY generation',
                    (rev,len(existing),end))
    rows=existing+tuple(json.loads(edit_payloads.read(db,body)) for body, in tail)
    if len(rows)!=end:raise ValueError('Incomplete edit sequence')
    _remember_records(key,rows)
    return list(rows)


def _remember_records(key,rows):
    with _record_lock:
        if key not in _record_cache and len(_record_cache)>=4:_record_cache.pop(next(iter(_record_cache)))
        if len(_record_cache.get(key,()))<len(rows):_record_cache[key]=rows


def pending_keys(db,rev):
    return db.execute('SELECT stamp,rev FROM pending_edits WHERE rev<>? AND error IS NULL ORDER BY rowid',(rev,)).fetchall()


_range_lock=threading.Lock()


def _range_rows(db,rev):
    # Imports and running older workers may have appended without the projection.
    # New saves write the projection atomically. Only read a missing record once.
    end=generation(db,rev)
    if not end or db.execute('SELECT count(*) FROM edit_ranges WHERE rev=?',(rev,)).fetchone()[0]==end:
        return
    with _range_lock:
        known={n for n, in db.execute('SELECT generation FROM edit_ranges WHERE rev=?',(rev,))}
        for n in range(1,end+1):
            if n in known:continue
            item=db.execute("SELECT body FROM edits WHERE rev=? AND generation=?",(rev,n)).fetchone()
            if not item:raise ValueError('Incomplete edit sequence')
            record=json.loads(edit_payloads.read(db,item[0]))
            item=(record['stamp'],json.dumps(record['ranges']))
            with db:
                db.execute('INSERT OR IGNORE INTO edit_ranges VALUES (?,?,?,?)',(rev,n,*item))


def snapshot(rev,latest,after=0):
    # Reading the catalog never replays, publishes or moves pending edits.
    # A consistent generation and pending set are required even during a carry.
    with closing(journal()) as db:
        while True:
            _range_rows(db,rev)
            if latest:
                for base in {base for _,base in pending_keys(db,rev) if base}:
                    _range_rows(db,base)
            with db:
                db.execute('BEGIN')
                end=generation(db,rev)
                start=after if type(after) is int and 0<=after<=end else 0
                rows=db.execute('SELECT generation,stamp,ranges FROM edit_ranges WHERE rev=? AND generation>? ORDER BY generation',(rev,start)).fetchall()
                if len(rows)!=end-start:continue
                pending=pending_keys(db,rev) if latest else []
                waiting={}
                for stamp,base in pending:
                    row=db.execute('SELECT ranges FROM edit_ranges WHERE rev=? AND stamp=?',(base,stamp)).fetchone()
                    if not row:
                        key=db.execute("SELECT body FROM pending_edits WHERE stamp=?",(stamp,)).fetchone()
                        if not key:continue
                        spans=json.loads(edit_payloads.read(db,key[0]))['ranges']
                    else:
                        spans=json.loads(row[0])
                    for span in spans:
                        for owner in span['owners']:
                            waiting.setdefault(owner,[]).append([span['start'],span['end'],stamp])
                break
    ranges={}
    for n,stamp,body in rows:
        for span in json.loads(body):
            for owner in span['owners']:
                ranges.setdefault(owner,[]).append([span['start'],span['end'],n])
    state=dict(generation=end,ranges=ranges)
    if start:state['after']=start
    if rows:state['stamps']=[row[1] for row in rows]
    if pending:
        state['waiting']=waiting
        state['pendingKey']=digest(pending)
    return state


def original(rev,asset):
    return sh.from_geojson(call(rev,'geometry',ref=asset['id']))

def _path_checksum(key,start,end,body):
    return hashlib.sha256((key+start+end).encode()+body).digest()


def _store_paths(db,rows):
    if not rows:return
    # Never hold the writer while projecting or compressing geometry.
    timeout=db.execute('PRAGMA busy_timeout').fetchone()[0]
    try:
        db.execute('PRAGMA busy_timeout=0')
        with db:
            db.executemany('INSERT OR REPLACE INTO draft_paths VALUES(?,?,?,?,?,?)',rows)
            db.execute("""DELETE FROM draft_paths WHERE rowid IN
                (SELECT id FROM (SELECT rowid id,sum(size) OVER (ORDER BY rowid DESC) total
                                 FROM draft_paths) WHERE total>?)""",(cache_bytes['draftPaths'],))
    except sqlite3.OperationalError as error:
        if (error.sqlite_errorcode & 255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):raise
    finally:db.execute(f'PRAGMA busy_timeout={timeout}')


def _draft_paths(r,db,rev,count,day,requested):
    # Scope before consulting the cache: a future or newly appended edit can
    # change the dependencies even inside the old geometry's effective span.
    receipt=cached_catalog(db,str(os.environ.get('PANDOLAB_LIBRARY_DATA_ROOT',JOURNAL.parent.parent)),rev)
    topology=receipt[2] if receipt else rev
    _range_rows(db,rev)
    rows=db.execute("""SELECT e.body,t.stamp,t.ranges,d.scope FROM edits e JOIN edit_ranges t USING(rev,generation)
                       LEFT JOIN edit_dependencies d ON d.body=e.body
                       WHERE e.rev=? AND e.generation<=? ORDER BY e.generation""",(rev,count)).fetchall()
    if len(rows)!=count:raise ValueError('Incomplete draft sequence')
    live={owner for _,_,raw,_ in rows for span in json.loads(raw)
          if span['start']<=day<=span['end'] for owner in span['owners']}
    scopes=[indexed_scope(db,body,raw) for body,_,_,raw in rows]
    paths,intervals,groups,keys={},{},{},{}
    for owner in sorted(live.intersection(requested)):
        selected=tuple(required_indices(scopes,dependency_scope({},owners=[owner]),(day,day)))
        key=digest(['projected-path-1',r.PROJECTION_FORMAT,topology,owner,[rows[i][0].hex() for i in selected]])
        hit=db.execute("""SELECT first,last,body,checksum FROM draft_paths
                          WHERE cache_key=? AND first<=? AND last>=?""",(key,day,day)).fetchone()
        if hit:
            start,end,body,checksum=hit
            if checksum==_path_checksum(key,start,end,body):
                paths[owner]=base64.b64encode(zlib.decompress(body)).decode()
                intervals[owner]=[start,end]
                continue
        keys[owner]=key
        groups.setdefault(selected,[]).append(owner)
    for selected,ids in groups.items():
        edits=[dict(stamp=rows[i][1],journalBody=rows[i][0].hex()) for i in selected]
        prepared=[]
        for owner,geometry,interval in call(rev,'drafts',date=day,ids=ids,edits=edits):
            start,end=interval
            if owner not in ids or owner in paths or not start<=day<=end:raise ValueError('Invalid draft response')
            # A reviewed partition can have no paths for this owner. Keep
            # the dated empty response so a prior outline cannot bleed through.
            raw=b'' if geometry is None else r.encode(r.project_geometry(sh.geometry.shape(geometry),registered=False))
            paths[owner]=base64.b64encode(raw).decode()
            intervals[owner]=interval
            key=keys[owner]
            body=zlib.compress(raw,1)
            prepared.append((key,start,end,body,_path_checksum(key,start,end,body),len(body)))
        _store_paths(db,prepared)
    return dict(generation=count,paths=paths,intervals=intervals)


def display(r,rev,day,requested,*,latest=False):
    # An empty selection is the explicit edit-generation barrier. Ordinary
    # display reads only need the journal if an owner is live on this date.
    if requested:
        state=snapshot(rev,latest)
        def visible(by_owner):
            return any(span[0]<=day<=span[1] for owner in requested for span in by_owner.get(owner,()))
        pending=visible(state.get('waiting',{}))
        if not pending and not visible(state['ranges']):
            return dict(generation=state['generation'],paths={},intervals={})
    with closing(journal()) as db:
        if not requested:
            pending=latest and pending_keys(db,rev)
            if not pending:
                return dict(generation=generation(db,rev),paths={},intervals={})
        if pending:current_generation(db,rev,target=dependency_scope({},owners=requested),interval=(day,day))
        count=generation(db,rev)
        if not requested:return dict(generation=count,paths={},intervals={})
        return _draft_paths(r,db,rev,count,day,requested)


def project(r,path):
    return np.column_stack(r.proj.transform(*np.asarray(path).T))/r.U

def nearest(r,q,rows):
    pos=np.asarray(q['position'])
    best=None
    for run,path in rows:
        xy=project(r,path)
        v=np.diff(xy,axis=0)
        t=np.clip(np.sum((pos-xy[:-1])*v,axis=1)/np.maximum(np.sum(v*v,axis=1),1e-30),0,1)
        distances=np.sum((xy[:-1]+v*t[:,None]-pos)**2,axis=1)
        j=int(np.argmin(distances))
        if best is None or distances[j]<best[0]:best=distances[j],run,j,xy,path
    if best is None:raise ValueError('No active shared boundary')
    distance,run,j,xy,path=best
    a,b=j,j+1
    radius=q.get('radius',0)
    while a and np.linalg.norm(pos-xy[a-1])<=radius:a-=1
    while b+1<len(xy) and np.linalg.norm(pos-xy[b+1])<=radius:b+=1
    if np.array_equal(xy[a],xy[b]):a,b=j,j+1
    return dict(boundary=run,source=path,points=xy.tolist(),distance=float(distance**.5),start=a,end=b,
                index=int(np.argmin(np.linalg.norm(xy-pos,axis=1))),faceGeneration=q['faceGeneration'])

def pick(r,q,packet):
    hits=[]
    p=sh.Point(r.proj.transform(*(np.array(q['position'])*r.U),direction=TransformDirection.INVERSE))
    for row in packet['faces']:
        lines=[sh.LineString(path) for path in row['paths']]
        if sum(poly.contains(p) for poly in sh.get_parts(sh.polygonize(lines)))%2:hits.append(row)
    if len(hits)!=1:raise ValueError('귀속이 명확한 조각 내부를 선택하세요.')
    row=hits[0]
    return dict(face=str(row['face']),owner=row['owner'],start=row['from'],end=row['to'],
        members=packet['members'],paths=[project(r,path).tolist() for path in row['paths']])

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,allow_nan=False).encode()).hexdigest()


def approval_key(request,result):
    if map_sync.WORK:
        if 'boundary' in request:
            line=result.get('exactLine',result['line'])
            subject=[min(result['source'],result['reversedSource']),
                     min(line,line[::-1],key=lambda x:json.dumps(x,sort_keys=True)),
                     sorted(result['ranges'],key=lambda x:json.dumps(x,sort_keys=True)),
                     request.get('sourceSubdivision',False)]
        else:
            subject=[request,{k:v for k,v in result.items() if k!='counts'}]
        return json.dumps(subject,sort_keys=True,separators=(',',':'),allow_nan=False)
    if 'boundary' not in request:
        return digest([request,{k:v for k,v in result.items() if k!='counts'}])
    # Run numbers, offsets and the untouched ends of the run can change.
    # Bind the approval to the exact source vertices and both dated sides.
    source=min(result['source'],result['reversedSource'])
    line=result['line']
    scope=sorted(result['ranges'],key=digest)
    if 'exactLine' in result:
        raw=result['exactLine']
        return digest([source,min(digest(raw),digest(raw[::-1])),scope,request.get('sourceSubdivision',False)])
    return digest([source,
                   min(line,line[::-1]),scope,request.get('sourceSubdivision',False)])


def work_preview(db,rev,count,subject,approved=None):
    # UUIDs are assigned only to new reviews. Compare the actual selected
    # coordinates and dated ownership, including across worker restarts.
    if approved is not None:
        row=db.execute('SELECT subject FROM work_previews WHERE stamp=? AND rev=? AND generation=?',
                       (approved,rev,count)).fetchone()
        if not row or zlib.decompress(row[0]).decode()!=subject:
            raise ValueError('The approved map selection has changed')
        return approved
    encoded=zlib.compress(subject.encode(),1)
    with db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT stamp FROM work_previews WHERE rev=? AND generation=? AND subject=?',
                       (rev,count,encoded)).fetchone()
        if row:return row[0]
        stamp=str(uuid.uuid4())
        db.execute('INSERT INTO work_previews VALUES (?,?,?,?)',(stamp,rev,count,encoded))
        return stamp


def selected_range(q,line):
    section=q.get('section')
    if not isinstance(section,list) or len(section)<2 or 'start' in q or 'end' in q:
        raise ValueError('원래 경계선 좌표를 선택하세요.')
    hits=[i for i,p in enumerate(line) if p==section[0] and line[i:i+len(section)]==section]
    if len(hits)!=1:raise ValueError('공유선이 변경되었거나 구간이 중복됩니다.')
    return hits[0],hits[0]+len(section)-1


def anchor(request,line):
    start=request.pop('start')
    end=request.pop('end')
    if not 0<=start<end<len(line):raise ValueError('Invalid boundary range')
    request['section']=line[start:end+1]
    anchored=[]
    for item in request['inside']:
        if type(item) is int:
            if not start<item<end:raise ValueError('Invalid retained vertex')
            anchored.append(dict(vertex=line[item]))
        elif isinstance(item,dict):
            cut=item['sourceCut']
            offset=cut['segmentIndex']
            anchored.append(dict(cut=line[offset:offset+2],parameter=cut['parameter']))
        else:anchored.append(item)
    request['inside']=anchored


class ChangedSelection(ValueError):
    pass


def replay(rev,edits,record,*,db=None):
    request=record['request']
    interval=request.get('periodRange')
    if db is not None:
        target=query_scope(db,rev,request,record,interval=interval)
        prior=scoped_records(db,rev,edits,interval,target=target,worker=True)
    else:
        target=dependency_scope(request,record)
        scopes=[dependency_scope(e['request'],e) for e in edits]
        prior=[edits[i] for i in required_indices(scopes,target,interval)]
    result,stamp=preview(rev,prior,request)
    if stamp!=(record['approvedScope'] if map_sync.WORK else record['stamp']):
        raise ChangedSelection('공유 국경의 좌표·소속 또는 적용 기간이 달라졌습니다.')
    return dict(record,request=request,before=result.get('before'))


def append_record(db,rev,count,record,*,expected=None,send=False):
    # Compare and append under a short write transaction. No geometry work here.
    prepared=edit_payloads.prepare(json.dumps(record,ensure_ascii=False))
    ranges=json.dumps(record['ranges'])
    scope=json.dumps(dependency_scope(record.get('request',{}),record))
    with db:
        if expected is None:edit_payloads.begin_save(db)
        else:db.execute('BEGIN IMMEDIATE')
        if expected is not None:
            row=db.execute('SELECT rev FROM pending_edits WHERE stamp=?',(record['stamp'],)).fetchone()
            if row!=(expected,):return False
        if generation(db,rev)!=count:return False
        body=edit_payloads.store(db,prepared)
        db.execute('INSERT OR REPLACE INTO edit_dependencies VALUES (?,?)',(body,scope))
        prior=db.execute('SELECT body FROM pending_edits WHERE stamp=?',(record['stamp'],)).fetchone()
        db.execute('INSERT INTO edits VALUES (?,?,?)',(rev,count+1,body))
        db.execute('INSERT INTO edit_ranges VALUES (?,?,?,?)',(rev,count+1,record['stamp'],ranges))
        if prior and expected is None and prior[0]!=body:
            raise ValueError('기존 수정안과 겹칩니다. 현재 작업의 미게시 편집을 먼저 확인하세요.')
        db.execute('''INSERT INTO pending_edits VALUES (?,?,?,NULL)
            ON CONFLICT(stamp) DO UPDATE SET rev=excluded.rev,body=excluded.body,error=NULL''',(record['stamp'],rev,body))
        if send:map_sync.remember(db,record,rev,count+1)
        if prior and prior[0]!=body:_release_pending(db,prior[0])
    return True


def _release_pending(db,body):
    if map_sync.WORK and db.execute('SELECT 1 FROM transfer_intent WHERE body=?',(body,)).fetchone():return
    # A conflict raised during save may never have entered the edits table.
    if not db.execute('SELECT 1 FROM resolved_conflicts WHERE body=? LIMIT 1',(body,)).fetchone():
        edit_payloads.release(db,body)


def conflict_readback(rev,stamps,*,identities=None,replacements=None):
    """Bind a superseding review to the exact failed edits and published dated outlines."""
    import review
    keys=sorted(stamps)
    if not keys or len(set(keys))!=len(keys):raise ValueError('Select distinct conflicts')
    identities=identities or {}
    replacements=replacements or {}
    if replacements and (set(replacements)-set(keys) or
                         set(replacements.values())-set(call(rev,'publishedStamps'))):
        raise ValueError('Missing published replacement')
    conflicts={}
    spans=set()
    with closing(journal()) as db:
        for key in keys:
            row=db.execute('''SELECT rev,body,error FROM pending_edits WHERE stamp=? AND error IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM pending_viewer WHERE stamp=?)''',(key,key)).fetchone()
            if not row:raise ValueError('Missing conflict or pending Viewer connection')
            base,body,error=row
            record=json.loads(edit_payloads.read(db,body))
            check_approval(record,key)
            request=record['request']
            targets=request.get('territories',[])
            if not record['ranges'] or any(not r['owners'] for r in record['ranges']):
                raise ValueError('Missing conflict coverage')
            if request.get('boundary'):
                if (set(request)!={'id','boundary','date','inside','periodRange','section'} or
                    len(request['section'])<2 or not any(request['id'] in r['owners'] for r in record['ranges'])):
                    raise ValueError('Incomplete boundary review')
            elif not targets or set(request)-{'territories','definitions'}:
                raise ValueError('Only dated territory or boundary conflicts can be reconciled')
            if request.get('definitions') and key not in replacements:
                raise ValueError('Definitions require a published replacement')
            if key in replacements:
                replacement=db.execute('SELECT ranges FROM edit_ranges WHERE stamp=? LIMIT 1',
                                       (replacements[key],)).fetchone()
                def coverage(ranges):
                    return {(identities.get(o,o),r['start'],r['end']) for r in ranges for o in r['owners']}
                if not replacement or coverage(json.loads(replacement[0]))!=coverage(record['ranges']):
                    raise ValueError('Published replacement coverage changed')
            spans.update((t['id'],t['start'],t['end']) for t in targets)
            spans.update((owner,r['start'],r['end']) for r in record['ranges'] for owner in r['owners'])
            conflicts[key]=dict(base=base,body=body.hex(),error=error)
            del targets,request,record
    catalog,_=review.base_catalog(rev)
    owners={i for i,_,_ in spans}
    if identities:
        live={t['id'] for t in catalog['rows']}
        if (set(identities)-owners or set(identities)&live or set(identities.values())-live or
            len({identities.get(i,i) for i in owners})!=len(owners)):
            raise ValueError('Ambiguous published identity')
        spans={(identities.get(i,i),a,b) for i,a,b in spans}
        owners={i for i,_,_ in spans}
    bindings={t['id']:sorted(t['geo']) for t in catalog['rows'] if t['id'] in owners}
    outlines=set()
    for owner,start,end in sorted(spans):
        cursor=start
        for a,b,h in bindings.get(owner,()):
            if a>end or b and b<start:continue
            left,right=max(start,a),min(end,b or end)
            if left!=cursor or not h:raise ValueError('Missing or overlapping published outline '+owner)
            outlines.add((owner,left,right,h))
            cursor=None if right==end else (date.fromisoformat(right)+timedelta(days=1)).isoformat()
        if cursor is not None:raise ValueError('Incomplete published coverage '+owner+' '+cursor)
    if remote('head')!=rev:raise ValueError('Published edition changed')
    result=dict(revision=rev,conflicts=conflicts,outlines=list(map(list,sorted(outlines))))
    if identities:result['identities']=identities
    if replacements:result['replacements']=replacements
    return result


def resolve_published_conflicts(rev,stamps,review):
    """Retire only conflicts re-reviewed against an immutable published comparison."""
    snapshot=conflict_readback(rev,stamps,identities=review.get('identities'),replacements=review.get('replacements'))
    check_approval(review,digest(snapshot))
    ref=review['approval']['reference']
    path=ref['reference']
    if not path.startswith('reports/borders/validation/') or not ref.get('revision'):
        raise ValueError('Published validation evidence required')
    if not remote('ancestor',record=ref['revision'],revision=remote('reports')):
        raise ValueError('Unpublished conflict evidence')
    data=remote('read',revision=ref['revision'],path=path)
    if hashlib.sha256(data).hexdigest()!=ref['sha256']:raise ValueError('Conflict evidence changed')
    report=json.loads(data)
    findings=report.get('findings',{})
    if (report.get('readback')!=snapshot or not isinstance(findings,dict) or
        set(findings)!=set(snapshot['conflicts']) or
        not all(isinstance(v,str) and v.strip() for v in findings.values())):
        raise ValueError('Incomplete reviewed conflict evidence')
    receipt=json.dumps(review,ensure_ascii=False,allow_nan=False)
    if remote('head')!=rev:raise ValueError('Published edition changed')
    with closing(journal()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        for key,item in snapshot['conflicts'].items():
            expected=(key,item['base'],bytes.fromhex(item['body']),item['error'])
            changed=db.execute('''DELETE FROM pending_edits WHERE stamp=? AND rev=? AND body=? AND error=?
                AND NOT EXISTS (SELECT 1 FROM pending_viewer WHERE stamp=?)''',(*expected,key)).rowcount
            if changed!=1:raise ValueError('Conflict changed during review')
            db.execute('INSERT INTO resolved_conflicts VALUES (?,?,?,?,?,?)',(*expected,rev,receipt))
    return sorted(snapshot['conflicts'])


def resolve_territory_conflict(rev,previous,approved):
    """Retire only the stale queue pointer after an identical, re-reviewed save."""
    with closing(journal()) as db:
        def selected(key,failed):
            row=db.execute('''SELECT p.rev,p.body FROM pending_edits p
                JOIN edits e ON e.rev=p.rev AND e.body=p.body
                WHERE p.stamp=? AND (p.error IS NOT NULL)=?
                AND NOT EXISTS (SELECT 1 FROM pending_viewer WHERE stamp=p.stamp)''',(key,failed)).fetchone()
            if not row:raise ValueError('Missing saved territory review')
            record=json.loads(edit_payloads.read(db,row[1]))
            check_approval(record,key)
            return row,record
        prior,old=selected(previous,True)
        current,new=selected(approved,False)
        if (current[0]!=rev or not new['request'].get('territories') or
            old['request']!=new['request'] or old['ranges']!=new['ranges']):
            raise ValueError('Changed territory review')
        # Both bodies remain in immutable history. Compare the queue again
        # under the writer lock, after decoding the potentially large requests.
        with db:
            changed=db.execute('''DELETE FROM pending_edits WHERE stamp=? AND rev=? AND body=? AND error IS NOT NULL
                AND EXISTS (SELECT 1 FROM pending_edits WHERE stamp=? AND rev=? AND body=? AND error IS NULL)
                AND NOT EXISTS (SELECT 1 FROM pending_viewer WHERE stamp IN (?,?))''',
                (previous,*prior,approved,*current,previous,approved)).rowcount
            if changed!=1:raise ValueError('Review changed while resolving conflict')


def cached_catalog(db,root,rev):
    hit=db.execute('SELECT body,checksum FROM edition_catalog WHERE root=? AND rev=?',(root,rev)).fetchone()
    if hit and digest([root,rev,hit[0]])==hit[1]:return tuple(json.loads(hit[0]))


@lru_cache(maxsize=32)
def catalog_objects(root,rev):
    # Immutable receipts only. Never cache the moving head or approvals.
    with closing(journal()) as db:
        hit=cached_catalog(db,root,rev)
        if hit:return hit
    result=tuple(remote('catalog',revision=rev))
    if len(result)!=3 or not all(isinstance(v,str) and v for v in result):
        raise ValueError('Incomplete edition catalog')
    body=json.dumps(result)
    with closing(journal()) as db,db:
        db.execute('PRAGMA busy_timeout=0')
        try:
            db.execute('INSERT OR REPLACE INTO edition_catalog VALUES(?,?,?,?)',
                       (root,rev,body,digest([root,rev,body])))
        except sqlite3.OperationalError as error:
            if (error.sqlite_errorcode & 255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):raise
    return result


from history_sources import remote


@lru_cache(maxsize=128)
def edit_base(current,requested):
    """Only verified ancestors may supply a prior preview or journal prefix."""
    if not requested or requested==current:return current
    import re
    if (not isinstance(requested,str) or not re.fullmatch('[0-9a-f]{40}',requested)
            or remote('ancestor',record=requested,revision=current) is not True):
        raise ValueError('Unknown edit baseline')
    return requested


def catalog_root(root,rev):
    return catalog_objects(str(root),rev)[0]


@lru_cache(maxsize=12)
def topology_tree(rev):
    # A content tree match is a fast path only. A miss requires comparison
    # of the selected path and its owners, never blanket invalidation.
    root=os.environ.get('PANDOLAB_LIBRARY_DATA_ROOT',JOURNAL.parent.parent)
    return catalog_objects(str(root),rev)[2]


def has_stamp(db,rev,key,end,after=0):
    return db.execute('SELECT 1 FROM edit_ranges_rows WHERE rev=? AND stamp=? AND generation>? AND generation<=? LIMIT 1',
                      (rev,key,after,end)).fetchone() is not None


_carry_lock=threading.Lock()


def current_generation(db,rev,*,target=None,interval=None,recheck=frozenset()):
    if not db.execute('SELECT 1 FROM pending_edits WHERE rev<>? AND error IS NULL LIMIT 1',(rev,)).fetchone():
        return generation(db,rev)
    # Serialize carries, never decompress unrelated bodies just to get the cursor.
    with _carry_lock:
        return _carry_records(db,rev,target=target,interval=interval,recheck=recheck)


def current_records(db,rev,*,target=None,interval=None):
    end=current_generation(db,rev,target=target,interval=interval)
    return records(db,rev)[:end]


def _carry_records(db,rev,attempt=0,*,target=None,interval=None,recheck=frozenset()):
    """Carry unpublished approvals forward when a different chat advances the head."""
    end=generation(db,rev)
    if target:
        rows=db.execute('SELECT stamp,rev,body FROM pending_edits WHERE rev<>? AND error IS NULL ORDER BY rowid',(rev,)).fetchall()
        scopes=[indexed_scope(db,row[2]) for row in rows]
        pending=[rows[i][:2] for i in required_indices(scopes,target,interval)]
    else:pending=pending_keys(db,rev)
    if not pending:return end
    published=None
    _range_rows(db,rev)
    checked=set()
    for key,base in pending:
        if has_stamp(db,rev,key,end):continue
        if base and base not in checked:
            _range_rows(db,base)
            checked.add(base)
        row=db.execute('SELECT body FROM pending_edits WHERE stamp=? AND rev=? AND error IS NULL',(key,base)).fetchone()
        if row is None:continue
        record=json.loads(edit_payloads.read(db,row[0]))
        original=db.execute('SELECT generation FROM edit_ranges_rows WHERE rev=? AND stamp=? ORDER BY generation DESC LIMIT 1',(base,key)).fetchone()
        identical=False
        # A corrected workspace cache can change a dependent preview even
        # with identical edition bytes. Explicitly replay the selected stamps.
        if original and key not in recheck and topology_tree(base)==topology_tree(rev):
            # A selective carry may renumber generations. Compare immutable
            # inputs in dependency order, never just the cursor or the count.
            request=record['request']
            span=request.get('periodRange')
            scope=query_scope(db,base,request,record,interval=span)
            def inputs(edition,count):
                return [body for _,body in selected_bodies(db,edition,count,span,target=scope)]
            identical=inputs(base,original[0]-1)==inputs(rev,end)
        if not identical:
            if published is None:published=dict(call(rev,'publishedOperations'))
            if published.get(record.get('operationId'))==key:
                # A channel move can succeed while the Viewer pin fails.
                # Do not replay the geometry or acknowledge the approval.
                await_viewer(db,rev,[(0,key,row[0])])
                continue
        try:
            check_approval(record,key)
            moved=record if identical else replay(rev,end,record,db=db)
        except ValueError as err:
            row=record['ranges'][0]
            place=', '.join(row['owners'])+' · '+row['start']+' – '+row['end']+' · '+str(err)
            with db:db.execute('UPDATE pending_edits SET error=? WHERE stamp=? AND rev=?',(place,key,base))
            continue
        if not append_record(db,rev,end,moved,expected=base):
            if attempt>=3:raise ValueError('편집 내역이 변경 중입니다. 다시 시도하세요.')
            return _carry_records(db,rev,attempt+1,target=target,interval=interval,recheck=recheck)
        end+=1
    return end


@lru_cache(maxsize=16)
def cached_preview(rev,inputs,request_json):
    # Only immutable journal bodies used by this preview participate in its key.
    prior=[dict(stamp=stamp,journalBody=body) for stamp,body in inputs]
    return preview(rev,prior,json.loads(request_json))


def verify_aggregate_coverage(rev,edits,row,*,prepared=None):
    """No point of a retired aggregate may lose its local administration."""
    ids=[row['id'],*row['retireAggregate']]
    cursor=row['start']
    while cursor<=row['end']:
        def read(source,prior,owners):
            return call(source,'drafts',ids=owners,date=cursor,edits=prior,
                        sharedRuns=True,aggregateCoverage=True)
        if prepared is None:
            parts=read(rev,edits,ids)
        else:
            parts=read(rev,edits,ids[:1])
            after=read(prepared,[],ids)
            if after[0][1] is not None or after[0][2][1]<row['end']:
                raise ValueError('Aggregate still mapped '+row['id']+' '+cursor)
            parts.extend(after[1:])
        if ([k for k,_,_ in parts]!=ids or parts[0][1] is None or
                any(not start<=cursor<=end for _,_,(start,end) in parts)):
            raise ValueError('Missing aggregate coverage period '+cursor)
        parent=sh.geometry.shape(parts[0][1])
        children=[sh.geometry.shape(body) for _,body,_ in parts[1:] if body is not None]
        if (len(children)<2 or any(g.is_empty or not g.is_valid for g in [parent,*children])
                or not parent.difference(sh.union_all(children)).is_empty):
            raise ValueError('Incomplete aggregate replacement '+row['id']+' '+cursor)
        until=min(end for _,_,(_,end) in parts)
        if until>=row['end']:break
        cursor=(date.fromisoformat(until)+timedelta(days=1)).isoformat()


def preview(rev,edits,request):
    box=None
    if 'boundary' in request:
        old=request['section']
        points=old+[p for p in request['inside'] if isinstance(p,list)]
        box=sh.MultiPoint(display_coordinates(points)).bounds
    result=call(rev,'preview',edits=edits,request=request,box=box)
    if 'boundary' in request:
        if result.get('sourceSubdivisionProof',{}).get('exactDirectedLineConserved') is True:
            if request.get('sourceSubdivision') is not True:
                raise ValueError('Unexpected subdivision proof')
            result.pop('neighbours',None)
            stamp=approval_key(request,result)
            return result,stamp
        if request.get('sourceSubdivision') is True:
            raise ValueError('Missing exact source subdivision proof')
        moved=sh.LineString(result['line'])
        if not sh.LineString(result['candidate']).is_simple or any(
            a==b or abs(a[0]-b[0])>180 for a,b in zip(result['line'],result['line'][1:])):
            raise ValueError('공유선 자체 교차 또는 잘못된 선분')
        lines=sh.union_all([sh.LineString(result['before']),moved])
        zone=sh.union_all([lines,sh.polygonize(sh.get_parts(lines))])
        allowed=sh.MultiPoint([result['line'][0],result['line'][-1]])
        for path in result.pop('neighbours'):
            if not zone.intersection(sh.LineString(path)).difference(allowed).is_empty:
                raise ValueError('인접 경계와 교차합니다.')
    elif 'frontier' in request:
        reviews=request['frontier']['reviews']
        if not reviews or not result.get('ranges'):raise ValueError('Empty frontier')
        ordered=sorted(reviews,key=lambda t:t['start'])
        for row in result['ranges']:
            for owner in row['owners']:
                cursor=row['start']
                for t in ordered:
                    if t['id']!=owner or t['end']<cursor:continue
                    if t['start']>cursor:break
                    if t['end']>=row['end']:
                        cursor=None
                        break
                    cursor=(date.fromisoformat(t['end'])+timedelta(days=1)).isoformat()
                if cursor:raise ValueError('Missing frontier review '+owner+' '+cursor)
        candidate=edits+[dict(request=request,stamp='frontier-preview-'+digest(request))]
        projected=call(rev,'draftFrontier',edits=candidate)
        for row,body in zip(reviews,projected,strict=True):
            poly=sh.geometry.shape(body)
            if poly.is_empty or not poly.is_valid:
                raise ValueError(row['id']+' '+row['start']+' '+sh.is_valid_reason(poly))
    elif 'relink' in request:
        if not result.get('ranges') or len(result.get('proof',[]))!=len(request['relink']['chains']):
            raise ValueError('Incomplete shared boundary proof')
    elif 'territories' in request:
        bodies=[]
        parent=next((t for t in request['territories'] if t.get('partitionParent')),None)
        for row in request['territories']:
            if row['geometry'] is None:
                bodies.append((row,None))
                continue
            poly=sh.geometry.shape(row['geometry'])
            if poly.is_empty or not poly.is_valid:
                raise ValueError(row['id']+' '+sh.is_valid_reason(poly))
            for prior,peer in bodies:
                if parent is not None and (prior is parent or row is parent):
                    continue
                if peer is not None and prior['start']<=row['end'] and row['start']<=prior['end'] and poly.intersection(peer).area>1e-12:
                    raise ValueError('Overlapping replacements '+prior['id']+' '+row['id']+' '+row['start'])
            bodies.append((row,poly))
        if parent is not None:
            parts=[poly for row,poly in bodies if row is not parent]
            if parent.get('remainder') is not None:
                remainder=sh.geometry.shape(parent['remainder'])
                if (parent['partitionParent']!='restore' or remainder.is_empty or not remainder.is_valid
                        or any(remainder.intersection(poly).area>0 for poly in parts)):
                    raise ValueError('Invalid directly administered area')
                parts.append(remainder)
            if not sh.geometry.shape(parent['geometry']).equals(sh.union_all(parts)):
                raise ValueError('Incomplete administrative partition')
        if bodies and all(row.get('retireAggregate') and poly is None for row,poly in bodies):
            for row,_ in bodies:verify_aggregate_coverage(rev,edits,row)
        elif any(poly is None for _,poly in bodies):
            # The face service checks dates and ownership. Verify the whole
            # footprint independently, including disconnected pieces and holes.
            prior=call(rev,'drafts',date=bodies[0][0]['start'],ids=[row['id'] for row,_ in bodies],edits=edits)
            before=sh.union_all([sh.geometry.shape(raw) for _,raw,_ in prior])
            if not before.equals(sh.union_all([poly for _,poly in bodies if poly is not None])):
                raise ValueError('Territory partition changed the outer footprint')
        candidate=edits+[dict(request=request,stamp='territory-preview-'+hashlib.sha256(json.dumps(request).encode()).hexdigest())]
        projected=call(rev,'draftTerritories',edits=candidate)
        for (row,poly),raw in zip(bodies,projected,strict=True):
            if poly is None:
                if raw is not None:raise ValueError('Partition owner still has visible territory '+row['id'])
                continue
            actual=sh.geometry.shape(raw)
            if not actual.is_valid or not actual.equals(poly):
                raise ValueError('Territory projection mismatch '+row['id']+' '+row['start'])
    elif 'restore' in request:
        old,new=map(sh.LineString,(result['before'],result['line']))
        if not new.is_simple or not new.is_valid:
            raise ValueError('Invalid archived line')
        lines=old.union(new)
        zone=sh.union_all([lines,sh.polygonize(sh.get_parts(lines))]).buffer(1e-10)
        candidate=edits+[dict(request=request,stamp='restore-preview-'+hashlib.sha256(json.dumps(request).encode()).hexdigest())]
        originals=[]
        for row in result['ranges']:
            args=dict(date=row['start'],id=row['owners'][0])
            originals.append(sh.from_geojson(json.dumps(call(rev,'draft',edits=edits,**args))))
        restored=[]
        for row,source in zip(result['ranges'],originals):
            target=sh.from_geojson(json.dumps(call(rev,'draft',edits=candidate,date=row['start'],id=row['owners'][0])))
            if not target.boundary.covers(new) or not target.symmetric_difference(source).difference(zone).is_empty:
                raise ValueError('Restoration exceeds the archived boundary')
            if sh.is_valid_reason(source)!=sh.is_valid_reason(target) and not target.is_valid:
                raise ValueError(sh.is_valid_reason(target))
            for other,peer in restored:
                if row['start']<=other['end'] and other['start']<=row['end'] and target.intersection(peer).intersection(zone).area>1e-12:
                    raise ValueError('Overlapping restored territories')
            restored.append((row,target))
    else:
        result['ranges']=[dict(start=request['start'],end=request['end'],owners=sorted(set(result['ids']+result['previous'])))]
    stamp=approval_key(request,result)
    return result,stamp

def dependency_scope(request,record=None,owners=()):
    # Persistent identifiers refer to the same objects across dates. A saved
    # operation is atomic, even when only one of its spans intersects the query.
    names=set(owners)
    numbers={'face':set(),'edge':set()}
    boxes=[]
    tiles=set()
    spans=(record or {}).get('ranges',[])
    for row in spans:
        names.update(row.get('owners',()))
        if row.get('face'):numbers['face'].add(int(row['face']))
    for field in ('id','from','owner','parent'):
        if isinstance(request.get(field),str):names.add(request[field])
    frontier=request.get('frontier',{})
    for change in [request,frontier.get('transfer',{}),*frontier.get('retire',[])]:
        for field in ('face','anchorFace'):
            if change.get(field):numbers['face'].add(int(change[field]))
    for line in frontier.get('align',[]):
        numbers['edge'].update(line.get('sources',[]))
        numbers['edge'].update(edge['edge'] for edge in line['edges'])
    names.update(row['id'] for row in frontier.get('reviews',[]))
    boundary=request.get('boundary')
    edge=boundary.get('edge') if isinstance(boundary,dict) else None
    if edge:numbers['edge'].add(int(edge))
    if (record or {}).get('bounds'):
        boxes.append(record['bounds'])
    elif request.get('section'):
        points=request['section']+[p for p in request.get('inside',[]) if isinstance(p,list)]
        boxes.append(sh.MultiPoint(display_coordinates(points)).bounds)
    if request.get('piece'):boxes.append(sh.Polygon(request['piece']).bounds)
    restore=request.get('restore',{})
    for field in ('original','current'):
        if restore.get(field):boxes.append(sh.MultiPoint(display_coordinates(restore[field])).bounds)
    for row in [*request.get('territories',[]),*request.get('definitions',[]),
                *restore.get('intervals',[])]:
        for field in ('id','parent','owner'):
            if isinstance(row.get(field),str):names.add(row[field])
        names.update(row.get('members') or [])
        names.update(row.get('retireAggregate') or [])
        numbers['edge'].update(abs(n) for n in row.get('peerArcs',[]))
        selection=row.get('selection') or {}
        patches=[p.get('sourceFace') for p in selection.get('patches',[])]
        for face in [row.get('sourceFace'),*row.get('faces',[]),*patches]:
            if face:numbers['face'].add(int(face))
        for item in (row,row.get('reuseFrom') or {}):
            if not isinstance(item,dict):continue
            if isinstance(item.get('id'),str):names.add(item['id'])
            if item.get('geometry'):
                # Keep islands separate. A single envelope around Alaska and
                # the Aleutians would make central Asia depend on US edits.
                geom=sh.geometry.shape(item['geometry'])
                components=sh.get_parts(geom)
                # The territory writer verifies the unchanged prefix by hash.
                # Keep the owner dependency, but only additions touch new peers.
                retained=item.get('retainComponents')
                if type(retained) is int and 0<retained<len(components):
                    components=components[retained:]
                for a,b,c,d in sh.bounds(components):
                    tile=(int(a//5),int(b//5),int(c//5),int(d//5))
                    if tile in tiles:continue
                    tiles.add(tile)
                    boxes.append([tile[0]*5,tile[1]*5,(tile[2]+1)*5,(tile[3]+1)*5])
    allocations=(record or {}).get('allocation') or {}
    refs={}
    for kind,ids in numbers.items():
        refs[kind]=[[n,n] for n in sorted(ids)]
        grant=allocations.get(kind)
        if grant and grant['count']:refs[kind].append([grant['start'],grant['start']+grant['count']-1])
    return dict(version=4,names=sorted(names),boxes=boxes,refs=refs,dates=[(r['start'],r['end']) for r in spans],
                unknown=bool(request.get('relink') or not (names or boxes or any(refs.values()))))


def shares_reference(left,right):
    return any(a<=d and c<=b for kind,rows in left['refs'].items()
               for a,b in rows for c,d in right['refs'][kind])


def related(left,right):
    if left['unknown'] or right['unknown'] or not set(left['names']).isdisjoint(right['names']):return True
    if not set(left['names']).isdisjoint(right.get('adjacent',())):return True
    if shares_reference(left,right):return True
    return any(x<=u+1e-10 and a<=w+1e-10 and y<=v+1e-10 and b<=h+1e-10
               for x,y,w,h in left['boxes'] for a,b,u,v in right['boxes'])


def required_indices(scopes,target,interval):
    # Walk backwards only. A later unrelated edit cannot be a prerequisite.
    needed=[]
    for i in reversed(range(len(scopes))):
        scope=scopes[i]
        live=not interval or not scope['dates'] or any(a<=interval[1] and b>=interval[0] for a,b in scope['dates'])
        if (live and related(scope,target)) or any(related(scope,scopes[j]) for j in needed):
            needed.append(i)
    return reversed(needed)


# A different process may hold the SQLite writer while we first encounter
# an old payload. Retain just its immutable projection until it can be stored.
_deferred_scopes={}


@lru_cache(maxsize=1024)
def _scope_projection(raw):
    # Read-only by contract. A replacement projection carries different bytes.
    return json.loads(raw)


def indexed_scope(db,key,raw=None):
    if raw is None:
        row=db.execute('SELECT scope FROM edit_dependencies WHERE body=?',(key,)).fetchone()
        if row:raw=row[0]
    if raw:
        scope=_scope_projection(raw) if len(raw)<=4096 else json.loads(raw)
        if scope.get('version')==4:return scope
    with _record_lock:scope=_deferred_scopes.get(key)
    if scope is None:
        record=json.loads(edit_payloads.read(db,key))
        scope=dependency_scope(record.get('request',{}),record)
    if not db.in_transaction:
        # Do not wait for another editor to commit just to cache a projection.
        timeout=db.execute('PRAGMA busy_timeout').fetchone()[0]
        try:
            db.execute('PRAGMA busy_timeout=0')
            with db:db.execute('INSERT OR REPLACE INTO edit_dependencies VALUES (?,?)',(key,json.dumps(scope)))
            with _record_lock:_deferred_scopes.pop(key,None)
        except sqlite3.OperationalError as error:
            if (error.sqlite_errorcode & 255) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):raise
            with _record_lock:
                if len(_deferred_scopes)>=128:_deferred_scopes.pop(next(iter(_deferred_scopes)))
                _deferred_scopes[key]=scope
        finally:db.execute(f'PRAGMA busy_timeout={timeout}')
    return scope


@lru_cache(maxsize=64)
def geometry_revision(journal_path,rev):
    # A catalog-only revision may reuse another edition's verified topology.
    return call(rev,'stats')['dataRevision']


def query_scope(db,rev,request,record=None,owners=(),interval=None):
    target=dependency_scope(request,record,owners)
    # The edited side alone does not identify former or opposite owners.
    # Read only incident faces of this immutable edition, including ancestors.
    boundary=request.get('boundary')
    if not isinstance(boundary,dict) or not boundary.get('edge'):return target
    if map_sync.WORK or remote('local-status'):
        names=set()
        for side in call(rev,'incidentOwners',edge=int(boundary['edge']),interval=interval):
            face=side['face']
            target['refs']['face'].append([face,face])
            names.update(side['owners'])
        target['adjacent']=sorted(names.difference(target['names']))
        return target
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='edition'").fetchone():return target
    edition=db.execute('SELECT id FROM edition WHERE revision=?',(rev,)).fetchone()
    if not edition:
        source=geometry_revision(str(JOURNAL),rev)
        edition=db.execute('SELECT id FROM edition WHERE revision=?',(source,)).fetchone()
        if not edition:raise ValueError('Missing verified topology for shared boundary')
    faces=set()
    for pair in db.execute('''SELECT l,r FROM edge WHERE number=? AND EXISTS
                           (SELECT 1 FROM edition_member WHERE edition=? AND block=edge.block)''',
                           (int(boundary['edge']),edition[0])):
        faces.update(n for n in pair if n)
    names=set(target['names'])
    for face in faces:
        target['refs']['face'].append([face,face])
        for start,end,chain in db.execute('''SELECT first,last,chain FROM ownership WHERE face=? AND EXISTS
                                         (SELECT 1 FROM edition_member WHERE edition=? AND block=ownership.block)''',
                                         (face,edition[0])):
            if not interval or start<=interval[1] and end>=interval[0]:names.update(json.loads(chain))
    target['adjacent']=sorted(names.difference(target['names']))
    return target


def selected_bodies(db,rev,count,interval,request=None,owners=(),*,target=None):
    if not count:return []
    rows=db.execute('''SELECT e.body,d.scope FROM edits e LEFT JOIN edit_dependencies d ON d.body=e.body
                       WHERE e.rev=? AND e.generation<=? ORDER BY e.generation''',(rev,count)).fetchall()
    if len(rows)!=count:raise ValueError('Incomplete edit sequence')
    target=target or query_scope(db,rev,request or {},owners=owners,interval=interval)
    indices=required_indices([indexed_scope(db,k,raw) for k,raw in rows],target,interval)
    return [(i,rows[i][0]) for i in indices]


def load_selected(db,rev,selected):
    with _record_lock:
        cached=_record_cache.get((str(JOURNAL),rev),())
    return [cached[i] if i<len(cached) else json.loads(edit_payloads.read(db,body)) for i,body in selected]


def scoped_records(db,rev,count,interval,request=None,owners=(),*,target=None,worker=False):
    selected=selected_bodies(db,rev,count,interval,request,owners,target=target)
    if not worker or not selected:return load_selected(db,rev,selected)
    _range_rows(db,rev)
    def stamp(n):
        return db.execute('SELECT stamp FROM edit_ranges_rows WHERE rev=? AND generation=?',(rev,n)).fetchone()[0]
    return [dict(stamp=stamp(i+1),journalBody=body.hex()) for i,body in selected]


def handle(r,route,q,rev,current):
    with closing(journal()) as db,db:
        count=q.get('faceGeneration')
        if type(count) is not int or not 0<=count<=generation(db,rev):
            raise ValueError('수정 시작 당시의 국경을 찾을 수 없습니다.')
        interval=None
        if route=='/vertices':
            interval=(q['date'],q['date'])
        elif q.get('boundary') and not q.get('continuous') and q.get('faceAction')!='delta':
            interval=q.get('periodRange')
        # UI inside points are projected. Only the anchored preview below
        # has canonical coordinates suitable for spatial dependency lookup.
        scope={**q,**q.get('transfer',{}),'inside':[]}
        edits=scoped_records(db,rev,count,interval,scope,worker=True)
        args=dict(edits=edits,id=q['id'],date=q['date'])
        if q.get('faceAction')=='delta' and route in ('/preview','/save'):
            import boundary_restore
            request=boundary_restore.resolve(r,rev,edits,q)
        elif q.get('faceAction')=='restore':
            import editing
            change=editing.archived_review(r.git,q['record'])
            periods=q['intervals']
            for row in periods:
                if not any(c['id']==row['id'] and c['start']<=row['start']<=row['end']<=c['end'] for c in change['changes']):
                    raise ValueError('Outside archived edit dates')
            request=dict(restore=dict(current=change['arc']['after'],original=change['arc']['before'],intervals=periods))
        elif q.get('faceAction')=='territories':
            request=dict(territories=q['territories'],definitions=q.get('definitions',[]))
            if 'seams' in q:request['seams']=q['seams']
        elif q.get('faceAction')=='frontier':
            if not any(t['id']==q['id'] and t['start']<=q['date']<=t['end'] for t in q['frontier']['reviews']):
                raise ValueError('Select a reviewed frontier period')
            request=dict(frontier=q['frontier'])
        elif q.get('faceAction')=='ownership':
            if route=='/vertices':
                point=r.proj.transform(*(np.array(q['position'])*r.U),direction=TransformDirection.INVERSE)
                return pick(r,q,call(rev,'faces',point=list(point),**args))
            request=dict(q['transfer'])
            number=str(request['face'])
            if not number.isascii() or not number.isdecimal() or not 0<int(number)<=9007199254740991:
                raise ValueError('영토 조각 번호를 확인하세요.')
            request['face']=int(number)
            if not request['start']<=q['date']<=request['end']:raise ValueError('선택 날짜를 확인하세요.')
        elif route=='/vertices':
            if 'boundary' not in q:return nearest(r,q,call(rev,'near',**args))
            line=call(rev,'boundaryPath',**args,boundary=q['boundary'])
            a,b=selected_range(q,line)
            if q.get('restoreRange'):
                return dict(ringPoints=project(r,line).tolist(),source=line,start=a,end=b,pins=[])
            coords=line[a:b+1]
            return dict(pins=[],coordinates=coords,fixedAnchors=[coords[0],coords[-1]])
        else:
            line=call(rev,'boundaryPath',**args,boundary=q['boundary'],exact=True)
            # The screen only identifies a unique range. Bind its section, retained
            # vertices and source cuts against the original coordinates below.
            start,end=selected_range(q,display_coordinates(line))
            exact=source_tokens(q['inside'],start,end)
            if exact is not None:
                inside=exact
            else:
                inside=[start+p if type(p) is int else list(r.proj.transform(
                    p[0]*r.U,p[1]*r.U,direction=TransformDirection.INVERSE,errcheck=True)) for p in q['inside']]
            request=dict(id=q['id'],boundary=q['boundary'],date=q['date'],inside=inside,start=start,
                         end=end,periodRange=q.get('periodRange'))
            if exact is not None:
                request.update(sourceSubdivision=True,generatedSourceCut=True)
        if 'boundary' in request:
            if q.get('faceAction')=='delta':
                line=call(rev,'boundaryPath',**args,boundary=request['boundary'],exact=True)
            anchor(request,line)
        if 'boundary' in request and (q.get('faceAction')=='delta' or q.get('continuous')):
            import boundary_restore
            import world_faces
            request.pop('periodRange',None)
            boundary_restore.limit(world_faces,rev,edits,request,q.get('periodRange'))
        span=request.get('periodRange') if 'boundary' in request else None
        prior=scoped_records(db,rev,count,span,request,worker=True)
        inputs=tuple((e['stamp'],e['journalBody']) for e in prior)
        result,stamp=cached_preview(rev,inputs,json.dumps(request,sort_keys=True))
        if map_sync.WORK:
            subject=stamp
            stamp=work_preview(db,rev,count,subject,q['stamp'] if route=='/save' else None)
        if route=='/save':
            check_approval(q,stamp)
            operation=stamp if map_sync.WORK else (str(uuid.UUID(q['operationId'])) if q.get('operationId') else str(uuid.uuid4()))
            previous=db.execute('SELECT body,error FROM pending_edits WHERE stamp=?',(stamp,)).fetchone()
            if previous and previous[1]:
                old=json.loads(edit_payloads.read(db,previous[0]))
                if (old.get('request'),old.get('approval'),old.get('reason'))==(request,q['approval'],q['reason']):
                    operation=old['operationId']
            record=dict(request=request,stamp=stamp,operationId=operation,approval=q['approval'],reason=q['reason'],
                        ranges=result['ranges'],before=result.get('before'),origin=rev)
            if map_sync.WORK:record['approvedScope']=subject
            if 'boundary' in request:
                record['bounds']=sh.MultiPoint(result['before']+result['line']).bounds
            for attempt in range(4):
                latest=r.head()
                target=query_scope(db,latest,request,record,interval=interval)
                active=current_generation(db,latest,target=target,interval=interval)
                _range_rows(db,latest)
                # A deliberate repeat after undo has a fresh baseline.
                if has_stamp(db,latest,stamp,active,count if latest==rev else 0) or (
                        latest!=rev and dict(call(latest,'publishedOperations')).get(operation)==stamp):
                    return dict(localSaved=True,faceSaved=True,revision=latest,generation=active,queued=False,duplicate=True)
                if result.get('counts') and 'allocation' not in record:
                    record['allocation']=call(rev,'reserve',counts=result['counts'],operationId=record['operationId'])
                try:
                    unchanged=latest==rev and count==active
                    if not unchanged and (latest==rev or topology_tree(rev)==topology_tree(latest)):
                        def dependencies(edition,end):
                            return [body for _,body in selected_bodies(db,edition,end,span,target=target)]
                        unchanged=dependencies(rev,count)==dependencies(latest,active)
                    moved=record if unchanged else replay(latest,active,record,db=db)
                except ValueError as error:
                    place=f"{q['id']} · {q['date']} · {request.get('boundary','영토')} · {error}"
                    with db:
                        edit_payloads.queue(db,stamp,rev,json.dumps(record,ensure_ascii=False),place)
                        map_sync.remember(db,record,rev,count+1,place)
                    transfer=map_sync.saved(record,rev,count+1,place,db=db)
                    if 'boundary' in request and q.get('compareConflict'):
                        prior=scoped_records(db,latest,active,interval,target=target,worker=True)
                        paths=call(latest,'near',edits=prior,id=request['id'],date=request['date'],
                                   box=sh.LineString(record['before']).bounds)
                        return dict(localSaved=False,conflict=place,**transfer,
                                    paths=[project(r,line).tolist() for _,line in paths])
                    raise ValueError(place+' 해당 구간만 다시 확인하세요.') from error
                if append_record(db,latest,active,moved,send=True):
                    return dict(localSaved=True,faceSaved=True,revision=latest,generation=active+1,queued=False,
                                **map_sync.saved(moved,latest,active+1,db=db))
            with db:
                edit_payloads.queue(db,stamp,'',json.dumps(record,ensure_ascii=False))
                map_sync.remember(db,record,rev,count+1)
            return dict(localSaved=True,faceSaved=True,revision=latest,queued=True,
                        **map_sync.saved(record,rev,count+1,db=db))
        if q.get('faceAction')=='delta':
            return dict(stamp=stamp,affected=result['ranges'])
        if 'face' in request or 'frontier' in request or 'restore' in request or 'territories' in request:return dict(stamp=stamp,change=result)
        return dict(stamp=stamp,faceEdit=True,periodRange=request.get('periodRange'),affected=result['ranges'],line=project(r,result['line']).tolist(),
                    targets=[dict(id=q['id'],boundary=request['boundary'],start=q['date'],end=q['date'],key=stamp)],
                    groups=[dict(keys=[stamp],required=True)],similar=[],pins=[],anchors=[],segments=[])

def selected_stamps(stamps):
    if (not isinstance(stamps,list) or not stamps or
        not all(isinstance(k,str) and k.strip() for k in stamps) or len(set(stamps))!=len(stamps)):
        raise ValueError('게시할 편집의 고유 stamp 목록을 선택하세요.')
    return set(stamps)


def publication_token(rev,rows):
    # Bind the exact approval bodies and their journal order, never a prefix length.
    keys=[stamp for n,stamp,body in rows]
    receipt=[rev,[(n,body.hex()) for n,stamp,body in rows]]
    return json.dumps([keys,receipt],separators=(',',':'))


def publication_dependency(db,body,scope,target):
    if not related(scope,target):return False
    if scope['unknown'] or target['unknown'] or not scope['dates'] or not target['dates']:return True
    if any(a<=d and c<=b for a,b in scope['dates'] for c,d in target['dates']):return True
    if not shares_reference(scope,target):return False
    # An identity first allocated by an earlier edit must exist even if the
    # subsequent edit assigns it to a different historical period.
    grants=json.loads(edit_payloads.read(db,body)).get('allocation') or {}
    return any(g['start']<=b and a<g['start']+g['count'] for kind,g in grants.items()
               for a,b in target['refs'][kind])


def independent_selection(rev,prefix,record,boundary):
    """Prove that an unselected, detached boundary commutes with a face selection."""
    req=record['request']
    if (set(req)!={'territories','definitions'} or req['definitions'] or not req['territories']
            or 'boundary' not in boundary['request'] or not boundary.get('bounds')
            or not boundary.get('ranges') or any(not b.get('face') for b in boundary['ranges'])):
        return None
    faces={b['face'] for b in boundary['ranges']}
    for t in req['territories']:
        s=t.get('selection') or {}
        if (set(t)!={'id','start','end','geometry','selection'} or set(s)!={'faces','replacement'}
                or not s['faces'] or faces.intersection(s['faces'])):
            return None
    check_approval(boundary,boundary['stamp'])
    # Both original approvals must still pass, in their original context.
    replay(rev,prefix,boundary)
    replay(rev,[*prefix,boundary],record)
    replay(rev,[*prefix,record],boundary)
    def outline(edits,t):
        [(owner,raw,(start,end))]=call(rev,'drafts',ids=[t['id']],date=t['start'],
                                      sharedRuns=True,edits=edits)
        if owner!=t['id'] or start>t['start'] or end<t['end']:
            raise ValueError('Split the detached selection at each existing boundary change')
        g=sh.geometry.shape(raw)
        if not g.is_valid or g.is_empty:raise ValueError('Invalid detached outline')
        return g
    standalone={}
    for t in req['territories']:
        before=outline(prefix,t)
        with_boundary=outline([*prefix,boundary],t)
        after=outline([*prefix,record],t)
        approved=sh.geometry.shape(t['geometry'])
        if not outline([*prefix,record,boundary],t).equals(approved):return None
        change=before.symmetric_difference(after)
        # A difference in any selected component, shared endpoint, or
        # effective date keeps the dependency mandatory.
        if (change.is_empty or not change.equals(with_boundary.symmetric_difference(approved))
                or change.distance(before.symmetric_difference(with_boundary))<=1e-10
                or not before.symmetric_difference(with_boundary).equals(after.symmetric_difference(approved))):
            return None
        standalone[(t['id'],t['start'],t['end'])]=after
    return standalone


def publication_selection(db,rev,stamps,token=None,*,independent=None):
    wanted=None if stamps is None else selected_stamps(stamps)
    if token is not None:
        try:
            listed,receipt=json.loads(token)
            confirmed=selected_stamps(listed)
        except (TypeError,ValueError):
            raise ValueError('게시 목록을 다시 확인하세요.') from None
        if wanted is not None and wanted!=confirmed:raise ValueError('선택한 편집이 확인 목록과 다릅니다.')
        wanted=confirmed
    _range_rows(db,rev)
    pending=db.execute('''SELECT r.generation,r.stamp,e.body,p.rev,p.body,p.error
        FROM edit_ranges_rows r JOIN edits e USING (rev,generation)
        JOIN pending_edits p ON p.stamp=r.stamp WHERE r.rev=? ORDER BY r.generation''',(rev,)).fetchall()
    rows=[(n,key,body) for n,key,body,base,current,error in pending
          if base==rev and body==current and error is None and (wanted is None or key in wanted)]
    keys={key for n,key,body in rows}
    if len(keys)!=len(rows) or (wanted is not None and keys!=wanted):
        raise ValueError('미게시 편집의 판본이나 상태가 바뀌었습니다. 게시 목록을 다시 확인하세요.')
    if token is not None and token!=publication_token(rev,rows):
        raise ValueError('편집 내역이 바뀌었습니다. 다시 확인하세요.')
    edits=load_selected(db,rev,[(n-1,body) for n,key,body in rows])
    omitted=[(n,key,body) for n,key,body,*rest in pending if key not in keys]
    missing=set()
    for index,((n,key,_),record) in enumerate(zip(rows,edits,strict=True)):
        if record['stamp']!=key:raise ValueError('편집 승인 기록이 일치하지 않습니다.')
        if not omitted or omitted[0][0]>=n:continue
        request=record['request']
        target=query_scope(db,rev,request,record,interval=request.get('periodRange'))
        # Coarse grid cells can span several countries. A source-only walk
        # cannot introduce new sides. Prove its approval still matches on
        # the selected prefix before discounting a spatial-only dependency.
        walk=(set(request)<=set(('territories','definitions')) and not request.get('definitions')
              and request.get('territories') and all(
                  t.get('retainSourceWalk') is True and set(t)=={'id','start','end','geometry','retainSourceWalk'}
                  for t in request['territories']))
        complete=(not request.get('definitions') and set(request)<={'territories','definitions'}
                  and request.get('territories') and all(t.get('geometry') and set(t)<={
                      'id','start','end','geometry','partitionParent','remainder','reviewedFragments'}
                      for t in request['territories']))
        outlines=None
        checked=False
        detached=False
        for generation_no,other,body in omitted:
            if generation_no>=n:break
            if other in missing:continue
            scope=indexed_scope(db,body)
            if not publication_dependency(db,body,scope,target):continue
            if (walk or complete) and scope['dates'] and target['dates'] and not related(scope,dict(target,boxes=[])):
                # Replaying checks the original side of a replacement. Also
                # exclude any new contact with an omitted edit's real extent.
                if not walk:
                    if outlines is None:
                        outlines=[sh.geometry.shape(t['geometry']) for t in request['territories']]
                    if any(poly.distance(sh.box(*box))<=1e-10 for box in scope['boxes'] for poly in outlines):
                        missing.add(other)
                        continue
                if not checked:
                    replay(rev,edits[:index],record)
                    checked=True
                continue
            if not detached and request.get('territories') and all(t.get('selection') for t in request['territories']):
                proof=independent_selection(rev,edits[:index],record,json.loads(edit_payloads.read(db,body)))
                if proof:
                    if independent is not None:independent[key]=proof
                    detached=True
                    continue
            missing.add(other)
    if missing:
        raise ValueError('필수 선행 편집이 선택되지 않아 게시 보류 · '+', '.join(sorted(missing)))
    return rows,edits


def await_viewer(db,edition,rows):
    with db:
        for _,stamp,body in rows:
            if db.execute("""UPDATE pending_edits SET error=? WHERE stamp=? AND body=? AND error IS NULL""",
                          ('데이터 게시됨 · Viewer 연결 확인 대기 '+edition,stamp,body)).rowcount:
                db.execute('INSERT OR REPLACE INTO pending_viewer VALUES(?,?,?)',(stamp,body,edition))


def viewer_rows(db,rev,stamps):
    wanted=None if stamps is None else selected_stamps(stamps)
    return [(n,key,body) for n,key,body in db.execute('''SELECT p.rowid,p.stamp,p.body FROM pending_edits p
        JOIN pending_viewer v USING(stamp,body) WHERE v.edition=? ORDER BY p.rowid''',(rev,))
        if wanted is None or key in wanted]


def publication_list(rev,*,stamps=None):
    with closing(journal()) as db:
        if stamps is None:current_generation(db,rev)
        waiting=viewer_rows(db,rev,stamps)
        if waiting:
            if stamps is not None and len(waiting)!=len(stamps):
                raise ValueError('Viewer 연결 확인과 새 편집 게시를 분리하세요.')
            items=[]
            for _,key,body in waiting:
                record=json.loads(edit_payloads.read(db,body))
                items.append(dict(stamp=key,reason=record['reason'],ranges=record['ranges']))
            return dict(revision=rev,items=items,conflicts=[],resumeViewer=True,
                        token='viewer:'+publication_token(rev,waiting))
        rows,edits=publication_selection(db,rev,stamps)
        conflicts=[dict(stamp=k,message=msg) for k,msg in db.execute(
            'SELECT stamp,error FROM pending_edits WHERE error IS NOT NULL')]
    return dict(revision=rev,conflicts=conflicts,transfer=map_sync.status(),
                items=[dict(stamp=e['stamp'],reason=e['reason'],ranges=e['ranges']) for e in edits],
                token=publication_token(rev,rows))

def publish_candidate(base,source):
    payload=json.dumps(dict(action='resumeViewer' if base is None else 'publish',base=base,source=source)).encode()
    proc=subprocess.run(['node','tools/data/face-edition.mjs'],cwd=APP,input=payload,
        stdout=subprocess.PIPE,check=True,creationflags=subprocess.CREATE_NO_WINDOW)
    result=json.loads(proc.stdout.splitlines()[-1])
    if result.get('local'):
        map_sync.resume_world()
    if 'retryBase' not in result and result.get('revision') != source and not result.get('duplicate'):
        raise ValueError('Unexpected confirmed edition')
    return result


def resume_viewer(db,rev,rows):
    published=dict(call(rev,'publishedOperations'))
    for _,key,body in rows:
        record=json.loads(edit_payloads.read(db,body))
        check_approval(record,key)
        if published.get(record.get('operationId'))!=key:raise ValueError('게시한 편집과 원격 판본이 다릅니다.')
    result=publish_candidate(None,rev)
    if result.get('revision')!=rev:raise ValueError('Viewer 연결 중 원격 판본이 변경되었습니다.')
    finish_viewer(db,rev,rows)
    return dict(result,resumed=True)


def finish_viewer(db,rev,rows):
    with db:
        for _,key,body in rows:
            removed=db.execute('''DELETE FROM pending_viewer WHERE stamp=? AND body=? AND edition=?''',
                               (key,body,rev)).rowcount
            if removed:
                db.execute('DELETE FROM pending_edits WHERE stamp=? AND body=?',(key,body))
                _release_pending(db,body)


def verify_prepared_territories(revision,edits,*,base=None,independent=None):
    """Check every stored period covered by a complete outline approval."""
    def outline(source,batch,owner,day):
        [(name,body,(first,stop))]=call(source,'drafts',edits=batch,
            ids=[owner],date=day,sharedRuns=True)
        if name!=owner or not first<=day<=stop or body is None:
            raise ValueError(f'승인 외곽 적용 기간 불일치 · {owner} · {day}')
        geometry=sh.geometry.shape(body)
        if geometry.is_empty or not geometry.is_valid:
            raise ValueError(f'잘못된 외곽 · {owner} · {day} · {sh.is_valid_reason(geometry)}')
        return geometry,stop

    # Later replacements supersede an interval. Later shared lines instead
    # require checking both the original approval and the composed outline.
    covered={}
    boundaries={}
    for i in reversed(range(len(edits))):
        edit=edits[i]
        if 'boundary' in edit['request']:
            for span in edit['ranges']:
                for owner in span['owners']:
                    boundaries.setdefault(owner,[]).append((span['start'],span['end']))
        for row in edit['request'].get('territories',()):
            owner=row['id']
            start,end=row['start'],row['end']
            later=covered.setdefault(owner,[])
            if row.get('retireAggregate'):
                if base is None:raise ValueError('Missing aggregate source edition')
                verify_aggregate_coverage(base,edits[:i],row,prepared=revision)
            if row.get('geometry') is not None and 'sourceFace' not in row:
                approved=sh.geometry.shape(row['geometry'])
                if independent and edit['stamp'] in independent:
                    approved=independent[edit['stamp']][owner,start,end]
                patches=[(a,b) for a,b in boundaries.get(owner,[]) if a<=end and start<=b]
                day=start
                while day<=end:
                    stop=max((b for a,b in later if a<=day<=b),default=None)
                    if stop is None:
                        actual,stop=outline(revision,[],owner,day)
                        expected=approved
                        if any(a<=day<=b for a,b in patches):
                            if base is None:raise ValueError('공유선 검증 기준 판본이 필요합니다.')
                            original,prior_end=outline(base,edits[:i+1],owner,day)
                            if not original.equals(approved):
                                raise ValueError(f'공유선 수정 전 승인 외곽 불일치 · {owner} · {day}')
                            expected,final_end=outline(base,edits,owner,day)
                            stop=min(stop,prior_end,final_end)
                        if not actual.equals(expected):
                            raise ValueError(f'저장된 정본과 승인 외곽 불일치 · {owner} · {day} · {sh.is_valid_reason(actual)}')
                        for a,b in patches:
                            if day<a<=stop:stop=(date.fromisoformat(a)-timedelta(days=1)).isoformat()
                            elif day<=b<stop:stop=b
                    if stop>=end:break
                    day=(date.fromisoformat(stop)+timedelta(days=1)).isoformat()
            if 'sourceFace' not in row:later.append((start,end))


def _publication_queue_revision(db,rev,rows):
    """Accept an identical carry, never a changed or partially moved selection."""
    moved=set()
    for _,key,body in rows:
        row=db.execute('SELECT rev FROM pending_edits WHERE stamp=? AND body=? AND error IS NULL',
                       (key,body)).fetchone()
        if row:moved.add(row[0])
        if not row or len(moved)!=1:
            raise ValueError('게시 준비 중 선택한 편집이 변경되었습니다. 게시 목록을 다시 확인하세요.')
    if rev in moved:return rev
    current,=moved
    tree=topology_tree(rev)
    if tree and tree==topology_tree(current):
        # Re-run dependency checks against the new queue. Generation numbers
        # can differ, but selected immutable bodies and order must not.
        verified,_=publication_selection(db,current,[key for _,key,_ in rows])
        if [r[1:] for r in verified]==[r[1:] for r in rows]:return current
    raise ValueError('게시 준비 중 선택한 편집이 변경되었습니다. 게시 목록을 다시 확인하세요.')


def revalidate_selection(db,base,rows,selected,published):
    remaining,records,edits,held=[],[],[],[]
    for row,record in zip(rows,selected,strict=True):
        _,key,body=row
        operation=record.get('operationId')
        if operation in published:
            if published[operation]!=key:raise ValueError('게시 번호에 다른 승인이 연결되었습니다.')
        else:
            if held:
                target=query_scope(db,base,record['request'],record,interval=record['request'].get('periodRange'))
                if any(publication_dependency(db,other,indexed_scope(db,other),target) for _,other,_ in held):
                    held.append((key,body,'보류된 선행 편집과 연결된 구간'))
                    continue
            try:edits.append(replay(base,edits,record))
            except ChangedSelection as error:
                held.append((key,body,str(error)))
                continue
        remaining.append(row)
        records.append(record)
    if held:
        with db:
            for key,body,reason in held:
                if db.execute('''UPDATE pending_edits SET error=?
                                 WHERE stamp=? AND body=? AND error IS NULL''',(reason,key,body)).rowcount!=1:
                    raise ValueError('게시 중 편집이 변경되었습니다. 다시 확인하세요.')
    return remaining,records,edits,[key for key,_,_ in held]


def store(rev,publish=False,token=None,*,stamps=None):
    if stamps is None and token is None:
        raise ValueError('게시할 편집 stamp 목록 또는 확인한 게시 목록이 필요합니다.')
    with closing(journal()) as db:
        if isinstance(token,str) and token.startswith('viewer:'):
            rows=viewer_rows(db,rev,stamps)
            if not publish or not rows or token!='viewer:'+publication_token(rev,rows):
                raise ValueError('Viewer 연결 대기 목록을 다시 확인하세요.')
            return resume_viewer(db,rev,rows)
        independent={}
        rows,selected=publication_selection(db,rev,stamps,token,independent=independent)
        for e in selected:check_approval(e,e['stamp'])
        base,edits=rev,selected
        deferred=[]
        for attempt in range(4):
            candidate=call(base,'prepare',edits=edits)
            verify_prepared_territories(candidate['revision'],edits,base=base,independent=independent)
            if not publish or not edits:return candidate
            # A concurrent carry may move a selected approval while preparing.
            # New, unrelated approvals never join this immutable selection.
            queue_revision=_publication_queue_revision(db,rev,rows)
            result=publish_candidate(base,candidate['revision'])
            if 'retryBase' not in result:break
            if attempt==3:
                raise ValueError('원격 판본이 계속 변경되어 게시를 보류했습니다. 저장한 변경은 유지됩니다.')
            base=result['retryBase']
            independent.clear()
            published=dict(call(base,'publishedOperations'))
            rows,selected,edits,held=revalidate_selection(db,base,rows,selected,published)
            deferred.extend(held)
            if not rows:raise ValueError('공유 경계 충돌로 게시 보류 · '+str(len(deferred))+'건')
            if not edits:
                await_viewer(db,base,rows)
                return dict(resume_viewer(db,base,rows),held=deferred)
        with db:
            db.executemany('DELETE FROM pending_edits WHERE stamp=? AND rev=? AND body=? AND error IS NULL',
                           [(key,queue_revision,body) for _,key,body in rows])
        # A parallel reader may have observed the channel before the pin.
        finish_viewer(db,result['revision'],rows)
        return dict(result,retries=attempt+int(bool(result.get('duplicate'))),held=deferred)
