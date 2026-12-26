"""Review geographic coordinates. Screen coordinates are never written back as originals."""
import json
import sys
import calendar
from datetime import date as calendar_date
from datetime import timedelta
import functools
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
import float32_geometry as precision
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


def replay_change(command, revision, change):
    result=subprocess.run(['node','tools/data/save-review.mjs','--replay'],cwd=APP,
        input=json.dumps(dict(revision=revision,change=change)).encode(),env=review_env(command),
        capture_output=True,creationflags=sources.CREATE)
    if result.returncode:
        raise ValueError(result.stderr.decode('utf8','replace')[:600])
    return json.loads(result.stdout)


def reconcile(command, local, remote):
    # Only replay approved local records. A merge keeps both histories; the
    # remote first parent makes another push race replay just our records.
    git(command,'merge-base',local,remote)
    revisions=git(command,'rev-list','--first-parent','--reverse',remote+'..'+local).splitlines()
    result=remote
    records=[]
    conflicts={}
    namespace=PENDING.rsplit('/',1)[0]
    with closing(journal(command)) as db:
        for revision in revisions:
            message=git(command,'show','-s','--format=%B',revision)
            keys=[s.removeprefix('Review record: ') for s in message.splitlines() if s.startswith('Review record: ')]
            if not keys and not message.startswith('Reconcile reviewed changes\n'):
                raise ValueError('검수기 외부에서 저장된 작업이 있어 자동 병합을 중단했습니다.')
            for key in keys:
                row=db.execute('SELECT payload,revision FROM changesets WHERE record=?',(key,)).fetchone()
                if not row or not row[1] or scoped.key(json.loads(row[0]))!=key:
                    raise ValueError('로컬 검수 기록 확인 필요 · '+key)
                if git(command,'rev-parse',namespace+'/records/'+key)!=row[1]:
                    raise ValueError('검수 판본이 변경되었습니다.')
                applied=replay_change(command,result,json.loads(row[0]))
                if 'conflict' in applied:
                    conflicts[key]=(row[1],applied['conflict'])
                elif applied['revision']!=result:
                    result=applied['revision']
                    records.append(key)
    message='Reconcile reviewed changes\n\n'+''.join('Review record: '+key+'\n' for key in records)
    message+='Review conflicts: '+json.dumps(conflicts)
    merged=git(command,'-c','user.name=Pando library publisher','-c',
               'user.email=library-publisher@users.noreply.github.com',
               'commit-tree',git(command,'rev-parse',result+'^{tree}'),
               '-p',remote,'-p',local,'-m',message)
    updates=['start','update '+BRANCH+' '+merged+' '+local,'update '+PENDING+' '+merged+' '+local]
    if conflicts:
        updates.append('create '+namespace+'/reconciling '+merged)
        for key,(old,_) in conflicts.items():
            updates.append('delete '+namespace+'/records/'+key+' '+old)
    transaction='\n'.join([*updates,'prepare','commit',''])
    proc=subprocess.run(command+['update-ref','--stdin'],input=transaction.encode(),capture_output=True,creationflags=sources.CREATE)
    if proc.returncode:raise ValueError(proc.stderr.decode('utf8','replace')[:400])
    return merged


def recover_conflicts(command):
    # The transaction marker survives a stop between Git and SQLite commits.
    ref=PENDING.rsplit('/',1)[0]+'/reconciling'
    merged=git(command,'rev-parse','--verify','--quiet',ref,optional=True)
    if not merged:return
    message=git(command,'show','-s','--format=%B',merged)
    conflicts=json.loads(message.split('\nReview conflicts: ',1)[1])
    with closing(journal(command)) as db,db:
        for key,(old,error) in conflicts.items():
            db.execute('UPDATE changesets SET revision=NULL,error=? WHERE record=? AND revision=?',(error,key,old))
    git(command,'update-ref','-d',ref,merged)


def sync(command, revision):
    for attempt in range(4):
        recover_conflicts(command)
        if not revision or pending(command)!=revision or git(command,'rev-parse',BRANCH)!=revision:
            raise ValueError('동기화할 작업판이 달라졌습니다.')
        tracking='refs/remotes/origin/'+BRANCH.removeprefix('refs/heads/')
        git(command,'fetch','--no-tags','--no-write-fetch-head','origin',BRANCH+':'+tracking)
        current=git(command,'rev-parse',tracking)
        base=git(command,'merge-base',current,revision)
        if base==revision:break
        if base!=current:
            revision=reconcile(command,revision,current)
            recover_conflicts(command)
        try:
            git(command,'push','origin',revision+':'+BRANCH)
        except ValueError:
            if attempt==3:raise
            continue
        if git(command,'ls-remote','--exit-code','origin',BRANCH).split()[0]==revision:break
    else:raise ValueError('원격 판본 확인 실패')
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


def modern_references(r,rows,edge):
    modern_rows=[dict(row,geo=[v for v in row['geo'] if not v[1]]) for row in rows]
    nearby_hashes=nearby(r,modern_rows,edge.buffer(.03))
    result={}
    for row in modern_rows:
        for _,_,h in row['geo']:
            if h in nearby_hashes:
                require_reference(r,row['id'],h)
                result[h]=r.original(h)
    return result


def prepare_modern_rings(r,references):
    prepared=[]
    for h,g in sorted(references.items()):
        for ring in arcs.rings(g):
            xy=np.asarray(screen(r,ring));v=np.diff(xy,axis=0)
            index={}
            for j,p in enumerate(ring[:-1]):index.setdefault(p,j)
            prepared.append((h,ring,xy,v,np.sum(v*v,axis=1),index,np.min(xy,axis=0),np.max(xy,axis=0)))
    boxes=[sh.box(*lower,*upper) for _,_,_,_,_,_,lower,upper in prepared]
    return dict(rings=prepared,tree=sh.STRtree(boxes))


def modern_single_path(r, rows, old, selection=None, references=None, prepared=None, preferred=None):
    """Find a single modern ring path using the exact stored coordinates."""
    edge=sh.LineString(old)
    if prepared is None:
        if references is None:references=modern_references(r,rows,edge)
        prepared=prepare_modern_rings(r,references)
    old_view=sh.LineString(screen(r,old))
    endpoints=np.asarray([old_view.coords[0],old_view.coords[-1]])
    candidates={}
    point=endpoints[0]
    candidates_at_start=prepared['tree'].query(sh.box(*(point-.22),*(point+.22)))
    for i in candidates_at_start:
        h,ring,xy,v,norm,index,lower,upper=prepared['rings'][i]
        if selection and h!=selection['hash']:continue
        if np.any(endpoints<lower-.22) or np.any(endpoints>upper+.22):continue
        points=ring[:-1]
        hits=[]
        for endpoint_index,point in enumerate([old[0],old[-1]]):
            if point in index:
                j=index[point];hits.append((j,0.,point,0.))
                continue
            t=np.clip(np.sum((endpoints[endpoint_index]-xy[:-1])*v,axis=1)/np.maximum(norm,1e-30),0,1)
            d=np.sum((xy[:-1]+v*t[:,None]-endpoints[endpoint_index])**2,axis=1)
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
            signature=arcs.digest(route)
            descriptor=dict(hash=h,path=signature,connected=connected)
            if selection:
                if signature==selection['path']:return route,descriptor
                continue
            score=(0 if route==old else view.hausdorff_distance(old_view))+sum(hit[3] for hit in hits)
            if signature not in candidates or score<candidates[signature][0]:
                candidates[signature]=(score,route,descriptor)
    if selection:
        valid=candidates.get(selection['path'])
        if not valid:raise ValueError('선택한 현대 국경선을 찾지 못했습니다.')
        return valid[1],valid[2]
    if not candidates:raise ValueError('양 끝점과 연결되는 현대 국경선이 없습니다. 현대선에 가까운 양 끝점을 다시 지정하세요.')
    ranked=sorted(candidates.values(),key=lambda v:v[0])
    tied=[candidate for candidate in ranked if abs(candidate[0]-ranked[0][0])<.001]
    if len(tied)>1:
        unchanged=[candidate for candidate in tied if candidate[1]==old]
        if len(unchanged)==1:return unchanged[0][1],unchanged[0][2]
        # The whole selected path may identify one reference ring uniquely, even
        # when a tiny section has a near-tie against an adjacent modern owner.
        matching=[candidate for candidate in tied if candidate[2]['hash']==preferred]
        if len(matching)==1:return matching[0][1],matching[0][2]
        first=sh.LineString(tied[0][1])
        if not all(first.equals(sh.LineString(candidate[1])) for candidate in tied[1:]):
            raise ValueError('현대 경계 후보가 둘 이상입니다. 범위를 좁혀 다시 선택하세요.')
    return ranked[0][1],ranked[0][2]


def modern_path(r,rows,old,selection=None,pins=()):
    """Compose matching sections while preparing each reference ring only once."""
    edge=sh.LineString(old)
    references=modern_references(r,rows,edge)
    prepared=prepare_modern_rings(r,references)
    if selection and not selection.get('parts'):
        return modern_single_path(r,rows,old,selection,prepared=prepared)
    if selection:
        anchors=[tuple(p) for p in selection['anchors']]
        pieces=sections(old,anchors)
        if len(pieces)!=len(selection['parts']):raise ValueError('현대선 분할 경로가 달라졌습니다.')
        matched=[modern_single_path(r,rows,piece,ref,prepared=prepared) for piece,ref in zip(pieces,selection['parts'])]
    else:
        preferred=None;direct_candidate=None
        try:
            direct,ref=modern_single_path(r,rows,old,prepared=prepared)
            preferred=ref['hash'];direct_candidate=(direct,ref)
            if not pins or np.all(sh.covers(sh.LineString(direct),sh.points(pins))):return direct,ref
        except ValueError:
            pass
        # A run of already identical consecutive edges needs one match. Start a
        # new section only when the reference ring changes, at a real junction,
        # or where unmatched segments meet an existing reference vertex.
        old_edges=[tuple(sorted((a,b))) for a,b in zip(old,old[1:])]
        wanted=set(old_edges);support={};vertices=set();old_points=set(old)
        for i,(_,ring,*_) in enumerate(prepared['rings']):
            vertices.update(old_points.intersection(ring))
            for a,b in zip(ring,ring[1:]):
                k=tuple(sorted((a,b)))
                if k in wanted:support.setdefault(k,set()).add(i)
        anchors=set(pins)
        common=support.get(old_edges[0],set()).copy()
        for i,p in enumerate(old[1:-1],1):
            following=support.get(old_edges[i],set())
            joined=common&following
            if (common or following) and not joined or (not common and not following and p in vertices):
                anchors.add(p);common=following.copy()
            elif joined:common=joined
        anchors=sorted(anchors,key=path_offsets(old,anchors).__getitem__)
        if not anchors:raise ValueError('양 끝점을 연결하는 현대선을 찾지 못했습니다.')
        pieces=sections(old,anchors)
        matched=[]
        for piece in pieces:
            try:matched.append(modern_single_path(r,rows,piece,prepared=prepared,preferred=preferred))
            except ValueError as err:
                # A uniquely matched overall route still identifies the exact
                # incompatible junctions. The scope caller renders those as
                # blocked, and never applies this route to a saved draft.
                if direct_candidate is not None:return direct_candidate
                raise ValueError('현대선 분할 구간 대조 실패 · '+str(err)) from err

    route=[matched[0][0][0]]+[point for path,_ in matched for point in path[1:]]
    if not sh.LineString(route).is_simple:raise ValueError('연결한 현대선이 교차합니다.')
    references=[ref for _,ref in matched]
    descriptor=dict(hash=references[0]['hash'],path=arcs.digest(route),
                    connected=any(ref['connected'] for ref in references),
                    anchors=[list(p) for p in anchors],parts=references)
    return route,descriptor


@functools.lru_cache(2)
def physical_coast(checkout,revision,date):
    # Use the Viewer resource decoder and date-selection policy at the exact review revision.
    script="""
import {execFileSync} from 'node:child_process';
import {gunzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {decodeArchiveEntry} from './tools/data/library-context.mjs';
import {neutralLandAsset,decodePhysicalResource,loadPhysicalLandGeometry} from './src/data/physical-land-patch.js';
const [checkout,revision,date]=process.argv.slice(1);
const archive=JSON.parse(execFileSync('git',['-C',checkout,'show',revision+':archive/index.json'],{maxBuffer:32*1024*1024}));
const read=path=>decodeArchiveEntry(checkout,archive.files[path],revision,{fetch:true});
const manifest=JSON.parse(read('assets/data/physical-land/v1/manifest.json'));
const spec=neutralLandAsset(manifest.modernCoast?.asset??manifest.asset,manifest.neutralLandPeriods,date);
function load(spec){
 const stored=read(spec.url);
 if(createHash('sha256').update(stored).digest('hex')!==spec.sha256)throw Error('Physical reference hash mismatch');
 const bytes=spec.encoding==='gzip'?gunzipSync(stored):stored;
 return decodePhysicalResource(spec,bytes);
}
const geometry=await loadPhysicalLandGeometry(spec,{loadGeometry:load,loadPatch:load});
console.log(JSON.stringify({hash:spec.contentSha256??spec.sha256,geometry}));
"""
    proc=subprocess.run(['node','--input-type=module','-e',script,checkout,revision,date],cwd=APP,
                        capture_output=True,creationflags=sources.CREATE)
    if proc.returncode:raise ValueError('해당 시점의 육지 기준 자료를 읽을 수 없습니다 · '+proc.stderr.decode('utf8','replace')[-700:])
    value=json.loads(proc.stdout)
    return value['hash'],sh.geometry.shape(value['geometry'])


def coast_path(r,q,old,selection=None):
    h,land=physical_coast(r.git[2],q['rev'].split(':')[0],q['date'])
    area=sh.LineString(old).envelope.buffer(.06)
    parts=[p for p in sh.get_parts(land) if p.envelope.intersects(area)]
    if not parts:raise ValueError('선택 구간 근처에 육지 해안선이 없습니다.')
    geometry=sh.MultiPolygon(parts)
    path,reference=modern_single_path(r,[],old,selection,references={h:geometry})
    reference['coast']=True
    return path,reference


def modern_outline(r,rows,g,q):
    """Whole exterior only. Require a unique modern counterpart with mutual majority coverage."""
    if g.geom_type!='Polygon' or g.interiors or q['ring']!=0:
        raise ValueError('섬·내륙 구멍이 있는 객체는 구간별로 선택하세요.')
    options=[]
    for h,p in modern_references(r,rows,g).items():
        if p.geom_type!='Polygon' or p.interiors or not p.is_valid:continue
        common=g.intersection(p).area
        if common>max(p.area,g.area)/2:options.append((h,p))
    if len(options)!=1:raise ValueError('전체 경계에 대응하는 현대 형상을 하나로 확정할 수 없습니다.')
    h,p=options[0]
    if g.equals(p):raise ValueError('이미 현대 국경과 일치합니다.')
    return p,dict(hash=h,whole=True,path=arcs.digest(list(p.exterior.coords)),connected=True)


def follow_outline(peer,original,modern,parent=False):
    # Rejoin subdivisions separated by a strip returning to the same neighbour.
    # Never give an unconnected strip to the nearest country.
    before=peer
    if not parent and peer.geom_type=='MultiPolygon':
        for strip in compare.polygons(original.difference(modern)):
            if sum(part.boundary.intersection(strip.boundary).length>0 for part in peer.geoms if part.envelope.intersects(strip))>=2:
                peer=peer.union(strip)
                if peer.geom_type!='MultiPolygon':break
    target=list(modern.exterior.coords)[:-1]
    coords=np.array(target)
    moved=set()
    def remap(ring):
        if not sh.LineString(ring).envelope.intersects(original.envelope):return ring
        pts=np.array(ring[:-1])
        # Allow legacy coordinate rounding only on continuous runs. Do not
        # pull a coastal continuation or an isolated near point onto the ring.
        def near(x):
            hit=sh.dwithin(sh.points(x),original.boundary,1e-5)
            if peer is not before:hit|=sh.dwithin(sh.points(x),modern.boundary,1e-5)
            return hit
        hits=near(pts)
        mask=hits & np.roll(hits,-1)
        idx=np.flatnonzero(mask)
        mask[idx]=near((pts[idx]+pts[(idx+1)%len(pts)])/2)
        if not mask.any():return ring
        if mask.all():raise ValueError('동일한 전체 경계의 소속을 확인하세요.')
        start=int(np.flatnonzero(~mask)[0])
        out=[];i=start
        while i<start+len(pts):
            j=i%len(pts)
            if not mask[j]:
                if not mask[j-1]:out.append(ring[j])
                i+=1
                continue
            end=i+1
            while mask[end%len(pts)]:end+=1
            seq=[ring[k%len(pts)] for k in range(i,end+1)]
            a,b=[int(np.argmin(np.sum((coords-v)**2,axis=1))) for v in (seq[0],seq[-1])]
            options=[]
            for d in (1,-1):
                path=[target[(a+d*k)%len(target)] for k in range(((b-a)*d)%len(target)+1)]
                if len(path)<2:continue
                dist=sh.hausdorff_distance(sh.LineString(seq),sh.LineString(path))
                if dist<.01:options.append(path)
            if len(options)==1:
                path=options[0]
                if path!=seq:moved.update((path[0],path[-1]))
                out.extend(path)
            elif (parent or peer is not before) and min(modern.boundary.distance(sh.Point(v)) for v in seq)>.01:
                out.extend(seq)
            else:raise ValueError('연결된 국경의 대응 구간이 불분명합니다. '+str(seq[0]))
            i=end
        return out
    parts=[]
    for part in sh.get_parts(peer):
        outer,*holes=arcs.rings(part)
        poly=sh.Polygon(remap(outer),holes)
        if not poly.is_valid or poly.exterior.is_ccw!=part.exterior.is_ccw:
            raise ValueError('연결 경계 교차 · '+sh.is_valid_reason(poly))
        parts.append(poly)
    result=parts[0] if peer.geom_type=='Polygon' else sh.MultiPolygon(parts)
    if not result.is_valid:raise ValueError(sh.is_valid_reason(result))
    if sum(len(p.interiors) for p in sh.get_parts(result))!=sum(len(p.interiors) for p in sh.get_parts(before)):
        raise ValueError('내부 구멍 변경')
    return result,moved

def connected_outline_plan(r,rows,q,g,modern):
    owner=q['id'];h=q['hash']
    timeline=list(periods(rows))
    uses=[t for t in timeline if t['hash']==h and t['id']==owner]
    relevant=[t for t in timeline if t['id']!=owner and any(overlaps(t,u) for u in uses)]
    hashes=nearby(r,rows,g.union(modern))
    by_id={o['id']:o for o in rows}
    parents={v[2] for v in by_id[owner].get('parents',[]) if v[2] and any(overlaps(dict(start=v[0],end=v[1]),u) for u in uses)}
    changes={h:modern};anchors=set();connected={};keys=set()
    for t in relevant:
        k=t['hash']
        if k not in hashes or k in connected:continue
        p=r.original(k)
        if not p.envelope.intersects(g.envelope):continue
        parent=t['id'] in parents
        if not parent and p.boundary.intersection(g.boundary).length==0:
            if p.intersection(modern).difference(g).area>0:
                raise ValueError('공유하지 않은 경계 침범 · '+t['id'])
            continue
        connected[k]=p
        try:out,points=follow_outline(p,g,modern,parent)
        except ValueError as err:raise ValueError(t['id']+' · '+str(err)) from err
        if parent:
            if not out.covers(modern):raise ValueError('상위 객체 경계를 확인하세요. '+t['id'])
        elif out.intersection(modern).area>0 or not out.boundary.intersection(modern.boundary).length:
            raise ValueError('현대선 연결 실패 · '+t['id'])
        if not out.equals(p):
            changes[k]=out
            anchors.update(points)
            keys.add((t['id'],k))
    targets=[t for t in timeline if (t['id'],t['hash']) in keys or (t['id']==owner and t['hash']==h)]
    for t in targets:t['key']=scoped.key(t)
    if q.get('selected') is not None and set(q['selected'])!={t['key'] for t in targets}:
        raise ValueError('연결된 경계는 함께 반영해야 합니다.')
    # Check the seams on both sides of each relocated junction, including
    # periods with a different neighbour on the opposite side of the same arc.
    checked=set()
    for a in relevant:
        k=a['hash']
        if k not in changes or a['id'] in parents:continue
        for b in relevant:
            j=b['hash']
            if j not in connected or b['id'] in parents or k==j or not overlaps(a,b) or (k,j) in checked:continue
            checked.update([(k,j),(j,k)])
            before=connected[k].boundary.intersection(connected[j].boundary)
            left=changes[k];right=changes.get(j,connected[j])
            if before.length and before.intersects(g.boundary) and not left.boundary.intersection(right.boundary).intersects(modern.boundary):
                raise ValueError('연결 접점 단절 · '+a['id']+' / '+b['id'])
            if left.intersection(right).area>connected[k].intersection(connected[j]).area+1e-14:
                raise ValueError('인접 객체 겹침 · '+a['id']+' / '+b['id'])
    return dict(targets=targets,selected=targets,similar=[],anchors=sorted(anchors),line=list(modern.exterior.coords),
                shapes={k:sh.geometry.mapping(v) for k,v in changes.items()},whole=True)


def scope(r, g, rows, q, reference_rows=None):
    """Select the directed ring segment under the cursor, with exact shared junctions."""
    reference_rows=rows if reference_rows is None else reference_rows
    rings=list(arcs.rings(g))
    if q.get('whole') and q.get('modernFit'):
        modern,reference=modern_outline(r,reference_rows,g,q)
        return dict(points=screen(r,list(modern.exterior.coords)),original=screen(r,rings[0]),modern=reference)
    pos=np.asarray(q['position'])
    if 'ring' in q and 'start' in q and 'end' in q:
        i,a,b=q['ring'],q['start'],q['end']
        ring=rings[i][:-1]
        if not (0<=a<len(ring) and 0<=b<len(ring) and a!=b):
            raise ValueError('수정 범위를 확인하세요.')
        edge=sh.LineString((ring[a:]+ring[:a])[:(b-a)%len(ring)+1])
        if q.get('modernFit') and not q.get('coastFit') and len(edge.coords)==len(ring) and g.geom_type=='Polygon' and not g.interiors:
            modern,reference=modern_outline(r,reference_rows,g,q)
            return dict(points=screen(r,list(modern.exterior.coords)),modern=reference,pins=[],connected=True)
        peers={h:r.original(h) for h in nearby(r,rows,edge)}
        pins=junctions(edge,peers,rows)
        if q.get('modernFit'):
            path,reference=coast_path(r,q,list(edge.coords)) if q.get('coastFit') else modern_path(r,reference_rows,list(edge.coords),pins=pins)
            missing=[pin for pin,covered in zip(pins,sh.covers(sh.LineString(path),sh.points(pins))) if not covered] if pins else []
            if missing:
                return dict(blocked=screen(r,missing),pins=screen(r,pins) if pins else [],
                            message='현대선과 다른 고정 접점이 있습니다. 접점까지 포함해 변경할 연결 경계를 함께 수정해야 합니다.')
            return dict(points=screen(r,path),modern=reference,pins=screen(r,pins) if pins else [],
                        connected=reference['connected'])
        result=dict(pins=screen(r,pins) if pins else [])
        if q.get('sourceRange'):
            old=list(edge.coords)
            affected=set()
            for part in sections(old,pins):
                matched,_=shared_matches(part,sh.LineString(part),peers)
                affected.update(matched)
            targets=sorted((t for t in periods(rows) if t['hash'] in affected),key=lambda t:(t['id'],t['start'],t['end']))
            result.update(coordinates=old,fixedAnchors=[edge.coords[0],*pins,edge.coords[-1]],targets=targets)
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
        points,reference=coast_path(r,q,old,q['modern']) if q['modern'].get('coast') else modern_path(r,rows,old,q['modern'])
        if reference != q['modern']:raise ValueError('현대 국경 판본이나 경로가 달라졌습니다. 다시 선택하세요.')
        return validate_path(old,points)
    if 'insideWgs84' in q:
        if 'inside' in q:raise ValueError('지도 좌표와 확정 경위도를 동시에 입력할 수 없습니다.')
        points=[old[0]]
        for point in q['insideWgs84']:
            if len(point)!=2 or not np.isfinite(point).all() or not (-180<=point[0]<=180 and -90<=point[1]<=90):
                raise ValueError('올바른 WGS84 경위도를 입력하세요.')
            points.append(tuple(point))
        points.append(old[-1])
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
            candidate=sh.LineString(path)
            if (candidate.equals(line) or
                    abs(candidate.length-line.length)<=1e-12 and candidate.hausdorff_distance(line)<=1e-12):
                yield path,direction


def periods(rows):
    for row in rows:
        for a,b,h in row['geo']:
            yield dict(id=row['id'],start=a,end=b,hash=h)


def period_rows(rows, q):
    """Limit an explicitly dated geometry edit to its historical review scope."""
    if 'periodRange' not in q:
        return rows
    first,last=q['periodRange']
    a,b=calendar_date.fromisoformat(first),calendar_date.fromisoformat(last)
    day=calendar_date.fromisoformat(q['date'])
    if not a<=day<=b:
        raise ValueError('수정 날짜가 지정한 검수 기간 밖에 있습니다.')
    lo,hi=a.toordinal(),b.toordinal()
    scoped=[]
    for row in rows:
        bindings=[(start,end,h) for start,end,h in row['geo']
                  if (span:=span_ordinals(start,end))[0]<=hi and span[1]>=lo]
        if bindings:scoped.append(dict(row,geo=bindings))
    return scoped


def overlaps(a,b):
    def interval(t):
        return scoped.interval([[t['start'],t['end']]])
    x,y=interval(a),interval(b)
    return max(x[0],y[0])<=min(x[1] or '9999',y[1] or '9999')


def nearby(r, rows, zone, index=None):
    # A batch may reuse one index for its fixed set of modern shapes.
    if index is None:index={}
    if 'bounds' not in index:
        with closing(sources.database()) as db:
            hashes={t['hash'] for t in periods(rows)}
            index['bounds']=scoped.bounds_index(db,r,{h:h for h in sorted(hashes)})
    tree,ids=index['bounds']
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
    contacts={}
    for h,g in geometries.items():
        # Independent overlays can insert collinear vertices a few floating
        # point ulps off the same exact source line. That is a single shared
        # run, not a sequence of historical junctions.
        if list(matching(g,list(edge.coords))):
            shared.append(h)
            continue
        common=edge.intersection(g.boundary)
        if common.is_empty:continue
        lines=[part for part in sh.get_parts(sh.line_merge(common)) if part.geom_type=='LineString']
        if lines:
            shared.append(h)
            for line in lines:
                stops.update((line.coords[0],line.coords[-1]))
        for part in sh.get_parts(common):
            if part.geom_type=='Point':contacts.setdefault(h,set()).add(part.coords[0])
    for h,points in contacts.items():
        if any(overlaps(a,b) for other in shared for a in uses.get(h,[]) for b in uses.get(other,[])):
            vertices={point for ring in arcs.rings(geometries[h]) for point in ring}
            stops.update(points&vertices)
    stops.difference_update((edge.coords[0],edge.coords[-1]))
    return sorted(stops,key=path_offsets(list(edge.coords),stops).__getitem__)


def path_offsets(path,points):
    offsets={};distance=0.
    offsets[path[0]]=0.
    for a,b in zip(path,path[1:]):
        distance+=((a[0]-b[0])**2+(a[1]-b[1])**2)**.5
        offsets.setdefault(b,distance)
    result={p:offsets[p] for p in points if p in offsets}
    missing=[p for p in points if p not in result]
    if missing:
        line=sh.LineString(path)
        result.update({p:line.project(sh.Point(p)) for p in missing})
    return result


def sections(path,stops):
    line=sh.LineString(path)
    by_point=path_offsets(path,stops)
    offsets=[by_point[p] for p in stops]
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


def shared_matches(old,zone,geometries):
    edge=sh.LineString(old)
    matched={}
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
        matched[h]=(g,path,sign)
    return matched,others


def single(rows, old, new, selected, geometries):
    edge=sh.LineString(old)
    moved=sh.LineString(new)
    zone=edge.union(moved).convex_hull
    changes={}
    matched,others=shared_matches(old,zone,geometries)
    numerical={h for h,(_,path,_) in matched.items() if not sh.LineString(path).equals(edge)}
    for h,(g,path,sign) in matched.items():
        edited=arcs.replace(g,new[::sign],{arcs.digest(path)},set())
        if any(p.exterior.is_ccw!=v.exterior.is_ccw for p,v in zip(sh.get_parts(g),sh.get_parts(edited))):
            raise ValueError('링 방향 변경')
        # The storage ring winding is not a territorial side. A Soviet
        # republic and its parent can store the same outline in opposite
        # directions while owning the same side of the border.
        oriented=list(matching(sh.orient_polygons(g),old))
        if len(oriented)!=1:raise ValueError('공유 경계의 귀속 방향을 확인할 수 없습니다.')
        changes[h]=(g,edited,oriented[0][1])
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
    # replace() changes only the exact directed span. All changed area lies
    # inside its old/new envelope, so avoid re-unioning entire continental
    # polygons for every short section and every historical binding.
    window=sh.box(*(np.asarray(zone.bounds)+[-1e-7,-1e-7,1e-7,1e-7]))
    local={h:(a.intersection(window),b.intersection(window),sign) for h,(a,b,sign) in changes.items()}
    deltas={h:a.symmetric_difference(b) for h,(a,b,_) in local.items()}
    similar=[]
    for a in chosen:
        h=a['hash']
        g,edited,sign=local[h]
        for b in targets:
            if not overlaps(a,b) or a==b:continue
            if b not in chosen:raise ValueError('같은 시점의 공유 객체를 함께 선택하세요.')
            k=b['hash']
            if (h,k) in checks:continue
            checks.add((h,k))
            peer,other,s=local[k]
            if sign!=s:
                prior_overlap=g.intersection(peer)
                after_overlap=edited.intersection(other)
                changed_area=deltas[h].union(deltas[k])
                prior_union=g.union(peer)
                edited_union=edited.union(other)
                # A proven numerically coincident seam may contain tiny
                # pre-existing overlay residue. The new shared path must
                # still close completely and preserve the outer union.
                tolerance=1e-12 if h in numerical or k in numerical else 0
                union_delta=prior_union.symmetric_difference(edited_union).area if tolerance else 0
                if (after_overlap.difference(prior_overlap).area>tolerance or
                        after_overlap.intersection(changed_area).area>tolerance or
                        (union_delta>tolerance if tolerance else not prior_union.equals(edited_union))):
                    raise ValueError('공유 경계의 틈·중복 또는 외곽 변경 · '+a['id']+' / '+b['id'])
            if sign==s and not deltas[h].equals(deltas[k]):
                raise ValueError('상하위 경계 변경 범위 불일치')
    for t in periods(rows):
        k=t['hash']
        if k not in others:continue
        peer=others[k]
        boundary=peer.boundary.intersection(window)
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


def span_ordinals(start,end):
    start=start or '0001-01-01';end=end or '9999-12-31'
    if len(start)==4:start+='-01-01'
    if len(start)==7:start+='-01'
    if len(end)==4:end+='-12-31'
    if len(end)==7:end+='-%02d'%calendar.monthrange(*map(int,end.split('-')))[1]
    return calendar_date.fromisoformat(start).toordinal(),calendar_date.fromisoformat(end).toordinal()


def keeper_covers_period(r,target,owner,peer,reference,piece):
    valid=[]
    lo_target,hi_target=span_ordinals(target['start'],target['end'])
    for a,b,h in peer['geo']:
        x,y=span_ordinals(a,b)
        if x>hi_target or y<lo_target:continue
        if h!=reference and not r.original(h).covers(piece):continue
        for start,end in peer['life']:
            lo,hi=span_ordinals(start,end);lo=max(lo,x);hi=min(hi,y)
            if lo<=hi:valid.append((lo,hi))
    x,y=span_ordinals(target['start'],target['end'])
    for a,b in owner['life']:
        lo,hi=span_ordinals(a,b);lo=max(lo,x);hi=min(hi,y)
        if lo>hi:continue
        cursor=lo
        for start,end in sorted(valid):
            if end<cursor:continue
            if start>cursor:break
            cursor=end+1
            if cursor>hi:break
        if cursor<=hi:return False
    return True


def overlap_parts(cache,key,left,right):
    if key not in cache:
        cache[key]={compare.overlap_piece_key(p):p for p in compare.polygons(left.intersection(right)) if p.area>0}
    return cache[key]


def subtraction_plan(r,rows,q,g,cache=None):
    spec=q['subtract'];peer=next((o for o in rows if o['id']==spec['peer']),None)
    other=compare.active(peer['geo'],q['date']) if peer and compare.active(peer['life'],q['date']) else None
    if not other or peer['id']==q['id']:raise ValueError('상대 객체가 해당 시점에 존재하지 않습니다.')
    owner=next(o for o in rows if o['id']==q['id'])
    by_id={o['id']:o for o in rows}
    def ancestor_ids(row):
        ids=set()
        while row:
            binding=compare.active(row.get('parents',[]),q['date'])
            if not binding or binding[2] in ids:break
            ids.add(binding[2]);row=by_id.get(binding[2])
        return ids
    if peer['id'] in ancestor_ids(owner) or owner['id'] in ancestor_ids(peer):
        raise ValueError('상하위 객체의 의도된 중첩은 차감할 수 없습니다.')
    for a,b in ((owner,peer),(peer,owner)):
        origin=(compare.active(b.get('origins',[]),q['date']) or ['','',''])[2]
        if any(p['phase']=='wartime' and p['territorialOwnerId'] in (b['id'],origin) and p['validFrom']<=q['date']<=p['validTo'] for p in a.get('occupation',[])):
            raise ValueError('점령 행정 표시의 의도된 중첩입니다.')
    recipient=r.original(other[2])
    if cache is None or (q['hash'],other[2]) not in cache:
        if not g.is_valid or not recipient.is_valid:raise ValueError('원본 형상 유효성을 먼저 확인하세요.')
    piece=overlap_parts({} if cache is None else cache,(q['hash'],other[2]),g,recipient).get(spec['pieceKey'])
    if piece is None:raise ValueError('선택한 겹침 영역이 달라졌습니다. 다시 검수하세요.')
    targets=[t for t in periods(rows) if t['id']==q['id'] and t['hash']==q['hash']]
    for t in targets:t['key']=scoped.key(t)
    if q.get('selected') is not None and set(q['selected'])!={t['key'] for t in targets}:
        raise ValueError('동일 형상의 모든 사용 기간을 함께 반영해야 합니다.')
    # Every changed period uses the exact same original geometry. The keeper
    # remains untouched; show any periods whose keeper geometry differs.
    if cache is not None:return piece,targets,other[2]
    new=g.difference(piece)
    if new.is_empty or new.geom_type not in ('Polygon','MultiPolygon') or not new.is_valid:raise ValueError('차감 후 객체 형상이 사라지거나 유효하지 않습니다.')
    for t in targets:
        t['coverageWarning']=not keeper_covers_period(r,t,owner,peer,other[2],piece)
    return dict(targets=targets,selected=targets,similar=[],shapes={q['hash']:sh.geometry.mapping(new)},
                subtraction=dict(peer=peer['id'],peerHash=other[2],pieceKey=spec['pieceKey']),
                removed=sh.geometry.mapping(piece)),list(piece.exterior.coords)


def gap_repairs(r,rows,rev,origin,day):
    return compare.check(rows,dict(id=origin,date=day,revision=rev,issues=True),r.shape,r.payload,r.lakejs,r.original,r.edition)['gapRepairs']


def parent_expansion_mask(r,rows,operation):
    """Restore a direct parent outline at an explicitly identified dependency transition."""
    by_id={row['id']:row for row in rows}
    parent=by_id[operation['id']];child=by_id[operation['peer']]
    transition=calendar_date.fromisoformat(operation['transitionDate'])
    day=transition.isoformat();before=(transition-timedelta(days=1)).isoformat()
    relation=compare.active(child['parents'],day)
    preceding_relation=compare.active(child['parents'],before)
    prior=compare.active(parent['geo'],before)
    first=compare.active(parent['geo'],day)
    child_binding=compare.active(child['geo'],day)
    if (not relation or relation[2:]!=[parent['id'],'explicit'] or relation[0]!=day
            or preceding_relation and preceding_relation[2]==parent['id']
            or not prior or not first or first[0]!=day or not child_binding):
        raise ValueError('명시적 하위 객체가 생성된 시점과 상위 객체 형상 변경이 일치하지 않습니다.')
    original=r.original(prior[2]);expanded=r.original(first[2]);child_geometry=r.original(child_binding[2])
    mask=expanded.difference(original)
    if mask.is_empty or not mask.is_valid or mask.geom_type not in ('Polygon','MultiPolygon'):
        raise ValueError('상위 객체의 추가 형상이 유효하지 않습니다.')
    # Any noncoincident fringe must be confined to the existing map-scale
    # seam. A separately annexed territory cannot be removed by this repair.
    seam=scoped.projected(r,child_geometry.boundary).buffer(500/r.U)
    fringes=[mask.difference(child_geometry),child_geometry.difference(mask)]
    if any(not fringe.is_empty and not seam.covers(scoped.projected(r,fringe)) for fringe in fringes):
        raise ValueError('상위 객체의 추가 형상과 하위 객체가 같은 경로를 따르지 않습니다.')
    return mask,prior,first,child_binding,relation


def restore_parent_plan(r,rows,operation,old):
    mask,prior,first,child_binding,relation=parent_expansion_mask(r,rows,operation)
    if compare.overlap_piece_key(mask)!=operation['pieceKey'] or old.intersection(mask).area<=0:
        raise ValueError('검수한 상위 객체 추가 형상이 달라졌습니다.')
    targets=[t for t in periods(rows) if t['id']==operation['id'] and t['hash']==operation['hash']]
    lo,hi=span_ordinals(*relation[:2]);a,b=span_ordinals(*child_binding[:2])
    for t in targets:
        start,end=span_ordinals(t['start'],t['end'])
        if start<max(lo,a) or end>min(hi,b):
            raise ValueError('같은 형상의 모든 사용 기간에 하위 객체의 동일한 명시적 소속이 필요합니다.')
        t['key']=scoped.key(t)
    return mask,targets,prior[2],dict(transitionParent=first[2],child=child_binding[2],transitionDate=operation['transitionDate'])


def modern_index(r,rows):
    today=calendar_date.today().isoformat()
    modern=[]
    parents={}
    for row in rows:
        binding=compare.active(row['geo'],today)
        if not binding or not compare.active(row['life'],today):continue
        modern.append(dict(row,geo=[binding]))
        relation=compare.active(row.get('parents',[]),today)
        if relation:parents[row['id']]=relation[2]
    return modern,parents,{},{}


def modern_shared_reference(r,rows,piece,cache):
    if 'modern' not in cache:cache['modern']=modern_index(r,rows)
    modern,parents,index,lines=cache['modern']
    hashes=nearby(r,modern,piece,index)
    def ancestors(oid):
        ids=set()
        while oid in parents and parents[oid] not in ids:
            oid=parents[oid];ids.add(oid)
        return ids
    # Clip existing boundaries, never polygon exteriors reconstructed by clipping.
    # Only a boundary shared by distinct modern owners is a border reference.
    paths=[]
    for row in modern:
        h=row['geo'][0][2]
        if h not in hashes:continue
        if h not in lines:
            g=r.original(h)
            lines[h]=g.boundary if g.is_valid else None
        if lines[h] is None or not lines[h].envelope.intersects(piece.envelope):continue
        line=lines[h].intersection(piece.envelope)
        if line.length>0:
            require_reference(r,row['id'],h)
            paths.append((row['id'],h,line))
    shared=[];references=set()
    for i,(owner,h,line) in enumerate(paths):
        for peer,other_hash,other in paths[i+1:]:
            if peer in ancestors(owner) or owner in ancestors(peer):continue
            common=line.intersection(other)
            if common.length>0:
                shared.append(common);references.add((owner,h));references.add((peer,other_hash))
    return sh.union_all(shared),sorted(references)


def score_repair_candidates(piece,owners,reference,kind):
    if reference.is_empty or reference.length<=0:return []
    geodesic=compare.Geod(ellps='WGS84')
    scores=[]
    for oid,original in owners.items():
        if kind=='gap' and not original.is_valid:continue
        updated=original.difference(piece) if kind=='overlap' else original.union(piece)
        if updated.is_empty or not updated.is_valid or updated.geom_type not in ('Polygon','MultiPolygon'):continue
        # A coincident interval can also touch isolated points. Only the
        # linear components have length and can participate in line overlays.
        before=sh.line_merge(reference.intersection(original.boundary))
        after=sh.line_merge(reference.intersection(updated.boundary))
        added=after.difference(before);lost=before.difference(after)
        scores.append(dict(id=oid,addedMetres=geodesic.geometry_length(added),lostMetres=geodesic.geometry_length(lost),
                           matches=added.length>0 and lost.length==0))
    return scores


def recommend_batch(r,rows,q,rev):
    cache={};results=[];pending_ops=[]
    for entry in q['items']:
        try:
            result=recommend_repair(r,rows,dict(entry,id=q['id'],date=q['date']),rev,cache)
            if result.get('operation'):pending_ops.append((result,result.pop('operation')))
        except ValueError as err:result=dict(blocked=str(err),recommended=None)
        except sh.errors.GEOSException as err:
            result=dict(blocked='경계 대조 실패 · '+str(err),recommended=None)
        results.append(result)
    def validate(items):
        if not items:return
        blocked={}
        try:batch_repair_plan(r,rows,dict(repairs=[op for _,op in items]),rev,blocked=blocked)
        except (ValueError,sh.errors.GEOSException) as err:
            if len(items)==1:items[0][0].update(recommended=None,blocked=str(err))
            else:
                mid=len(items)//2
                validate(items[:mid]);validate(items[mid:])
            return
        for result,op in items:
            reason=blocked.get(op['pieceKey'])
            if reason:result.update(recommended=None,blocked=reason)
    validate(pending_ops)
    remaining=[op for result,op in pending_ops if result['recommended']]
    if remaining and len(remaining)!=len(pending_ops):
        try:batch_repair_plan(r,rows,dict(repairs=remaining),rev)
        except (ValueError,sh.errors.GEOSException) as err:
            for result,_ in pending_ops:
                if result['recommended']:result.update(recommended=None,blocked=str(err))
    return results


def recommend_repair(r,rows,q,rev,cache=None):
    batch=cache is not None
    if not batch:cache={}
    by_id={row['id']:row for row in rows}
    origin=q['id'];day=q['date'];kind=q['kind'];piece_key=q['pieceKey']
    def geometry(oid):
        row=by_id.get(oid)
        binding=compare.active(row['geo'],day) if row and compare.active(row['life'],day) else None
        if not binding:raise ValueError('선택한 객체의 역사 형상이 달라졌습니다.')
        return r.original(binding[2])
    if kind=='collapsed-component':
        binding=compare.active(by_id[origin]['geo'],day)
        if not binding or not compare.active(by_id[origin]['life'],day):
            raise ValueError('선택한 객체의 역사 형상이 달라졌습니다.')
        op=dict(kind=kind,source=origin,id=origin,hash=binding[2],date=day,pieceKey=piece_key)
        if batch:return dict(recommended=origin,operation=op)
        try:batch_repair_plan(r,rows,dict(repairs=[op]),rev)
        except ValueError as error:return dict(recommended=None,blocked=str(error))
        return dict(recommended=origin,coordinateMatch=origin,blocked=None,scores=[],references=[])
    if kind=='overlap':
        peer=q['peer'];owners={origin:geometry(origin),peer:geometry(peer)}
        if (origin,peer) not in cache and not all(g.is_valid for g in owners.values()):raise ValueError('원본 형상 유효성을 먼저 확인하세요.')
        piece=overlap_parts(cache,(origin,peer),owners[origin],owners[peer]).get(piece_key)
        if piece is None:raise ValueError('겹침 영역이 달라졌습니다. 다시 검수하세요.')
    elif kind=='gap':
        if 'gaps' not in cache:cache['gaps']=gap_repairs(r,rows,rev,origin,day)
        matches=[g for g in cache['gaps'] if g['pieceKey']==piece_key]
        if len(matches)!=1:raise ValueError('틈의 범위가 달라졌습니다. 다시 검수하세요.')
        piece=sh.geometry.shape(matches[0]['geometry']);owners={oid:geometry(oid) for oid in matches[0]['owners']}
    else:raise ValueError('지원하지 않는 문제 종류')
    reference,refs=modern_shared_reference(r,rows,piece,cache)
    scores=score_repair_candidates(piece,owners,reference,kind)
    eligible=[score for score in scores if score['matches']]
    target=eligible[0]['id'] if len(eligible)==1 else None
    recommended=target;blocked=None
    if target:
        binding=compare.active(by_id[target]['geo'],day)
        operation=dict(kind='subtract' if kind=='overlap' else 'fill',source=origin,id=target,hash=binding[2],date=day,pieceKey=piece_key)
        if kind=='overlap':operation['peer']=peer if target==origin else origin
        if batch:return dict(recommended=target,operation=operation)
        try:batch_repair_plan(r,rows,dict(repairs=[operation]),rev)
        except ValueError as error:
            recommended=None;blocked=str(error)
    return dict(recommended=recommended,coordinateMatch=target,blocked=blocked,
                scores=scores,references=[dict(id=oid,hash=h) for oid,h in refs])


def batch_repair_plan(r,rows,q,rev,*,blocked=None):
    operations=q['repairs']
    if not operations:raise ValueError('수정할 문제를 선택하세요.')
    by_id={row['id']:row for row in rows}
    changes={};targets={};owners={};repairs=[];gap_results={};seen=set();intersections={}
    valid=set()
    cuts_by_shape={} if all(op['kind']=='subtract' for op in operations) else None
    def conflict(op,reason):
        if blocked is None:raise ValueError(reason)
        blocked.setdefault(op['pieceKey'],reason)
    for op in operations:
        oid=op['id'];h=op['hash'];day=op['date'];kind=op['kind'];origin=op['source']
        row=by_id[oid];binding=compare.active(row['geo'],day)
        if not binding or binding[2]!=h or not compare.active(row['life'],day):raise ValueError('수정 대상 형상이 달라졌습니다.')
        if h in owners and owners[h]!=oid:raise ValueError('동일 원본 형상에 서로 다른 객체 수정이 선택됐습니다.')
        owners[h]=oid
        old=r.original(h)
        if h not in valid:
            if not old.is_valid:raise ValueError('원본 형상의 유효성부터 수정하세요.')
            valid.add(h)
        identity=(day,op['pieceKey'])
        if identity in seen:raise ValueError('같은 문제 구역에 수정 대상이 중복됐습니다.')
        seen.add(identity)
        if kind=='subtract':
            peer=op['peer']
            if origin not in (oid,peer):raise ValueError('겹침 수정 대상 불일치')
            piece,items,reference=subtraction_plan(r,rows,dict(id=oid,hash=h,date=day,subtract=dict(peer=peer,pieceKey=op['pieceKey'])),old,intersections)
        elif kind=='fill':
            scope=(origin,day)
            if scope not in gap_results:
                gap_results[scope]=gap_repairs(r,rows,rev,origin,day)
            matches=[g for g in gap_results[scope] if g['pieceKey']==op['pieceKey'] and oid in g['owners']]
            if len(matches)!=1:raise ValueError('틈의 범위 또는 인접 객체가 달라졌습니다. 다시 검수하세요.')
            piece=sh.geometry.shape(matches[0]['geometry'])
            reference,land=physical_coast(r.git[2],rev,day)
            if not land.covers(piece):raise ValueError('해당 시점의 육지 기준과 일치하지 않는 수역·해안 틈입니다. 직접 검수하세요.')
            items=[t for t in periods(rows) if t['id']==oid and t['hash']==h]
            for t in items:t['key']=scoped.key(t)
        elif kind=='collapsed-component':
            if origin!=oid:
                raise ValueError('숫자 오차로 붕괴한 구성요소의 객체가 달라졌습니다.')
            matches=[p for p in precision.collapsed_components(r,old)
                     if compare.overlap_piece_key(p)==op['pieceKey']]
            if len(matches)!=1:
                raise ValueError('붕괴한 구성요소가 달라졌습니다. 다시 검수하세요.')
            piece=matches[0]
            reference=h
            items=[t for t in periods(rows) if t['id']==oid and t['hash']==h]
            for t in items:t['key']=scoped.key(t)
        elif kind=='restore-parent-extent':
            if origin!=oid:raise ValueError('상위 객체 수정 대상이 달라졌습니다.')
            piece,items,reference,transition_proof=restore_parent_plan(r,rows,op,old)
        else:raise ValueError('지원하지 않는 수정 종류')
        for item in items:targets[item['key']]=item
        repairs.append(dict(kind=kind,id=oid,hash=h,date=day,source=origin,pieceKey=op['pieceKey'],
                           peer=op.get('peer'),reference=reference,geometry=sh.geometry.mapping(piece)))
        if kind=='restore-parent-extent':repairs[-1].update(transition_proof)
        if cuts_by_shape is not None:
            cuts_by_shape.setdefault(h,[]).append(piece)
            continue
        current=changes.get(h,old)
        if kind in ('subtract','restore-parent-extent'):
            if current.intersection(piece).area<=0:raise ValueError('이미 차감한 구역입니다.')
            updated=current.difference(piece)
        elif kind=='fill':
            if current.intersection(piece).area>0 or current.boundary.intersection(piece.boundary).length<=0:
                raise ValueError('틈이 중복되거나 현재 수정안과 연결되지 않습니다.')
            updated=current.union(piece)
        else:
            updated=precision.remove_collapsed_component(r,current,piece)
        if updated.is_empty or not updated.is_valid or updated.geom_type not in ('Polygon','MultiPolygon'):
            raise ValueError('수정 결과가 유효한 영토 형상이 아닙니다.')
        changes[h]=updated
    removed={}
    for h,pieces in (cuts_by_shape or {}).items():
        removed[h]=area=sh.union_all(pieces)
        if len({op['pieceKey'] for op in repairs if op['hash']==h})!=len(pieces):
            raise ValueError('이미 차감한 구역입니다.')
        updated=r.original(h).difference(area)
        if updated.is_empty or not updated.is_valid or updated.geom_type not in ('Polygon','MultiPolygon'):
            raise ValueError('차감 후 객체 형상이 사라지거나 유효하지 않습니다.')
        changes[h]=updated
    # Verify the combined change at each effective historical binding. A
    # successor may cover the exact same area when the original keeper ends.
    for h in changes:
        group=[op for op in repairs if op['hash']==h and op['kind'] not in ('collapsed-component','restore-parent-extent')]
        if not group:
            # A return triangle is a numerical artifact, with no representable
            # area. Its removal preserves every other ring exactly.
            continue
        oid=owners[h];owner=by_id[oid]
        own_targets=[t for t in targets.values() if t['hash']==h]
        zone=sh.union_all([sh.geometry.shape(op['geometry']) for op in group])
        candidate_rows=[dict(row,geo=[v for v in row['geo'] if any(overlaps(dict(start=v[0],end=v[1]),t) for t in own_targets)]) for row in rows if row['id']!=oid]
        hashes=nearby(r,candidate_rows,zone)
        neighbors=[]
        for other in candidate_rows:
            for a,b,other_hash in other['geo']:
                if other_hash not in hashes:continue
                g=changes[other_hash] if owners.get(other_hash)==other['id'] else r.original(other_hash)
                if not g.envelope.intersects(zone.envelope):continue
                lo,hi=span_ordinals(a,b)
                for start,end in other['life']:
                    x,y=span_ordinals(start,end);x=max(x,lo);y=min(y,hi)
                    if x<=y:neighbors.append((x,y,other_hash,g,other['id']))
        for op in group:
            piece=sh.geometry.shape(op['geometry'])
            coverage=[]
            for lo,hi,other_hash,g,peer in neighbors:
                if not g.envelope.intersects(piece.envelope):continue
                if other_hash not in valid:
                    if not g.is_valid:raise ValueError(f"{owner['base']}: 인접 형상에 오류가 있어 자동 수정 범위를 확정할 수 없습니다.")
                    valid.add(other_hash)
                # The unchanged original keeper is proven by the original intersection.
                if op['kind']=='subtract' and other_hash==op['reference'] and (other_hash not in changes or other_hash in removed):
                    # Re-clipping the keeper can introduce a floating point
                    # sliver. Its original coverage is known by construction.
                    clip=piece if other_hash not in removed else piece.difference(removed[other_hash])
                else:clip=piece.intersection(g)
                if clip.area>0:coverage.append((lo,hi,clip))
            for t in own_targets:
                a,b=span_ordinals(t['start'],t['end'])
                for start,end in owner['life']:
                    lo,hi=span_ordinals(start,end);lo=max(lo,a);hi=min(hi,b)
                    if lo>hi:continue
                    cuts=sorted({lo,hi+1,*[x for x,y,_ in coverage if lo<x<=hi],*[y+1 for x,y,_ in coverage if lo<=y<hi]})
                    for day in cuts[:-1]:
                        covered=sh.union_all([g for x,y,g in coverage if x<=day<=y])
                        if op['kind']=='subtract' and piece.difference(covered).area>0:
                            conflict(op,f"{owner['base']} · {calendar_date.fromordinal(day)}: 동일 형상 적용 시 다른 기간에 새로운 틈이 생깁니다.")
                        if op['kind']=='fill' and covered.area>0:
                            conflict(op,f"{owner['base']} · {calendar_date.fromordinal(day)}: 동일 형상 적용 시 다른 기간에 겹침이 생깁니다.")
    for t in targets.values():t.pop('coverageWarning',None)
    chosen=list(targets.values())
    if q.get('selected') is not None and set(q['selected'])!=set(targets):raise ValueError('동일 형상의 모든 사용 기간을 함께 반영해야 합니다.')
    return dict(targets=chosen,selected=chosen,similar=[],shapes={h:sh.geometry.mapping(g) for h,g in changes.items()},repairs=repairs)


def target_groups(draft, owner, binding):
    """Periods sharing an edited segment at the same time must change together."""
    targets=draft['targets']
    if draft.get('whole'):return [dict(keys=[t['key'] for t in targets],required=True)]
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


def prepare_precision(r, rows, draft):
    """Repair harmless retraces only when every reused path is in the edit."""
    inputs={h:sh.geometry.shape(g) for h,g in draft['shapes'].items()}
    proposals={}
    initial_errors={}
    scope=draft.get('precisionScope')
    screen_scope=scoped.projected(r,scope).envelope.buffer(1e-6) if scope is not None else None
    def outside(error):
        return (screen_scope is not None and error and error['position'] is not None
                and not screen_scope.covers(sh.Point(error['position'])))

    for h,g in inputs.items():
        initial_errors[h]=precision.issue(r,g)
        if not g.is_valid or initial_errors[h] is None or outside(initial_errors[h]):continue
        _,paths,_=precision.repair_paths(r,g)
        for old,new in paths:
            if screen_scope is not None and not screen_scope.covers(scoped.projected(r,sh.LineString(old))):continue
            proposals[precision.canonical(old)]=(old,new)
    applied=0
    if proposals:
        zone=sh.MultiLineString([old for old,_ in proposals.values()]).envelope
        peers={h:r.original(h) for h in nearby(r,rows,zone) if h not in inputs}
        for old,new in proposals.values():
            # An exact reused path outside the existing shared-boundary scope
            # needs a separately reviewed edit; never alter just one side.
            if any(not precision.replace_paths(g,[(old,new)]).equals_exact(g,0) for g in peers.values()):continue
            candidate={h:precision.replace_paths(g,[(old,new)]) for h,g in inputs.items()}
            changed=[h for h,g in candidate.items() if not g.equals_exact(inputs[h],0)]
            if not changed or any(not candidate[h].is_valid or candidate[h].symmetric_difference(inputs[h]).area>precision.allowed_delta(old) for h in changed):continue
            if any(precision.issue(r,inputs[h]) is None and precision.issue(r,candidate[h]) is not None for h in changed):continue
            inputs=candidate;applied+=1
    draft['shapes']={h:sh.geometry.mapping(g) for h,g in inputs.items()}
    failures=[]
    preexisting=[]
    for h,g in inputs.items():
        error=precision.issue(r,g) if applied else initial_errors[h]
        if error:
            entry=dict(hash=h,owners=sorted({t['id'] for t in draft['selected'] if t['hash']==h}),**error)
            prior=r.original(h) if outside(error) else None
            prior_error=precision.issue(r,prior) if prior is not None else None
            if prior_error and (prior_error==error or precision.same_display_boundary_at(r,prior,g,error['position'])):
                # The first full-shape error can hide a new local error. Test
                # the actual changed extent separately before retaining it.
                # Clip the actual Float32 display geometry after projection.
                # Clipping WGS84 first inserts artificial vertices that can
                # collapse at the screen window edge and report false errors.
                local=sh.clip_by_rect(precision.display(r,g),*screen_scope.bounds)
                local_error=precision.display_issue(local) if not local.is_empty else None
                if local_error is None:
                    preexisting.append(entry)
                    continue
                entry.update(local_error)
            failures.append(entry)
    draft['precision']=dict(repaired=applied,issues=failures,preexisting=preexisting)
    return draft

def approval(r,rev,rows,draft,line,stamp,form,modern=None):
    if form.get('confirmed') is not True or form.get('stamp')!=stamp:
        raise ValueError('현재 미리보기의 검수 확인이 필요합니다.')
    if draft.get('precision',{}).get('issues'):
        raise ValueError('Float32 오류 위치를 확인하고 수정한 뒤 다시 미리보기를 실행하세요.')
    sources_used=form.get('sources',[])
    repairs=draft.get('repairs')
    if repairs:
        reference=dict(reference=f'{rev}/검수한 원본 겹침·틈',sha256=scoped.key([(op['pieceKey'],op['reference']) for op in repairs]))
    elif modern:
        # The modern route was resolved from immutable stored geometry again
        # during this save. The historical binding remains the attribution input.
        if form.get('sameHistoricalRoute') is not True:
            raise ValueError('해당 시기의 국경도 현대선과 동일한 경로인지 확인하세요.')
        reference=dict(reference=f"{rev}/{'시점별 육지 해안선' if modern.get('coast') else '현대 표시 형상'}/{modern['hash']}",sha256=modern['hash'])
    else:
        reference=form.get('reference')
        if not sources_used:raise ValueError('사료·비교 자료가 필요합니다.')
    if not all(item and item.get('reference') and len(item.get('sha256',''))==64
               for item in [*sources_used,reference,form.get('visual')]):
        raise ValueError('사료·비교 자료와 검수 화면이 필요합니다.')
    def record(label,content):
        return dict(reference=label,sha256=scoped.key(content))
    window=sh.union_all([sh.geometry.shape(op['geometry']) for op in repairs]).boundary if repairs else sh.LineString(line)
    projected=scoped.projected(r,window)
    projection=dict(definition='EPSG:8857',units='metre',
                    evidence=record('EPSG:8857 projected metres', (sh.get_coordinates(projected)*r.U).tolist()))
    selected=draft['selected']
    by_id={o['id']:o for o in rows}
    checks=['validity','shared-boundary','union','gaps-overlaps','connectivity','holes-islands','dates']
    evidence={}
    for t in selected:
        g=sh.geometry.shape(draft['shapes'][t['hash']])
        prior=r.original(t['hash'])
        if not g.is_valid or g.is_empty or (not repairs and not draft.get('whole') and [len(p.interiors) for p in sh.get_parts(g)]!=[len(p.interiors) for p in sh.get_parts(prior)]):
            raise ValueError('유효성·섬·구멍 검사 실패 · '+t['id'])
        counterparts=[]
        for peer in selected:
            if t==peer or not overlaps(t,peer):continue
            if repairs and not any(op['hash']==t['hash'] and op.get('peer')==peer['id'] for op in repairs):continue
            if draft.get('segments') and not any({t['key'],peer['key']}<=set(s['targets']) for s in draft['segments']):continue
            for a,b,version in by_id[peer['id']]['sources']:
                if version and overlaps(peer,dict(start=a,end=b)) and overlaps(t,dict(start=a,end=b)):
                    counterparts.append(dict(entityId=peer['id'],versionId=version,geometryKey=peer['hash']))
        master=dict(reference=f"{rev}/{t['id']}/{t['start'] or 'start'}/기존 역사 표시 형상",sha256=t['hash'])
        certainty=form.get('boundaryCertainty','source')
        opposite=form.get('oppositeSide','review')
        if certainty not in ('source','estimated') or opposite not in ('review','unmapped','unknown','unclaimed','water'):
            raise ValueError('경계 위치와 맞은편 상태를 확인하세요.')
        if counterparts and opposite!='review':
            raise ValueError('공유 국경의 상대를 미수록·미확정·무주지·수역으로 변경할 수 없습니다.')
        params=dict(sources=sources_used,preview=stamp,operation='shared-boundary-edit',
                    boundaryCertainty=certainty,oppositeSide=opposite)
        if draft.get('precision',{}).get('repaired'):params['float32Repairs']=draft['precision']['repaired']
        if draft.get('precision',{}).get('preexisting'):
            params['preexistingDisplayIssues']=[e for e in draft['precision']['preexisting'] if e['hash']==t['hash']]
        if repairs:
            own_repairs=[{k:v for k,v in op.items() if k!='geometry'} for op in repairs if op['hash']==t['hash']]
            collapsed=all(op['kind']=='collapsed-component' for op in own_repairs)
            restored=all(op['kind']=='restore-parent-extent' for op in own_repairs)
            params.update(repairs=own_repairs,attributionBasis='numeric collapsed ring or component' if collapsed else 'registered direct parent outline' if restored else 'reviewer selected owner')
        if modern:params.update(modernReference=modern,historicalRouteConfirmedByReviewer=True,
                                attributionBasis='existing historical binding')
        evidence[t['key']]=dict(schemaVersion=1,status='passed',
            master=master,source=master if modern or repairs else sources_used[0],
            visual=form['visual'],method='reviewed-display-generalization',
            parameters=params,
            comparison=dict(reference=reference,projection=projection,extent=list(window.bounds),
                            arcSha256=scoped.key([op['pieceKey'] for op in repairs]) if repairs else arcs.digest(line),scaleDenominator=10000000),
            topology=dict(status='passed',checks=checks,evidence=record('WGS84 shared path review',[stamp,t,checks])),
            counterpartVersions=counterparts,fixedAnchors=[] if repairs else [line[0],*draft.get('anchors',[]),line[-1]],
            noSharedBoundaryReason=None if counterparts else ('표시 정밀도에서 붕괴한 수치 잔선 구성요소 제거' if repairs and collapsed else '동일한 하위 객체의 중복 편입 이전 상위 객체 직접 경계 복원' if repairs and restored else '검수에서 선택한 겹침·틈의 실제 형상만 변경' if repairs else '선택 기간에 같은 경로를 공유하는 다른 객체 없음'))
    return evidence


# Approved edits are original user work, stored outside materialized caches.
# SQLite commits the record atomically even while the runtime cache is locked.
local_worker=threading.BoundedSemaphore(2)
remote_worker=threading.Lock()
remote_error=None


def queue_path(command):
    return Path(command[2])/'.pando-store'/'review-save.sqlite'


def journal(command):
    path=queue_path(command)
    path.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(path,timeout=10)
    db.execute("""CREATE TABLE IF NOT EXISTS changesets (
        record TEXT PRIMARY KEY, payload TEXT NOT NULL, error TEXT, revision TEXT, created INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_claims(
        record TEXT PRIMARY KEY, owner TEXT NOT NULL, expires INTEGER NOT NULL)""")
    # Preserve an outstanding save on first upgrade. An older server cannot
    # consume records from this table. Stop it before switching versions.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_review'").fetchone():
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_review'").fetchone():
                db.execute('INSERT OR IGNORE INTO changesets SELECT record,payload,error,NULL,0 FROM pending_review')
                db.execute('DROP TABLE pending_review')
    return db


def queued(command, *, ready=False, owner=None, exists_only=False, record=None, retry=False):
    if not queue_path(command).exists():return None
    with closing(journal(command)) as db:
        if owner:db.execute('BEGIN IMMEDIATE')
        available='AND record NOT IN (SELECT record FROM review_claims WHERE expires>unixepoch()) ' if ready else ''
        if ready and not retry:available+='AND error IS NULL '
        if record:available+='AND record=? '
        if retry and (not record or not owner or not ready):raise ValueError('Retry requires an exact record claim')
        fields='1' if exists_only else 'record,payload,error'
        row=db.execute('SELECT '+fields+' FROM changesets WHERE revision IS NULL '+
                       available+'ORDER BY created,rowid LIMIT 1', (record,) if record else ()).fetchone()
        if owner:
            if row:
                db.execute('INSERT OR REPLACE INTO review_claims VALUES(?,?,unixepoch()+90)',(row[0],owner))
                if retry:db.execute('UPDATE changesets SET error=NULL WHERE record=?',(row[0],))
            db.commit()
    if exists_only:return bool(row)
    return dict(record=row[0],payload=json.loads(row[1]),error=row[2]) if row else None


def replay_arc(r, arc, current, approved):
    """Replay only the exact old path, retaining other edits to the same ring."""
    before,after=([tuple(p) for p in arc[k]] for k in ('before','after'))
    if before[0]!=after[0] or before[-1]!=after[-1]:raise ValueError('공유 접점 변경')
    def replace_path(g,src,dest):
        g=with_anchors(g,[src[0],src[-1]])
        paths=list(matching(g,src))
        if len(paths)!=1:raise ValueError('이미 다른 경계로 수정된 구간입니다.')
        path,sign=paths[0]
        if path!=src:raise ValueError('구간의 꼭짓점이 달라졌습니다.')
        return arcs.replace(g,dest[::sign],{arcs.digest(path)},set())
    original=replace_path(approved,after,before)
    if list(matching(current,after)):
        if not replace_path(current,after,before).symmetric_difference(current).equals(original.symmetric_difference(approved)):
            raise ValueError('공유 구간 영향 범위가 달라졌습니다.')
        return current
    merged=replace_path(current,before,after)
    if (not original.difference(approved).equals(current.difference(merged)) or
            not approved.difference(original).equals(merged.difference(current))):
        raise ValueError('공유 구간 영향 범위가 달라졌습니다.')
    error=precision.issue(r,merged)
    if error:
        window=scoped.projected(r,sh.LineString(before).union(sh.LineString(after))).envelope.buffer(1e-6)
        prior=precision.issue(r,current)
        if (not prior or error['position'] is None or window.covers(sh.Point(error['position'])) or
                (prior!=error and not precision.same_display_boundary_at(r,current,merged,error['position'])) or
                precision.display_issue(sh.clip_by_rect(precision.display(r,merged),*window.bounds))):
            raise ValueError('공유 구간 영향 범위가 달라졌습니다.')
    return merged


def independent_changes(payload):
    # One atomic group per connected component of the reviewed geometry graph.
    if payload.get('connected'):
        yield payload
        return
    groups=[]
    for change in payload['changes']:
        proof=payload['evidence'].get(change['key'],{})
        links={change['hash']}
        links.update(v['geometryKey'] for v in proof.get('counterpartVersions',[]) if v.get('geometryKey'))
        links.update(v['pieceKey'] for v in proof.get('parameters',{}).get('repairs',[]) if v.get('pieceKey'))
        rows=[change]
        for group in groups[:]:
            if not links.isdisjoint(group[0]):
                links.update(group[0])
                rows=group[1]+rows
                groups.remove(group)
        groups.append((links,rows))
    if len(groups)<2:
        yield payload
        return
    for _,rows in groups:
        yield dict(payload,changes=rows,shapes={r['hash']:payload['shapes'][r['hash']] for r in rows},
                   evidence={r['key']:payload['evidence'][r['key']] for r in rows})


def save_locally(command,payload):
    if (queue_path(command).parent/'modern-boundary-freeze.json').exists() and any(
            not row['end'] for row in payload['changes']):
        raise ValueError('현대 형상 전환 중입니다. 역사 기간만 선택해 저장하세요.')
    records=[(scoped.key(part),json.dumps(part,ensure_ascii=False),time.time_ns()) for part in independent_changes(payload)]
    with closing(journal(command)) as db,db:
        db.executemany('INSERT OR IGNORE INTO changesets(record,payload,created) VALUES (?,?,?)',records)
    return [row[0] for row in records]


def local_status(command):
    count,error=0,None
    if queue_path(command).exists():
        with closing(journal(command)) as db:
            count,error=db.execute('SELECT count(*),min(error) FROM changesets WHERE revision IS NULL').fetchone()
    waiting=pending(command)
    return dict(queued=bool(count),queueCount=count,queueError=error,
                pending=waiting,syncError=remote_error if waiting else None)


def apply_queue(command, *, record=None, retry=False):
    owner=os.urandom(16).hex()
    saved=queued(command,ready=True,owner=owner,record=record,retry=retry)
    if not saved:return 'empty'
    record=saved['record']
    stop=threading.Event()
    def renew():
        while not stop.wait(30):
            with closing(journal(command)) as db,db:
                db.execute('UPDATE review_claims SET expires=unixepoch()+90 WHERE record=? AND owner=?',(record,owner))
    threading.Thread(target=renew,daemon=True).start()
    try:
        return apply_saved(command,saved)
    finally:
        stop.set()
        with closing(journal(command)) as db,db:
            db.execute('DELETE FROM review_claims WHERE record=? AND owner=?',(record,owner))


def apply_arc_batch(command, records):
    """Store compatible, individually approved arc records in one data edition.

    Claims and durable refs remain per immutable approval. Only queued,
    unclaimed records with the same arc and base can be combined.
    """
    owner=os.urandom(16).hex()
    with closing(journal(command)) as db,db:
        db.execute('BEGIN IMMEDIATE')
        rows=[]
        for record in records:
            row=db.execute('SELECT record,payload FROM changesets WHERE record=? AND revision IS NULL AND record NOT IN (SELECT record FROM review_claims WHERE expires>unixepoch())',(record,)).fetchone()
            if row:rows.append((row[0],json.loads(row[1])))
        if not rows:return []
        first=rows[0][1]
        if not first.get('arc'):raise ValueError('Batch requires an exact reviewed arc')
        combined=dict(first,changes=[],shapes={},evidence={},connected=True)
        keys=[];bindings=set()
        for record,payload in rows:
            if scoped.key(payload)!=record or any(payload.get(k)!=first.get(k) for k in ('base','arc','reason')):
                raise ValueError('Incompatible arc review batch')
            for change in payload['changes']:
                binding=(change['id'],change['start'],change['end'])
                if binding in bindings:raise ValueError('Overlapping arc review bindings')
                bindings.add(binding)
            for h,shape in payload['shapes'].items():
                if h in combined['shapes'] and combined['shapes'][h]!=shape:raise ValueError('Conflicting arc review shape')
            combined['changes'].extend(payload['changes']);combined['shapes'].update(payload['shapes']);combined['evidence'].update(payload['evidence']);keys.append(record)
        for record in keys:
            db.execute('INSERT OR REPLACE INTO review_claims VALUES(?,?,unixepoch()+90)',(record,owner))
    stop=threading.Event()
    def renew():
        while not stop.wait(30):
            with closing(journal(command)) as db,db:
                db.execute('UPDATE review_claims SET expires=unixepoch()+90 WHERE owner=?',(owner,))
    threading.Thread(target=renew,daemon=True).start()
    try:
        # Records recovered after a storage commit must use their own durable
        # revision rather than being written a second time.
        unsaved=[]
        for record,payload in rows:
            if git(command,'rev-parse','--verify','--quiet','refs/pando/review/records/'+record,optional=True):
                apply_saved(command,dict(record=record,payload=payload))
            else:unsaved.append((record,payload))
        if not unsaved:return [record for record,_ in rows]
        if len(unsaved)!=len(rows):
            keys=[key for key,_ in unsaved]
            combined=dict(first,changes=[c for _,payload in unsaved for c in payload['changes']],
                          shapes={h:g for _,payload in unsaved for h,g in payload['shapes'].items()},
                          evidence={h:g for _,payload in unsaved for h,g in payload['evidence'].items()},connected=True)
        deadline=time.monotonic()+180
        while True:
            proc=subprocess.run(['node','tools/data/save-review.mjs'],cwd=APP,
                                input=json.dumps(dict(combined,reviewRecords=keys)).encode(),env=review_env(command),
                                capture_output=True,creationflags=sources.CREATE)
            if not proc.returncode:break
            err=proc.stderr.decode('utf8','replace')
            if any(msg in err for msg in ('Library preparation is already running','Library storage is already running','cannot lock ref','PANDO_RETRY_HEAD','A library writer overlaps')):
                if time.monotonic()>=deadline:return []
                time.sleep(2)
                continue
            raise ValueError(next((line for line in err.splitlines() if line.startswith(('fatal:','error:','Error:'))),err[:300]))
        result=json.loads(proc.stdout);revision=result['revision']
        if (queue_path(command).parent/'boundary-recipes.sqlite').exists():
            from boundary_migration import update_review,catalog,review_reader
            parent=git(command,'rev-parse',revision+'^')
            if parent!=combined['base']:
                from workbench import review
                with review_reader(review,parent) as reader:
                    bindings={(b.owner,b.start,b.end):b.content for b,_ in catalog(reader,bindings)}
                combined=dict(combined,changes=[dict(t,hash=bindings[t['id'],t['start'],t['end']]) for t in combined['changes']])
            update_review(command,revision,combined)
        with closing(journal(command)) as db,db:
            db.executemany('UPDATE changesets SET revision=?,error=NULL WHERE record=?',((revision,key) for key in keys))
        return keys
    except (ValueError,OSError,sqlite3.Error,subprocess.SubprocessError,KeyError) as error:
        with closing(journal(command)) as db,db:
            db.executemany('UPDATE changesets SET error=? WHERE record=? AND revision IS NULL',((str(error),key) for key in keys))
        return []
    finally:
        stop.set()
        with closing(journal(command)) as db,db:
            db.execute('DELETE FROM review_claims WHERE owner=?',(owner,))


def review_env(command):
    return {**os.environ,'PANDOLAB_LIBRARY_DATA_ROOT':command[2],
            'PANDO_REVIEW_PYTHON':sys.executable,'PANDO_REVIEW_MODULE':str(Path(__file__).resolve())}


def apply_saved(command,saved):
    record=saved['record']
    changed=True
    try:
        # The durable record ref moves atomically with the local work ref.
        revision=git(command,'rev-parse','--verify','--quiet','refs/pando/review/records/'+record,optional=True)
        if not revision:
            payload={**saved['payload'],'reviewRecord':record}
            p=subprocess.run(['node','tools/data/save-review.mjs'],cwd=APP,input=json.dumps(payload).encode(),
                             env=review_env(command),
                             capture_output=True,creationflags=sources.CREATE)
            if p.returncode:
                err=p.stderr.decode('utf8','replace')
                if any(msg in err for msg in ('Library preparation is already running','Library storage is already running','cannot lock ref','PANDO_RETRY_HEAD','A library writer overlaps')):
                    return 'waiting'
                raise ValueError(next((line for line in err.splitlines() if line.startswith(('fatal:','error:','Error:'))),err[:300]))
            result=json.loads(p.stdout)
            revision=result['revision']
            changed=result.get('files')!=[]
        if changed and (queue_path(command).parent/'boundary-recipes.sqlite').exists():
            from boundary_migration import update_review,catalog,review_reader
            payload=saved['payload']
            if payload.get('arc'):
                parent=git(command,'rev-parse',revision+'^')
                if parent!=payload['base']:
                    # The graph compares with the commit's true preimage after
                    # replay. Keep the original approval in the immutable journal.
                    from workbench import review
                    with review_reader(review,parent) as reader:
                        before={(b.owner,b.start,b.end):b.content for b,_ in catalog(reader)}
                    payload=dict(payload,changes=[dict(t,hash=before[t['id'],t['start'],t['end']])
                                                  for t in payload['changes']])
            update_review(command,revision,payload)
    except (ValueError,OSError,sqlite3.Error,subprocess.SubprocessError,KeyError) as err:
        with closing(journal(command)) as db,db:
            db.execute('UPDATE changesets SET error=? WHERE record=? AND revision IS NULL',(str(err),record))
        return 'conflict'
    with closing(journal(command)) as db,db:
        db.execute('UPDATE changesets SET revision=?,error=NULL WHERE record=?',(revision,record))
    return 'applied'


def run_remote(command):
    global remote_error
    try:
        while pending(command):
            try:
                sync(command,pending(command));remote_error=None
            except (ValueError,OSError,sqlite3.Error,subprocess.SubprocessError) as err:
                remote_error=str(err);time.sleep(15)
    finally:remote_worker.release()
    # A save can land between the final pending check and releasing the worker.
    kick_remote(command)


def kick_remote(command):
    if pending(command) and remote_worker.acquire(blocking=False):
        threading.Thread(target=run_remote,args=(command,),daemon=True).start()


def run_local(command,retry=False):
    try:
        if retry:
            result=apply_queue(command,record=retry,retry=True)
            if result=='applied':kick_remote(command)
        while True:
            result=apply_queue(command)
            if result=='empty':break
            if result=='waiting':time.sleep(2)
            elif result=='applied':kick_remote(command)
    finally:
        local_worker.release()
    if queued(command,ready=True,exists_only=True):kick(command,local_only=True)


def kick(command,retry=False,*,local_only=False):
    if retry and queue_path(command).exists() and local_worker.acquire(blocking=False):
        threading.Thread(target=run_local,args=(command,retry),daemon=True).start()
    for _ in range(2):
        if not queued(command,ready=True,exists_only=True) or not local_worker.acquire(blocking=False):break
        threading.Thread(target=run_local,args=(command,),daemon=True).start()
    if not local_only:kick_remote(command)


def publish(r,rev,draft,reason,evidence):
    if draft.get('precision',{}).get('issues'):
        raise ValueError('Float32 오류 위치를 확인하고 수정한 뒤 다시 미리보기를 실행하세요.')
    payload=dict(base=rev,changes=draft['selected'],shapes=draft['shapes'],reason=reason,evidence=evidence)
    if draft.get('whole') or draft.get('segments') or 'arc' in draft:payload['connected']=True
    if 'arc' in draft:payload['arc']=draft['arc']
    record=save_locally(r.git,payload)
    kick(r.git,local_only=True)
    return dict(localSaved=True,queued=True,record=record[0],records=record,pending=False)


def preview_key(q,rev):
    return scoped.key([rev,{k:v for k,v in q.items()
                           if k not in ('stamp','approval','evidence','reason','export','display','compareConflict')}])


def handle(r,path,q,rows,rev,current):
    import face_editing
    if 'faceGeneration' in q and q.get('rev')!=f'{rev}:{rev}':
        raise ValueError('영토 조각 판본을 다시 불러오세요.')
    face_result=face_editing.handle(r,path,q,rev,current)
    if face_result is not None:
        return face_result
    key=preview_key(q,rev) if path in ('/preview','/save') else None
    entry=getattr(r,'last_edit_preview',None)
    cached=entry if path=='/save' and entry and entry['key']==key and entry['stamp']==q.get('stamp') else None
    if path in ('/preview','/save') and 'repairs' in q:
        if cached:
            draft,stamp=cached['draft'],cached['stamp']
        else:
            draft=batch_repair_plan(r,rows,q,rev)
            draft['precisionScope']=sh.union_all([sh.geometry.shape(op['geometry']) for op in draft['repairs']])
            draft=prepare_precision(r,rows,draft)
            stamp=scoped.key([draft['targets'],draft['repairs'],draft['shapes']])
        if path=='/preview':
            r.last_edit_preview=dict(key=key,draft=draft,stamp=stamp)
            return dict(targets=draft['targets'],similar=[],stamp=stamp,line=[],anchors=[],pins=[],segments=[],precision=draft['precision'],
                groups=[dict(keys=[t['key'] for t in draft['targets']],required=True)],
                repairAreas=[dict(kind=op['kind'],polygons=sh.geometry.mapping(scoped.projected(r,sh.geometry.shape(op['geometry'])))['coordinates']) for op in draft['repairs']],
                **(dict(request=q,shapes=draft['shapes']) if q.get('export') else {}),
                **(dict(display=[dict(hash=h,polygons=sh.geometry.mapping(scoped.projected(r,sh.geometry.shape(g)))['coordinates'],type=g['type']) for h,g in draft['shapes'].items()]) if q.get('display') else {}))
        if q.get('stamp')!=stamp or not q.get('reason','').strip():raise ValueError('변경 범위와 근거를 다시 확인하세요.')
        proof=approval(r,rev,rows,draft,[],stamp,q['approval']) if q.get('approval') else q.get('evidence',{})
        result=publish(r,rev,draft,q['reason'],proof)
        r.last_edit_preview=None
        return result
    row=next(o for o in rows if o['id']==q['id'])
    binding=compare.active(row['geo'],q['date'])
    if not binding or binding[2]!=q['hash'] or not compare.active(row['life'],q['date']):
        raise ValueError('해당 날짜의 형상이 달라졌습니다.')
    g=r.original(q['hash'])
    edit_rows=period_rows(rows,q)
    if path=='/vertices':return scope(r,g,edit_rows,q,rows) if q.get('scope') else vertices(r,g,q['position'])
    if cached:
        draft,new,stamp=cached['draft'],cached['new'],cached['stamp']
    elif (q.get('modern') or {}).get('whole'):
        modern,reference=modern_outline(r,rows,g,q)
        if reference!=q['modern']:raise ValueError('현대 형상이 변경됐습니다.')
        old=list(g.exterior.coords);new=list(modern.exterior.coords)
        draft=connected_outline_plan(r,edit_rows,q,g,modern)
    else:
        old,new=projected_edit(r,g,q,rows)
        draft=plan(r,edit_rows,old,new,q.get('selected'))
    if not cached:
        if not any(t['id']==q['id'] and t['hash']==q['hash'] and t['start']==binding[0] for t in draft['selected']):
            raise ValueError('편집을 시작한 구간은 선택해야 합니다.')
        final=draft.get('line',new)
        if q.get('modern') and not sh.LineString(final).equals(sh.LineString(new)):
            raise ValueError('고정 접점 때문에 현대선과 완전히 일치하지 않습니다. 변경 확인에서 접점을 먼저 확인하세요.')
        new=final
        if not draft.get('whole') and not draft.get('segments') and old[0]==new[0] and old[-1]==new[-1]:
            draft['arc']=dict(before=old,after=new)
        draft['precisionScope']=sh.LineString(old).union(sh.LineString(new))
        draft=prepare_precision(r,rows,draft)
        stamp=scoped.key([draft['targets'],draft['selected'],old,new,draft['shapes'],q.get('modern')])
    if path=='/preview':
        r.last_edit_preview=dict(key=key,draft=draft,stamp=stamp,new=new)
        return dict(targets=draft['targets'],similar=draft['similar'],stamp=stamp,line=screen(r,new),groups=target_groups(draft,q['id'],binding),precision=draft['precision'],
                    pins=screen(r,draft["anchors"]) if draft.get("anchors") else [],anchors=draft.get("anchors",[]),segments=draft.get("segments",[]),
                    **(dict(request=q,shapes=draft['shapes']) if q.get('export') else {}),
                    **(dict(display=[dict(hash=h,polygons=sh.geometry.mapping(
                        scoped.projected(r,sh.geometry.shape(g)))['coordinates'],
                        type=g['type']) for h,g in draft['shapes'].items()]) if q.get('display') else {}))
    if q.get('stamp')!=stamp or not q.get('reason','').strip():
        raise ValueError('변경 범위와 근거를 다시 확인하세요.')
    if q.get('approval'):
        proof=approval(r,rev,rows,draft,new,stamp,q['approval'],q.get('modern'))
    else:
        proof=q.get('evidence',{})
    result=publish(r,rev,draft,q['reason'],proof)
    r.last_edit_preview=None
    return result
