"""Review geographic coordinates. Screen coordinates are never written back as originals."""
import json
import os
import subprocess
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import numpy as np
import shapely as sh
from pyproj.enums import TransformDirection

import compare
import history_arcs as arcs
import history_review as scoped
import history_sources as sources
from boundary_migration import project_shared_draft, require_reference

BRANCH = 'refs/heads/work/active'
PENDING = 'refs/pando/review/pending'
APP = Path(os.environ.get('PANDO_CONSUMER_ROOT', 'D:/dev/PandoLab'))


def git(command, *args, optional=False):
    p = subprocess.run(command + list(args), capture_output=True, creationflags=sources.CREATE,
                       env={**os.environ, 'GIT_TERMINAL_PROMPT':'0'}, timeout=90)
    if p.returncode and not (optional and p.returncode == 1):
        raise ValueError(p.stderr.decode('utf8','replace')[:400] or '작업판 확인 실패')
    return p.stdout.decode().strip()


def pending(command):
    return git(command,'rev-parse','--verify','--quiet',PENDING,optional=True)


def sync(command, revision):
    if not revision or pending(command) != revision or git(command,'rev-parse',BRANCH) != revision:
        raise ValueError('동기화할 작업판이 달라졌습니다.')
    def remote():
        return git(command,'ls-remote','--exit-code','origin',BRANCH).split()[0]
    current=remote()
    if current!=revision:
        git(command,'merge-base','--is-ancestor',current,revision)
        git(command,'push','origin',revision+':'+BRANCH)
    if remote()!=revision:raise ValueError('원격 판본 확인 실패')
    # Another reviewed local commit can advance the pending ref during this push.
    if pending(command)==revision:
        try:git(command,'update-ref','-d',PENDING,revision)
        except ValueError:
            if pending(command)==revision:raise
    return dict(revision=revision,pending=bool(pending(command)))


def screen(r, points):
    return (np.column_stack(r.proj.transform(*np.array(points).T))/r.U).tolist()


def vertices(r, g, pos):
    best = None
    for i, ring in enumerate(arcs.rings(g)):
        xy = np.asarray(screen(r, ring))
        lengths = np.sum((xy-pos)**2,axis=1)
        j = int(np.argmin(lengths)) % (len(ring)-1)
        if best is None or lengths[j] < best[0]:
            best = lengths[j],dict(ring=i,points=xy[:-1].tolist(),index=j)
    return best[1]


def modern_single_path(r, rows, old, selection=None):
    """Find a single modern ring path using the exact stored coordinates."""
    edge=sh.LineString(old)
    modern_rows=[dict(row,geo=[v for v in row['geo'] if not v[1]]) for row in rows]
    source_hashes={h for row in modern_rows for a,b,h in row['geo']} & nearby(r,modern_rows,edge.buffer(.03))
    if selection:source_hashes.intersection_update([selection['hash']])
    for row in modern_rows:
        for _,_,h in row['geo']:
            if h in source_hashes:
                require_reference(r,row['id'],h)
    old_view=sh.LineString(screen(r,old))
    endpoints=np.asarray([old_view.coords[0],old_view.coords[-1]])
    candidates={}
    for h in sorted(source_hashes):
        for ring in arcs.rings(r.original(h)):
            points=ring[:-1]
            xy=np.asarray(screen(r,ring))
            v=np.diff(xy,axis=0)
            norm=np.sum(v*v,axis=1)
            hits=[]
            for index,point in enumerate([old[0],old[-1]]):
                if point in points:
                    j=points.index(point);hits.append((j,0.,point,0.))
                    continue
                t=np.clip(np.sum((endpoints[index]-xy[:-1])*v,axis=1)/np.maximum(norm,1e-30),0,1)
                d=np.sum((xy[:-1]+v*t[:,None]-endpoints[index])**2,axis=1)
                j=int(np.argmin(d))
                if d[j]>.22**2:break
                f=float(t[j]);a,b=ring[j],ring[j+1]
                p=tuple(a[k]+f*(b[k]-a[k]) for k in range(2))
                if f==1:j=(j+1)%len(points);f=0.
                if sh.LineString([a,b]).covers(sh.Point(point)):p=point
                hits.append((j,f,p,float(d[j]**.5)))
            if len(hits)!=2:continue
            n=len(points)
            for direction in (1,-1):
                a,b=hits if direction==1 else hits[::-1]
                u,j=a[0]+a[1],b[0]+b[1]
                length=(j-u)%n
                if length<=1e-12:continue
                vertices=[a[2],*[points[k%n] for k in range(int(u)+1,int(u+length)+1) if k<u+length-1e-12],b[2]]
                if direction<0:vertices.reverse()
                connected=vertices[0]!=old[0] or vertices[-1]!=old[-1]
                route=[]
                for p in [old[0],*vertices,old[-1]]:
                    if not route or route[-1]!=p:route.append(p)
                line=sh.LineString(route)
                if not line.is_simple or any(abs(a[0]-b[0])>180 for a,b in zip(route,route[1:])):continue
                view=sh.LineString(screen(r,route))
                ratio=view.length/max(old_view.length,1e-12)
                if ratio>3 or ratio<1/3:continue
                score=view.hausdorff_distance(old_view)+sum(hit[3] for hit in hits)
                signature=arcs.digest(route)
                if signature not in candidates or score<candidates[signature][0]:
                    candidates[signature]=(score,route,dict(hash=h,path=signature,connected=connected))
    if selection:
        valid=candidates.get(selection['path'])
        if not valid:raise ValueError('선택한 현대 국경선을 찾지 못했습니다.')
        return valid[1],valid[2]
    if not candidates:raise ValueError('양 끝점과 연결되는 현대 국경선이 없습니다. 현대선에 가까운 양 끝점을 다시 지정하세요.')
    ranked=sorted(candidates.values(),key=lambda v:v[0])
    if len(ranked)>1 and abs(ranked[1][0]-ranked[0][0])<.001:
        raise ValueError('현대 경계 후보가 둘 이상입니다. 범위를 좁혀 다시 선택하세요.')
    return ranked[0][1],ranked[0][2]


def modern_path(r,rows,old,selection=None,pins=()):
    """Compose independently matched modern sections at shared exact anchors."""
    if selection and not selection.get('parts'):
        return modern_single_path(r,rows,old,selection)
    edge=sh.LineString(old)
    if selection:
        anchors=[tuple(p) for p in selection['anchors']]
        pieces=sections(old,anchors)
        if len(pieces)!=len(selection['parts']):raise ValueError('현대선 분할 경로가 달라졌습니다.')
        matched=[modern_single_path(r,rows,piece,ref) for piece,ref in zip(pieces,selection['parts'])]
    else:
        try:
            direct,ref=modern_single_path(r,rows,old)
            if all(sh.LineString(direct).covers(sh.Point(pin)) for pin in pins):
                return direct,ref
        except ValueError:
            pass
        modern_rows=[dict(row,geo=[v for v in row['geo'] if not v[1]]) for row in rows]
        hashes=nearby(r,modern_rows,edge.buffer(.03))
        vertices={p for h in hashes for ring in arcs.rings(r.original(h)) for p in ring}
        anchors=set(pins)|{p for p in old[1:-1] if p in vertices}
        anchors=sorted(anchors,key=lambda pt:edge.project(sh.Point(pt)))
        if not anchors:raise ValueError('양 끝점을 연결하는 현대선을 찾지 못했습니다.')
        pieces=sections(old,anchors)
        matched=[]
        for piece in pieces:
            try:matched.append(modern_single_path(r,rows,piece))
            except ValueError as err:raise ValueError('현대선 분할 구간 대조 실패 · '+str(err)) from err
    route=[matched[0][0][0]]+[point for path,_ in matched for point in path[1:]]
    if not sh.LineString(route).is_simple:raise ValueError('연결한 현대선이 교차합니다.')
    references=[ref for _,ref in matched]
    descriptor=dict(hash=references[0]['hash'],path=arcs.digest(route),
                    connected=any(ref['connected'] for ref in references),
                    anchors=[list(p) for p in anchors],parts=references)
    return route,descriptor


def scope(r, g, rows, q):
    """Select the directed ring segment under the cursor, with exact shared junctions."""
    rings=list(arcs.rings(g))
    pos=np.asarray(q['position'])
    if 'ring' in q and 'start' in q and 'end' in q:
        i,a,b=q['ring'],q['start'],q['end']
        ring=rings[i][:-1]
        if not (0<=a<len(ring) and 0<=b<len(ring) and a!=b):
            raise ValueError('수정 범위를 확인하세요.')
        edge=sh.LineString((ring[a:]+ring[:a])[:(b-a)%len(ring)+1])
        peers={h:r.original(h) for h in nearby(r,rows,edge)}
        pins=junctions(edge,peers,rows)
        if q.get('modernFit'):
            path,reference=modern_path(r,rows,list(edge.coords),pins=pins)
            missing=[pin for pin in pins if not sh.LineString(path).covers(sh.Point(pin))]
            if missing:
                return dict(blocked=screen(r,missing),pins=screen(r,pins) if pins else [],
                            message='현대선과 다른 고정 접점이 있습니다. 접점까지 포함해 변경할 연결 경계를 함께 수정해야 합니다.')
            return dict(points=screen(r,path),modern=reference,pins=screen(r,pins) if pins else [],
                        connected=reference['connected'])
        result=dict(pins=screen(r,pins) if pins else [])
        if q.get('restoreRange'):result['ringPoints']=screen(r,ring)
        return result
    best=None
    for i,ring in enumerate(rings):
        xy=np.asarray(screen(r,ring))
        v=np.diff(xy,axis=0)
        norm=np.sum(v*v,axis=1)
        t=np.clip(np.sum((pos-xy[:-1])*v,axis=1)/np.maximum(norm,1e-30),0,1)
        d=np.sum((xy[:-1]+v*t[:,None]-pos)**2,axis=1)
        j=int(np.argmin(d))
        if best is None or d[j]<best[0]:best=(d[j],i,j,xy)
    distance,i,j,xy=best
    ring=rings[i][:-1]
    n=len(ring)
    if q.get('direct'):
        index=int(np.argmin(np.sum((xy[:-1]-pos)**2,axis=1)))
        return dict(ring=i,index=index,points=xy[:-1].tolist(),distance=float(np.linalg.norm(xy[index]-pos)))
    edge=sh.LineString([ring[j],ring[(j+1)%n]])
    peers=[r.original(h) for h in nearby(r,rows,edge)]
    # Identify the contiguous coincident boundary on either side of the hit.
    boundaries=[p.boundary for p in peers if not p.equals(g) and p.boundary.covers(edge)]
    a=j;b=(j+1)%n
    if boundaries:
        same=lambda k: all(line.covers(sh.LineString([ring[k],ring[(k+1)%n]])) for line in boundaries)
        while (b-a)%n<n-1 and same((a-1)%n):a=(a-1)%n
        while (b-a)%n<n-1 and same(b):b=(b+1)%n
        if (b-a)%n==n-1:a=j;b=(j+1)%n
    else:
        # Coastline or unresolved neighbour: propose a local extent.
        radius=max(float(q.get('radius',0)),0)
        while (b-a)%n<n-1 and np.linalg.norm(xy[(a-1)%n]-pos)<=radius:a=(a-1)%n
        while (b-a)%n<n-1 and np.linalg.norm(xy[(b+1)%n]-pos)<=radius:b=(b+1)%n
    return dict(ring=i,points=xy[:-1].tolist(),index=j,start=a,end=b,distance=float(distance**.5))


def projected_edit(r, g, q, rows=None):
    ring = list(arcs.rings(g))[q['ring']][:-1]
    start,end = q['start'],q['end']
    if not (0 <= start < len(ring) and 0 <= end < len(ring) and start != end):
        raise ValueError('서로 다른 두 끝점을 선택하세요.')
    seq = ring[start:]+ring[:start]
    old = seq[:(end-start)%len(ring)+1]
    if q.get('modern'):
        if rows is None:raise ValueError('현대선 원본을 확인할 수 없습니다.')
        points,reference=modern_path(r,rows,old,q['modern'])
        if reference != q['modern']:raise ValueError('현대 국경 판본이나 경로가 달라졌습니다. 다시 선택하세요.')
        return validate_path(old,points)
    points = [old[0]]
    for v in q['inside']:
        if isinstance(v,int) and 0<v<len(old)-1:
            points.append(old[v])
        else:
            a,b = v
            p = r.proj.transform(a*r.U,b*r.U,direction=TransformDirection.INVERSE,errcheck=True)
            if not (-180<=p[0]<=180 and -90<=p[1]<=90) or np.linalg.norm(np.array(screen(r,[p])[0])-v)>1e-6:
                raise ValueError('지도 밖의 좌표')
            points.append(p)
    points.append(old[-1])
    return validate_path(old,points)


def validate_path(old,points):
    if old==points or not sh.LineString(points).is_simple or any(a==b or abs(a[0]-b[0])>180 for a,b in zip(points,points[1:])):
        raise ValueError('중복·교차·날짜변경선 또는 변경 없는 구간')
    return old,points


def matching(g, old):
    line = sh.LineString(old)
    for ring in arcs.rings(g):
        seq=ring[:-1]
        if old[0] not in seq or old[-1] not in seq:
            continue
        for direction in (1,-1):
            v=seq[::direction]
            i=v.index(old[0])
            v=v[i:]+v[:i]
            path=v[:v.index(old[-1])+1]
            if sh.LineString(path).equals(line):
                yield path,direction


def periods(rows):
    for row in rows:
        for a,b,h in row['geo']:
            yield dict(id=row['id'],start=a,end=b,hash=h)


def overlaps(a,b):
    def interval(t):
        return scoped.interval([[t['start'],t['end']]])
    x,y=interval(a),interval(b)
    return max(x[0],y[0])<=min(x[1] or '9999',y[1] or '9999')


def nearby(r, rows, zone):
    # Reuse the existing display envelopes, decoding missing bounds only once.
    with closing(sources.database()) as db:
        hashes={t['hash'] for t in periods(rows)}
        tree,ids=scoped.bounds_index(db,r,{h:h for h in sorted(hashes)})
        return {ids[i] for i in tree.query(scoped.projected(r,zone).envelope.buffer(.01))}


def with_anchors(g, anchors):
    """Insert only exact on-edge vertices. Never snap a nearby border."""
    parts=[]
    for p in sh.get_parts(g):
        lines=[]
        for ring in arcs.rings(p):
            pending=[pt for pt in anchors if pt not in ring and sh.LineString(ring).covers(sh.Point(pt))]
            if not pending:
                lines.append(ring)
                continue
            line=[]
            for a,b in zip(ring,ring[1:]):
                line.append(a)
                edge=sh.LineString([a,b])
                line.extend(sorted((v for v in pending if edge.covers(sh.Point(v))),
                                   key=lambda v:edge.project(sh.Point(v))))
            lines.append(line+[ring[-1]])
        parts.append(sh.Polygon(lines[0],lines[1:]))
    return sh.MultiPolygon(parts) if g.geom_type=='MultiPolygon' else parts[0]


def junctions(edge, geometries, rows):
    """Shared-run endpoints and actual contemporaneous contact vertices."""
    stops=set()
    uses={}
    for t in periods(rows):uses.setdefault(t['hash'],[]).append(t)
    shared=[]
    contacts=[]
    for h,g in geometries.items():
        common=edge.intersection(g.boundary)
        if common.is_empty:continue
        lines=[part for part in sh.get_parts(sh.line_merge(common)) if part.geom_type=='LineString']
        if lines:
            shared.append(h)
            for line in lines:
                stops.update((line.coords[0],line.coords[-1]))
        for part in sh.get_parts(common):
            if part.geom_type=='Point':contacts.append((h,part.coords[0]))
    for h,point in contacts:
        if any(point in ring for ring in arcs.rings(geometries[h])) and any(
            overlaps(a,b) for other in shared for a in uses.get(h,[]) for b in uses.get(other,[])
        ):stops.add(point)
    stops.difference_update((edge.coords[0],edge.coords[-1]))
    return sorted(stops,key=lambda pt:edge.project(sh.Point(pt)))


def sections(path,stops):
    line=sh.LineString(path)
    offsets=[line.project(sh.Point(p)) for p in stops]
    if any(b<=a for a,b in zip([0,*offsets],[*offsets,line.length])):
        raise ValueError('삼중점 순서가 바뀝니다. 표시된 접점을 유지하세요.')
    chunks=[[path[0]]]
    j=0
    distance=0
    for a,p in zip(path,path[1:]):
        distance+=((a[0]-p[0])**2+(a[1]-p[1])**2)**.5
        if p==path[-1]:distance=line.length
        while j<len(stops) and (offsets[j]<=distance or stops[j]==p):
            chunks[-1].append(stops[j])
            chunks.append([stops[j]])
            j+=1
        if chunks[-1][-1]!=p:chunks[-1].append(p)
    return chunks


def plan(r,rows,old,new,selected=None):
    edge=sh.LineString(old)
    zone=edge.union(sh.LineString(new)).convex_hull
    geometries={h:r.original(h) for h in nearby(r,rows,zone)}
    stops=junctions(edge,geometries,rows)
    if not stops:
        return single(rows,old,new,selected,geometries)
    if len(new)==len(old):
        fixed=set(stops)
        new=[p if p in fixed and p not in new else q for p,q in zip(old,new)]
    originals=sections(old,stops)
    replacements=sections(new,stops)
    full=[new[0]]+[p for line in replacements for p in line[1:]]
    if not sh.LineString(full).is_simple or any(abs(a[0]-b[0])>180 for a,b in zip(full,full[1:])):
        raise ValueError('삼중점 고정 후 수정선이 교차합니다.')
    updated={}
    targets={}
    similar={}
    segments=[]
    for source,line in zip(originals,replacements):
        if source==line:continue
        draft=single(rows,source,line,None,geometries)
        for t in draft['targets']:targets[t['key']]=t
        for t in draft['similar']:similar[scoped.key(t)]=t
        keys=[t['key'] for t in draft['targets']]
        segments.append(dict(start=line[0],end=line[-1],targets=keys))
        for h in draft['shapes']:
            g=with_anchors(updated.get(h,geometries[h]),[source[0],source[-1]])
            path,sign=next(matching(g,source))
            updated[h]=arcs.replace(g,line[::sign],{arcs.digest(path)},set())
    if not targets:raise ValueError('삼중점은 고정됩니다. 접점 사이에 수정할 점을 추가하세요.')
    chosen=[t for k,t in targets.items() if selected is None or k in selected]
    if not chosen or selected is not None and len(chosen)!=len(selected):
        raise ValueError('수정 대상이 변경됐습니다. 다시 확인하세요.')
    for a in chosen:
        for k,b in targets.items():
            if b not in chosen and overlaps(a,b) and any(a['key'] in s['targets'] and k in s['targets'] for s in segments):
                raise ValueError('같은 시점의 공유 객체를 함께 선택하세요.')
    return dict(targets=list(targets.values()),selected=chosen,similar=[t for k,t in similar.items() if k not in targets],
                anchors=stops,segments=segments,line=full,
                shapes={t['hash']:sh.geometry.mapping(updated[t['hash']]) for t in chosen})


def single(rows, old, new, selected, geometries):
    edge=sh.LineString(old)
    moved=sh.LineString(new)
    zone=edge.union(moved).convex_hull
    changes={}
    others={}
    for h in sorted(geometries):
        g=geometries[h]
        if not sh.dwithin(g,zone,.01):continue
        if g.boundary.covers(edge):g=with_anchors(g,[old[0],old[-1]])
        matches=list(matching(g,old))
        if not matches:
            others[h]=g
            continue
        if len(matches)!=1:raise ValueError('같은 형상에 동일 경계가 여러 개 있습니다.')
        path,sign=matches[0]
        edited=arcs.replace(g,new[::sign],{arcs.digest(path)},set())
        if any(p.exterior.is_ccw!=v.exterior.is_ccw for p,v in zip(sh.get_parts(g),sh.get_parts(edited))):
            raise ValueError('링 방향 변경')
        changes[h]=(g,edited,sign)
    targets=[t for t in periods(rows) if t['hash'] in changes]
    targets.sort(key=lambda t:(t['id'],t['start'],t['end']))
    if not targets:raise ValueError('선택한 원본 구간을 찾지 못했습니다.')
    for t in targets:
        t['key']=scoped.key(t)
    chosen=[t for t in targets if selected is None or t['key'] in selected]
    if not chosen or selected is not None and len(chosen)!=len(selected):
        raise ValueError('수정 대상이 변경됐습니다. 다시 확인하세요.')
    for h,assembled in project_shared_draft(chosen,old,new).items():
        prior,edited,sign=changes[h]
        if not assembled.equals(edited):
            raise ValueError('공유 경계 조립 결과와 검수 형상이 다릅니다.')
        changes[h]=prior,assembled,sign
    checks=set()
    deltas={h:a.symmetric_difference(b) for h,(a,b,_) in changes.items()}
    similar=[]
    for a in chosen:
        h=a['hash']
        g,edited,sign=changes[h]
        for b in targets:
            if not overlaps(a,b) or a==b:continue
            if b not in chosen:raise ValueError('같은 시점의 공유 객체를 함께 선택하세요.')
            k=b['hash']
            if (h,k) in checks:continue
            checks.add((h,k))
            peer,other,s=changes[k]
            if sign!=s and (edited.intersection(other).area>0 or not g.union(peer).equals(edited.union(other))):
                raise ValueError('공유 경계의 틈·중복 또는 외곽 변경')
            if sign==s and not deltas[h].equals(deltas[k]):
                raise ValueError('상하위 경계 변경 범위 불일치')
    for t in periods(rows):
        k=t['hash']
        if k not in others:continue
        peer=others[k]
        boundary=peer.boundary
        if boundary.distance(edge)<.01:similar.append(t)
        for a in chosen:
            h=a['hash']
            if (h,k) in checks or not overlaps(a,t):continue
            checks.add((h,k))
            touch=boundary.intersection(edge)
            if not touch.equals(boundary.intersection(moved)) or not touch.difference(edge.boundary).is_empty:
                raise ValueError('삼중점·부분 공유선에서 구간을 나누세요 · '+t['id'])
            if deltas[h].intersects(boundary) and not deltas[h].intersection(boundary).difference(edge.boundary).is_empty:
                raise ValueError('다른 경계 침범 · '+t['id'])
    return dict(targets=targets,similar=similar,selected=chosen,
                shapes={t['hash']:sh.geometry.mapping(changes[t['hash']][1]) for t in chosen})


def target_groups(draft, owner, binding):
    """Periods sharing an edited segment at the same time must change together."""
    targets=draft['targets']
    groups=[{t['key']} for t in targets]
    memberships=[set(s['targets']) for s in draft.get('segments',[])]
    for i,a in enumerate(targets):
        for b in targets[i+1:]:
            pair={a['key'],b['key']}
            if not overlaps(a,b) or memberships and not any(pair<=s for s in memberships):
                continue
            left=next(group for group in groups if a['key'] in group)
            right=next(group for group in groups if b['key'] in group)
            if left is not right:
                left.update(right)
                groups.remove(right)
    mandatory=next(t['key'] for t in targets if t['id']==owner and t['start']==binding[0] and t['hash']==binding[2])
    return [dict(keys=sorted(group),required=mandatory in group) for group in groups]


def approval(r,rev,rows,draft,line,stamp,form,modern=None):
    if form.get('confirmed') is not True or form.get('stamp')!=stamp:
        raise ValueError('현재 미리보기의 검수 확인이 필요합니다.')
    sources_used=form.get('sources',[])
    if modern:
        # The modern route was resolved from immutable stored geometry again
        # during this save. The historical binding remains the attribution input.
        if form.get('sameHistoricalRoute') is not True:
            raise ValueError('해당 시기의 국경도 현대선과 동일한 경로인지 확인하세요.')
        reference=dict(reference=f"{rev}/현대 표시 형상/{modern['hash']}",sha256=modern['hash'])
    else:
        reference=form.get('reference')
        if not sources_used:raise ValueError('사료·비교 자료가 필요합니다.')
    if not all(item and item.get('reference') and len(item.get('sha256',''))==64
               for item in [*sources_used,reference,form.get('visual')]):
        raise ValueError('사료·비교 자료와 검수 화면이 필요합니다.')
    def record(label,content):
        return dict(reference=label,sha256=scoped.key(content))
    window=sh.LineString(line)
    projected=scoped.projected(r,window)
    projection=dict(definition='EPSG:8857',units='metre',
                    evidence=record('EPSG:8857 projected metres', (np.array(projected.coords)*r.U).tolist()))
    selected=draft['selected']
    by_id={o['id']:o for o in rows}
    checks=['validity','shared-boundary','union','gaps-overlaps','connectivity','holes-islands','dates']
    evidence={}
    for t in selected:
        g=sh.geometry.shape(draft['shapes'][t['hash']])
        prior=r.original(t['hash'])
        if not g.is_valid or g.is_empty or [len(p.interiors) for p in sh.get_parts(g)]!=[len(p.interiors) for p in sh.get_parts(prior)]:
            raise ValueError('유효성·섬·구멍 검사 실패 · '+t['id'])
        counterparts=[]
        for peer in selected:
            if t==peer or not overlaps(t,peer):continue
            if draft.get('segments') and not any({t['key'],peer['key']}<=set(s['targets']) for s in draft['segments']):continue
            for a,b,version in by_id[peer['id']]['sources']:
                if version and overlaps(peer,dict(start=a,end=b)) and overlaps(t,dict(start=a,end=b)):
                    counterparts.append(dict(entityId=peer['id'],versionId=version,geometryKey=peer['hash']))
        master=dict(reference=f"{rev}/{t['id']}/{t['start'] or 'start'}/기존 역사 표시 형상",sha256=t['hash'])
        params=dict(sources=sources_used,preview=stamp,operation='shared-boundary-edit')
        if modern:params.update(modernReference=modern,historicalRouteConfirmedByReviewer=True,
                                attributionBasis='existing historical binding')
        evidence[t['key']]=dict(schemaVersion=1,status='passed',
            master=master,source=master if modern else sources_used[0],
            visual=form['visual'],method='reviewed-display-generalization',
            parameters=params,
            comparison=dict(reference=reference,projection=projection,extent=list(window.bounds),
                            arcSha256=arcs.digest(line),scaleDenominator=10000000),
            topology=dict(status='passed',checks=checks,evidence=record('WGS84 shared path review',[stamp,t,checks])),
            counterpartVersions=counterparts,fixedAnchors=[line[0],*draft.get('anchors',[]),line[-1]],
            noSharedBoundaryReason=None if counterparts else '선택 기간에 같은 경로를 공유하는 다른 객체 없음')
    return evidence


# Approved edits are original user work, stored outside materialized caches.
# SQLite commits the record atomically even while the runtime cache is locked.
local_worker=threading.Lock()
remote_worker=threading.Lock()
remote_error=None


def queue_path(command):
    return Path(command[2])/'.pando-store'/'review-save.sqlite'


def journal(command):
    path=queue_path(command)
    path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS pending_review (slot INTEGER PRIMARY KEY CHECK(slot=1), record TEXT NOT NULL, payload TEXT NOT NULL, error TEXT)")
    return db


def queued(command):
    if not queue_path(command).exists():return None
    with closing(journal(command)) as db:
        row=db.execute('SELECT record,payload,error FROM pending_review WHERE slot=1').fetchone()
    return dict(record=row[0],payload=json.loads(row[1]),error=row[2]) if row else None


def save_locally(command,payload):
    record=scoped.key(payload)
    with closing(journal(command)) as db,db:
        db.execute('BEGIN IMMEDIATE')
        prior=db.execute('SELECT record FROM pending_review WHERE slot=1').fetchone()
        if prior and prior[0]!=record:
            raise ValueError('이전에 로컬 저장한 수정안이 지도 판본 반영을 기다리고 있습니다.')
        if not prior:db.execute('INSERT INTO pending_review VALUES (1,?,?,NULL)',(record,json.dumps(payload)))
    return record


def local_status(command):
    saved=queued(command)
    return dict(queued=bool(saved),queueError=saved['error'] if saved else None,
                pending=pending(command),syncError=remote_error)


def apply_queue(command):
    saved=queued(command)
    if not saved:return 'empty'
    record=saved['record']
    # If interrupted immediately after the ref transaction, recognize our commit.
    local=git(command,'rev-parse',BRANCH)
    message=git(command,'show','-s','--format=%B',local)
    if 'Review record: '+record not in message:
        payload={**saved['payload'],'reviewRecord':record}
        p=subprocess.run(['node','tools/data/save-review.mjs'],cwd=APP,input=json.dumps(payload).encode(),
                         env={**os.environ,'PANDOLAB_LIBRARY_DATA_ROOT':command[2]},
                         capture_output=True,creationflags=sources.CREATE)
        if p.returncode:
            err=p.stderr.decode('utf8','replace')
            if 'Library preparation is already running' in err or 'Library storage is already running in another worktree' in err or 'A library writer overlaps' in err:
                return 'waiting'
            error=next((line for line in err.splitlines() if line.startswith('Error:')),err[:300])
            with closing(journal(command)) as db,db:
                db.execute('UPDATE pending_review SET error=? WHERE record=?',(error,record))
            return 'conflict'
    from boundary_migration import update_review
    try:
        if (queue_path(command).parent/'boundary-recipes.sqlite').exists():
            update_review(command,git(command,'rev-parse',BRANCH),saved['payload'])
    except (ValueError,OSError,sqlite3.Error,subprocess.SubprocessError,KeyError) as err:
        with closing(journal(command)) as db,db:
            db.execute('UPDATE pending_review SET error=? WHERE record=?',(str(err),record))
        return 'conflict'
    with closing(journal(command)) as db,db:
        db.execute('DELETE FROM pending_review WHERE record=?',(record,))
    return 'applied'


def run_remote(command):
    global remote_error
    try:
        while pending(command):
            try:
                sync(command,pending(command));remote_error=None
            except (ValueError,OSError,subprocess.TimeoutExpired) as err:
                remote_error=str(err);time.sleep(15)
    finally:remote_worker.release()


def kick_remote(command):
    if pending(command) and remote_worker.acquire(blocking=False):
        threading.Thread(target=run_remote,args=(command,),daemon=True).start()


def run_local(command):
    try:
        while queued(command):
            if queued(command)['error']:break
            try:result=apply_queue(command)
            except (ValueError,OSError,subprocess.TimeoutExpired) as err:
                with closing(journal(command)) as db,db:
                    db.execute('UPDATE pending_review SET error=? WHERE slot=1',(str(err),))
                break
            if result=='waiting':time.sleep(5)
            elif result=='applied':kick_remote(command)
            else:break
    finally:local_worker.release()


def kick(command,retry=False):
    if retry and queue_path(command).exists():
        with closing(journal(command)) as db,db:db.execute('UPDATE pending_review SET error=NULL WHERE slot=1')
    saved=queued(command)
    if saved and not saved['error'] and local_worker.acquire(blocking=False):
        threading.Thread(target=run_local,args=(command,),daemon=True).start()
    kick_remote(command)


def publish(r,rev,draft,reason,evidence):
    payload=dict(base=rev,changes=draft['selected'],shapes=draft['shapes'],reason=reason,evidence=evidence)
    record=save_locally(r.git,payload)
    kick(r.git)
    return dict(localSaved=True,queued=True,record=record,pending=False)


def handle(r,path,q,rows,rev,current):
    if path=='/retry':
        kick(r.git,retry=True)
        return local_status(r.git)
    row=next(o for o in rows if o['id']==q['id'])
    binding=compare.active(row['geo'],q['date'])
    if not binding or binding[2]!=q['hash'] or not compare.active(row['life'],q['date']):
        raise ValueError('해당 날짜의 형상이 달라졌습니다.')
    g=r.original(q['hash'])
    if path=='/vertices':return scope(r,g,rows,q) if q.get('scope') else vertices(r,g,q['position'])
    old,new=projected_edit(r,g,q,rows)
    draft=plan(r,rows,old,new,q.get('selected'))
    if not any(t['id']==q['id'] and t['hash']==q['hash'] and t['start']==binding[0] for t in draft['selected']):
        raise ValueError('편집을 시작한 구간은 선택해야 합니다.')
    final=draft.get('line',new)
    if q.get('modern') and not sh.LineString(final).equals(sh.LineString(new)):
        raise ValueError('고정 접점 때문에 현대선과 완전히 일치하지 않습니다. 변경 확인에서 접점을 먼저 확인하세요.')
    new=final
    stamp=scoped.key([q.get('previous',rev),draft['targets'],draft['selected'],old,new])
    if path=='/preview':
        return dict(targets=draft['targets'],similar=draft['similar'],stamp=stamp,line=screen(r,new),groups=target_groups(draft,q['id'],binding),
                    pins=screen(r,draft["anchors"]) if draft.get("anchors") else [],anchors=draft.get("anchors",[]),segments=draft.get("segments",[]),
                    **(dict(request=q,shapes=draft['shapes']) if q.get('export') else {}),
                    **(dict(display=[dict(hash=h,polygons=sh.geometry.mapping(
                        scoped.projected(r,sh.geometry.shape(g)))['coordinates'],
                        type=g['type']) for h,g in draft['shapes'].items()]) if q.get('display') else {}))
    if current!=rev or q.get('stamp')!=stamp or not q.get('reason','').strip():
        raise ValueError('변경 범위와 근거를 다시 확인하세요.')
    if q.get('approval'):
        proof=approval(r,rev,rows,draft,new,stamp,q['approval'],q.get('modern'))
    else:
        proof=q.get('evidence',{})
    return publish(r,rev,draft,q['reason'],proof)

