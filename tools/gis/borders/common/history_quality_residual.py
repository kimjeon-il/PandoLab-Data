"""Batch review of unique historical paths. Coordinates never leave the GIS process."""
from collections import defaultdict, Counter
from functools import lru_cache
import gzip
import os
import json
import re
from pathlib import Path
import numpy as np
import shapely as sh
from pyproj import Transformer
from history_arcs import rings, digest, canonical, edges
from history_quality import bindings, defects, historical_curve, aligned_paths, summarize_inventory


def edge(a,b):
    return (a,b) if a<=b else (b,a)


def path_edges(seq):
    return {edge(a,b) for a,b in zip(seq,seq[1:]) if a!=b}


def rounded(e):
    return tuple(tuple(round(v,6) for v in p) for p in e)


def segments(mask):
    idx=np.flatnonzero(mask)
    return [] if not len(idx) else np.split(idx,np.flatnonzero(np.diff(idx)>1)+1)


def current_rows(reader, compare, rev, all_shapes=False):
    cat,reader.assets=reader.base_catalog(rev)
    reader.packs={}
    rows=cat['rows']
    uses=defaultdict(list)
    for r in rows:
        for f,t,h in r['geo']:
            uses[h].append((r['id'],f,t))
    current={}
    with reader.Reader(rev) as reader.db:
        for r in rows:
            b=compare.active(r['geo'],'2026-01-01')
            if b and compare.active(r['life'],'2026-01-01'):
                current[r['id']]=reader.original(b[2])
        geos={h:reader.original(h) for h in uses} if all_shapes else {}
    return rows,uses,current,geos


def split_chains(eligible, memberships, neighbors):
    adjacency=defaultdict(list)
    for a,b in eligible:
        adjacency[a].append(b)
        adjacency[b].append(a)
    visited=set()
    def stop(v):
        links=adjacency[v]
        return len(links)!=2 or len(neighbors[v])!=2 or memberships[edge(v,links[0])]!=memberships[edge(v,links[1])]
    def walk(a,b):
        seq=[a,b]
        visited.add(edge(a,b))
        while not stop(b):
            nxt=next(v for v in adjacency[b] if v!=a)
            if edge(b,nxt) in visited:break
            visited.add(edge(b,nxt))
            seq.append(nxt)
            a,b=b,nxt
        return seq
    for a in adjacency:
        if not stop(a):continue
        for b in adjacency[a]:
            if edge(a,b) not in visited:
                yield walk(a,b)
    # Closed candidate rings have no verified endpoint; retain their topology.
    for a,b in eligible-visited:
        if edge(a,b) not in visited:
            yield walk(a,b)


def rebuild(g, replacements):
    directed={}
    for old,new in replacements:
        for a,b in [(old,new),(old[::-1],new[::-1])]:
            key=(a[0],a[1])
            if key in directed and directed[key]!=(a,b):
                raise ValueError('Conflicting directed replacements')
            directed[key]=(a,b)
    hits=0
    def ring_edit(ring):
        nonlocal hits
        points=list(ring.coords)[:-1]
        n=len(points)
        if not n:return points
        starts=[i for i in range(n) if (points[i],points[(i+1)%n]) in directed]
        if not starts:return points+[points[0]]
        start=starts[0]
        points=points[start:]+points[:start]+[points[start]]
        out=[]
        i=0
        while i<n:
            replacement=directed.get((points[i],points[i+1]))
            if replacement:
                old,new=replacement
                if points[i:i+len(old)]==old:
                    out.extend(new[:-1])
                    i+=len(old)-1
                    hits+=1
                    continue
            out.append(points[i]);i+=1
        return out+[out[0]]
    parts=[]
    for poly in sh.get_parts(g):
        parts.append(sh.Polygon(ring_edit(poly.exterior),[ring_edit(r) for r in poly.interiors]))
    result=parts[0] if g.geom_type=='Polygon' else sh.MultiPolygon(parts)
    if hits!=len(replacements) or not result.is_valid:
        raise ValueError('Incomplete path replacement or invalid ring: '+sh.is_valid_reason(result))
    return result


def add_independent_components(g,components):
    """Add sourced independent islands without merging or changing rings."""
    if not components:return g
    parts=list(sh.get_parts(g))
    for component in components:
        if component.geom_type!='Polygon' or not component.is_valid or component.is_empty:
            raise ValueError('Invalid reference island')
        if any(p.intersects(component) for p in parts):
            raise ValueError('Reference island still intersects an existing component')
        parts.append(component)
    result=parts[0] if len(parts)==1 else sh.MultiPolygon(parts)
    if not result.is_valid:raise ValueError(sh.is_valid_reason(result))
    return result


def local_clip(g, rectangle):
    try:
        local=sh.clip_by_rect(g,*rectangle.bounds)
        if local.is_valid:return local
    except sh.errors.GEOSException:
        pass
    try:return g.intersection(rectangle)
    except sh.errors.GEOSException:return sh.make_valid(g).intersection(rectangle)


def shared_parent_gap(child_before,parent_before,child_after,parent_after,rectangle):
    """Only a previously shared exterior edge can become a parent/child gap.

    A child may cover only part of a parent. A changing remainder of the
    parent's territory is not evidence of a missing territorial assignment.
    Do not count the artificial edges introduced by clipping to a local tile.
    """
    shared=child_before.boundary.intersection(parent_before.boundary).difference(rectangle.boundary)
    if shared.length<=1e-8:return sh.Polygon()
    previous=parent_before.difference(child_before)
    extra=parent_after.difference(child_after).difference(previous)
    return sh.union_all([part for part in sh.get_parts(extra)
                         if part.area>1e-11 and part.intersection(shared).length>1e-8])

def strip(old,new):
    if old==new:return sh.Polygon()
    if old[0]!=new[0] or old[-1]!=new[-1]:raise ValueError('Unfixed endpoint')
    raw=sh.Polygon(old+new[-2::-1])
    if not raw.is_valid:raw=sh.make_valid(raw)
    def polys(g):
        if g.geom_type=='Polygon':yield g
        elif hasattr(g,'geoms'):
            for p in g.geoms:yield from polys(p)
    return sh.union_all(list(polys(raw)))


def tight_spike(seq, project):
    """A narrow backtracking display artefact that collapses to a straight chord."""
    if len(seq)<3 or seq[0]==seq[-1]:return None
    xy=project(np.asarray(seq))
    line=sh.LineString(xy)
    chord=sh.LineString([xy[0],xy[-1]])
    if chord.length<.025 or line.length<1.15*chord.length or line.hausdorff_distance(chord)>.115:
        return None
    delta=np.diff(xy,axis=0)
    a,b=delta[:-1],delta[1:]
    turns=np.degrees(np.abs(np.arctan2(a[:,0]*b[:,1]-a[:,1]*b[:,0],np.sum(a*b,axis=1))))
    return [seq[0],seq[-1]] if turns.max(initial=0)>=160 else None


def approximate_paths(old,current,project):
    """Earlier modern coordinates anchored to unique nearby current vertices."""
    refs=list(rings(sh.orient_polygons(current)))
    positions=[(k,j) for k,seq in enumerate(refs) for j in range(len(seq)-1)]
    if not positions:return
    points=np.asarray([refs[k][j] for k,j in positions])
    projected=project(points)
    tree=sh.STRtree(sh.points(projected))
    for ring in rings(sh.orient_polygons(old)):
        old_screen=project(np.asarray(ring[:-1]))
        matches=tree.query_nearest(sh.points(old_screen),max_distance=.012,all_matches=True)
        by_index=defaultdict(list)
        for i,j in zip(*matches):by_index[int(i)].append(int(j))
        anchors=[(i,positions[js[0]]) for i,js in sorted(by_index.items()) if len(js)==1]
        for (i,(k,j)),(end,(other,last)) in zip(anchors,anchors[1:]):
            if k!=other or last==j:continue
            ref=refs[k][:-1];n=len(ref);count=(last-j)%n
            old_path=ring[i:end+1]
            if len(old_path)>1000 or min(count,n-count)>1000:continue
            new_path=([ref[t%n] for t in range(j,j+count+1)] if count<=n-count
                      else [ref[t%n] for t in range(j,j-(n-count)-1,-1)])
            if old_path[0]==new_path[0] and old_path[-1]==new_path[-1]:continue
            if old_path[0]!=new_path[0]:new_path=[old_path[0]]+new_path
            if old_path[-1]!=new_path[-1]:new_path=new_path+[old_path[-1]]
            a=sh.LineString(project(np.asarray(old_path)));b=sh.LineString(project(np.asarray(new_path)))
            if not b.is_simple or a.length==0 or not .8<=b.length/a.length<=1.25:continue
            if a.hausdorff_distance(b)<=.22:yield old_path,new_path


def reference_index(modern, project):
    parts=[]
    for g in modern.values():
        for ring in rings(g):
            points=project(np.asarray(ring))
            for i in range(0,len(points)-1,64):
                parts.append(sh.LineString(points[i:i+65]))
    return sh.STRtree(parts)


def reference_equivalent(seq, project, tree):
    xy=project(np.asarray(seq))
    line=sh.LineString(xy)
    if line.is_empty or line.length==0:return False
    # Cheap negative test first. Most genuine historical paths are nowhere
    # near a current boundary, so avoid constructing a union or buffer.
    probes=sh.line_interpolate_point(line,[0,.25,.5,.75,1],normalized=True)
    nearest=tree.query_nearest(probes,max_distance=.012,all_matches=False)
    if len(nearest[0])!=len(probes):return False
    count=max(2,int(np.ceil(line.length/.08)))
    points=sh.line_interpolate_point(line,np.linspace(0,1,count+1),normalized=True)
    nearest=tree.query_nearest(points,max_distance=.012,all_matches=False)
    if len(nearest[0])!=len(points):return False
    matches=tree.query(line,predicate='dwithin',distance=.012)
    if not len(matches):return False
    reference=sh.union_all(tree.geometries[matches])
    return line.difference(reference.buffer(.012)).length<=max(1e-8,line.length*1e-6)

def run_residual(reader, compare, revision, audit_path, old_revision=None, draft_input=None):
    from history_quality import write_inventory
    saved=json.loads(audit_path.read_text(encoding='utf8'))
    old_revision=old_revision or saved['comparisonRevision']
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    inv=Transformer.from_crs(8857,4326,always_xy=True)
    unproject=lambda a:np.column_stack(inv.transform(*(a*reader.U).T))
    fast=os.environ.get('PANDO_RESIDUAL_FAST','1')=='1'
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows)
    inherited={}
    prior=None
    previously_changed=set()
    corner_protected=set()
    if draft_input:
        with gzip.open(draft_input,'rt',encoding='utf8') as fp:
            data=json.load(fp)
        period_hash={p:h for h,periods in hist.items() for p in periods}
        for feature in data['features']:
            p=feature['properties'];h=period_hash[p['entity'],p['validFrom'],p['validTo']]
            g=sh.from_geojson(json.dumps(feature['geometry']))
            if h in inherited and not inherited[h].equals_exact(g,0):raise ValueError('Conflicting draft')
            inherited[h]=g
        del data
        # The first batch used exact coordinate protection. Recheck a near-
        # coincident 022 display path and a single straight corner before
        # accepting any further curve. Roll back every consumer together.
        ref_tree=reference_index(modern,project)
        reversals=defaultdict(list)
        for h,new in inherited.items():
            for modified,source in aligned_paths(new,geos[h],project):
                source_line=sh.LineString(project(np.asarray(source)))
                control=np.asarray(source_line.simplify(.012,preserve_topology=True).coords)
                corner=False
                if len(control)==3:
                    v=np.diff(control,axis=0)
                    angle=float(np.degrees(np.abs(np.arctan2(v[0,0]*v[1,1]-v[0,1]*v[1,0],np.dot(v[0],v[1])))))
                    corner=65<angle<150 and np.linalg.norm(v,axis=1).min()>=.3
                if corner or (reference_equivalent(source,project,ref_tree) and not reference_equivalent(modified,project,ref_tree)):
                    k=digest(modified)
                    if tuple(modified)!=canonical(modified):modified,source=modified[::-1],source[::-1]
                    reversals[k].append((h,modified,source))
        wanted={k:path_edges(items[0][1]) for k,items in reversals.items()}
        index=defaultdict(set)
        for k,ee in wanted.items():
            for e in ee:index[e].add(k)
        groups=defaultdict(set);blocked=set()
        if index:
            for h,g in inherited.items():
                seen=defaultdict(set)
                for a,b in edges(g):
                    e=edge(a,b)
                    for k in index.get(e,()):seen[k].add(e)
                for k,subset in seen.items():
                    if subset!=wanted[k]:blocked.add(k)
                    else:groups[k].add(h)
        while True:
            revert=defaultdict(list)
            for k,items in reversals.items():
                if k in blocked:continue
                a,b=items[0][1:]
                for h in groups[k]:revert[h].append((k,a,b))
            rollback={};failed=set()
            for h,items in revert.items():
                try:rollback[h]=rebuild(inherited[h],[(a,b) for k,a,b in items])
                except ValueError:failed.update(k for k,a,b in items)
            if not failed:
                inherited.update(rollback)
                for k,items in reversals.items():
                    if k not in blocked:corner_protected.update(path_edges(items[0][2]))
                break
            blocked.update(failed)
        for h,g in inherited.items():
            previously_changed.update({edge(a,b) for a,b in edges(g)}-{edge(a,b) for a,b in edges(geos[h])})
        geos.update(inherited)
        print('protected reference/corner paths reviewed',len(reversals),flush=True)
        prior_path=Path(audit_path).with_name('residual-ledger.json.gz')
        with gzip.open(prior_path,'rt',encoding='utf8') as fp:prior=json.load(fp)
        print('reuse checked drafts',len(inherited),flush=True)
    modern_exact={edge(a,b) for g in modern.values() for a,b in edges(g)}
    modern_round={rounded(e) for e in modern_exact}
    _,_,legacy,_=current_rows(reader,compare,old_revision)
    legacy_exact={edge(a,b) for g in legacy.values() for a,b in edges(g)}-modern_exact
    for g in geos.values():sh.prepare(g)
    print('decoded',len(geos),'historic',len(hist),'modern edges',len(modern_exact),flush=True)
    records={}
    paths={}
    flags=defaultdict(set)
    queue_only=os.environ.get('PANDO_RESIDUAL_ONLY_QUEUED')=='1'
    queued={(item['kind'],item.get('arc')) for value in saved['results'].values() for item in value['issues']} if queue_only else None
    def register(h,item,seq):
        key=(item['kind'],item['arc'])
        if queued is not None and key not in queued:return
        if key not in records:
            records[key]=dict(item=item,hashes=set(),edges=path_edges(seq))
            paths[key]=list(seq)
        records[key]['hashes'].add(h)
        for e in records[key]['edges']:flags[e].add(item['kind'])
    cached_queue=None
    if queue_only:
        try:
            with gzip.open(Path(audit_path).with_name('residual-ledger.json.gz'),'rt',encoding='utf8') as fp:queue_ledger=json.load(fp)
            if queue_ledger.get('queueRevision')==revision:
                cached_queue=queue_ledger.get('candidatePaths')
                previously_changed.update(e for seq in queue_ledger.get('approvedPathSequences',[]) for e in path_edges(list(map(tuple,seq))))
        except (OSError,ValueError):pass
        if cached_queue is not None and {(x['kind'],x['arc']) for x in cached_queue}!=queued:cached_queue=None
    if cached_queue is not None:
        for item in cached_queue:
            seq=list(map(tuple,item['path']))
            for h in item['hashes']:
                if h in hist:register(h,item,seq)
        print('reused exact queued coordinate runs',len(cached_queue),flush=True)
    else:
        for h in hist:
            g=geos[h]
            for item,seq in defects(g,project,modern_exact,with_paths=True):
                register(h,item,seq)
            for ring in rings(g):
                mask=[edge(a,b) in legacy_exact for a,b in zip(ring,ring[1:])]
                for run in segments(mask):
                    seq=ring[run[0]:run[-1]+2]
                    register(h,dict(kind='legacy-modern',arc=digest(seq),bounds=list(sh.LineString(seq).bounds),segments=len(run)),seq)
    print('candidate paths',len(records),'edges',len(flags),flush=True)
    # Extend legacy candidates only along earlier modern paths with exact
    # anchors in the verified current edition; no nearest-node snapping.
    legacy_edges={e for e,kinds in flags.items() if 'legacy-modern' in kinds}
    aligned={}
    conflicts=set()
    for owner in legacy.keys()&modern.keys():
        if not any(edge(a,b) in legacy_edges for a,b in edges(legacy[owner])):continue
        from itertools import chain
        source=aligned_paths(legacy[owner],modern[owner],project) if fast else chain(aligned_paths(legacy[owner],modern[owner],project),approximate_paths(legacy[owner],modern[owner],project))
        for a,b in source:
            if not path_edges(a)&legacy_edges:continue
            k=digest(a)
            if tuple(a)!=canonical(a):a,b=a[::-1],b[::-1]
            if k in aligned and aligned[k]!=(a,b):conflicts.add(k)
            aligned[k]=(a,b)
    for k in conflicts:aligned.pop(k,None)
    for a,b in aligned.values():
        for e in path_edges(a):flags.setdefault(e,set())
    vertices={p for e in flags for p in e}
    memberships=defaultdict(set)
    neighbors=defaultdict(set)
    duplicate=set()
    for h,g in geos.items():
        seen=set()
        for ring in rings(g):
            for a,b in zip(ring,ring[1:]):
                if a==b:continue
                if a in vertices:neighbors[a].add(b)
                if b in vertices:neighbors[b].add(a)
                e=edge(a,b)
                if e in flags:
                    if e in seen:duplicate.add(e)
                    seen.add(e)
                    memberships[e].add(h)
    keys=list(flags)
    xy=project(np.asarray(keys).reshape(-1,2)).reshape(-1,2,2)
    length=dict(zip(keys,np.linalg.norm(xy[:,1]-xy[:,0],axis=1)))
    protected={}
    for e in flags:
        if e in modern_exact:protected[e]='022-exact'
        elif rounded(e) in modern_round:protected[e]='022-display-equivalent'
        elif any(h not in hist or len(hist[h])!=len(uses[h]) for h in memberships[e]):protected[e]='active-shared'
        elif e in previously_changed:protected[e]='previously-corrected'
        elif e in corner_protected:protected[e]='fixed-source-corner'
        elif e in duplicate:protected[e]='repeated-edge'
    byid={r['id']:r for r in rows}
    @lru_cache(maxsize=8192)
    def relations(h,k):
        result=[]
        for a,f,t in uses[h]:
            for b,u,v in uses[k]:
                start,end=max(f,u),min(t or '9999-12-31',v or '9999-12-31')
                if a==b or start>end:continue
                a_child=any(p==b and x<=end and (y or '9999-12-31')>=start for x,y,p,*_ in byid[a]['parents'])
                b_child=any(p==a and x<=end and (y or '9999-12-31')>=start for x,y,p,*_ in byid[b]['parents'])
                result.append((a_child,b_child))
        return tuple(set(result))
    shape_keys=list(geos)
    # Component boxes avoid a global query for remote island polygons.
    part_keys=[];boxes=[]
    for h,g in geos.items():
        for part in sh.get_parts(g):
            boxes.append(sh.box(*part.bounds));part_keys.append(h)
    tree=sh.STRtree(boxes)
    accepted={}
    changed_edges={}
    rejected=Counter()
    retry_paths=[]
    occupied=set()
    def approve(old,new,kind):
        old_edges=path_edges(old)
        def defer(reason,peer=None,detail=None):
            rejected[reason]+=1
            retry_paths.append(dict(old=old,new=new,kind=kind,reason=reason,consumers=sorted(set().union(*(memberships[e] for e in old_edges))),peer=peer,detail=detail))
            return False
        if not old_edges or old[0]==old[-1] or old_edges&occupied:
            rejected['conflicting-path']+=1;return False
        if any(e in protected for e in old_edges):
            rejected['protected-edge']+=1;return False
        group=memberships[next(iter(old_edges))]
        if not group or any(memberships[e]!=group for e in old_edges):
            rejected['partial-consumer']+=1;return False
        if any(len(neighbors[v])!=2 for v in old[1:-1]):
            rejected['junction']+=1;return False
        try:
            delta=strip(old,new)
            if not delta.is_empty:
                # Reconstruct the actual local owner portions by toggling only the
                # area between the two paths. Reject an unpaired boundary.
                local=sh.box(*delta.bounds).buffer(.0001)
                nearby={part_keys[j] for j in tree.query(local)}
                old_local={h:local_clip(geos[h],local) for h in group}
                new_local={h:old_local[h].symmetric_difference(delta) for h in group}
                for h in group:
                    for peer in nearby:
                        if peer==h:continue
                        rel=relations(h,peer)
                        if not rel:continue
                        before=old_local.get(peer)
                        if before is None:
                            if not geos[peer].intersects(delta):continue
                            before=local_clip(geos[peer],local)
                        after=new_local.get(peer,before)
                        a,b=old_local[h],new_local[h]
                        for h_child,p_child in rel:
                            if h_child:
                                if b.difference(after).area>a.difference(before).area+1e-12:
                                    return defer('parent-containment',peer)
                                if not shared_parent_gap(a,before,b,after,local.envelope).is_empty:
                                    return defer('parent-child-shared-gap',peer)
                            elif p_child:
                                if after.difference(b).area>before.difference(a).area+1e-12:
                                    return defer('child-containment',peer)
                                if not shared_parent_gap(before,a,after,b,local.envelope).is_empty:
                                    return defer('parent-child-shared-gap',peer)
                            elif (b.intersection(after).area>a.intersection(before).area+1e-12
                                  or a.union(before).symmetric_difference(b.union(after)).area>1e-12):
                                # For an unrelated peer, only test shared area
                                # where the peer actually intersects the strip.
                                if peer in group or before.intersects(delta):
                                    return defer('coeval-peer',peer)
            key=digest(old)
            accepted[key]=(list(old),list(new),set(group),kind)
            for e in old_edges:changed_edges[e]=key
            occupied.update(old_edges)
            return True
        except (ValueError,sh.errors.GEOSException) as exc:
            return defer('local-topology',detail=str(exc))
    # Prioritize exact source replacement over curve generation.
    for a,b in aligned.values():approve(a,b,'022-reuse')
    print('reference proposals',len(aligned),'accepted',len(accepted),flush=True)
    eligible={e for e,kinds in flags.items() if 'angular-or-dense' in kinds and e not in protected and e not in occupied and
              'legacy-modern' not in kinds and length[e]<1 and memberships[e]}
    ref_tree=reference_index(modern,project)
    curves=0
    for n,seq in enumerate(split_chains(eligible,memberships,neighbors)):
        if n%500==0:print('curve chain',n,'accepted',len(accepted),flush=True)
        if len(seq)<3 or seq[0]==seq[-1]:continue
        if reference_equivalent(seq,project,ref_tree):
            for e in path_edges(seq):protected[e]='022-equivalent-display'
            continue
        # No re-generalization of already smooth runs. The existing profile
        # requires a measurable reduction of peak turn within .22 CSS px.
        new=tight_spike(seq,project)
        if new is None and len(seq)>=5:
            control=np.asarray(sh.LineString(project(np.asarray(seq))).simplify(.012,preserve_topology=True).coords)
            corner=False
            if len(control)==3:
                v=np.diff(control,axis=0)
                angle=float(np.degrees(np.abs(np.arctan2(v[0,0]*v[1,1]-v[0,1]*v[1,0],np.dot(v[0],v[1])))))
                corner=65<angle<150 and np.linalg.norm(v,axis=1).min()>=.3
            if corner:
                for e in path_edges(seq):protected[e]='fixed-source-corner'
                continue
            new=historical_curve(seq,project,unproject)
        if new is not None:
            curves+=1
            approve(seq,new,'historical-curve')
    print('draft paths',len(accepted),'curve fits',curves,'rejected',dict(rejected),flush=True)
    capture=os.environ.get('PANDO_CAPTURE_PREASSEMBLY')
    if capture:
        with gzip.open(capture,'wt',encoding='utf8',compresslevel=3) as fp:
            json.dump(dict(revision=revision,paths=[dict(old=a,new=b,consumers=sorted(group),kind=kind) for a,b,group,kind in accepted.values()],retryPaths=retry_paths),fp,separators=(',',':'))
        return
    # Rebuild each geometry only once. If a batch is invalid, drop all paths
    # touching it, including their other dated consumers, then retry.
    rebuilt_cache={}
    while True:
        per_shape=defaultdict(list)
        for k,(a,b,group,kind) in accepted.items():
            for h in group:per_shape[h].append((k,a,b))
        repaired={};bad=set();ring_errors={}
        for h,items in per_shape.items():
            signature=tuple(k for k,a,b in items)
            if h in rebuilt_cache and rebuilt_cache[h][0]==signature:
                repaired[h]=rebuilt_cache[h][1]
                continue
            try:
                repaired[h]=rebuild(geos[h],[(a,b) for k,a,b in items])
                rebuilt_cache[h]=(signature,repaired[h])
            except ValueError as exc:
                ring_errors[h]=str(exc)
                numbers=re.search(r'\[(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\]',str(exc))
                if numbers:
                    point=sh.Point(float(numbers.group(1)),float(numbers.group(2)))
                    distances=[(sh.LineString(b).distance(point),k) for k,a,b in items]
                    minimum=min(d for d,k in distances)
                    bad.update(k for d,k in distances if d<=minimum+1e-7)
                else:bad.update(k for k,a,b in items)
        if not bad:break
        for k in bad:
            a,b,group,kind=accepted.pop(k)
            retry_paths.append(dict(old=a,new=b,kind=kind,reason='batch-ring',consumers=sorted(group),detail={h:ring_errors[h] for h in group if h in ring_errors}))
        rejected['batch-ring']+=len(bad)
        print('ring retry: excluded',len(bad),'remaining',len(accepted),flush=True)
    preliminary=Path(audit_path).with_name('residual-preliminary.json.gz')
    with gzip.open(preliminary,'wt',encoding='utf8',compresslevel=3) as fp:
        json.dump(dict(revision=revision,retryPaths=retry_paths,paths=[dict(old=a,new=b,consumers=sorted(group),kind=kind) for a,b,group,kind in accepted.values()]),fp,separators=(',',':'))
    # Independent post-assembly checks: every changed strip must have the
    # intended exact replacement sequence on every consumer.
    bad=set()
    for h,g in repaired.items():
        e={edge(a,b) for a,b in edges(g)}
        for k,a,b in per_shape[h]:
            if not path_edges(b)<=e:bad.add(k)
    if bad:raise RuntimeError('Stored candidate ring lost replacement edge')
    applied_edges={e for k,(a,b,group,kind) in accepted.items() for e in path_edges(a)}
    # Final local comparison against actual assembled geometries. Validate
    # cross-object overlap and containment per coeval binding, not area totals.
    bad=set()
    for k,(a,b,group,kind) in accepted.items():
        delta=strip(a,b)
        if delta.is_empty:continue
        local=sh.box(*delta.bounds).buffer(.0001)
        nearby={part_keys[j] for j in tree.query(local)}
        for h in group:
            old_g=local_clip(geos[h],local);new_g=local_clip(repaired[h],local)
            for peer in nearby:
                if peer==h:continue
                rel=relations(h,peer)
                if not rel:continue
                other=geos[peer]
                nxt=repaired.get(peer,other)
                if peer not in repaired and not other.intersects(delta):continue
                old_p=local_clip(other,local);new_p=local_clip(nxt,local)
                for hc,pc in rel:
                    if hc:
                        fail=new_g.difference(new_p).area>old_g.difference(old_p).area+1e-12 or not shared_parent_gap(old_g,old_p,new_g,new_p,local.envelope).is_empty
                    elif pc:
                        fail=new_p.difference(new_g).area>old_p.difference(old_g).area+1e-12 or not shared_parent_gap(old_p,old_g,new_p,new_g,local.envelope).is_empty
                    else:
                        fail=new_g.intersection(new_p).area>old_g.intersection(old_p).area+1e-12
                        if peer in group:fail|=old_g.union(old_p).symmetric_difference(new_g.union(new_p)).area>1e-12
                    if fail:bad.add(k)
    if bad:
        for k in bad:
            a,b,group,kind=accepted.pop(k)
            retry_paths.append(dict(old=a,new=b,kind=kind,reason='assembled-topology',consumers=sorted(group)))
        rejected['assembled-topology']+=len(bad)
        per_shape=defaultdict(list)
        for k,(a,b,group,kind) in accepted.items():
            for h in group:per_shape[h].append((k,a,b))
        repaired={h:rebuild(geos[h],[(a,b) for k,a,b in items]) for h,items in per_shape.items()}
        applied_edges={e for k,(a,b,group,kind) in accepted.items() for e in path_edges(a)}
    print('accepted',len(accepted),'shapes',len(repaired),'rejected',dict(rejected),flush=True)
    dispositions={}
    reference=ref_tree
    for token,v in records.items():
        es=v['edges']
        applied=es&applied_edges
        safe_protection={e for e in es if protected.get(e) in ('022-exact','022-display-equivalent','active-shared','previously-corrected','fixed-source-corner','022-equivalent-display')}
        unresolved=es-applied-safe_protection
        if not unresolved:
            status='corrected' if applied else 'reference-preserved'
        elif token[0]=='angular-or-dense' and v['item'].get('maxTurn',0)<65 and not applied:
            status='density-only'
        elif reference is not None and not applied and reference_equivalent(paths[token],project,reference):
            status='022-equivalent-display'
        else:
            status='partly-corrected' if applied else 'needs-review'
        dispositions[token]=dict(status=status,appliedEdges=len(applied),remainingEdges=len(unresolved),
                                 bounds=v['item']['bounds'],periods=[p for h in v['hashes'] for p in hist[h]])
    # Preserve the identity of every original saved candidate/queue cell.
    original={}
    for h,v in saved['results'].items():
        for item in v['issues']:
            k=(item['kind'],item.get('arc'))
            original.setdefault(k,dict(bounds=item['bounds'],hashes=set()))['hashes'].add(h)
    prior_decisions={(x['kind'],x['arc']):x for x in prior['dispositions']} if prior else {}
    for k,v in original.items():
        if k in dispositions:continue
        if k in prior_decisions and prior_decisions[k]['status'] in ('corrected','reference-preserved','density-only'):
            dispositions[k]={x:y for x,y in prior_decisions[k].items() if x not in ('kind','arc')}
            continue
        dispositions[k]=dict(status='revision-rechecked' if not v['hashes']&set(hist) else 'detector-rechecked',
                             bounds=v['bounds'],appliedEdges=0,remainingEdges=0,periods=[])
    cells=defaultdict(Counter)
    locations=np.asarray([v['bounds'] for v in original.values()])
    centers=project((locations[:,:2]+locations[:,2:])/2)
    for token,xy in zip(original,centers):
        cell=tuple(map(int,np.floor(xy/16)))
        cells[(token[0],*cell)][dispositions[token]['status']]+=1
    combined={**inherited,**repaired}
    count=sum(len(hist[h]) for h in combined)
    ledger=dict(revision=revision,initialRevision=saved['revision'],initialRegions=len(cells),initialCandidates=len(original),
                currentCandidates=len(records),dispositions=[dict(kind=k[0],arc=k[1],**v) for k,v in dispositions.items()],
                regions=[dict(kind=k[0],cell=k[1:],counts=dict(v)) for k,v in cells.items()],
                approvedPaths=Counter(v[3] for v in accepted.values()),records=count,rejected=dict(rejected))
    ledger['firstPassApproved']=prior['approvedPaths'] if prior else {}
    ledger['retryPaths']=retry_paths
    checkpoint=Path(audit_path).with_name('residual-path-checkpoint.json.gz')
    with gzip.open(checkpoint,'wt',encoding='utf8',compresslevel=3) as fp:
        json.dump(dict(revision=revision,retryPaths=retry_paths,paths=[dict(old=a,new=b,consumers=sorted(group),kind=kind) for a,b,group,kind in accepted.values()]),fp,separators=(',',':'))
    ledger_path=Path(audit_path).with_name('residual-ledger.json.gz')
    with gzip.open(ledger_path,'wt',encoding='utf8',compresslevel=3) as fp:
        json.dump(ledger,fp,separators=(',',':'))
    print('checkpoint saved',len(accepted),'shapes',len(combined),'records',count,flush=True)
    path=Path(audit_path).with_name('residual-repairs.ndjson.gz')
    with gzip.open(path,'wt',encoding='utf8',compresslevel=2) as fp:
        for h,g in combined.items():
            props=json.dumps(dict(baseHash=h,periods=hist[h]),separators=(',',':'))
            fp.write('{"binding":'+props+',"geometry":'+sh.to_geojson(g)+'}'+chr(10))
    print('regions',len(cells),'initial candidate decisions',dict(Counter(dispositions[k]['status'] for k in original)),
          'current candidate decisions',dict(Counter(dispositions[k]['status'] for k in records)),
          'approved',dict(ledger['approvedPaths']),'records',count,flush=True)


def verify_draft(reader,compare,revision,source,output,rebuild_queue=True):
    """Independent local geometry validation of a complete staged candidate."""
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows)
    period_hash={p:h for h,periods in hist.items() for p in periods}
    changed={}
    with gzip.open(source,'rt',encoding='utf8') as fp:
        for line in fp:
            candidate=json.loads(line)
            binding=candidate['binding'];h=binding['baseHash']
            if h in changed or h not in hist or set(map(tuple,binding['periods']))!=set(hist[h]) or len(hist[h])!=len(uses[h]):
                raise ValueError('Missing historical consumer or changed modern shape')
            g=sh.from_geojson(json.dumps(candidate['geometry']))
            if not g.is_valid:raise ValueError('Invalid draft '+h)
            changed[h]=g
    # Replay the immutable approved coordinate runs independently. This is
    # cheaper than repeating a whole-country overlay for every historical
    # date, and proves that no coordinates outside the approved runs changed.
    checkpoint=Path(source).with_name('residual-path-checkpoint.json.gz')
    with gzip.open(checkpoint,'rt',encoding='utf8') as fp:proof=json.load(fp)
    if proof['revision']!=revision:raise ValueError('Proof revision mismatch')
    per_shape=defaultdict(list);tiles=defaultdict(list);islands=defaultdict(list)
    for item in proof['paths']:
        a=list(map(tuple,item['old']));b=list(map(tuple,item['new']))
        delta=strip(a,b)
        for h in item['consumers']:per_shape[h].append((a,b))
        for part in sh.get_parts(delta):
            if part.geom_type!='Polygon' or part.area<1e-15:continue
            point=part.representative_point()
            key=(int(np.floor(point.x*2)),int(np.floor(point.y*2)))
            for h in item['consumers']:tiles[key].append((h,part.bounds))
    for item in proof.get('componentAdditions',[]):
        part=sh.from_geojson(json.dumps(item['geometry']))
        point=part.representative_point();key=(int(np.floor(point.x*2)),int(np.floor(point.y*2)))
        for h in item['consumers']:
            islands[h].append(part);per_shape.setdefault(h,[]);tiles[key].append((h,part.bounds))
    if set(per_shape)!=set(changed):raise ValueError('Proof and draft consumers differ')
    for h,g in changed.items():
        expected=add_independent_components(rebuild(geos[h],per_shape[h]),islands[h])
        if not expected.equals_exact(g,0):raise ValueError('Draft differs from approved paths '+h)
    print('coordinate replay',len(changed),'shapes',len(proof['paths']),'paths',flush=True)
    keys=[];boxes=[]
    for h,g in geos.items():
        for part in sh.get_parts(g):
            keys.append(h);boxes.append(sh.box(*part.bounds))
    tree=sh.STRtree(boxes)
    byid={r['id']:r for r in rows}
    @lru_cache(maxsize=16384)
    def relations(h,k):
        result=set()
        for a,f,t in uses[h]:
            for b,u,v in uses[k]:
                start,end=max(f,u),min(t or '9999-12-31',v or '9999-12-31')
                if a==b or start>end:continue
                ac=any(p==b and x<=end and (y or '9999-12-31')>=start for x,y,p,*_ in byid[a]['parents'])
                bc=any(p==a and x<=end and (y or '9999-12-31')>=start for x,y,p,*_ in byid[b]['parents'])
                result.add((ac,bc))
        return result
    issues=[];parent_shared_checks=0
    affected_pairs=0
    for key,items in tiles.items():
        bs=np.asarray([b for h,b in items])
        local=sh.box(bs[:,0].min(),bs[:,1].min(),bs[:,2].max(),bs[:,3].max()).buffer(.002).envelope
        involved={h for h,b in items}
        near={keys[j] for j in tree.query(local)}|involved
        old={h:local_clip(geos[h],local) for h in near}
        new={h:local_clip(changed.get(h,geos[h]),local) for h in near}
        seen=set()
        for h in involved:
            for k in near:
                pair=tuple(sorted((h,k)))
                if h==k or pair in seen:continue
                seen.add(pair)
                r=relations(h,k)
                if not r:continue
                a,b=old[h],old[k]
                A,B=new[h],new[k]
                if not (a.intersects(b) or A.intersects(B)):continue
                affected_pairs+=1
                reason=None
                for ac,bc in r:
                    if ac:
                        if A.difference(B).area>a.difference(b).area+1e-11:reason='parent-containment'
                        gap=shared_parent_gap(a,b,A,B,local)
                        parent_shared_checks+=1
                        if not gap.is_empty:
                            for part in sh.get_parts(gap):
                                issues.append(dict(tile=key,hashes=[h,k],reason='parent-child-shared-gap',bounds=list(part.bounds),area=part.area))
                    elif bc:
                        if B.difference(A).area>b.difference(a).area+1e-11:reason='child-containment'
                        gap=shared_parent_gap(b,a,B,A,local)
                        parent_shared_checks+=1
                        if not gap.is_empty:
                            for part in sh.get_parts(gap):
                                issues.append(dict(tile=key,hashes=[h,k],reason='parent-child-shared-gap',bounds=list(part.bounds),area=part.area))
                    else:
                        if A.intersection(B).area>a.intersection(b).area+1e-11:reason='overlap'
                        # A lost face meeting both current frontiers is an
                        # unintended internal gap, unlike an exterior coast.
                        if a.boundary.intersection(b.boundary).length>1e-8:
                            lost=a.union(b).difference(A.union(B))
                            for part in sh.get_parts(lost):
                                if part.area>1e-11 and part.boundary.intersection(A.boundary).length>1e-8 and part.boundary.intersection(B.boundary).length>1e-8:
                                    reason='shared-gap';break
                if reason:issues.append(dict(tile=key,hashes=[h,k],reason=reason,bounds=list(local.bounds)))
    print('verify',len(changed),'shapes',len(tiles),'local regions',affected_pairs,'coeval pairs',parent_shared_checks,'parent-child checks','issues',len(issues),flush=True)
    Path(output).write_text(json.dumps(dict(revision=revision,shapes=len(changed),regions=len(tiles),pairs=affected_pairs,parentSharedChecks=parent_shared_checks,issues=issues),separators=(',',':')),encoding='utf8')
    if issues:
        print('failed',Counter(x['reason'] for x in issues),flush=True)
        return False
    if not rebuild_queue:return True
    ledger_path=Path(source).with_name('residual-ledger.json.gz')
    try:
        with gzip.open(ledger_path,'rt',encoding='utf8') as fp:ledger=json.load(fp)
        if ledger['revision']!=revision:raise ValueError('outdated ledger')
    except (OSError,EOFError,ValueError):
        rebuild_ledger(reader,compare,revision,Path(source).parent,rows,uses,modern,geos,proof)
    return True


def resume_checkpoint(reader,compare,revision,checkpoint,output,failed=None):
    """Rebuild only validated paths, optionally excluding failed local groups."""
    with gzip.open(checkpoint,'rt',encoding='utf8') as fp:
        saved=json.load(fp)
    if saved['revision']!=revision:raise ValueError('Checkpoint revision changed')
    failures=json.loads(Path(failed).read_text(encoding='utf8'))['issues'] if failed else []
    per_shape=defaultdict(list);kept=[];removed=[];islands=defaultdict(list)
    failed_groups=defaultdict(list)
    for item in saved['paths']:
        if not item.get('groupId'):continue
        a=list(map(tuple,item['old']));b=list(map(tuple,item['new']))
        area=sh.LineString(a).envelope.union(sh.LineString(b).envelope)
        failed_groups[item['groupId']].extend(issue for issue in failures if set(item['consumers']).intersection(issue['hashes']) and area.intersects(sh.box(*issue['bounds'])))
    for item in saved.get('componentAdditions',[]):
        if not item.get('groupId'):continue
        area=sh.from_geojson(json.dumps(item['geometry']))
        failed_groups[item['groupId']].extend(issue for issue in failures if set(item['consumers']).intersection(issue['hashes']) and area.intersects(sh.box(*issue['bounds'])))
    for item in saved['paths']:
        a=list(map(tuple,item['old']));b=list(map(tuple,item['new']))
        group=set(item['consumers'])
        area=sh.LineString(a).envelope.union(sh.LineString(b).envelope)
        reasons=[issue for issue in failures if group.intersection(issue['hashes']) and area.intersects(sh.box(*issue['bounds']))]
        group_reasons=failed_groups.get(item.get('groupId'),[])
        if reasons or group_reasons:
            removed.append(item)
            saved.setdefault('retryPaths',[]).append(dict(item,reason='post-assembly-validation',issues=reasons or group_reasons))
            continue
        kept.append(item)
        for h in group:per_shape[h].append((a,b))
    kept_components=[]
    for item in saved.get('componentAdditions',[]):
        part=sh.from_geojson(json.dumps(item['geometry']))
        if failed_groups.get(item.get('groupId')):
            saved.setdefault('retryPaths',[]).append(dict(item,reason='component-validation-failed',issues=failed_groups[item['groupId']]))
            continue
        kept_components.append(item)
        for h in item['consumers']:islands[h].append(part);per_shape.setdefault(h,[])
    saved['componentAdditions']=kept_components
    cat,reader.assets=reader.base_catalog(revision)
    reader.packs={};hist=bindings(cat['rows'])
    with reader.Reader(revision) as reader.db,gzip.open(output,'wt',encoding='utf8',compresslevel=2) as fp:
        for h,changes in per_shape.items():
            g=add_independent_components(rebuild(reader.original(h),changes),islands[h])
            props=json.dumps(dict(baseHash=h,periods=hist[h]),separators=(',',':'))
            fp.write('{"binding":'+props+',"geometry":'+sh.to_geojson(g)+'}'+chr(10))
    if removed:
        ledger_path=Path(checkpoint).with_name('residual-ledger.json.gz')
        try:
            with gzip.open(ledger_path,'rt',encoding='utf8') as fp:ledger=json.load(fp)
        except (OSError,EOFError,ValueError):ledger=None
        if ledger is None:
            saved['paths']=kept
            with gzip.open(checkpoint,'wt',encoding='utf8',compresslevel=3) as fp:json.dump(saved,fp,separators=(',',':'))
            print('resumed',len(kept),'paths','excluded',len(removed),'unique shapes',len(per_shape),flush=True)
            return
        for item in ledger['dispositions']:
            if item['status'] not in ('corrected','partly-corrected'):continue
            if any(sh.box(*item['bounds']).intersects(sh.box(*issue['bounds'])) for issue in failures):
                item['status']='needs-review-after-validation'
        ledger['retryPaths']=saved.get('retryPaths',[])
        ledger['approvedPaths']=dict(Counter(x['kind'] for x in kept))
        ledger['records']=sum(len(hist[h]) for h in per_shape)
        ledger['validationExcludedPaths']=ledger.get('validationExcludedPaths',0)+len(removed)
        audit=json.loads(Path(checkpoint).with_name('quality-audit.json').read_text(encoding='utf8'))
        statuses={(item['kind'],item['arc']):item['status'] for item in ledger['dispositions']}
        original={}
        for value in audit['results'].values():
            for item in value['issues']:
                original.setdefault((item['kind'],item.get('arc')),item['bounds'])
        bounds=np.asarray(list(original.values()))
        xy=np.column_stack(reader.proj.transform(*((bounds[:,:2]+bounds[:,2:])/2).T))/reader.U
        cells=defaultdict(Counter)
        for token,center in zip(original,xy):
            cell=tuple(map(int,np.floor(center/16)))
            cells[(token[0],*cell)][statuses[token]]+=1
        ledger['regions']=[dict(kind=k[0],cell=k[1:],counts=dict(v)) for k,v in cells.items()]
        with gzip.open(ledger_path,'wt',encoding='utf8',compresslevel=3) as fp:json.dump(ledger,fp,separators=(',',':'))
        saved['paths']=kept
        with gzip.open(checkpoint,'wt',encoding='utf8',compresslevel=3) as fp:json.dump(saved,fp,separators=(',',':'))
    print('resumed',len(kept),'paths','excluded',len(removed),'unique shapes',len(per_shape),flush=True)


def rebuild_ledger(reader, compare, revision, folder, rows, uses, modern, geos, proof):
    """Recover a compact decision ledger from the saved exact-path proof."""
    path=Path(folder)/'quality-audit.json'
    saved=json.loads(path.read_text(encoding='utf8'))
    hist=bindings(rows)
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    modern_exact={edge(a,b) for g in modern.values() for a,b in edges(g)}
    modern_round={rounded(e) for e in modern_exact}
    _,_,legacy,_=current_rows(reader,compare,saved['comparisonRevision'])
    legacy_exact={edge(a,b) for g in legacy.values() for a,b in edges(g)}-modern_exact
    reference=reference_index(modern,project)
    applied={e for item in proof['paths'] for e in path_edges(list(map(tuple,item['old'])))}
    preserved={e for item in proof.get('reviewedRetryPaths',[]) if item.get('resolution')=='preserved' for e in path_edges(list(map(tuple,item['old'])))}
    original={}
    for h,value in saved['results'].items():
        for item in value['issues']:
            token=item['kind'],item.get('arc')
            original.setdefault(token,dict(bounds=item['bounds'],hashes=set()))['hashes'].add(h)
    found={}
    def register(h,item,seq):
        token=item['kind'],item['arc']
        if token not in original:return
        if token not in found:
            es=path_edges(seq)
            edited=es&applied
            unresolved={e for e in es-edited-preserved if e not in modern_exact and rounded(e) not in modern_round}
            if not unresolved:
                status='corrected' if edited else 'minimum-ring-preserved' if es&preserved else 'reference-preserved'
            elif item['kind']=='angular-or-dense' and item.get('maxTurn',0)<65 and not edited:status='density-only'
            elif not edited and reference_equivalent(seq,project,reference):status='022-equivalent-display'
            else:status='partly-corrected' if edited else 'needs-review'
            found[token]=dict(kind=token[0],arc=token[1],bounds=item['bounds'],status=status,
                              appliedEdges=len(edited),remainingEdges=len(unresolved),periods=[])
        found[token]['periods'].extend(hist[h])
    scoped=[h for h in saved['results'] if h in hist]
    for n,h in enumerate(scoped):
        g=geos[h]
        for item,seq in defects(g,project,modern_exact,with_paths=True):register(h,item,seq)
        for ring in rings(g):
            for run in segments([edge(a,b) in legacy_exact for a,b in zip(ring,ring[1:])]):
                seq=ring[run[0]:run[-1]+2]
                register(h,dict(kind='legacy-modern',arc=digest(seq),bounds=list(sh.LineString(seq).bounds)),seq)
        if n%100==0:print('ledger recovery',n,len(scoped),flush=True)
    for token,value in original.items():
        if token not in found:
            found[token]=dict(kind=token[0],arc=token[1],bounds=value['bounds'],
                             status='revision-rechecked' if not value['hashes']&set(hist) else 'detector-rechecked',
                             appliedEdges=0,remainingEdges=0,periods=[])
    cells=defaultdict(Counter)
    bounds=np.asarray([v['bounds'] for v in original.values()])
    for token,xy in zip(original,project((bounds[:,:2]+bounds[:,2:])/2)):
        cell=tuple(map(int,np.floor(xy/16)))
        cells[(token[0],*cell)][found[token]['status']]+=1
    modified={h for item in proof['paths'] for h in item['consumers']}
    ledger=dict(revision=revision,initialRevision=saved['revision'],initialRegions=len(cells),
                initialCandidates=len(original),currentCandidates=len(found),dispositions=list(found.values()),
                regions=[dict(kind=k[0],cell=k[1:],counts=dict(v)) for k,v in cells.items()],
                approvedPaths=dict(Counter(x['kind'] for x in proof['paths'])),
                records=sum(len(hist[h]) for h in modified),recovered=True)
    ledger['retryPaths']=proof.get('retryPaths',[])
    ledger['reviewedRetryPaths']=proof.get('reviewedRetryPaths',[])
    active_groups={x.get('groupId') for x in proof['paths']}
    for item in ledger['reviewedRetryPaths']:
        if item.get('resolution')=='repaired' and digest(item['old']) not in active_groups:
            item['resolution']='deferred-after-topology-check'
    ledger['legacyDecisions']=proof.get('legacyDecisions',[])
    for item in ledger['retryPaths']:
        item['bounds']=list(sh.LineString(item['old']).bounds)
        item['periods']=[period for h in item['consumers'] for period in hist.get(h,[])]
        item['nextAction']='Identify unpaired parent/child shore or border segment and rebuild the shared coordinate run together' if item['reason']=='post-assembly-validation' else 'Inspect the recorded collision and revise only its affected coordinate run'
    with gzip.open(Path(folder)/'residual-ledger.json.gz','wt',encoding='utf8',compresslevel=3) as fp:
        json.dump(ledger,fp,separators=(',',':'))
    print('ledger recovered',len(cells),dict(Counter(found[k]['status'] for k in original)),flush=True)
