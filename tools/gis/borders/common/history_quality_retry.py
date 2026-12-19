"""Retry verified display-path proposals together with their dated counterparts."""
import gzip
import json
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

import numpy as np
import shapely as sh
from shapely.ops import substring

from history_arcs import canonical, digest, rings
from history_quality import bindings, historical_curve
from history_quality_residual import current_rows, edge, path_edges, rebuild, strip, tight_spike, segments
from pyproj import Transformer


def read_gzip(path):
    with gzip.open(path, 'rt', encoding='utf8') as fp:
        return json.load(fp)


def write_gzip(path, value):
    path = Path(path)
    tmp = path.with_suffix('.tmp')
    with gzip.open(tmp, 'wt', encoding='utf8', compresslevel=3) as fp:
        json.dump(value, fp, separators=(',', ':'))
    tmp.replace(path)


def matching_route(geometry, path, project, endpoint_limit=.012):
    """Find a unique, near-equivalent boundary run with fixed original anchors."""
    target = sh.LineString(project(np.asarray(path)))
    if target.length == 0:
        return None
    endpoints = np.asarray([path[0], path[-1]])
    ends = project(endpoints)
    padding = .15
    candidates = {}
    for ring in rings(geometry):
        arr = np.asarray(ring[:-1]); n = len(arr)
        if n < 3:
            continue
        indexes = []
        for point, screen in zip(endpoints, ends):
            nearby = np.flatnonzero(np.max(np.abs(arr - point), axis=1) <= padding)
            if not len(nearby):
                break
            distances = np.linalg.norm(project(arr[nearby]) - screen, axis=1)
            exact = nearby[distances <= endpoint_limit]
            if not len(exact):
                break
            indexes.append(exact[np.argsort(distances[distances <= endpoint_limit])[:3]])
        if len(indexes) == 2:
            for start in indexes[0]:
                for end in indexes[1]:
                    if start == end:
                        continue
                    forward = (end-start) % n
                    backward = n-forward
                    for step, count in [(1,forward),(-1,backward)]:
                        if count > 1000:
                            continue
                        seq = [ring[(start+step*i) % n] for i in range(count+1)]
                        line = sh.LineString(project(np.asarray(seq)))
                        if not .8 <= line.length/target.length <= 1.25:
                            continue
                        distance = line.hausdorff_distance(target)
                        if distance <= .22:
                            candidates[tuple(seq)] = distance
        # An endpoint can sit inside a longer segment in another edition.
        # Preserve the enclosing segment endpoints and compare only the
        # common central route before proposing its replacement.
        following=np.roll(arr,-1,axis=0)
        segments=[]
        for point,screen in zip(endpoints,ends):
            low=np.minimum(arr,following)-padding
            high=np.maximum(arr,following)+padding
            ids=np.flatnonzero(np.all((low<=point)&(point<=high),axis=1))
            if not len(ids):break
            a=project(arr[ids]); b=project(following[ids]); v=b-a
            denom=np.sum(v*v,axis=1)
            t=np.clip(np.divide(np.sum((screen-a)*v,axis=1),denom,out=np.zeros_like(denom),where=denom>0),0,1)
            distance=np.linalg.norm(a+t[:,None]*v-screen,axis=1)
            near=ids[distance<=endpoint_limit]
            if not len(near):break
            segments.append(near[np.argsort(distance[distance<=endpoint_limit])[:3]])
        if len(segments)!=2:continue
        for start in segments[0]:
            for end in segments[1]:
                for step,first,last in [(1,start,(end+1)%n),(-1,(start+1)%n,end)]:
                    count=((last-first)*step)%n
                    if not count or count>1000:continue
                    seq=[ring[(first+step*i)%n] for i in range(count+1)]
                    line=sh.LineString(project(np.asarray(seq)))
                    d0=line.project(sh.Point(ends[0])); d1=line.project(sh.Point(ends[1]))
                    if d1<=d0:continue
                    center=substring(line,d0,d1)
                    if not .8<=center.length/target.length<=1.25:continue
                    distance=center.hausdorff_distance(target)
                    if distance<=.22:candidates.setdefault(tuple(seq),distance+.000001)
    if not candidates:
        return None
    ranked = sorted(candidates, key=lambda seq: (candidates[seq], len(seq)))
    # A competing path around a tiny island can be as near as the true route.
    if len(ranked)>1 and candidates[ranked[1]]-candidates[ranked[0]]<1e-8:
        if not path_edges(ranked[0]) <= path_edges(ranked[1]) and not path_edges(ranked[1]) <= path_edges(ranked[0]):
            return None
    return list(ranked[0])


def anchored_replacement(old, shared):
    """Reuse one central path while retaining each unmodified ring junction."""
    result = list(shared)
    if old[0] != result[0]:
        result.insert(0,old[0])
    if old[-1] != result[-1]:
        result.append(old[-1])
    return result


def trim_reference(old,reference,project,limit=.22):
    """Use reference vertices between fixed historical junctions."""
    if reference is None:return None
    xy=project(np.asarray(reference));line=sh.LineString(xy)
    ends=project(np.asarray([old[0],old[-1]]));dist=[line.project(sh.Point(v)) for v in ends]
    if dist[1]<=dist[0] or any(line.distance(sh.Point(v))>limit for v in ends):return None
    along=np.r_[0,np.cumsum(np.linalg.norm(np.diff(xy,axis=0),axis=1))]
    middle=[p for p,d in zip(reference,along) if dist[0]<d<dist[1] and p not in (old[0],old[-1])]
    result=[old[0]]+middle+[old[-1]]
    candidate=sh.LineString(project(np.asarray(result)))
    return result if candidate.is_simple and candidate.hausdorff_distance(sh.LineString(project(np.asarray(old))))<=limit else None


def consumers_index(geos, wanted):
    memberships=defaultdict(set)
    for h,g in geos.items():
        for ring in rings(g):
            for a,b in zip(ring,ring[1:]):
                e=edge(a,b)
                if e in wanted:memberships[e].add(h)
    return memberships


def exact_consumers(seq, index):
    edges=path_edges(seq)
    if not edges:return set(),set()
    owners=[index.get(e,set()) for e in edges]
    both=set.intersection(*owners)
    return both,set.union(*owners)-both


def recover_candidates(before_path, after_path, old_rows, new_rows):
    """Remap only genuinely missing preassembly paths by dated object identity."""
    before=read_gzip(before_path); after=read_gzip(after_path)
    after_ids={digest(x['old']) for x in after['paths']}
    old=bindings(old_rows); new=bindings(new_rows)
    new_hash={p:h for h,periods in new.items() for p in periods}
    recovered=[]
    for item in before['paths']:
        if digest(item['old']) in after_ids:continue
        periods=[p for h in item['consumers'] for p in old[h]]
        recovered.append(dict(item,reason='batch-ring-recovered',periods=periods,
                              sourceConsumers=item['consumers'],
                              consumers=sorted({new_hash[p] for p in periods if p in new_hash})))
    print('preassembly recovered',len(before['paths']),len(after_ids),len(recovered),flush=True)
    return recovered


def diagnose_recovered(reader, capture_path, recovered):
    """Recover the actual old batch failure on its original consumer rings."""
    capture=read_gzip(capture_path)
    wanted={h for item in recovered for h in item['sourceConsumers']}
    groups=defaultdict(list)
    for item in capture['paths']:
        for h in set(item['consumers'])&wanted:
            groups[h].append((list(map(tuple,item['old'])),list(map(tuple,item['new']))))
    _,reader.assets=reader.base_catalog(capture['revision']);reader.packs={}
    errors={}
    with reader.Reader(capture['revision']) as reader.db:
        for h,items in groups.items():
            try:rebuild(reader.original(h),items)
            except ValueError as exc:errors[h]=str(exc)
    for item in recovered:
        item['originalRingErrors']={h:errors[h] for h in item['sourceConsumers'] if h in errors}
    print('original ring diagnostics',len(errors),'shapes',sum(bool(x['originalRingErrors']) for x in recovered),'paths',flush=True)


def prepare_retry(reader, compare, revision, previous_ledger, captures, destination, only_origin=None):
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows)
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    inv=Transformer.from_crs(8857,4326,always_xy=True)
    unproject=lambda a:np.column_stack(inv.transform(*(a*reader.U).T))
    eligible={h for h in hist if len(hist[h])==len(uses[h])}
    ledger=read_gzip(previous_ledger)
    candidates=[]
    for item in ledger['retryPaths']:
        if only_origin and item.get('origin')!=only_origin:continue
        current={x['currentHash'] for x in item['currentBindings'] if x.get('currentHash')}
        primary={x['currentHash'] for x in item['currentBindings'] if x.get('currentHash') and x['sourceHash'] in item['consumers']}
        candidates.append(dict(item,consumers=sorted(primary),peers=sorted(current-primary),origin=item.get('origin','previous-127')))
    for capture in captures:
        candidates.extend(capture)
    unique={}
    for item in candidates:
        key=digest(item['old'])
        if key not in unique:unique[key]=item
    candidates=list(unique.values())
    print('retry unique candidates',len(candidates),Counter(x['origin'] for x in candidates),flush=True)
    wanted={e for item in candidates for e in path_edges(list(map(tuple,item['old'])))}
    index=consumers_index(geos,wanted)
    modern_edges={edge(a,b) for g in modern.values() for ring in rings(g) for a,b in zip(ring,ring[1:])}
    groups=[]; deferred=[]
    for n,item in enumerate(candidates):
        old=list(map(tuple,item['old'])); new=list(map(tuple,item['new']))
        key=digest(old)
        primary,partial=exact_consumers(old,index)
        if not primary or not primary<=eligible or path_edges(old)&modern_edges:
            deferred.append(dict(item,reason='missing-or-protected-source-path'));continue
        patches=[dict(old=old,new=new,consumers=sorted(primary),kind=item['kind'],groupId=key,origin=item['origin'])]
        blocked=False
        peers=set(item.get('peers',[]))|partial
        if item.get('peer'):peers.add(item['peer'])
        for h in peers-primary:
            if h not in geos:continue
            route=matching_route(geos[h],old,project,endpoint_limit=.1 if only_origin else .012)
            if route is None:
                if h in partial:blocked=True
                continue
            if h not in eligible or path_edges(route)&modern_edges:
                if route!=new:blocked=True
                continue
            replacement=anchored_replacement(route,new)
            if route!=replacement:
                patches.append(dict(old=route,new=replacement,consumers=[h],kind='shared-retry',groupId=key,origin=item['origin']))
        if blocked:
            deferred.append(dict(item,reason='partial-or-immutable-counterpart',counterpartHashes=sorted(peers)));continue
        groups.append((item,patches))
        if n%100==0:print('route matching',n,len(candidates),len(groups),flush=True)
    # Expand every alternative path to all its exact consumers, including
    # copies in dates that did not participate in the original failing tile.
    extra={e for _,patches in groups for patch in patches for e in path_edges(patch['old']) if e not in wanted}
    if extra:index.update(consumers_index(geos,extra))
    accepted=[]; occupied=defaultdict(set); accepted_groups={}
    for item,patches in groups:
        final={}; conflict=False; coverage=defaultdict(set)
        for patch in patches:
            owners,partial=exact_consumers(patch['old'],index)
            if not owners or not owners<=eligible:
                conflict=True;break
            es=path_edges(patch['old'])
            if any(es&occupied[h] for h in owners):
                conflict=True;break
            k=digest(patch['old'])
            final[k]=dict(patch,consumers=sorted(owners))
            for h in owners:coverage[h].update(es)
        if not conflict:
            for patch in final.values():
                for e in path_edges(patch['old']):
                    if any(e not in coverage[h] for h in index[e]):conflict=True;break
                if conflict:break
        if conflict:
            deferred.append(dict(item,reason='overlapping-or-partial-counterpart'));continue
        accepted_groups[patches[0]['groupId']]=item
        for patch in final.values():
            for h in patch['consumers']:occupied[h].update(path_edges(patch['old']))
            accepted.append(patch)
    # Keep failed candidates and the specific ring error. Rebuild in groups so
    # the opposite boundary can never be published on its own.
    retried=set(); checked={}
    while True:
        byshape=defaultdict(list)
        for patch in accepted:
            for h in patch['consumers']:byshape[h].append(patch)
        failed={}
        for h,items in byshape.items():
            signature=tuple((p['groupId'],digest(p['new'])) for p in items)
            if checked.get(h)==signature:continue
            try:
                rebuild(geos[h],[(p['old'],p['new']) for p in items])
                checked[h]=signature
            except ValueError as exc:
                import re
                m=re.search(r'\[(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\]',str(exc))
                nearest=items
                if m:
                    point=sh.Point(float(m.group(1)),float(m.group(2)))
                    ds=[sh.LineString(p['new']).distance(point) for p in items]
                    nearest=[p for p,d in zip(items,ds) if d<=min(ds)+1e-7]
                for p in nearest:failed[p['groupId']]=dict(shape=h,error=str(exc))
        if not failed:break
        corrected=set()
        for key,detail in failed.items():
            # A ring collision may be caused by only one small bend. Keep
            # that source bend, and apply the same display profile separately
            # on the remaining arcs with a fixed original junction.
            if key not in retried:
                retried.add(key)
                item=accepted_groups[key]
                old=list(map(tuple,item['old']))
                import re
                m=re.search(r'\[(-?[\d.eE+]+)\s+(-?[\d.eE+]+)\]',detail['error'])
                if m and len(old)>=6:
                    point=np.array([float(m.group(1)),float(m.group(2))])
                    center=int(np.argmin(np.linalg.norm(project(np.asarray(old))-project(point[None,:]),axis=1)))
                    lo=max(0,center-1);hi=min(len(old)-1,center+1)
                    left=old[:lo+1];right=old[hi:]
                    def curve(seq):
                        if len(seq)<3:return seq
                        return tight_spike(seq,project) or (historical_curve(seq,project,unproject) if len(seq)>=5 else None) or seq
                    alternate=curve(left)[:-1]+old[lo:hi+1]+curve(right)[1:]
                    if alternate!=old and alternate!=list(map(tuple,item['new'])):
                        for patch in accepted:
                            if patch['groupId']==key:patch['new']=anchored_replacement(patch['old'],alternate)
                        corrected.add(key)
                        continue
            deferred.append(dict(accepted_groups[key],reason='ring-retry',detail=detail))
        accepted=[p for p in accepted if p['groupId'] not in failed or p['groupId'] in corrected]
        print('ring failures',len(failed),'remaining',len(accepted),flush=True)
    result=dict(revision=revision,paths=accepted,retryPaths=deferred,candidateCount=len(candidates))
    write_gzip(destination,result)
    print('prepared',len(accepted),'paths',len({p['groupId'] for p in accepted}),'groups','deferred',len(deferred),flush=True)


def refine_recovered(reader,compare,revision,checkpoint):
    """Resolve collapsed tiny rings and retry genuine intersections locally."""
    proof=read_gzip(checkpoint)
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows)
    eligible={h for h in hist if len(hist[h])==len(uses[h])}
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    inv=Transformer.from_crs(8857,4326,always_xy=True)
    unproject=lambda a:np.column_stack(inv.transform(*(a*reader.U).T))
    targets=[p for p in proof['retryPaths'] if p['origin']=='recovered-ring' and p['reason']=='ring-retry']
    index=consumers_index(geos,{e for item in targets for e in path_edges(list(map(tuple,item['old'])))})
    byshape=defaultdict(list)
    for p in proof['paths']:
        for h in p['consumers']:byshape[h].append((list(map(tuple,p['old'])),list(map(tuple,p['new']))))
    resolved=[]; remaining=[]
    for item in targets:
        old=list(map(tuple,item['old'])); key=digest(old)
        group,partial=exact_consumers(old,index)
        if not group or partial or not group<=eligible:
            remaining.append(item);continue
        variants=[];diagnostics=[]
        error=item.get('detail',{}).get('error','')
        if 'Too few points' in error:
            # Three non-collinear source vertices are the minimum valid ring.
            # Keep the source vertex furthest from the proposed chord.
            xy=project(np.asarray(old)); chord=sh.LineString([xy[0],xy[-1]])
            distances=[chord.distance(sh.Point(v)) for v in xy[1:-1]]
            if distances:
                vertex=int(np.argmax(distances))+1
                variants.append([old[0],old[vertex],old[-1]])
            for h in group:
                for ring in rings(geos[h]):
                    if path_edges(old)<=path_edges(ring):
                        shown=sh.Polygon(project(np.asarray(ring)))
                        diagnostics.append(dict(shape=h,vertices=len(set(ring)),areaPx2=shown.area))
                        break
            if len(diagnostics)==len(group) and all(v['vertices']==3 for v in diagnostics):
                resolved.append(dict(item,reason='valid-minimum-ring',resolution='preserved',ringDetails=diagnostics));continue
        else:
            # Keep a source anchor at the affected turn, then apply the same
            # profile only to the smaller arc on either side.
            for first in range(len(old)-2):
                for last in range(first+2,len(old)):
                    if first==0 and last==len(old)-1:continue
                    sub=old[first:last+1]
                    new=tight_spike(sub,project) or (historical_curve(sub,project,unproject) if len(sub)>=5 else None)
                    if new:variants.append(old[:first]+new+old[last+1:])
        edit=None
        for new in sorted(variants,key=len):
            if new==old:continue
            if any(path_edges(old)&path_edges(a) for h in group for a,_ in byshape[h]):continue
            try:
                for h in group:rebuild(geos[h],byshape[h]+[(old,new)])
            except ValueError:continue
            edit=new;break
        if edit is None:
            remaining.append(dict(item,ringDetails=diagnostics,remedy='Preserve original ring until a valid shared local replacement is available'));continue
        patch=dict(old=old,new=edit,consumers=sorted(group),groupId=key,kind='ring-repair',origin=item['origin'])
        proof['paths'].append(patch)
        for h in group:byshape[h].append((old,edit))
        resolved.append(dict(item,reason='recovered-ring-repaired',resolution='repaired',ringDetails=diagnostics))
    proof['retryPaths']=[p for p in proof['retryPaths'] if p not in targets]+remaining
    proof['reviewedRetryPaths']=resolved
    write_gzip(checkpoint,proof)
    print('recovered ring review',Counter(p['reason'] for p in resolved),'remaining',len(remaining),flush=True)


def legacy_route_candidates(reader,compare,revision,audit_path,output):
    """Investigate every remaining old-modern route against its known owner."""
    audit=json.loads(Path(audit_path).read_text(encoding='utf8'))
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    historic=bindings(rows)
    _,_,legacy,_=current_rows(reader,compare,audit['comparisonRevision'])
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    modern_edges={edge(a,b) for g in modern.values() for ring in rings(g) for a,b in zip(ring,ring[1:])}
    legacy_edges={edge(a,b) for g in legacy.values() for ring in rings(g) for a,b in zip(ring,ring[1:])}-modern_edges
    wanted={(h,x['arc']) for h,v in audit['results'].items() for x in v['issues'] if x['kind']=='legacy-modern'}
    routes={}
    for h in {h for h,_ in wanted}:
        if h not in geos:continue
        for ring in rings(geos[h]):
            for run in segments([edge(a,b) in legacy_edges for a,b in zip(ring,ring[1:])]):
                seq=ring[run[0]:run[-1]+2];k=digest(seq)
                if (h,k) in wanted:
                    routes.setdefault(k,dict(old=seq,consumers=set()))['consumers'].add(h)
    requested={e for x in routes.values() for e in path_edges(x['old'])}
    source_owners=consumers_index(legacy,requested)
    proposals=[]; decisions=[]
    for k,item in routes.items():
        old=item['old']; owners,_=exact_consumers(old,source_owners)
        matches={}
        for owner in owners&modern.keys():
            # A valid exact-anchor match allows the original modern WGS84
            # coordinate run to be copied with no new smoothing or snapping.
            route=matching_route(modern[owner],old,project)
            if route is not None and route[0]==old[0] and route[-1]==old[-1] and route!=old:
                matches[tuple(route)]=owner
        if len(matches)==1:
            new,owner=next(iter(matches.items()))
            proposals.append(dict(old=old,new=list(new),consumers=sorted(item['consumers']),kind='022-reuse',origin='remaining-837-legacy',referenceOwner=owner))
            status='verified-exact-reference'
        else:status='reference-route-ambiguous' if len(matches)>1 else 'no-identical-modern-junctions'
        decisions.append(dict(arc=k,status=status,sourceOwners=sorted(owners),periods=[p for h in item['consumers'] for p in historic.get(h,[])],bounds=list(sh.LineString(old).bounds)))
    write_gzip(output,dict(revision=revision,paths=proposals,decisions=decisions,missing=len({k for _,k in wanted}-routes.keys())))
    print('legacy routes',len(routes),'proposals',len(proposals),Counter(x['status'] for x in decisions),flush=True)


def combine_followup(reader,compare,revision,checkpoint,legacy_path):
    """Check exact reference replacements and remaining isolated ring failures."""
    proof=read_gzip(checkpoint); legacy=read_gzip(legacy_path)
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows); eligible={h for h in hist if len(hist[h])==len(uses[h])}
    ring_items=[p for p in proof['retryPaths'] if p['origin']=='recovered-ring']
    items=legacy['paths']+ring_items
    wanted={e for p in items for e in path_edges(list(map(tuple,p['old'])))}
    index=consumers_index(geos,wanted)
    byshape=defaultdict(list)
    for p in proof['paths']:
        for h in p['consumers']:byshape[h].append(p)
    settled=set(); added=Counter(); notes=[]
    for item in items:
        old=list(map(tuple,item['old'])); new=list(map(tuple,item['new'])); key=digest(old)
        group,partial=exact_consumers(old,index)
        if not group or not group<=eligible or partial:
            notes.append(dict(item,reason='partial-or-immutable-reference-consumer'));continue
        def checks(patches):
            failures={}
            for h in group:
                try:rebuild(geos[h],[(list(map(tuple,p['old'])),list(map(tuple,p['new']))) for p in patches[h]]+[(old,new)])
                except ValueError as exc:failures[h]=str(exc)
            return failures
        es=path_edges(old)
        conflicts={p['groupId'] for h in group for p in byshape[h] if es&path_edges(list(map(tuple,p['old'])))}
        if conflicts:
            # A newer verified modern route takes precedence over an older
            # curve proposal, but never remove an unrelated shared group.
            if item['origin']!='remaining-837-legacy' or any(p['origin'] in ('previous-127','recovered-ring') for p in proof['paths'] if p['groupId'] in conflicts):
                notes.append(dict(item,reason='overlapping-verified-proposal'));continue
        active={h:[p for p in byshape[h] if p['groupId'] not in conflicts] for h in group}
        errors=checks(active)
        if errors:
            standalone=checks(defaultdict(list))
            if item['origin']=='recovered-ring':
                item['isolatedRingErrors']=standalone
                item['sourceValid']=all(geos[h].is_valid for h in group)
                item['combinedRingErrors']=errors
            notes.append(dict(item,reason='isolated-ring-intersection' if standalone else 'neighboring-proposal-collision',detail=errors));continue
        if conflicts:
            withdrawn=[p for p in proof['paths'] if p['groupId'] in conflicts]
            proof['paths']=[p for p in proof['paths'] if p['groupId'] not in conflicts]
            for p in withdrawn:
                for h in p['consumers']:byshape[h].remove(p)
                notes.append(dict(p,reason='superseded-by-022-reference'))
        patch=dict(old=old,new=new,consumers=sorted(group),groupId=key,kind=item['kind'],origin=item['origin'])
        proof['paths'].append(patch)
        for h in group:byshape[h].append(patch)
        settled.add(key);added[item['origin']]+=1
    proof['retryPaths']=[p for p in proof['retryPaths'] if p not in ring_items]+notes
    proof['legacyDecisions']=legacy['decisions']
    write_gzip(checkpoint,proof)
    print('combined followup',dict(added),'additional unresolved',len(notes),flush=True)


def repair_failed_partitions(reader,compare,revision,checkpoint,validation):
    """Try the actual implicated parent/child routes at the measured gap."""
    proof=read_gzip(checkpoint)
    failures=json.loads(Path(validation).read_text(encoding='utf8'))['issues']
    tree=sh.STRtree([sh.box(*x['bounds']) for x in failures])
    groups=defaultdict(list); affected=defaultdict(dict)
    for item in proof['paths']:
        key=item['groupId'];groups[key].append(item)
        delta=strip(list(map(tuple,item['old'])),list(map(tuple,item['new'])))
        if delta.is_empty:continue
        for i in tree.query(delta):
            issue=failures[int(i)]
            if set(item['consumers'])&set(issue['hashes']):affected[key][int(i)]=issue
    print('measured gap groups',len(affected),'issues',len(failures),flush=True)
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows);eligible={h for h in hist if len(hist[h])==len(uses[h])}
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    modern_edges={edge(a,b) for g in modern.values() for ring in rings(g) for a,b in zip(ring,ring[1:])}
    proposed={}; diagnostics={}
    from shapely.ops import nearest_points
    for key,issues in affected.items():
        primary=groups[key][0]
        old=list(map(tuple,primary['old'])); new=list(map(tuple,primary['new']))
        covered={h for p in groups[key] for h in p['consumers']}
        peer_hashes={h for x in issues.values() for h in x['hashes']}-covered
        patches=[]; info=[]
        for h in peer_hashes:
            g=geos[h]; boundary=g.boundary
            ends=np.asarray([old[0],old[-1]])
            nearest=np.asarray([nearest_points(sh.Point(p),boundary)[1].coords[0] for p in ends])
            d=np.linalg.norm(project(ends)-project(nearest),axis=1)
            if min(d)>.5:continue
            route=matching_route(g,old,project,endpoint_limit=.1)
            detail=dict(hash=h,periods=uses[h],endpointDistancePx=list(map(float,d)),matched=bool(route))
            if route:
                detail['counterpart']=route
                if h in eligible and not path_edges(route)&modern_edges:
                    replacement=anchored_replacement(route,new)
                    if route!=replacement:
                        patches.append(dict(old=route,new=replacement,consumers=[h],kind='shared-retry',groupId=key,origin=primary['origin']))
                else:detail['preserved']='modern-or-active-path'
            info.append(detail)
        proposed[key]=patches;diagnostics[key]=info
    wanted={e for patches in proposed.values() for p in patches for e in path_edges(p['old'])}
    index=consumers_index(geos,wanted)
    byshape=defaultdict(list)
    for key,items in groups.items():
        if key in affected:continue
        for p in items:
            for h in p['consumers']:byshape[h].append(p)
    accepted=[p for key,items in groups.items() if key not in affected for p in items]
    fixed=0;queued=[]
    for key,issues in affected.items():
        patches=proposed[key]; new_patches={}; blocked=False
        for p in patches:
            owners,partial=exact_consumers(p['old'],index)
            if not owners or partial or not owners<=eligible:
                blocked=True;break
            new_patches[digest(p['old'])]=dict(p,consumers=sorted(owners))
        items=groups[key]+list(new_patches.values())
        if not new_patches:blocked=True
        local=defaultdict(list)
        for p in items:
            for h in p['consumers']:local[h].append(p)
        if not blocked:
            for h,pp in local.items():
                occupied=set()
                for p in byshape[h]+pp:
                    es=path_edges(list(map(tuple,p['old'])))
                    if occupied&es:blocked=True;break
                    occupied.update(es)
                if blocked:break
                try:rebuild(geos[h],[(list(map(tuple,p['old'])),list(map(tuple,p['new']))) for p in byshape[h]+pp])
                except ValueError:blocked=True;break
        if blocked:
            queued.append(dict(groups[key][0],reason='parent-child-route-mismatch',issues=list(issues.values()),counterpartDiagnostics=diagnostics[key],groupPatches=groups[key]))
            continue
        accepted.extend(items)
        for h,pp in local.items():byshape[h].extend(pp)
        fixed+=1
    proof['paths']=accepted;proof['retryPaths'].extend(queued)
    write_gzip(checkpoint,proof)
    print('gap counterpart proposals',fixed,'groups; remaining',len(queued),'groups; assembled',len(accepted),'paths',flush=True)


def extend_common_route(geometry,path,reference,project):
    """Extend a mismatched short path to common vertices on its source coast."""
    refs=[ring[:-1] for ring in rings(reference)]
    vertices={p for ring in refs for p in ring}
    expected=path_edges(path)
    for ring in rings(geometry):
        if not expected<=path_edges(ring):continue
        seq=ring[:-1];n=len(seq)
        for i,p in enumerate(seq):
            if p!=path[0]:continue
            for step in (1,-1):
                if [seq[(i+step*k)%n] for k in range(len(path))]!=path:continue
                j=(i+step*(len(path)-1))%n
                left=next((seq[(i-step*k)%n] for k in range(min(n,600)) if seq[(i-step*k)%n] in vertices),None)
                right=next((seq[(j+step*k)%n] for k in range(min(n,600)) if seq[(j+step*k)%n] in vertices),None)
                if left is None or right is None or left==right:continue
                a=seq.index(left);b=seq.index(right);count=((b-a)*step)%n
                if not count or count>1000:continue
                extended=[seq[(a+step*k)%n] for k in range(count+1)]
                source=sh.LineString(project(np.asarray(extended)))
                options=[]
                for ref in refs:
                    if left not in ref or right not in ref:continue
                    a0=ref.index(left);b0=ref.index(right);m=len(ref)
                    for direction in (1,-1):
                        span=((b0-a0)*direction)%m
                        if not span or span>1000:continue
                        replacement=[ref[(a0+direction*k)%m] for k in range(span+1)]
                        target=sh.LineString(project(np.asarray(replacement)))
                        if .3<=target.length/source.length<=3:
                            options.append((source.hausdorff_distance(target),replacement))
                if options:
                    distance,replacement=min(options,key=lambda x:x[0])
                    return extended,replacement,distance
    return None


def authority_retry(reader,compare,revision,checkpoint):
    """Use the confirmed contemporaneous counterpart instead of re-smoothing it."""
    proof=read_gzip(checkpoint)
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows);eligible={h for h in hist if len(hist[h])==len(uses[h])}
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    targets=proof['retryPaths'];wanted={e for p in targets for e in path_edges(list(map(tuple,p['old'])))}
    index=consumers_index(geos,wanted)
    proposals=[];remaining=[]
    for item in targets:
        old=list(map(tuple,item['old']));group,partial=exact_consumers(old,index)
        key=digest(old);source_owners={p[0] for p in item.get('periods',[])}
        peers=[h for h in item.get('peers',[]) if h in geos]
        if not group or not group<=eligible or not peers:
            remaining.append(item);continue
        # Finland's 1811–1920 exterior is a confirmed contemporary child
        # boundary. It is authoritative for the Russian imperial outer coast
        # in the periods represented by these Gulf of Finland candidates.
        fin=[h for h in peers if any(i=='FIN' and f=='1811-12-23' for i,f,t in uses[h])]
        if fin and 'RUS' in source_owners and any(i=='RUS' and f.startswith('1917') for h in group for i,f,_ in uses[h]):
            reference=geos[fin[0]];classes=defaultdict(set);distances=[];fail=False
            for h in group:
                match=extend_common_route(geos[h],old,reference,project)
                if not match:fail=True;break
                extended,new,distance=match
                # Exact common terminal vertices delimit the same confirmed
                # exterior coast. A large disagreement is reviewed rather
                # than treated as an arbitrary nearby-border match.
                limit=max(1.5,item.get('sourceAuditDistance',0)+.02)
                if distance>limit:fail=True;break
                classes[(tuple(extended),tuple(new))].add(h);distances.append(distance)
            if not fail:
                patches=[dict(old=list(a),new=list(b),consumers=sorted(hs),groupId=key,kind='confirmed-finland-exterior-reuse',origin=item['origin']) for (a,b),hs in classes.items() if a!=b]
                if patches:proposals.append((item,patches,max(distances)));continue
        # A numerical duplicate of the same Caspian source path is neither
        # a separate country boundary nor a reason to keep two coordinate
        # encodings. Extend both variants to exact shared terminal vertices.
        if peers and all(any(i=='RUS' for i,_,_ in uses[h]) for h in peers):
            ref=geos[peers[0]];match=extend_common_route(geos[next(iter(group))],old,ref,project)
            if match and match[2]<1e-6:
                extended,canonical_path,distance=match
                # The reference is an already stored geometrically identical
                # route. Copy it as a whole, retaining its source vertices.
                classes=defaultdict(set);fail=False
                for h in group:
                    m=extend_common_route(geos[h],old,ref,project)
                    if not m or m[1]!=canonical_path or m[2]>1e-6:fail=True;break
                    classes[tuple(m[0])].add(h)
                if not fail:
                    patches=[dict(old=list(a),new=canonical_path,consumers=sorted(hs),groupId=key,kind='exact-caspian-reference-reuse',origin=item['origin']) for a,hs in classes.items() if list(a)!=canonical_path]
                    if patches:proposals.append((item,patches,distance));continue
        remaining.append(dict(item,reason='unresolved-authority-junction'))
    # All exact consumers of an extended path must participate. If an earlier
    # curve proposal is wholly superseded, publish the authoritative run once.
    extra={e for _,patches,_ in proposals for p in patches for e in path_edges(p['old'])}
    ix=consumers_index(geos,extra)
    paths=proof['paths'];settled=[]
    for item,patches,distance in proposals:
        blocked=False;coverage=defaultdict(set)
        for p in patches:
            owners,partial=exact_consumers(p['old'],ix)
            if not owners or not owners<=eligible:blocked=True;break
            p['consumers']=sorted(owners)
            for h in owners:coverage[h].update(path_edges(p['old']))
        if not blocked:
            for p in patches:
                # An exterior source run can contain long stretches already
                # shared with other dates. Only a removed edge requires all
                # its consumers to take part in this replacement.
                for e in path_edges(p['old'])-path_edges(p['new']):
                    if any(e not in coverage[h] for h in ix[e]):blocked=True;break
                if blocked:break
        conflicts={p['groupId'] for p in paths for h in p['consumers'] if path_edges(list(map(tuple,p['old'])))&coverage.get(h,set())}
        for p in paths:
            if p['groupId'] in conflicts and any(not path_edges(list(map(tuple,p['old'])))<=coverage.get(h,set()) for h in p['consumers']):blocked=True
        if blocked:
            remaining.append(dict(item,reason='authority-partial-consumer',extendedPatches=patches,distancePx=distance));continue
        candidate=[p for p in paths if p['groupId'] not in conflicts]+patches
        byshape=defaultdict(list)
        for p in candidate:
            for h in p['consumers']:
                if h in coverage:byshape[h].append((list(map(tuple,p['old'])),list(map(tuple,p['new']))))
        errors={}
        for h,pp in byshape.items():
            try:rebuild(geos[h],pp)
            except ValueError as exc:errors[h]=str(exc)
        if errors:
            remaining.append(dict(item,reason='authority-ring-collision',detail=errors,extendedPatches=patches));continue
        paths=candidate
        settled.append(dict(item,reason='verified-authority-path',resolution='repaired',supersededGroups=sorted(conflicts),distancePx=distance))
    proof['paths']=paths;proof['retryPaths']=remaining
    proof.setdefault('reviewedRetryPaths',[]).extend(settled)
    write_gzip(checkpoint,proof)
    print('authority repairs',len(settled),'remaining',len(remaining),'paths',len(paths),flush=True)


def add_finland_authority_targets(checkpoint,ledger_path,audit_path):
    """Collapse the inspected Finnish coastal candidates to unique source runs."""
    proof=read_gzip(checkpoint);ledger=read_gzip(ledger_path);review=read_gzip(audit_path)
    original={digest(x['old']):x for x in ledger['retryPaths'] if x.get('origin')=='previous-127'}
    coverage=defaultdict(set)
    for p in proof['paths']:
        if p['kind']!='confirmed-finland-exterior-reuse':continue
        for h in p['consumers']:coverage[h].update(path_edges(list(map(tuple,p['old']))))
    groups=defaultdict(list)
    for x in review:
        if x['status']=='matched':groups[digest(x['new'])].append(x)
    targets=[];existing={digest(x['old']) for x in proof['retryPaths']}
    for group in groups.values():
        def primary(item):return {x['currentHash'] for x in item['currentBindings'] if x.get('currentHash') and x['sourceHash'] in item['consumers']}
        unresolved=[]
        for x in group:
            item=original[x['id']];es=path_edges(list(map(tuple,item['old'])))
            owners=primary(item)
            if owners and all(es<=coverage[h] for h in owners):continue
            unresolved.append(x)
        if not unresolved:continue
        chosen=max(unresolved,key=lambda x:len(primary(original[x['id']])))
        item=original[chosen['id']];own=primary(item)
        current={x['currentHash'] for x in item['currentBindings'] if x.get('currentHash')}
        data=dict(item,consumers=sorted(own),peers=sorted(current-own),sourceAuditDistance=max(x['distance'] for x in group),authorityCandidateIds=[x['id'] for x in group])
        if chosen['id'] in existing:
            for i,p in enumerate(proof['retryPaths']):
                if digest(p['old'])==chosen['id']:proof['retryPaths'][i]=dict(p,sourceAuditDistance=data['sourceAuditDistance'],authorityCandidateIds=data['authorityCandidateIds'])
        else:targets.append(data)
    proof['retryPaths'].extend(targets)
    proof['finlandAuthorityAudit']=[dict(id=x['id'],status=x['status'],distance=x.get('distance')) for x in review]
    write_gzip(checkpoint,proof)
    print('Finnish authority review added',len(targets),'unique runs',flush=True)


def canonical_precision_paths(geos,modern,eligible,patch):
    """Normalize numeric coordinate copies across every dated ring consumer."""
    before=list(map(tuple,patch['old']));after=list(map(tuple,patch['new']))
    if len(before)!=len(after):return []
    changed={a:b for a,b in zip(before,after) if a!=b}
    if not changed or any(np.linalg.norm(np.asarray(a)-b)>1e-10 for a,b in changed.items()):return []
    modern_vertices={p for g in modern.values() for ring in rings(g) for p in ring if p in changed or p in changed.values()}
    for a,b in list(changed.items()):
        if a in modern_vertices:
            if b in modern_vertices:return []
            del changed[a];changed[b]=a
    groups=defaultdict(set)
    for h,g in geos.items():
        for ring in rings(g):
            seq=ring[:-1];n=len(seq);indexes=[i for i,p in enumerate(seq) if p in changed]
            if not indexes:continue
            if h not in eligible or len(indexes)>=n-1:return []
            start=next(i for i in indexes if seq[(i-1)%n] not in changed)
            ordered=[(start+k)%n for k in range(n)]
            for run in segments([seq[i] in changed for i in ordered]):
                a,b=int(run[0]),int(run[-1]);old=[seq[ordered[(j)%n]] for j in range(a-1,b+2)]
                new=[changed.get(p,p) for p in old]
                groups[tuple(old),tuple(new)].add(h)
    return [dict(old=list(a),new=list(b),consumers=sorted(hs)) for (a,b),hs in groups.items()]


def complete_authority_partials(reader,compare,revision,checkpoint):
    """Include only the missing consumers of actually changed source edges."""
    proof=read_gzip(checkpoint)
    rows,uses,modern,geos=current_rows(reader,compare,revision,True)
    hist=bindings(rows);eligible={h for h in hist if len(hist[h])==len(uses[h])}
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    remaining=[];settled=[];paths=proof['paths']
    for item in proof['retryPaths']:
        key=digest(item['old']);seed=item.get('extendedPatches',[])
        if not seed:
            remaining.append(item);continue
        source=[h for h in item.get('peers',[]) if h in geos and any(i=='FIN' and f=='1811-12-23' for i,f,_ in uses[h])]
        if source:
            ref=geos[source[0]];patches=seed[:];blocked=False
            diagnostics=[]
            for attempt in range(3):
                wanted={e for p in patches for e in path_edges(list(map(tuple,p['old'])))}
                ix=consumers_index(geos,wanted)
                coverage=defaultdict(set);missing=defaultdict(set)
                for p in patches:
                    old=list(map(tuple,p['old']));new=list(map(tuple,p['new']))
                    owners,_=exact_consumers(old,ix)
                    if not owners or not owners<=eligible:blocked=True;break
                    p['consumers']=sorted(owners)
                    for h in owners:coverage[h].update(path_edges(old))
                if blocked:break
                for p in patches:
                    for e in path_edges(list(map(tuple,p['old'])))-path_edges(list(map(tuple,p['new']))):
                        for h in ix[e]:
                            if e not in coverage[h]:missing[h].add(e)
                if not missing:break
                diagnostics.append(dict(attempt=attempt,consumers=[dict(hash=h,periods=uses[h],edges=len(es)) for h,es in missing.items()]))
                if any(h not in eligible for h in missing):
                    item['immutablePartialConsumers']=[dict(hash=h,periods=uses[h]) for h in missing if h not in eligible]
                    blocked=True;break
                added=[]
                for h,es in missing.items():
                    for ring in rings(geos[h]):
                        mask=[edge(a,b) in es for a,b in zip(ring,ring[1:])]
                        for run in segments(mask):
                            seq=ring[run[0]:run[-1]+2]
                            match=extend_common_route(geos[h],seq,ref,project)
                            if not match and 'RUS' in modern and any(i=='RUS' for i,_,_ in uses[h]):
                                # The post-1940 Russian coast has different
                                # historical land junctions. Reuse the source
                                # vertices only where the contemporaneous
                                # Finnish line and modern Russian line agree.
                                a=trim_reference(seq,matching_route(ref,seq,project,.22),project)
                                b=trim_reference(seq,matching_route(modern['RUS'],seq,project,.22),project)
                                if a is not None and a==b and len(a)>2:match=(seq,a,sh.LineString(project(np.asarray(seq))).hausdorff_distance(sh.LineString(project(np.asarray(a)))))
                            if not match or match[2]>max(1.5,item.get('sourceAuditDistance',0)+.02):
                                diagnostics[-1].setdefault('unmatched',[]).append(dict(hash=h,path=seq,distance=match[2] if match else None))
                                blocked=True;break
                            a,b,d=match
                            if a!=b:added.append(dict(old=a,new=b,consumers=[h],groupId=key,kind='confirmed-finland-exterior-reuse',origin=item['origin']))
                        if blocked:break
                    if blocked:break
                if blocked or not added:blocked=True;break
                patches.extend(added)
            else:blocked=True
            if blocked:
                remaining.append(dict(item,reason='unresolved-partial-authority-consumers',partialDiagnostics=diagnostics));continue
        else:
            patches=canonical_precision_paths(geos,modern,eligible,seed[0])
            if not patches:
                remaining.append(dict(item,reason='unresolved-precision-consumers'));continue
            for p in patches:p.update(groupId=key,kind='exact-caspian-coordinate-reuse',origin=item['origin'])
        # Consolidate duplicated and entirely contained replacements per
        # consumer. The same immutable reference path is reused in each.
        byshape=defaultdict(list)
        for p in patches:
            p['old']=list(map(tuple,p['old']));p['new']=list(map(tuple,p['new']))
            for h in p['consumers']:byshape[h].append(p)
        unique=defaultdict(set);blocked=False;coverage=defaultdict(set)
        for h,pp in byshape.items():
            selected=[];occupied=set()
            for p in sorted(pp,key=lambda x:-len(x['old'])):
                es=path_edges(p['old'])
                if es<=occupied:continue
                if es&occupied:blocked=True;break
                occupied.update(es);selected.append(p)
            if blocked:break
            for p in selected:unique[tuple(p['old']),tuple(p['new'])].add(h)
            coverage[h]=occupied
        if blocked:
            remaining.append(dict(item,reason='overlapping-extended-authority-runs'));continue
        final=[dict(old=list(a),new=list(b),consumers=sorted(hs),groupId=key,kind=patches[0]['kind'],origin=item['origin']) for (a,b),hs in unique.items()]
        conflicts={p['groupId'] for p in paths for h in p['consumers'] if path_edges(list(map(tuple,p['old'])))&coverage.get(h,set())}
        if any(p['groupId'] in conflicts and any(not path_edges(list(map(tuple,p['old'])))<=coverage.get(h,set()) for h in p['consumers']) for p in paths):
            remaining.append(dict(item,reason='authority-overlaps-existing-verified-run',extendedPatches=final));continue
        candidate=[p for p in paths if p['groupId'] not in conflicts]+final
        errors={};byshape=defaultdict(list)
        for p in candidate:
            for h in p['consumers']:
                if h in coverage:byshape[h].append((list(map(tuple,p['old'])),list(map(tuple,p['new']))))
        for h,pp in byshape.items():
            try:rebuild(geos[h],pp)
            except ValueError as exc:errors[h]=str(exc)
        if errors:
            remaining.append(dict(item,reason='partial-authority-ring-error',detail=errors,extendedPatches=final));continue
        paths=candidate;settled.append(dict(item,reason='verified-authority-path',resolution='repaired',supersededGroups=sorted(conflicts)))
    proof['paths']=paths;proof['retryPaths']=remaining;proof.setdefault('reviewedRetryPaths',[]).extend(settled)
    write_gzip(checkpoint,proof)
    print('completed missing authority consumers',len(settled),'remaining',len(remaining),'paths',len(paths),flush=True)
