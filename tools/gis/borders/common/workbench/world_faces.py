"""World topology workbench: immutable reads and approved edit journal."""
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import threading
from contextlib import closing
from pathlib import Path

import numpy as np
import shapely as sh
from pyproj.enums import TransformDirection

from editing import APP
from workbench.source_cut import source_tokens


def check_approval(q,stamp):
    import re
    proof=q['approval']
    if (not q['reason'].strip() or proof.get('confirmed') is not True or
        proof.get('stamp')!=stamp or q.get('stamp')!=stamp or not proof.get('sources')):
        raise ValueError('A current approved preview and sources are required')
    for item in [*proof['sources'],proof['reference'],proof['visual']]:
        if not item.get('reference') or not re.fullmatch('[0-9a-f]{64}',item.get('sha256','')):
            raise ValueError('Missing source, comparison or visual evidence')

JOURNAL=Path(__file__).resolve().parents[5]/'.pando-store'/'world-face-edits.sqlite'
_lock=threading.RLock()
_worker=None
_revision=None

def call(rev,action,**params):
    global _worker,_revision
    with _lock:
        if _worker is None or _revision!=rev or _worker.poll() is not None:
            if _worker and _worker.poll() is None:
                _worker.stdin.close()
                _worker.wait()
            _worker=subprocess.Popen(['node','--max-old-space-size=7000','tools/data/face-service.mjs',rev],
                cwd=APP,stdin=subprocess.PIPE,stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW)
            _revision=rev
        _worker.stdin.write(json.dumps(dict(action=action,**params),allow_nan=False).encode()+b'\n')
        _worker.stdin.flush()
        data=_worker.stdout.readline()
        if not data:raise RuntimeError('Territorial projection stopped')
        response=json.loads(data)
        if 'error' in response:raise ValueError(response['error'])
        return response['result']

def journal():
    JOURNAL.parent.mkdir(exist_ok=True,parents=True)
    db=sqlite3.connect(JOURNAL,timeout=15)
    db.execute('CREATE TABLE IF NOT EXISTS edits(rev TEXT, generation INTEGER, body TEXT, PRIMARY KEY(rev,generation))')
    return db

def records(db,rev):
    return [json.loads(body) for body, in db.execute('SELECT body FROM edits WHERE rev=? ORDER BY generation',(rev,))]

def original(rev,asset):
    return sh.from_geojson(call(rev,'geometry',ref=asset['id'],hash=asset['contentSha256']))

def display(r,rev,day,requested):
    with closing(journal()) as db:
        edits=records(db,rev)
    paths={}
    affected=set()
    for e in edits:
        for span in e['ranges']:
            if span['start']<=day<=span['end']:affected.update(span['owners'])
    for owner in affected.intersection(requested):
        g=sh.geometry.shape(call(rev,'draft',date=day,id=owner,edits=edits))
        screen=sh.transform(g,lambda xy:np.column_stack(r.proj.transform(*xy.T))/r.U)
        paths[owner]=base64.b64encode(r.encode(screen)).decode()
    return dict(generation=len(edits),paths=paths)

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
        if best is None or distances[j]<best[0]:best=distances[j],run,j,xy
    if best is None:raise ValueError('No active shared boundary')
    distance,run,j,xy=best
    a,b=j,j+1
    radius=q.get('radius',0)
    while a and np.linalg.norm(pos-xy[a-1])<=radius:a-=1
    while b+1<len(xy) and np.linalg.norm(pos-xy[b+1])<=radius:b+=1
    if np.array_equal(xy[a],xy[b]):a,b=j,j+1
    return dict(ring=run,points=xy.tolist(),distance=float(distance**.5),start=a,end=b,
                index=int(np.argmin(np.linalg.norm(xy-pos,axis=1))),faceGeneration=q['faceGeneration'])

def pick(r,q,packet):
    hits=[]
    p=sh.Point(r.proj.transform(*(np.array(q['position'])*r.U),direction=TransformDirection.INVERSE))
    for row in packet['faces']:
        lines=[sh.LineString(path) for path in row['paths']]
        if sum(poly.contains(p) for poly in sh.get_parts(sh.polygonize(lines)))%2:hits.append(row)
    if len(hits)!=1:raise ValueError('귀속이 명확한 조각 내부를 선택하세요.')
    row=hits[0]
    return dict(face=row['face'],owner=row['owner'],start=row['from'],end=row['to'],
        members=packet['members'],paths=[project(r,path).tolist() for path in row['paths']])

def preview(rev,edits,request):
    box=None
    if 'run' in request:
        path=dict(call(rev,'near',edits=edits,id=request['id'],date=request['date']))[request['run']]
        old=path[request['start']:request['end']+1]
        points=old+[p for p in request['inside'] if isinstance(p,list)]
        box=sh.MultiPoint(points).bounds
    result=call(rev,'preview',edits=edits,request=request,box=box)
    if 'run' in request:
        if result.get('sourceSubdivisionProof',{}).get('exactDirectedLineConserved') is True:
            if request.get('sourceSubdivision') is not True:
                raise ValueError('Unexpected subdivision proof')
            result.pop('neighbours',None)
            stamp=hashlib.sha256(json.dumps([rev,[e['stamp'] for e in edits],request,result],sort_keys=True).encode()).hexdigest()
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
    elif 'outlineRepairs' in request:
        if not request['bindings'] or not request['outlineRepairs']:
            raise ValueError('Empty outline repair')
    elif 'territories' in request:
        bodies=[]
        for row in request['territories']:
            poly=sh.geometry.shape(row['geometry'])
            if poly.is_empty or not poly.is_valid:
                raise ValueError(row['id']+' '+sh.is_valid_reason(poly))
            for prior,peer in bodies:
                if prior['start']<=row['end'] and row['start']<=prior['end'] and poly.intersection(peer).area>1e-12:
                    raise ValueError('Overlapping replacements '+prior['id']+' '+row['id']+' '+row['start'])
            bodies.append((row,poly))
        candidate=edits+[dict(request=request,stamp='territory-preview-'+hashlib.sha256(json.dumps(request).encode()).hexdigest())]
        projected=call(rev,'draftTerritories',edits=candidate)
        for (row,poly),raw in zip(bodies,projected,strict=True):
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
    stamp=hashlib.sha256(json.dumps([rev,[e['stamp'] for e in edits],request,result],sort_keys=True).encode()).hexdigest()
    return result,stamp

def handle(r,route,q,rev,current):
    with closing(journal()) as db,db:
        if route=='/save':db.execute('BEGIN IMMEDIATE')
        edits=records(db,rev)
        if q.get('faceGeneration')!=len(edits):raise ValueError('영토 조각 판본을 다시 불러오세요.')
        args=dict(edits=edits,id=q['id'],date=q['date'])
        if q.get('faceAction')=='restore':
            import editing
            with closing(editing.journal(r.git)) as archive:
                payload=archive.execute('SELECT payload FROM changesets WHERE record=? AND revision IS NOT NULL',(q['record'],)).fetchone()
            if not payload:raise ValueError('Missing archived review')
            change=json.loads(payload[0])
            periods=q['intervals']
            for row in periods:
                if not any(c['id']==row['id'] and c['start']<=row['start']<=row['end']<=c['end'] for c in change['changes']):
                    raise ValueError('Outside archived edit dates')
            request=dict(restore=dict(current=change['arc']['after'],original=change['arc']['before'],intervals=periods))
        elif q.get('faceAction')=='outlineRepairs':
            request=dict(outlineRepairs=q['outlineRepairs'],bindings=q['bindings'])
        elif q.get('faceAction')=='territories':
            request=dict(territories=q['territories'],definitions=q.get('definitions',[]))
            if 'seams' in q:request['seams']=q['seams']
        elif q.get('faceAction')=='ownership':
            if route=='/vertices':return pick(r,q,call(rev,'faces',**args))
            request=q['transfer']
            if not request['start']<=q['date']<=request['end']:raise ValueError('선택 날짜를 확인하세요.')
        elif route=='/vertices':
            rows=call(rev,'near',**args)
            if 'start' not in q:return nearest(r,q,rows)
            line=dict(rows)[q['ring']]
            if not 0<=q['start']<q['end']<len(line):raise ValueError('공유선 범위를 확인하세요.')
            coords=line[q['start']:q['end']+1]
            return dict(pins=[],coordinates=coords,fixedAnchors=[coords[0],coords[-1]])
        else:
            exact=source_tokens(q['inside'],q['start'],q['end'])
            if exact is not None:
                source=call(rev,'runSource',**args,run=q['ring'])
                if not 0<=q['start']<q['end']<source['count']:
                    raise ValueError('Invalid source range')
                inside=source_tokens(q['inside'],q['start'],q['end'],source['sourceSha256'])
            else:
                inside=[q['start']+p if type(p) is int else list(r.proj.transform(
                    p[0]*r.U,p[1]*r.U,direction=TransformDirection.INVERSE,errcheck=True)) for p in q['inside']]
            request=dict(id=q['id'],run=q['ring'],date=q['date'],inside=inside,start=q['start'],
                         end=q['end'],periodRange=q.get('periodRange'))
            if exact is not None:
                request.update(sourceSubdivision=True,generatedSourceCut=True)
        result,stamp=preview(rev,edits,request)
        if route=='/save':
            if current!=rev or r.head()!=rev:raise ValueError('저장 판본이 달라졌습니다.')
            check_approval(q,stamp)
            record=dict(request=request,stamp=stamp,approval=q['approval'],reason=q['reason'],ranges=result['ranges'])
            db.execute('INSERT INTO edits VALUES (?,?,?)',(rev,len(edits)+1,json.dumps(record)))
            return dict(localSaved=True,faceSaved=True,generation=len(edits)+1,queued=False)
        if 'face' in request or 'restore' in request or 'territories' in request or 'outlineRepairs' in request:return dict(stamp=stamp,change=result)
        return dict(stamp=stamp,faceEdit=True,affected=result['ranges'],line=project(r,result['line']).tolist(),
                    targets=[dict(id=q['id'],hash=q['hash'],start=q['date'],end=q['date'],key=stamp)],
                    groups=[dict(keys=[stamp],required=True)],similar=[],pins=[],anchors=[],segments=[])

def publication_list(rev):
    with closing(journal()) as db:
        edits=records(db,rev)
    return dict(revision=rev,items=[dict(reason=e['reason'],ranges=e['ranges']) for e in edits],
                token=publication_token(rev,edits))

def publication_token(rev,edits):
    return hashlib.sha256(json.dumps([rev,edits],sort_keys=True).encode()).hexdigest()

def store(rev,publish=False,token=None):
    with closing(journal()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        edits=records(db,rev)
        if token is not None and (not edits or token!=publication_token(rev,edits)):
            raise ValueError('편집 내역이 바뀌었습니다. 다시 확인하세요.')
        for e in edits:check_approval(e,e['stamp'])
        candidate=call(rev,'prepare',edits=edits)
        if not publish or not edits:return candidate
        proc=subprocess.run(['node','tools/data/face-edition.mjs'],cwd=APP,
          input=json.dumps(dict(action='publish',base=rev,source=candidate['revision'])).encode(),
          stdout=subprocess.PIPE,check=True,creationflags=subprocess.CREATE_NO_WINDOW)
        return json.loads(proc.stdout.splitlines()[-1])
