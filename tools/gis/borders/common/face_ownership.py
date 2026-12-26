"""Dated face ownership and shared arcs for the existing review workbench."""
from collections import defaultdict
from datetime import date, timedelta
from fractions import Fraction
import json
import zlib

from boundary_graph import Graph
from history_sources import sha
from territorial_faces import chains, locate, subdivision


def tables(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS face_scope(
        edition TEXT PRIMARY KEY, generation INTEGER NOT NULL, fingerprint TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS face_period(
        edition TEXT, day TEXT, until TEXT, parent TEXT, members TEXT,
        PRIMARY KEY(edition,day)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_owner(
        edition TEXT, face INTEGER, day TEXT, until TEXT, owners TEXT,
        PRIMARY KEY(edition,face,day)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_arc(
        edition TEXT, arc INTEGER, lhs INTEGER, rhs INTEGER, path BLOB,
        west REAL,south REAL,east REAL,north REAL,
        PRIMARY KEY(edition,arc)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_change(
        edition TEXT, generation INTEGER, receipt TEXT NOT NULL,
        PRIMARY KEY(edition,generation)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_variant(
        edition TEXT, arc INTEGER, day TEXT, until TEXT, path BLOB,
        PRIMARY KEY(edition,arc,day)) WITHOUT ROWID;
    """)


def encode(path):
    # Intersection vertices may not be representable as WGS84 doubles.
    return zlib.compress(json.dumps([[str(t) if isinstance(t,Fraction) else t for t in p]
                                    for p in path], separators=(',',':')).encode())


def decode(blob):
    return [tuple(Fraction(t) if isinstance(t,str) else t for t in p)
            for p in json.loads(zlib.decompress(blob))]


def bounds(path):
    x,y=zip(*path)
    return tuple(map(float,(min(x),min(y),max(x),max(y))))


def build(db, edition):
    tables(db)
    periods=defaultdict(dict)
    for day,until,parent,outer,owner,content in db.execute(
            'SELECT start,end,parent,output,owner,content FROM federation_member WHERE edition=? ORDER BY start,owner',(edition,)):
        periods[day,until,parent][parent]=outer
        periods[day,until,parent][owner]=content
    if not periods:
        raise ValueError('Unprepared federation')
    fingerprint=sha(json.dumps(list(periods.items())).encode())
    current=db.execute('SELECT fingerprint FROM face_scope WHERE edition=?',(edition,)).fetchone()
    if current:
        if current[0]!=fingerprint:
            raise ValueError('Immutable edition changed')
        return
    contents=sorted({h for values in periods.values() for h in values.values()})
    bits={h:1<<i for i,h in enumerate(contents)}
    lines, masks=subdivision(Graph(db),contents)
    arcs=[(edition,n,l,r,encode(path),*bounds(path))
          for n,(path,l,r) in enumerate(chains(lines),1)]
    histories={}
    for mask in set(masks.values()):
        runs=[]
        for (day,until,parent),owners in periods.items():
            state=tuple(k for k,h in owners.items() if mask & bits[h])
            if runs and runs[-1][2]==state and date.fromisoformat(runs[-1][1]).toordinal()+1==date.fromisoformat(day).toordinal():
                runs[-1]=(runs[-1][0],until,state)
            else:
                runs.append((day,until,state))
        histories[mask]=[(a,b,json.dumps(s)) for a,b,s in runs if s]
    # Commit only after the complete dual graph and all label cycles agree.
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO face_scope VALUES (?,0,?)',(edition,fingerprint))
        db.executemany('INSERT INTO face_period VALUES (?,?,?,?,?)',
                       ((edition,d,u,p,json.dumps([k for k in owners if k!=p]))
                        for (d,u,p),owners in periods.items()))
        db.executemany('INSERT INTO face_arc VALUES (?,?,?,?,?,?,?,?,?)',arcs)
        db.executemany('INSERT INTO face_owner VALUES (?,?,?,?,?)',
                       ((edition,f,*run) for f,mask in masks.items() for run in histories[mask]))
    return dict(faces=len(masks)-1,arcs=len(arcs),segments=len(lines),histories=len(histories))


def period(db, edition, day):
    day=date.fromisoformat(day).isoformat()
    row=db.execute("""SELECT day,until,parent,members,generation FROM face_period
                      JOIN face_scope USING(edition) WHERE edition=? AND day<=? AND until>=?""",
                   (edition,day,day)).fetchone()
    if not row:
        raise ValueError('No face edition for this date')
    return dict(start=row[0],end=row[1],parent=row[2],members=json.loads(row[3]),generation=row[4])


def owners_at(db, edition, day):
    return {face:tuple(json.loads(owners)) for face,owners in db.execute(
        'SELECT face,owners FROM face_owner WHERE edition=? AND day<=? AND until>=?',(edition,day,day))}


def variants(db,edition,day=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='face_variant'").fetchone():
        return {}
    return dict(db.execute('SELECT arc,path FROM face_variant WHERE edition=? AND day<=? AND until>=?',
                           (edition,day,day)))


def near(db,edition,box,day=None):
    west,south,east,north=box
    changes=variants(db,edition,day)
    for arc,l,r,data in db.execute("""SELECT arc,lhs,rhs,path FROM face_arc WHERE edition=?
            AND west<=? AND east>=? AND south<=? AND north>=?""",(edition,east,west,north,south)):
        yield arc,l,r,decode(changes.get(arc,data))


def inspect(db,edition,day,point=None):
    result=period(db,edition,day)
    if point is not None:
        x,y=point
        if not (-180<=x<=180 and -90<=y<=90):
            raise ValueError('Expected WGS84 longitude and latitude')
        segments=((a,b,l,r) for _,l,r,path in near(db,edition,(x,y,180,y),day)
                  for a,b in zip(path,path[1:]))
        faces=locate(segments,point)
        states=owners_at(db,edition,day)
        owners={k for f in faces for k in states.get(f,())}
        parent=result['parent']
        inside=parent in owners
        members=sorted(owners-{parent})
        result['point']=dict(faces=sorted(faces),inside=inside,members=members,
            unassigned=inside and not members,multipleMatches=len(members)>1,
            outsideParent=bool(members) and not inside)
    return result

def visible(db,edition,day,owner=None):
    states=owners_at(db,edition,day)
    changes=variants(db,edition,day)
    for n,l,r,data in db.execute('SELECT arc,lhs,rhs,path FROM face_arc WHERE edition=?',(edition,)):
        ids=set(states.get(l,()))^set(states.get(r,()))
        if ids and (owner is None or owner in ids):
            yield n,ids,decode(changes.get(n,data))


def display_rings(db,edition,day):
    """Trace visible outline runs only for the requested frame. No polygon overlay."""
    paths={}
    uses=defaultdict(dict)
    for n,ids,path in visible(db,edition,day):
        paths[n]=path
        for owner in ids:
            uses[owner][n]=None
    for owner,remaining in uses.items():
        incident=defaultdict(list)
        for n in remaining:
            path=paths[n]
            incident[path[0]].append(n)
            incident[path[-1]].append(n)
        rings=[]
        while remaining:
            n,_=remaining.popitem()
            ring=paths[n][:]
            while ring[-1]!=ring[0]:
                options=incident[ring[-1]]
                while options and options[-1] not in remaining:
                    options.pop()
                if not options:
                    raise ValueError('Open face outline')
                k=options.pop()
                del remaining[k]
                part=paths[k]
                ring.extend(part[1:] if ring[-1]==part[0] else part[-2::-1])
            rings.append(ring)
        yield owner,rings


def frame(db,edition,day,projection,unit):
    import numpy as np
    import base64
    state=period(db,edition,day)
    result={k:'' for k in [state['parent'],*state['members']]}
    for owner,rings in display_rings(db,edition,day):
        xy=np.asarray([p for ring in rings for p in ring],dtype=float)
        points=np.column_stack(projection.transform(*xy.T))/unit
        blocks=[[len(rings)]]
        offset=0
        for ring in rings:
            count=len(ring)
            blocks.extend(([count],points[offset:offset+count].ravel()))
            offset+=count
        result[owner]=base64.b64encode(np.concatenate(blocks).astype('<f4').tobytes()).decode()
    return dict(generation=state['generation'],paths=result)


def transfer(db,edition,q):
    """Change only this face's dated ownership, preserving all other intervals."""
    from datetime import timedelta
    start,end=map(date.fromisoformat,(q['start'],q['end']))
    face=q['face']
    if end<start or not isinstance(face,int) or face<=0:
        raise ValueError('Invalid face interval')
    first,last=start.isoformat(),end.isoformat()
    periods=db.execute("""SELECT day,until,parent,members FROM face_period
        WHERE edition=? AND day<=? AND until>=? ORDER BY day""",(edition,last,first)).fetchall()
    cursor=start
    for lo,hi,parent,members in periods:
        if date.fromisoformat(lo)>cursor or q['owner'] not in [parent,*json.loads(members)]:
            raise ValueError('Owner unavailable during interval')
        cursor=date.fromisoformat(hi)+timedelta(days=1)
    if cursor<=end:
        raise ValueError('Incomplete membership interval')
    prior=db.execute("""SELECT day,until,owners FROM face_owner WHERE edition=? AND face=?
        AND day<=? AND until>=? ORDER BY day""",(edition,face,last,first)).fetchall()
    source=[parent] if q['from']==parent else [parent,q['from']]
    target=[parent] if q['owner']==parent else [parent,q['owner']]
    cursor=start
    for lo,hi,raw in prior:
        if date.fromisoformat(lo)>cursor or json.loads(raw)!=source:
            raise ValueError('Ambiguous or stale face owner')
        cursor=date.fromisoformat(hi)+timedelta(days=1)
    if cursor<=end or source==target:
        raise ValueError('Missing or unchanged owner')
    rows=[(first,last,json.dumps(target))]
    if prior[0][0]<first:
        rows.append((prior[0][0],(start-timedelta(days=1)).isoformat(),prior[0][2]))
    if prior[-1][1]>last:
        rows.append(((end+timedelta(days=1)).isoformat(),prior[-1][1],prior[-1][2]))
    return dict(face=face,before=prior,after=rows)


def arc_intervals(db,edition,arc,left,right,day,limit):
    """Partition only at changes of adjacent owners or this arc's geometry."""
    rows=db.execute('SELECT face,day,until,owners FROM face_owner WHERE edition=? AND face IN (?,?)',
                    (edition,left,right)).fetchall()
    spans=db.execute('SELECT day,until,path FROM face_variant WHERE edition=? AND arc=? ORDER BY day',
                     (edition,arc)).fetchall()
    if not rows:
        raise ValueError('Unused boundary')
    first,last=min(x[1] for x in rows),max(x[2] for x in rows)
    day=day or first
    if date.fromisoformat(day).isoformat()!=day:
        raise ValueError('Invalid face date')
    if limit is not None:
        if not isinstance(limit,list) or len(limit)!=2:
            raise ValueError('교정 시작일과 종료일을 지정하세요.')
        a,b=limit
        if not first<=a<=day<=b<=last or any(date.fromisoformat(x).isoformat()!=x for x in limit):
            raise ValueError('선택 날짜를 포함하는 유효 기간을 지정하세요.')
        first,last=a,b
    def number(value):
        return date.fromisoformat(value).toordinal()
    cuts={number(first),number(last)+1}
    for a,b in [(s,e) for _,s,e,_ in rows]+[(s,e) for s,e,_ in spans]:
        cuts.update((number(a),number(b)+1))
    cuts=sorted(cuts)
    def version(at):
        return next((p for s,e,p in spans if s<=at<=e),None)
    selected=version(day)
    ranges=[]
    for start,stop in zip(cuts,cuts[1:]):
        if start<number(first) or start>number(last):
            continue
        a,b=date.fromordinal(start).isoformat(),date.fromordinal(stop-1).isoformat()
        owners=set()
        for _,s,e,raw in rows:
            if s<=a<=e:
                owners.symmetric_difference_update(json.loads(raw))
        if not owners:
            continue
        if version(a)!=selected:
            if limit:
                raise ValueError('지정 기간에 다른 경계선이 있습니다. 적용 기간을 좁히세요.')
            continue
        ranges.append(dict(start=a,end=b,owners=sorted(owners)))
    if not ranges:
        raise ValueError('Inactive boundary')
    return selected,ranges


def reshape(db,edition,q):
    """Check one open subpath, its fixed junctions and swept neighborhood."""
    import shapely as sh
    arc=q['arc']
    row=db.execute('SELECT path,lhs,rhs FROM face_arc WHERE edition=? AND arc=?',(edition,arc)).fetchone()
    if not row:
        raise ValueError('Unknown face arc')
    selected,ranges=arc_intervals(db,edition,arc,row[1],row[2],q.get('date'),q.get('periodRange'))
    path=decode(selected or row[0])
    i,j=q['start'],q['end']
    if not 0<=i<j<len(path) or path[i]==path[j]:
        raise ValueError('Select a section between two distinct points')
    inside=[tuple(Fraction(v) if isinstance(v,str) else v for v in p) for p in q['insideWgs84']]
    if 'sourceTokens' in q:
        from workbench.source_cut import legacy_exact_points
        # Revalidate the exact ordered original path, not a caller assertion.
        from fractions import Fraction as F
        expected=i+1
        last=F(0)
        for token in q['sourceTokens']:
            if type(token) is int:
                if token!=expected or token>=j:raise ValueError('Missing original source vertex')
                expected+=1;last=F(0)
            else:
                cut=token['sourceCut'];t=F(cut['parameter'])
                if cut['segmentIndex']!=expected-1 or not i<=expected-1<j or not last<t<1:
                    raise ValueError('Invalid exact source subdivision')
                last=t
        if expected!=j or not any(type(v) is not int for v in q['sourceTokens']):
            raise ValueError('Incomplete source subdivision')
        if legacy_exact_points(path,q['sourceTokens'])!=inside:
            raise ValueError('Source subdivision differs from authoritative path')
    if any(not (-180<=x<=180 and -90<=y<=90) for x,y in inside):
        raise ValueError('Invalid WGS84 line')
    before=path[i:j+1]
    after=[path[i],*inside,path[j]]
    if before==after or any(a==b or abs(a[0]-b[0])>180 for a,b in zip(after,after[1:])):
        raise ValueError('Unchanged, duplicate or antimeridian edge')
    candidate=path[:i]+after+path[j+1:]
    if 'sourceTokens' in q:
        return dict(arc=arc,left=row[1],right=row[2],before=encode(before).hex(),after=encode(after).hex(),
                    ranges=ranges,limited=bool(q.get('periodRange') or selected)),candidate
    moved=sh.LineString(after)
    if not sh.LineString(candidate).is_simple or not moved.is_simple:
        raise ValueError('Boundary self-intersection')
    # Use the actual swept strip. A convex hull across a long winding
    # boundary includes unrelated arcs far from any edited territory.
    linework=sh.union_all([sh.LineString(before),moved])
    swept=sh.polygonize(sh.get_parts(linework))
    zone=sh.union_all([linework,swept])
    allowed=sh.MultiPoint([after[0],after[-1]])
    overrides=defaultdict(list)
    for n,s,e,data in db.execute('SELECT arc,day,until,path FROM face_variant WHERE edition=? AND arc<>?',(edition,arc)):
        overrides[n].append((s,e))
        if any(s<=r['end'] and e>=r['start'] for r in ranges) and not zone.intersection(sh.LineString(decode(data))).difference(allowed).is_empty:
            raise ValueError('다른 기간의 인접 경계와 교차합니다.')
    for n,_,_,other in near(db,edition,zone.bounds):
        parts=[other] if n!=arc else [path[:i+1],path[j:]]
        if n in overrides and all(any(s<=r['start'] and e>=r['end'] for s,e in overrides[n]) for r in ranges):
            continue
        for part in parts:
            if len(part)<2:
                continue
            line=sh.LineString(part)
            if not zone.intersection(line).difference(allowed).is_empty:
                raise ValueError('Split the edit near the neighboring boundary')
    return dict(arc=arc,left=row[1],right=row[2],before=encode(before).hex(),after=encode(after).hex(),
                ranges=ranges,limited=bool(q.get('periodRange') or selected)),candidate


def save_line(db,edition,delta,path):
    arc=delta['arc']
    data=encode(path)
    if not delta['limited']:
        db.execute('UPDATE face_arc SET path=? WHERE edition=? AND arc=?',(data,edition,arc))
    else:
        for span in delta['ranges']:
            a,b=span['start'],span['end']
            prior=db.execute('SELECT day,until,path FROM face_variant WHERE edition=? AND arc=? AND day<=? AND until>=?',
                             (edition,arc,b,a)).fetchall()
            rows=[(a,b,data)]
            for s,e,old in prior:
                db.execute('DELETE FROM face_variant WHERE edition=? AND arc=? AND day=?',(edition,arc,s))
                if s<a:
                    rows.append((s,(date.fromisoformat(a)-timedelta(days=1)).isoformat(),old))
                if e>b:
                    rows.append(((date.fromisoformat(b)+timedelta(days=1)).isoformat(),e,old))
            db.executemany('INSERT INTO face_variant VALUES(?,?,?,?,?)',((edition,arc,*row) for row in rows))
    refresh_bounds(db,edition,arc)


def refresh_bounds(db,edition,arc):
    points=(point for blob, in db.execute('SELECT path FROM face_arc WHERE edition=? AND arc=? UNION ALL SELECT path FROM face_variant WHERE edition=? AND arc=?',
                                         (edition,arc,edition,arc)) for point in decode(blob))
    db.execute('UPDATE face_arc SET west=?,south=?,east=?,north=? WHERE edition=? AND arc=?',
               (*bounds(points),edition,arc))


def check_approval(q,stamp):
    import re
    proof=q['approval']
    if (not q['reason'].strip() or proof.get('confirmed') is not True or
        proof.get('stamp')!=stamp or q.get('stamp')!=stamp or not proof.get('sources')):
        raise ValueError('A current approved preview and sources are required')
    for item in [*proof['sources'],proof['reference'],proof['visual']]:
        if not item.get('reference') or not re.fullmatch('[0-9a-f]{64}',item.get('sha256','')):
            raise ValueError('Missing source, comparison or visual evidence')


def change_stamp(change,boundary):
    return sha(json.dumps([change,boundary],sort_keys=True).encode())


def edit(db,edition,q,save=False):
    """Approval and optimistic concurrency cover both the mutation and provenance."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='face_variant'").fetchone():
        tables(db)
    for attempt in range(4):
        with db:
            db.execute('BEGIN')
            version=db.execute('SELECT generation FROM face_scope WHERE edition=?',(edition,)).fetchone()
            if not version:
                raise ValueError('Unknown face edition')
            if 'face' in q:
                delta=transfer(db,edition,q)
                boundary=[]
                for arc,blob in db.execute(
                        'SELECT arc,path FROM face_arc WHERE edition=? AND (lhs=? OR rhs=?) ORDER BY arc',
                        (edition,q['face'],q['face'])):
                    paths=[(max(a,q['start']),min(b,q['end']),sha(value)) for a,b,value in db.execute(
                        'SELECT day,until,path FROM face_variant WHERE edition=? AND arc=? AND day<=? AND until>=? ORDER BY day',
                        (edition,arc,q['end'],q['start']))]
                    boundary.append((arc,sha(blob),paths))
            else:
                delta,path=reshape(db,edition,q)
                boundary=None
            stamp=change_stamp(delta,boundary)
        if not save:
            return dict(stamp=stamp,generation=version[0],change=delta)
        check_approval(q,stamp)
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT generation FROM face_scope WHERE edition=?',(edition,)).fetchone()!=version:
                continue
            if 'face' in delta:
                db.executemany('DELETE FROM face_owner WHERE edition=? AND face=? AND day=?',
                               ((edition,q['face'],a) for a,_,_ in delta['before']))
                db.executemany('INSERT INTO face_owner VALUES (?,?,?,?,?)',
                               ((edition,q['face'],*row) for row in delta['after']))
            else:
                save_line(db,edition,delta,path)
            new=version[0]+1
            db.execute('INSERT INTO face_change VALUES (?,?,?)',
                       (edition,new,json.dumps(dict(request=q,change=delta,boundary=boundary),ensure_ascii=False)))
            db.execute('UPDATE face_scope SET generation=? WHERE edition=?',(new,edition))
        return dict(localSaved=True,faceSaved=True,generation=new,queued=False)
    raise ValueError('국경 저장이 진행 중입니다. 수정안을 유지한 채 다시 저장하세요.')
