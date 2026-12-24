"""Face editing adapter for the workbench's existing vertex and approval controls."""
from contextlib import closing
import sqlite3
import numpy as np
from pyproj.enums import TransformDirection
from boundary_migration import GRAPH
from federation_boundary import edition_for, installed, USSR
from workbench.source_cut import source_tokens,legacy_exact_points,raw_pairs
from face_ownership import decode, edit, frame, period, visible, owners_at, inspect, variants


def selection(db,edition,day):
    if not installed(db):
        return None
    if not db.execute('SELECT 1 FROM face_period WHERE edition=? AND day<=? AND until>=?',
                      (edition,day,day)).fetchone():
        return None
    return period(db,edition,day)


def display(r,revision,day):
    prepared=False
    initialized=False
    if GRAPH.exists():
        with closing(sqlite3.connect(GRAPH.as_uri()+'?mode=ro',uri=True)) as probe:
            initialized=installed(probe)
            if initialized:
                prepared=probe.execute('SELECT 1 FROM face_scope WHERE edition=?',(edition_for(revision,USSR,probe),)).fetchone()
    if not initialized:
        from face_archive import INDEX
        from workbench import review
        if INDEX not in review.stored_objects(revision):
            return None
    if not prepared:
        from federation import compile_scope
        compile_scope(revision)
    with closing(sqlite3.connect(GRAPH.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        edition=edition_for(revision,USSR,db)
        if not selection(db,edition,day):
            return None
        return frame(db,edition,day,r.proj,r.U)


def nearest(r,db,edition,q,state):
    pos=np.array(q['position'])
    best=None
    radius=max(float(q.get('radius',0)),0)
    # Use a conservative local window for pointer hits. All final distances
    # are still evaluated in the workbench projection.
    candidates=visible(db,edition,q['date'],q['id'])
    if radius>0:
        from face_ownership import near
        import shapely as sh
        square=sh.box(*(pos-radius),*(pos+radius))
        samples=sh.get_coordinates(sh.segmentize(square,radius/4))
        sweep=np.column_stack(r.proj.transform(*(samples*r.U).T,direction=TransformDirection.INVERSE))
        if np.isfinite(sweep).all() and np.ptp(sweep[:,0])<180 and np.max(abs(sweep[:,1]))<85:
            window=(*sweep.min(axis=0)-.1,*sweep.max(axis=0)+.1)
            states=owners_at(db,edition,q['date'])
            candidates=((n,None,path) for n,l,h,path in near(db,edition,window,q['date'])
                        if (q['id'] in states.get(l,())) != (q['id'] in states.get(h,())))
    for n,ids,path in candidates:
        points=np.asarray(path,dtype=float)
        xy=np.column_stack(r.proj.transform(*points.T))/r.U
        vectors=np.diff(xy,axis=0)
        t=np.clip(np.sum((pos-xy[:-1])*vectors,axis=1)/np.maximum(np.sum(vectors*vectors,axis=1),1e-30),0,1)
        distances=np.sum((xy[:-1]+vectors*t[:,None]-pos)**2,axis=1)
        j=int(np.argmin(distances))
        if best is None or distances[j]<best[0]:
            best=distances[j],n,j,xy
    if best is None:
        raise ValueError('No active face boundary')
    distance,n,j,xy=best
    a,b=j,j+1
    while a>0 and np.linalg.norm(pos-xy[a-1])<=radius:
        a-=1
    while b+1<len(xy) and np.linalg.norm(pos-xy[b+1])<=radius:
        b+=1
    if np.array_equal(xy[a],xy[b]):
        a,b=j,j+1
    return dict(ring=n,points=xy.tolist(),distance=float(distance**.5),
                start=a,end=b,index=int(np.argmin(np.linalg.norm(xy-pos,axis=1))),
                faceGeneration=state['generation'])


def handle(r,route,q,revision,current):
    if not GRAPH.exists() or 'date' not in q or 'id' not in q:
        return None
    with closing(sqlite3.connect(GRAPH.as_uri()+'?mode=rw',uri=True,timeout=10)) as db:
        edition=edition_for(revision,USSR,db)
        state=selection(db,edition,q['date'])
        if not state or q['id'] not in [USSR,*state['members']]:
            if 'faceGeneration' in q:
                raise ValueError('영토 조각 판본을 다시 불러오세요.')
            return None
        if q.get('faceAction')=='ownership':
            if state['generation']!=q['faceGeneration']:
                raise ValueError('지도가 변경되었습니다. 다시 선택하세요.')
            if route=='/vertices':
                x,y=q['position']
                point=r.proj.transform(x*r.U,y*r.U,direction=TransformDirection.INVERSE,errcheck=True)
                hit=inspect(db,edition,q['date'],point)['point']
                if not hit['inside'] or len(hit['faces'])!=1 or hit['multipleMatches']:
                    raise ValueError('소련 내부의 귀속이 명확한 조각을 선택하세요.')
                face=hit['faces'][0]
                paths=[]
                dated=variants(db,edition,q['date'])
                for n,blob in db.execute('SELECT arc,path FROM face_arc WHERE edition=? AND (lhs=? OR rhs=?)',
                                          (edition,face,face)):
                    xy=np.asarray(decode(dated.get(n,blob)),dtype=float)
                    paths.append((np.column_stack(r.proj.transform(*xy.T))/r.U).tolist())
                return dict(**state,face=face,paths=paths,owner=(hit['members'] or [USSR])[0])
            request=dict(q['transfer'],generation=state['generation'])
            if not request['start']<=q['date']<=request['end']:
                raise ValueError('선택 날짜가 변경 기간에 포함되어야 합니다.')
            if route=='/save':
                if current!=revision:
                    raise ValueError('저장 판본이 달라졌습니다.')
                return edit(db,edition,dict(request,stamp=q['stamp'],approval=q['approval'],reason=q['reason']),True)
            return edit(db,edition,request)
        if q.get('whole') or q.get('modernFit') or q.get('modern'):
            raise ValueError('공유선에서 수정할 구간을 선택하세요.')
        if route=='/vertices' and 'start' not in q:
            return nearest(r,db,edition,q,state)
        if q.get('faceGeneration')!=state['generation']:
            raise ValueError('지도 변경 후 다시 구간을 선택하세요.')
        arc=q['ring']
        data=db.execute('SELECT path,lhs,rhs FROM face_arc WHERE edition=? AND arc=?',(edition,arc)).fetchone()
        if not data:
            raise ValueError('Unknown face arc')
        owners=owners_at(db,edition,q['date'])
        ids=set(owners.get(data[1],()))^set(owners.get(data[2],()))
        if q['id'] not in ids:
            raise ValueError('Inactive boundary')
        path=decode(variants(db,edition,q['date']).get(arc,data[0]))
        i,j=q['start'],q['end']
        if not 0<=i<j<len(path):
            raise ValueError('공유선의 시작점부터 끝점까지 순서대로 선택하세요.')
        old=path[i:j+1]
        if route=='/vertices':
            return dict(pins=[],coordinates=np.asarray(old,dtype=float).tolist())
        tokens=source_tokens(q['inside'],i,j)
        if tokens is not None:
            inside=legacy_exact_points(path,tokens)
        else:
            inside=[]
            for p in q['inside']:
                if type(p) is int:
                    if not 0<p<len(old)-1:
                        raise ValueError('Invalid vertex')
                    inside.append(old[p])
                else:
                    inside.append(r.proj.transform(p[0]*r.U,p[1]*r.U,direction=TransformDirection.INVERSE,errcheck=True))
        request=dict(generation=state['generation'],arc=arc,start=i,end=j,insideWgs84=raw_pairs(inside),
                     date=q['date'],periodRange=q.get('periodRange'))
        if tokens is not None:request['sourceTokens']=tokens
        if route=='/save':
            if current!=revision:
                raise ValueError('저장 판본이 달라졌습니다.')
            return edit(db,edition,dict(request,stamp=q['stamp'],approval=q['approval'],reason=q['reason']),True)
        result=edit(db,edition,request)
        key=result['stamp']
        xy=np.asarray([old[0],*inside,old[-1]],dtype=float)
        return dict(stamp=key,faceEdit=True,affected=result['change']['ranges'],line=(np.column_stack(r.proj.transform(*xy.T))/r.U).tolist(),
                    targets=[dict(id=q['id'],hash=q['hash'],start=state['start'],end=state['end'],key=key)],
                    groups=[dict(keys=[key],required=True)],similar=[],pins=[],anchors=[],segments=[])
