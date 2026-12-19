"""Opt-in inventory of dated display geometry defects, before water masking."""
import hashlib
import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
import numpy as np
import shapely as sh
from history_arcs import rings, digest


@lru_cache(maxsize=2)
def read_inventory(path, modified_ns):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def defects(geometry, project, modern_edges, with_paths=False):
    """Report suspicious runs in 1:10M CSS pixels, preserving source coordinates."""
    for ring in rings(geometry):
        a = np.asarray(ring)
        if len(a) < 4:
            continue
        xy = project(a)
        delta = np.diff(xy, axis=0)
        length = np.linalg.norm(delta, axis=1)
        if not len(length):
            continue
        before = np.roll(delta, 1, axis=0)
        prev = np.roll(length, 1)
        denom = prev * length
        cosine = np.divide(np.sum(before * delta, axis=1), denom,
                           out=np.ones_like(length), where=denom > 0)
        turns = np.degrees(np.arccos(np.clip(cosine, -1, 1)))
        known = np.array([tuple(sorted((p, q))) in modern_edges
                          for p, q in zip(ring, ring[1:])])
        # Exclude long legal corners and reference-confirmed segments.
        sharp = (turns > 65) & (np.minimum(prev, length) < .55)
        sharp &= ~(known & np.roll(known, 1))
        tiny = (length < .08) & ~known
        dense = np.convolve(tiny.astype(int), np.ones(9, dtype=int), mode='same') >= 6 if len(tiny) >= 9 else np.zeros_like(tiny)
        spike = (turns > 150) & (np.minimum(prev, length) < 1.0)
        mask = sharp | dense | spike
        indices = np.flatnonzero(mask)
        if not len(indices):
            continue
        splits = np.split(indices, np.flatnonzero(np.diff(indices) > 5) + 1)
        for group in splits:
            lo, hi = max(0, int(group[0])-2), min(len(ring)-1, int(group[-1])+3)
            seq = ring[lo:hi+1]
            if len(seq) < 2:
                continue
            item=dict(kind='angular-or-dense', arc=digest(seq),
                      bounds=list(sh.LineString(seq).bounds),
                      vertices=len(seq), maxTurn=round(float(turns[group].max()), 1),
                      tiny=int(tiny[group].sum()))
            yield (item,seq) if with_paths else item


def lake_holes(geometry, view, waters):
    """Identify explicit interior rings covered predominantly by known water."""
    for original, projected in zip(sh.get_parts(geometry), sh.get_parts(view)):
        for ring, screen in zip(original.interiors, projected.interiors):
            hole, shown = sh.Polygon(ring), sh.Polygon(screen)
            if not shown.is_valid or shown.area <= 0:
                continue
            ids = waters.query(shown, predicate='intersects')
            if not len(ids):
                continue
            water = sh.union_all(waters.geometries[ids])
            fraction = shown.intersection(water).area / shown.area
            if fraction >= .8:
                yield hole, float(fraction)


def write_inventory(path, report):
    path=Path(path)
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(report,separators=(',',':')),encoding='utf-8')
    temp.replace(path)


def bindings(rows):
    result = defaultdict(list)
    for row in rows:
        for start, end, key in row['geo']:
            if end and end < '2026-01-01':
                result[key].append((row['id'], start, end))
    return result


def run(reader, compare, revision, output):
    catalog, reader.assets = reader.base_catalog(revision)
    reader.packs = {}
    rows = catalog['rows']
    uses = bindings(rows)
    waters = compare.fixed_water(reader.payload[1], reader.lakejs)
    project = lambda a: np.column_stack(reader.proj.transform(*a.T)) / reader.U
    modern = {}
    modern_edges = set()
    reference_keys=[]
    results = {}
    repairs = {}
    from history_arcs import edges
    with reader.Reader(revision) as reader.db:
        for row in rows:
            record = compare.active(row['geo'], '2026-01-01')
            if record and compare.active(row['life'], '2026-01-01'):
                g = reader.original(record[2])
                modern[row['id']] = g
                reference_keys.append((row['id'],record[2]))
                modern_edges.update(tuple(sorted(e)) for e in edges(g))
        modern_signature=hashlib.sha256(json.dumps([sorted(reference_keys),catalog['modern'],'quality-profile-v1'],separators=(',',':')).encode()).hexdigest()
        signature=hashlib.sha256(json.dumps([modern_signature,[(row['id'],row['geo'],row['parents']) for row in rows]],separators=(',',':')).encode()).hexdigest()
        prior={}
        existing=Path(output)
        if existing.exists():
            prior=read_inventory(existing,existing.stat().st_mtime_ns)
            if prior.get('signature')==signature and prior.get('scanned')==sorted(uses) and existing.with_suffix('.geojson.gz').exists():
                print('Reused audit',len(uses),flush=True)
                prior['revision']=revision
                write_inventory(output,prior)
                return
        modern_tree=sh.STRtree(list(modern.values()))
        # Use WGS84 bounds to filter other dated polygons before loading them.
        bounds = {}
        all_uses = defaultdict(list)
        for row in rows:
            for f,t,h in row['geo']:
                all_uses[h].append((row['id'], f, t or '9999-12-31'))
        for h in all_uses:
            bounds[h] = reader.original(h).bounds
        keys = list(bounds)
        tree = sh.STRtree([sh.box(*bounds[h]) for h in keys])
        by_id = {row['id']: row for row in rows}
        # A parent or its children may share the same territorial envelope.
        def related(owner, peer, f, t):
            return any(p == peer and a <= t and (b or '9999-12-31') >= f
                       for a,b,p,*_ in by_id[owner]['parents'])
        for index, (h, periods) in enumerate(uses.items()):
            g = reader.original(h)
            view = sh.transform(g, project)
            if prior.get('modernSignature')==modern_signature and h in prior.get('scanned',[]):
                problems=[x for x in prior.get('results',{}).get(h,{}).get('issues',[]) if x['kind']=='angular-or-dense']
            else:
                problems=list(defects(g, project, modern_edges))
            if not g.is_valid:
                problems.append(dict(kind='invalid', reason=sh.is_valid_reason(g), bounds=g.bounds))
            for hole, fraction in lake_holes(g, view, waters):
                candidate = dict(kind='lake-hole', bounds=hole.bounds, waterFraction=round(fraction, 4))
                reference=sh.union_all([modern_tree.geometries[j].intersection(hole) for j in modern_tree.query(hole,predicate='intersects')])
                allowed = g.is_valid and fraction >= .98 and reference.covers(hole)
                for owner, f, t in periods:
                    # Historical enclosure and absence of any other coeval owner
                    # determine coverage, irrespective of the modern successor.
                    if any(parent and a<=t and (b or '9999-12-31')>=f for a,b,parent,*_ in by_id[owner]['parents']):
                        allowed=False
                    if not allowed:
                        break
                    for j in tree.query(hole):
                        k = keys[j]
                        if k == h:
                            continue
                        if not any(peer != owner and a <= t and b >= f
                                   and not related(owner,peer,f,t) and not related(peer,owner,f,t)
                                   for peer,a,b in all_uses[k]):
                            continue
                        if hole.intersection(reader.original(k)).area > 1e-15:
                            allowed = False
                            break
                candidate['auto'] = bool(allowed)
                problems.append(candidate)
                if allowed:
                    repairs.setdefault(h, []).append(hole)
            if problems:
                results[h] = dict(periods=periods, issues=problems)
            if index % 100 == 0:
                print(f'{index}/{len(uses)}', flush=True)
        features = []
        for h, holes in repairs.items():
            old = reader.original(h)
            new = old.union(sh.union_all(holes))
            if not new.is_valid or not new.covers(old):
                continue
            for owner, f, t in uses[h]:
                features.append(dict(type='Feature',properties=dict(entity=owner,validFrom=f,validTo=t),
                                     geometry=json.loads(sh.to_geojson(new))))
    import gzip
    output = Path(output)
    with gzip.open(output.with_suffix('.geojson.gz'),'wt',encoding='utf-8',compresslevel=3) as fp:
        json.dump(dict(type='FeatureCollection',features=features),fp,separators=(',',':'))
    write_inventory(output,dict(revision=revision,uniqueShapes=len(uses),reference=catalog['modern'],
                                      results=results,automatic=len(features),signature=signature,modernSignature=modern_signature,scanned=sorted(uses)))
    print('unique',len(uses),'flagged',len(results),'automatic',len(features),flush=True)


def coastal_lake_inventory(reader, compare, revision, output):
    """Restore missing enclosed/lagoon territory using exact current land faces."""
    import gzip
    from pyproj import Transformer
    report = json.loads(Path(output).read_text(encoding='utf-8'))
    if report['revision'] != revision:
        raise ValueError('Audit revision changed')
    for value in report['results'].values():
        value['issues']=[issue for issue in value['issues'] if issue['kind']!='coastal-lake-gap']
    catalog, reader.assets = reader.base_catalog(revision)
    rows = catalog['rows']
    uses = bindings(rows)
    reader.packs = {}
    waters = compare.fixed_water(reader.payload[1], reader.lakejs)
    project = lambda a: np.column_stack(reader.proj.transform(*a.T))/reader.U
    inverse = Transformer.from_crs(8857,4326,always_xy=True)
    unproject = lambda a: np.column_stack(inverse.transform(*(a*reader.U).T))
    owners = defaultdict(list)
    by_id = {row['id']:row for row in rows}
    with reader.Reader(revision) as reader.db:
        modern = []
        for row in rows:
            now = compare.active(row['geo'],'2026-01-01')
            if now and compare.active(row['life'],'2026-01-01'):
                modern.extend(sh.get_parts(reader.original(now[2])))
            for f,t,h in row['geo']:
                owners[h].append((row['id'],f,t or '9999-12-31'))
        gmap = {h:reader.original(h) for h in owners}
        keys = list(gmap)
        tree = sh.STRtree([sh.box(*gmap[h].bounds) for h in keys])
        modern_tree = sh.STRtree(modern)
        contexts = {}
        def context(k):
            if k not in contexts:
                water = waters.geometries[k]
                wgs = sh.transform(water,unproject)
                clip = sh.box(*wgs.buffer(.03).bounds)
                parts = [modern[j].intersection(clip) for j in modern_tree.query(clip,predicate='intersects')]
                land = sh.union_all(parts)
                contexts[k] = water,clip,land
            return contexts[k]
        def safe(gap,h,periods):
            for owner,f,t in periods:
                for j in tree.query(gap):
                    other = keys[j]
                    if other == h:
                        continue
                    for peer,a,b in owners[other]:
                        if owner == peer or a > t or b < f:
                            continue
                        # Any overlapping contemporaneous territory or parent
                        # change requires an explicit paired review.
                        if gmap[other].intersection(gap).area > 1e-13:
                            return False
                # Avoid leaving a hole in a dependent parent envelope.
                if any(parent and a<=t and (b or '9999-12-31')>=f
                       for a,b,parent,*_ in by_id[owner]['parents']):
                    return False
            return True
        features=[]
        corrected={}
        for index,(h,periods) in enumerate(uses.items()):
            g=gmap[h]
            if not g.is_valid:
                continue
            view=sh.transform(g,project)
            view_boundary=view.boundary
            holes=[]
            for k in waters.query(view_boundary,predicate='dwithin',distance=.15):
                w,clip,land=context(int(k))
                if w.area<.05 or view.intersection(w).area>=.99*w.area:
                    continue
                for gap in sh.get_parts(land-g.intersection(clip)):
                    if gap.geom_type!='Polygon' or gap.area<1e-9 or gap.intersects(clip.boundary):
                        continue
                    screen=sh.transform(gap,project)
                    if not screen.is_valid:
                        continue
                    if not screen.area:
                        continue
                    fraction=screen.intersection(w).area/screen.area
                    contact=gap.boundary.intersection(g.boundary).length/gap.length
                    if fraction<.85 or contact<.25:
                        continue
                    auto=fraction>=.95 and contact>=.75 and safe(gap,h,periods)
                    if any(owner=='NLD' and f<'1932-05-28' for owner,f,t in periods):
                        auto=False
                    issue=dict(kind='coastal-lake-gap',bounds=list(gap.bounds),
                               waterFraction=round(fraction,4),contact=round(contact,4),auto=auto)
                    report['results'].setdefault(h,dict(periods=periods,issues=[]))['issues'].append(issue)
                    if auto:
                        holes.append(gap)
            if holes:
                new=g.union(sh.union_all(holes))
                if new.is_valid and new.covers(g):
                    corrected[h]=new
                    print('repair',periods[0],len(holes),flush=True)
            if index%100==0:
                print('water',index,len(uses),flush=True)
        for h,g in corrected.items():
            for owner,f,t in uses[h]:
                features.append(dict(type='Feature',properties=dict(entity=owner,validFrom=f,validTo=t),
                                     geometry=json.loads(sh.to_geojson(g))))
    destination=Path(output).with_suffix('.geojson.gz')
    combined={}
    if destination.exists():
        with gzip.open(destination,'rt',encoding='utf-8') as fp:
            for feature in json.load(fp)['features']:
                p=feature['properties']
                combined[(p['entity'],p['validFrom'],p['validTo'])]=feature
    for feature in features:
        p=feature['properties']
        key=(p['entity'],p['validFrom'],p['validTo'])
        if key in combined:
            old=sh.from_geojson(json.dumps(combined[key]['geometry']))
            new=sh.from_geojson(json.dumps(feature['geometry']))
            merged=old.union(new)
            if not merged.is_valid:raise ValueError('Combined water repairs invalid')
            feature['geometry']=json.loads(sh.to_geojson(merged))
        combined[key]=feature
    features=list(combined.values())
    with gzip.open(destination,'wt',encoding='utf-8',compresslevel=3) as fp:
        json.dump(dict(type='FeatureCollection',features=features),fp,separators=(',',':'))
    report['automatic']=len(features)
    write_inventory(output,report)
    print('coastal repair records',len(features),flush=True)

def legacy_inventory(reader, compare, revision, old_revision, output):
    report = json.loads(Path(output).read_text(encoding='utf-8'))
    if report['revision'] != revision:
        raise ValueError('Audit revision changed')
    from history_arcs import edges
    def reference_edges(rev):
        catalog, reader.assets = reader.base_catalog(rev)
        reader.packs = {}
        out = set()
        with reader.Reader(rev) as reader.db:
            for row in catalog['rows']:
                record = compare.active(row['geo'], '2026-01-01')
                if record and compare.active(row['life'], '2026-01-01'):
                    out.update(tuple(sorted(e)) for e in edges(reader.original(record[2])))
        return out
    old = reference_edges(old_revision) - reference_edges(revision)
    for value in report['results'].values():
        value['issues']=[e for e in value['issues'] if e['kind']!='legacy-modern']
    catalog, reader.assets = reader.base_catalog(revision)
    reader.packs = {}
    uses = bindings(catalog['rows'])
    with reader.Reader(revision) as reader.db:
        for h, periods in uses.items():
            g = reader.original(h)
            issues = []
            for ring in rings(g):
                mask = np.array([tuple(sorted(e)) in old for e in zip(ring,ring[1:])])
                idx = np.flatnonzero(mask)
                if not len(idx):
                    continue
                for run in np.split(idx,np.flatnonzero(np.diff(idx)>1)+1):
                    seq = ring[run[0]:run[-1]+2]
                    issues.append(dict(kind='legacy-modern',arc=digest(seq),
                                       bounds=list(sh.LineString(seq).bounds),segments=len(run)))
            if issues:
                report['results'].setdefault(h,dict(periods=periods,issues=[]))['issues'].extend(issues)
    report['comparisonRevision'] = old_revision
    write_inventory(output,report)
    print('legacy flagged shapes',sum(any(x['kind']=='legacy-modern' for x in v['issues']) for v in report['results'].values()),flush=True)

def aligned_paths(old, current, project, limit=.22):
    """Yield complete old-modern paths anchored in the verified modern edition."""
    refs=list(rings(sh.orient_polygons(current)))
    lookup=defaultdict(list)
    for k,ref in enumerate(refs):
        for j,point in enumerate(ref[:-1]):
            lookup[point].append((k,j))
    for ring in rings(sh.orient_polygons(old)):
        anchors=[(i,lookup[p][0]) for i,p in enumerate(ring[:-1]) if len(lookup[p])==1]
        for (i,(k,j)),(end,(other,last)) in zip(anchors,anchors[1:]):
            if k!=other or last==j:
                continue
            ref=refs[k][:-1]
            n=len(ref)
            count=(last-j)%n
            previous=ring[i:end+1]
            if min(count,n-count)>1000 or len(previous)>1000:
                continue
            replacement=([ref[t%n] for t in range(j,j+count+1)] if count<=n-count
                         else [ref[t%n] for t in range(j,j-(n-count)-1,-1)])
            if previous==replacement:
                continue
            a=sh.LineString(project(np.asarray(previous)))
            b=sh.LineString(project(np.asarray(replacement)))
            if a.length==0 or b.length==0 or not .8<=b.length/a.length<=1.25:
                continue
            if a.hausdorff_distance(b)<=limit:
                yield previous,replacement


def reuse_reference(reader, compare, revision, old_revision, output):
    """Apply proven shared old-modern paths once, including every dated consumer."""
    import gzip
    from history_arcs import edges,replace,canonical
    def catalog(rev):
        cat,reader.assets=reader.base_catalog(rev)
        reader.packs={}
        rows=cat['rows']
        with reader.Reader(rev) as reader.db:
            current={}
            for row in rows:
                a=compare.active(row['geo'],'2026-01-01')
                if a and compare.active(row['life'],'2026-01-01'):
                    current[row['id']]=reader.original(a[2])
        return rows,current
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    previous,old=catalog(old_revision)
    rows,modern=catalog(revision)
    proposals={}
    conflict=set()
    for owner in old.keys()&modern.keys():
        for a,b in aligned_paths(old[owner],modern[owner],project):
            key=digest(a)
            if tuple(a)!=canonical(a):
                a,b=a[::-1],b[::-1]
            if key in proposals and proposals[key]!=(a,b):
                conflict.add(key)
            proposals[key]=(a,b)
    for k in conflict:
        proposals.pop(k,None)
    return apply_replacements(reader,rows,revision,proposals,output)


def apply_replacements(reader, rows, revision, proposals, output, geos=None):
    import gzip
    from history_arcs import edges,replace    # Index only proposed path edges. Every live and historical shape is
    # searched, including modern open bindings which must be protected.
    def edge_key(a,b):return tuple(sorted((a,b)))
    edge_index=defaultdict(set)
    wanted={}
    for k,(old_path,new_path) in proposals.items():
        wanted[k]={edge_key(a,b) for a,b in zip(old_path,old_path[1:])}
        for e in wanted[k]:edge_index[e].add(k)
    all_uses=defaultdict(list)
    for row in rows:
        for f,t,h in row['geo']:
            all_uses[h].append((row['id'],f,t))
    hist=bindings(rows)
    if geos is None:
        _,reader.assets=reader.base_catalog(revision)
        reader.packs={}
        with reader.Reader(revision) as reader.db:
            geos={h:reader.original(h) for h in all_uses}
    consumers=defaultdict(set)
    blocked=set()
    for h,g in geos.items():
        seen=defaultdict(set)
        for a,b in edges(g):
            e=edge_key(a,b)
            for k in edge_index.get(e,()):
                seen[k].add(e)
        for k,subset in seen.items():
            if subset!=wanted[k] or h not in hist or len(hist[h])!=len(all_uses[h]):
                blocked.add(k)
            else:
                consumers[k].add(h)
    keys=list(geos)
    tree=sh.STRtree([sh.box(*geos[h].bounds) for h in keys])
    by_id={row['id']:row for row in rows}
    @lru_cache(maxsize=4096)
    def overlap_times(h,k):
        return [(a,b,max(f,u),min(t or '9999-12-31',v or '9999-12-31')) for a,f,t in all_uses[h] for b,u,v in all_uses[k]
                if a!=b and f<=(v or '9999-12-31') and u<=(t or '9999-12-31')]
    def related(a,b,start,end):
        return any(p==b and f<=end and (t or '9999-12-31')>=start for f,t,p,*_ in by_id[a]['parents']) or any(p==a and f<=end and (t or '9999-12-31')>=start for f,t,p,*_ in by_id[b]['parents'])
    repaired={}
    approved=[]
    for key,group in consumers.items():
        if key in blocked:
            continue
        a,b=proposals[key]
        drafts={}
        try:
            for h in group:
                g=repaired.get(h,geos[h])
                try:drafts[h]=replace(g,b,{key},set())
                except ValueError:drafts[h]=replace(g,b[::-1],{key},set())
            changes={h:repaired.get(h,geos[h]).symmetric_difference(g) for h,g in drafts.items()}
            valid=True
            for h,delta in changes.items():
                if delta.is_empty:
                    continue
                old_g=repaired.get(h,geos[h]);new_g=drafts[h]
                for j in tree.query(delta):
                    k=keys[j]
                    if k==h:continue
                    pairs=overlap_times(h,k)
                    if not pairs:continue
                    other=repaired.get(k,geos[k]);next_other=drafts.get(k,other)
                    if k in drafts:
                        # Opposing sides must preserve their union, except parent
                        # and child geometries which preserve their containment.
                        if all(not related(*pair) for pair in pairs):
                            local=sh.box(*delta.bounds).buffer(.002)
                            if old_g.intersection(local).union(other.intersection(local)).symmetric_difference(new_g.intersection(local).union(next_other.intersection(local))).area>1e-12:
                                valid=False;break
                        if all(not related(*pair) for pair in pairs) and new_g.intersection(delta).intersection(next_other).area-old_g.intersection(delta).intersection(other).area>1e-12:
                            valid=False;break
                    elif delta.intersects(other):
                        # A nonmatching neighbor must be corrected together.
                        valid=False;break
                if not valid:break
            if not valid:continue
            repaired.update(drafts)
            approved.append(key)
        except (ValueError,sh.errors.GEOSException):
            continue
    features=[]
    for h,g in repaired.items():
        for owner,f,t in hist[h]:
            features.append(dict(type='Feature',properties=dict(entity=owner,validFrom=f,validTo=t),
                                 geometry=json.loads(sh.to_geojson(g))))
    with gzip.open(output,'wt',encoding='utf8',compresslevel=3) as fp:
        json.dump(dict(type='FeatureCollection',features=features),fp,separators=(',',':'))
    print('reference paths',len(proposals),'historic consumers',len(consumers),
          'approved paths',len(approved),'records',len(features),flush=True)

def historical_curve(points,project,unproject):
    """Use the recorded Bessarabia screen-space DP/Gaussian/cubic profile."""
    source=sh.LineString(project(np.asarray(points)))
    controls=np.asarray(source.simplify(.115,preserve_topology=False).coords)
    if len(controls)<3:
        return None
    distance=np.r_[0,np.cumsum(np.linalg.norm(np.diff(controls,axis=0),axis=1))]
    count=max(8,int(np.ceil(distance[-1]/.10)))
    samples=np.linspace(0,distance[-1],count+1)
    spaced=np.column_stack([np.interp(samples,distance,axis) for axis in controls.T])
    sigma=.22/(distance[-1]/count)
    radius=min(count,max(1,int(np.ceil(3*sigma))))
    weights=np.exp(-.5*(np.arange(-radius,radius+1)/sigma)**2)
    weights/=weights.sum()
    blurred=np.column_stack([np.convolve(np.pad(axis,radius,mode='edge'),weights,mode='valid') for axis in spaced.T])
    taper=np.minimum(1,np.minimum(samples,distance[-1]-samples)/.44)[:,None]
    blurred=spaced+(blurred-spaced)*taper
    # Uniform cubic B-spline with clamped end controls.
    controls=np.vstack([blurred[0],blurred,blurred[-1]])
    dense=[]
    for j in range(len(controls)-3):
        p0,p1,p2,p3=controls[j:j+4]
        for t in (0,.25,.5,.75):
            dense.append(((1-t)**3*p0+(3*t**3-6*t*t+4)*p1+
                          (-3*t**3+3*t*t+3*t+1)*p2+t**3*p3)/6)
    dense=np.vstack([spaced[0],dense,spaced[-1]])
    line=sh.LineString(dense).simplify(.012,preserve_topology=False)
    if not line.is_simple or source.hausdorff_distance(line)>.22:
        return None
    def peak(line):
        v=np.diff(np.asarray(line.coords),axis=0)
        a,b=v[:-1],v[1:]
        return float(np.degrees(np.abs(np.arctan2(a[:,0]*b[:,1]-a[:,1]*b[:,0],np.sum(a*b,axis=1)))).max(initial=0))
    if peak(source)<65 or peak(line)>=peak(source)-10:
        return None
    result=list(map(tuple,unproject(np.asarray(line.coords))))
    result[0],result[-1]=points[0],points[-1]
    return result


def reuse_historical_curve(reader, compare, revision, earlier, owner, peer, day, output):
    """Apply the existing generalization profile on a sourced coeval boundary."""
    from history_arcs import runs,edges,canonical
    from pyproj import Transformer
    reader.assets={};reader.packs={};reader.db=None
    def pair(rev):
        a=reader.edition(rev,owner,day)
        b=reader.edition(rev,peer,day)
        if a is None or b is None:raise ValueError('Missing historic pair')
        return list(runs(sh.orient_polygons(a),sh.orient_polygons(b)))
    previous=pair(earlier)
    current=pair(revision)
    protected={tuple(sorted(e)) for seq in previous for e in zip(seq,seq[1:])}
    rows,reader.assets=reader.base_catalog(revision)
    reader.packs={}
    with reader.Reader(revision) as reader.db:
        for row in rows['rows']:
            record=compare.active(row['geo'],'2026-01-01')
            if record and compare.active(row['life'],'2026-01-01'):
                protected.update(tuple(sorted(e)) for e in edges(reader.original(record[2])))
    project=lambda a:np.column_stack(reader.proj.transform(*a.T))/reader.U
    inv=Transformer.from_crs(8857,4326,always_xy=True)
    unproject=lambda a:np.column_stack(inv.transform(*(a*reader.U).T))
    proposals={}
    for seq in current:
        xy=project(np.asarray(seq))
        lengths=np.linalg.norm(np.diff(xy,axis=0),axis=1)
        mask=[tuple(sorted(e)) not in protected and lengths[j]<1 for j,e in enumerate(zip(seq,seq[1:]))]
        indices=np.flatnonzero(mask)
        if not len(indices):continue
        for index in np.split(indices,np.flatnonzero(np.diff(indices)>1)+1):
            old=seq[index[0]:index[-1]+2]
            if len(old)<8:continue
            new=historical_curve(old,project,unproject)
            if new is None:continue
            key=digest(old)
            if tuple(old)!=canonical(old):
                old,new=old[::-1],new[::-1]
            proposals[key]=(old,new)
    # Split at every historical consumer transition before fitting. This keeps
    # junctions fixed even when another date uses only a portion of the line.
    paths=list(proposals.values())
    geos=None
    if paths:
        geos={}
        membership=defaultdict(set)
        wanted={tuple(sorted(e)) for old,new in paths for e in zip(old,old[1:])}
        all_shapes={h for row in rows['rows'] for f,t,h in row['geo']}
        reader.packs={}
        with reader.Reader(revision) as reader.db:
            for h in all_shapes:
                g=reader.original(h)
                geos[h]=g
                if not any(sh.box(*g.bounds).intersects(sh.LineString(old).envelope) for old,new in paths):
                    continue
                for a,b in edges(g):
                    edge=tuple(sorted((a,b)))
                    if edge in wanted:membership[edge].add(h)
        proposals={}
        for old,_ in paths:
            signatures=[frozenset(membership[tuple(sorted(e))]) for e in zip(old,old[1:])]
            breaks=[0]+[i for i in range(1,len(signatures)) if signatures[i]!=signatures[i-1]]+[len(old)-1]
            for start,end in zip(breaks,breaks[1:]):
                seq=old[start:end+1]
                if len(seq)<8:continue
                new=historical_curve(seq,project,unproject)
                if new is not None:proposals[digest(seq)]=(seq,new)
    return apply_replacements(reader,rows['rows'],revision,proposals,output,geos)

def summarize_inventory(report, project, limit=12):
    """Read a compact work queue without exposing raw coordinates to an agent."""
    unique={}
    for value in report['results'].values():
        for issue in value['issues']:
            bounds=tuple(issue['bounds'])
            token=(issue['kind'],issue.get('arc',bounds))
            item=unique.setdefault(token,dict(issue=issue,owners=set(),periods=set()))
            for owner,start,end in value['periods']:
                item['owners'].add(owner)
                item['periods'].add((owner,start,end))
    groups={}
    totals=defaultdict(int)
    items=list(unique.values())
    if items:
        bounds=np.asarray([item['issue']['bounds'] for item in items])
        centers=project((bounds[:,:2]+bounds[:,2:])/2)
        for item,xy in zip(items,centers):
            issue=item['issue']
            kind=issue['kind']
            totals[kind]+=1
            cell=tuple(np.floor(xy/16).astype(int))
            group=groups.setdefault((kind,cell),dict(kind=kind,count=0,owners=set(),bounds=np.asarray(issue['bounds']),severity=0))
            group['count']+=1
            group['owners'].update(item['owners'])
            b=np.asarray(issue['bounds'])
            group['bounds']=np.r_[np.minimum(group['bounds'][:2],b[:2]),np.maximum(group['bounds'][2:],b[2:])]
            group['severity']=max(group['severity'],issue.get('maxTurn',0))
    ordered=sorted(groups.values(),key=lambda x:(x['kind'] in ('lake-hole','coastal-lake-gap','invalid'),x['severity'],x['count']),reverse=True)
    return dict(revision=report['revision'],uniqueShapes=report['uniqueShapes'],uniqueCandidates=dict(totals),
                reviewRegions=len(groups),top=[dict(kind=x['kind'],count=x['count'],owners=sorted(x['owners']),
                bounds=x['bounds'].tolist(),severity=x['severity']) for x in ordered[:limit]])

if __name__ == '__main__':
    import argparse
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review-dir', required=True)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--legacy-revision')
    parser.add_argument('--coastal-lakes', action='store_true')
    parser.add_argument('--reuse-reference')
    parser.add_argument('--history-reference')
    parser.add_argument('--history-pair',nargs=2)
    parser.add_argument('--history-date')
    parser.add_argument('--summary',action='store_true')
    parser.add_argument('--residual-summary',action='store_true')
    parser.add_argument('--residual',action='store_true',help='Review all saved candidate paths and prepare topology-checked repairs')
    parser.add_argument('--draft-input')
    parser.add_argument('--verify-draft')
    parser.add_argument('--resume-checkpoint')
    parser.add_argument('--failed-validation')
    parser.add_argument('--retry-followup',nargs=4,metavar=('LEDGER','OLD_PREASSEMBLY','OLD_ASSEMBLED','CURRENT_PREASSEMBLY'))
    parser.add_argument('--refine-recovered')
    parser.add_argument('--legacy-route-candidates')
    parser.add_argument('--combine-followup',nargs=2)
    parser.add_argument('--repair-failed-partitions',nargs=2)
    parser.add_argument('--retry-origin',nargs=2,metavar=('LEDGER','ORIGIN'))
    parser.add_argument('--authority-retry')
    parser.add_argument('--complete-authority-partials')
    parser.add_argument('--finland-authority-targets',nargs=3)
    parser.add_argument('--verify-scope-only',action='store_true')
    parser.add_argument('--batch-reference',help='Run all inventory passes and generate verified-route proposals using this earlier modern revision')
    args = parser.parse_args()
    sys.path.insert(0,args.review_dir)
    import review
    import compare
    if args.residual_summary:
        import gzip
        from collections import Counter
        with gzip.open(Path(args.output).with_name('residual-ledger.json.gz'),'rt',encoding='utf8') as fp:ledger=json.load(fp)
        counts=Counter(x['status'] for x in ledger['dispositions'])
        regions=sum(any('review' in status or status=='partly-corrected' for status in x['counts']) for x in ledger['regions'])
        print(json.dumps(dict(revision=ledger['revision'],regions=ledger['initialRegions'],candidates=ledger['initialCandidates'],counts=counts,remainingRegions=regions,approvedPaths=ledger['approvedPaths'],records=ledger['records'],retryPaths=len(ledger.get('retryPaths',[])),retryReasons=Counter(x['reason'] for x in ledger.get('retryPaths',[]))),ensure_ascii=False))
    elif args.finland_authority_targets:
        from history_quality_retry import add_finland_authority_targets
        add_finland_authority_targets(*args.finland_authority_targets)
    elif args.complete_authority_partials:
        from history_quality_retry import complete_authority_partials
        complete_authority_partials(review,compare,args.revision,args.complete_authority_partials)
    elif args.authority_retry:
        from history_quality_retry import authority_retry
        authority_retry(review,compare,args.revision,args.authority_retry)
    elif args.retry_origin:
        from history_quality_retry import prepare_retry
        ledger,origin=args.retry_origin
        prepare_retry(review,compare,args.revision,ledger,[],args.output,only_origin=origin)
    elif args.repair_failed_partitions:
        from history_quality_retry import repair_failed_partitions
        repair_failed_partitions(review,compare,args.revision,*args.repair_failed_partitions)
    elif args.combine_followup:
        from history_quality_retry import combine_followup
        combine_followup(review,compare,args.revision,*args.combine_followup)
    elif args.legacy_route_candidates:
        from history_quality_retry import legacy_route_candidates
        legacy_route_candidates(review,compare,args.revision,args.legacy_route_candidates,args.output)
    elif args.refine_recovered:
        from history_quality_retry import refine_recovered
        refine_recovered(review,compare,args.revision,args.refine_recovered)
    elif args.retry_followup:
        from history_quality_retry import prepare_retry, read_gzip, recover_candidates, diagnose_recovered
        ledger,before,after,current=args.retry_followup
        earlier=read_gzip(before)['revision']
        old_rows=review.base_catalog(earlier)[0]['rows']
        new_rows=review.base_catalog(args.revision)[0]['rows']
        recovered=[dict(item,origin='recovered-ring') for item in recover_candidates(before,after,old_rows,new_rows)]
        diagnose_recovered(review,before,recovered)
        draft=read_gzip(current)
        if draft['revision']!=args.revision:raise ValueError('Current capture revision mismatch')
        fresh=[dict(item,origin='remaining-837') for item in draft['paths']]
        fresh.extend(dict(item,origin='remaining-837-retry') for item in draft.get('retryPaths',[]) if item['reason'] in ('parent-containment','child-containment','coeval-peer','unpaired-parent-partition','local-topology'))
        prepare_retry(review,compare,args.revision,ledger,[recovered,fresh],args.output)
    elif args.resume_checkpoint:
        from history_quality_residual import resume_checkpoint
        resume_checkpoint(review,compare,args.revision,args.resume_checkpoint,args.output,args.failed_validation)
    elif args.verify_draft:
        from history_quality_residual import verify_draft
        if not verify_draft(review,compare,args.revision,args.verify_draft,args.output,rebuild_queue=not args.verify_scope_only):raise SystemExit(2)
    elif args.residual:
        from history_quality_residual import run_residual
        run_residual(review,compare,args.revision,Path(args.output),args.legacy_revision,args.draft_input)
    elif args.batch_reference:
        run(review,compare,args.revision,args.output)
        coastal_lake_inventory(review,compare,args.revision,args.output)
        legacy_inventory(review,compare,args.revision,args.batch_reference,args.output)
        reuse_reference(review,compare,args.revision,args.batch_reference,Path(args.output).with_suffix('.reuse.geojson.gz'))
    elif args.summary:
        report=json.loads(Path(args.output).read_text(encoding='utf8'))
        if report['revision']!=args.revision:raise ValueError('Audit revision changed')
        print(json.dumps(summarize_inventory(report,lambda a:np.column_stack(review.proj.transform(*a.T))/review.U),ensure_ascii=False))
    elif args.history_reference:
        reuse_historical_curve(review,compare,args.revision,args.history_reference,*args.history_pair,args.history_date,args.output)
    elif args.reuse_reference:
        reuse_reference(review,compare,args.revision,args.reuse_reference,args.output)
    elif args.coastal_lakes:
        coastal_lake_inventory(review,compare,args.revision,args.output)
    elif args.legacy_revision:
        legacy_inventory(review,compare,args.revision,args.legacy_revision,args.output)
    else:
        run(review,compare,args.revision,args.output)
