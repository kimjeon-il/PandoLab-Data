"""Spatially scoped review for the existing history-review reader, without publishing edits."""
import json
import zlib
from functools import cache
from datetime import date, timedelta
from itertools import chain
from pathlib import Path
import shapely as sh
import numpy as np
import history_arcs as arcs
import float32_geometry as precision
import territorial_faces
from history_sources import sha, database, index_sources, search, git


def key(data):
    return sha(json.dumps(data,sort_keys=True,ensure_ascii=False).encode())


@cache
def audit_recipe(comparison, reader):
    # A long-lived server must not sign results from its loaded modules
    # with replacement files installed by a different server or checkout.
    return tuple(sha(Path(path).read_bytes()) for path in
                 (__file__,arcs.__file__,comparison,territorial_faces.__file__,precision.__file__,reader))


def projected(r,g):
    return sh.transform(g,lambda xy:np.column_stack(r.proj.transform(*xy.T))/r.U)


def visible_stroke_changes(paths, opposite, units_per_screen):
    """Ignore sub-meter re-noding noise in *display* ink, not in GIS checks.

    A projected coastline may be represented by one segment before a change and
    two after it. Exact line subtraction flags both, even when they diverge
    only by float rounding or projection of the newly inserted coastal vertex.
    Keep genuine crossings through this narrow band joined to their endpoints.
    """
    paths=[line for line in sh.get_parts(paths) if line.geom_type=='LineString' and not line.is_empty]
    if not paths or opposite.is_empty:
        return paths
    epsilon=.5/units_per_screen
    band=opposite.buffer(epsilon,quad_segs=2)
    remaining=sh.difference(paths,band)
    result=[]
    for line,rest in zip(paths,remaining):
        if rest.is_empty:
            continue
        if line.length-rest.length<=4*epsilon:
            result.append(line)
        else:
            result.extend(part for part in sh.get_parts(rest) if part.geom_type=='LineString')
    return result


def return_spur_edges(geometry):
    """Raw coordinate round-off can leave a zero-area retraced boundary."""
    edges=set()
    for ring in arcs.rings(geometry):
        points=np.asarray(ring[:-1],dtype=float)
        if len(points)<3:continue
        before=np.roll(points,1,axis=0)
        after=np.roll(points,-1,axis=0)
        returned=(np.max(np.abs(before-after),axis=1)<=1e-10)
        displaced=(np.max(np.abs(before-points),axis=1)>1e-10)
        for i in np.flatnonzero(returned&displaced):
            a,b,c=ring[i-1 if i else len(points)-1],ring[i],ring[(i+1)%len(points)]
            edges.update((tuple(sorted((a,b))),tuple(sorted((b,c)))))
    return edges


def modern_periods(rows,active,today):
    """Use the open-ended outline of each live owner in this working catalog."""
    for row in rows:
        if 'life' in row and not active(row['life'],today):
            continue
        binding=next((item for item in row['geo'] if not item[1]),None)
        if binding:
            yield row,binding


def bounds_index(db,r,live):
    known=dict(db.execute('SELECT hash,boxes FROM footprints'))
    boxes=[]
    ids=[]
    for name,h in live.items():
        if h not in known:
            # Only envelope metadata, no validity or shape tests for unrelated countries.
            shape=r.shape(h)[0]
            items=[p.bounds for p in sh.get_parts(shape) if not p.is_empty]
            known[h]=json.dumps(items)
            db.execute('INSERT OR REPLACE INTO footprints VALUES (?,?)',(h,known[h]))
        for box in json.loads(known[h]):
            boxes.append(box)
            ids.append(name)
    db.commit()
    return sh.STRtree(sh.box(*np.asarray(boxes).T)),ids


def split_reference(seq,edges):
    start=0
    previous=None
    for i,pair in enumerate(zip(seq,seq[1:])):
        modern=pair in edges or pair[::-1] in edges
        if previous is not None and modern!=previous:
            yield seq[start:i+1]
            start=i
        previous=modern
    yield seq[start:]


def interval(items):
    starts,ends=zip(*(a[:2] for a in items))
    return max(starts),min(filter(bool,ends),default='')


def checks(g,view):
    problems=[]
    for label,obj in [('WGS84',g),('Float32',view)]:
        if not obj.is_valid:problems.append(label+' '+sh.is_valid_reason(obj))
    return problems


def short(result,limit=4):
    if 'summary' not in result:return result
    return {**{k:result[k] for k in ('summary','cached','source','changeCount','applied','reused','generalization','periods') if k in result},
            'issues':result['issues'][:limit],
            'exceptions':[x['label'] for x in result.get('exceptions',[])][:limit]}


def changed_edges(left,right):
    before,after=arcs.edges(left),arcs.edges(right)
    reversed_count=sum((b,a) in before for a,b in after if (a,b) not in before)
    return {tuple(sorted(e)) for e in before}^{tuple(sorted(e)) for e in after},reversed_count


def edits(r,compare,rev,rows,q,db):
    """Resolve every effective time slice intersecting a modified geometry binding."""
    old=q['referenceRevision']
    if old==rev:raise ValueError('Choose the revision before editing')
    who=q['id']
    base=r.base_catalog(old)[0]['rows']
    left={o['id']:o for o in base}
    right={o['id']:o for o in rows}
    times=set()
    for row in base+rows:
        for attr in ('geo','life','parents'):
            for a,b,*_ in row[attr]:
                if len(a)>=4 and a[:4].isdigit():times.add((a+'-01-01')[:10] if len(a)==4 else a+'-01' if len(a)==7 else a)
                if len(b)==10 and b<'9999-12-31':times.add((date.fromisoformat(b)+timedelta(days=1)).isoformat())
    def binding(table,d):
        o=table.get(who)
        if not o or not compare.active(o['life'],d):return None
        g=compare.active(o['geo'],d)
        return g and g[2]
    seen=set()
    scopes={}
    output=[]
    for d in sorted(times):
        a,b=binding(left,d),binding(right,d)
        if a==b or not (a or b):continue
        token=(a,b)
        if not b:
            state='형상 누락' if who in right and compare.active(right[who]['life'],d) else '존속기간 변경'
            token+=(state,)
            if token not in seen:output.append(dict(date=d,summary=state))
            seen.add(token)
            continue
        # Deduplicate only after resolving the actual local dependencies.
        live={o['id']:compare.active(o['geo'],d)[2] for o in rows if compare.active(o['life'],d) and compare.active(o['geo'],d)}
        if token not in scopes:
            touches=set()
            if a:touches,_=changed_edges(r.edition(old,who,d),r.original(b))
            area=projected(r,sh.multilinestrings(list(touches))) if touches else r.shape(b)[0]
            scopes[token]=(area,{})
        area,known=scopes[token]
        local={who}
        tree,ids=bounds_index(db,r,live)
        for i in set(ids[j] for j in tree.query(area.envelope.buffer(3))):
            h=live[i]
            if h not in known:known[h]=bool(sh.dwithin(r.shape(h)[0],area,3))
            if known[h]:local.add(i)
        token+=(key([(n,live[n],compare.active(right[n]['parents'],d),
                    [p for p in right[n]['occupation'] if p['validFrom']<=d<=p['validTo']]) for n in sorted(local)]),)
        if token in seen:continue
        seen.add(token)
        item=query(r,compare,rev,rows,dict(q,date=d,before=d,changedOnly=True),db)
        output.append(dict(date=d,**short(item)))
    return dict(owner=who,periods=output)


def related(db,owner,peer,day):
    return [dict(zip(('arc','geom','other','source','start','end','direction'),row)) for row in
        db.execute('SELECT hash,geom,other,source,start,end,direction FROM uses_of_arc WHERE owner=? AND peer=? AND start<=? AND (end="" OR end>=?) ORDER BY source,start',(owner,peer,day,day))]


def read_rules(r):
    path=r.HERE/'boundary-approvals.json'
    if not path.exists():return []
    return json.loads(path.read_text(encoding='utf8'))


def load_rules(r,db):
    rules=read_rules(r)
    if rules:index_sources(db,r.head())
    for rule in rules:
        if 'line' not in rule:continue
        seq=list(map(tuple,rule['line']))
        if arcs.digest(seq)!=rule['arc']:raise ValueError('Edited approval path')
        arcs.register(db,seq,rule['owner'],rule['peer'],rule['start'],rule['end'],rule['geom'],rule['other'],rule['source'])
    return rules

def saved_scope(db,focus,live):
    # Membership belongs to the projected shape. Resolve its owner again
    # for the requested day, including newly active and reassigned faces.
    row=db.execute('SELECT membership FROM audit_scopes WHERE hash=?',(focus,)).fetchone()
    if not row:return None
    membership,extent=json.loads(zlib.decompress(row[0]))
    left,bottom,right,top=extent
    for content in set(live.values()).difference(membership):
        entry=db.execute('SELECT boxes FROM footprints WHERE hash=?',(content,)).fetchone()
        if not entry:return None
        if any(a<=right and c>=left and b<=top and d>=bottom for a,b,c,d in json.loads(entry[0])):
            return None
    return {owner for owner,h in live.items() if membership.get(h)}


def audit_result(db,signature,total):
    cached=db.execute('SELECT result FROM audits WHERE hash=?',(signature,)).fetchone()
    if not cached:return None
    result=json.loads(zlib.decompress(cached[0]))
    if result['total']!=total:
        result['summary']=result['summary'].replace(f"/{result['total']}객체",f"/{total}객체",1)
    result.update(cached=True,total=total)
    return result


def query(r,compare,rev,rows,q,db,*,lookup_only=False,repairs_only=False,progress=None):
    day=q['date']
    date.fromisoformat(day)
    who=q['id']
    active=compare.active
    allrows={row['id']:row for row in rows}
    live={i:active(o['geo'],day)[2] for i,o in allrows.items() if active(o['life'],day) and active(o['geo'],day)}
    if who not in live:
        aliases=[i for i in live if (active(allrows[i].get('origins',[]),day) or ['','',''])[2]==who]
        if len(aliases)==1:who=aliases[0]
    if who not in live:
        return {'summary':'형상 누락' if who in allrows and active(allrows[who]['life'],day) else '존속기간 밖','issues':[]}
    if q.get('mode')=='sources':
        status=index_sources(db,rev)
        terms=[q['term']] if q.get('term') else [who.removeprefix('state:').replace('-',' '),who,allrows[who]['base']]
        if not q.get('term'):
            terms.extend(v for a,b,v in allrows[who]['names'] if v)
            terms.extend((active(allrows[who]['sources'],day) or ['','',''])[2].split(':')[1:-1])
            terms=list(dict.fromkeys(t for t in terms if t and t not in ('state','022')))
        return dict(index=status,sources=search(db,terms,day,q.get('bbox'),q.get('format',''),q.get('limit',6),q.get('filters')))
    h=live[who]
    before=q.get('before',day)
    date.fromisoformat(before)
    prior=q.get('referenceRevision') or rev
    reference=None
    if (prior,before)!=(rev,day):
        row=allrows.get(who) if prior==rev else next((o for o in r.base_catalog(prior)[0]['rows'] if o['id']==who),None)
        binding=active(row['geo'],before) if row else None
        reference=binding[2] if binding else None
    rules=[x for x in q.get('rules',[]) if who in (x['owner'],x['peer']) and x['start']<=day<=x['end']]
    reusable=not (rules or q.get('draft') or q.get('fresh'))
    if lookup_only and not reusable:return None
    recipe=audit_recipe(compare.__file__,r.__file__)
    focus=key([h,reference,bool(q.get('changedOnly')),r.PROJECTION_FORMAT,recipe])
    spatial=saved_scope(db,focus,live) if reusable else None
    if spatial is None and lookup_only:return None
    pending=None

    def prepare_extent():
        view=r.shape(h)[0]
        old=r.edition(prior,who,before) if reference is not None else None
        diff=set()
        reversed_count=0
        changed=None
        if old is not None:
            g=r.original(h)
            diff,reversed_count=changed_edges(old,g)
            if diff:
                changed=projected(r,sh.multilinestrings(list(diff)))
            elif q.get('changedOnly'):
                changed=sh.GeometryCollection()
        # Query each changed segment separately so distant islands never produce a world-sized window.
        extent=changed if changed is not None and not changed.is_empty else view
        parts=sh.get_parts(extent)
        boxes=sh.box(*(sh.bounds(parts)+[-3,-3,3,3]).T)
        return view,old,changed,diff,reversed_count,boxes

    if spatial is None:
        view,old,changed,diff,reversed_count,boxes=prepare_extent()
        tree,ids=bounds_index(db,r,live)
        spatial={ids[i] for i in np.unique(tree.query(boxes)[1])}
        membership={content:owner in spatial for owner,content in live.items()}
        pending=zlib.compress(json.dumps([membership,sh.total_bounds(boxes).tolist()]).encode())
    selected=spatial|{who}
    def ancestors(i):
        found=set()
        while i in live and i not in found:
            found.add(i)
            i=(active(allrows[i]['parents'],day) or ['','',''])[2]
        return found
    selected.update(set.union(*(ancestors(i) for i in list(selected))))
    context={i:[live[i],active(allrows[i]['parents'],day),allrows[i].get('occupation',[]),
                active(allrows[i].get('sources',[]),day)] for i in sorted(selected)}
    modern={row['id']:binding[2] for row,binding in modern_periods(rows,active,date.today().isoformat())
            if row['id'] in selected and row['id']!='ATA'}
    epoch=[]
    for category,start,end,entities,inputs,_,_ in compare._zones:
        if who in entities and start<=day<=end:
            masks=[active(allrows[i]['geo'],d) if i in allrows else None for i,d in inputs]
            epoch.append((category,start,end,masks))
    dates={i:interval([active(allrows[i]['geo'],day),active(allrows[i]['life'],day)]) for i in selected}
    origins={i:active(allrows[i].get('origins',[]),day) for i in selected}
    signature=key(['repairable-geometry-issues-v16',q.get('topologyTree'),focus,who,context,origins,dates,modern,epoch,r.digest,
                   [(i,link['sourceId']) for i in sorted(selected) for p in allrows[i].get('occupation',[])
                    for link in (p,*p.get('regionalOwners',[])) if link['validFrom']<=day<=(link['validTo'] or '9999-12-31')],
                   q.get('tol',.1),rules])
    def store_scope():
        if pending is not None:
            db.execute('INSERT OR REPLACE INTO audit_scopes VALUES (?,?)',(focus,pending))
    if reusable:
        cached=audit_result(db,signature,len(live))
        if cached is not None:
            if pending is not None:
                with db:store_scope()
            pieces=cached.pop('repairPieces')
            return pieces if repairs_only else cached
    if lookup_only:return None
    if pending is None:
        view,old,changed,diff,reversed_count,boxes=prepare_extent()
    g=r.original(h)
    roi=None if changed is None or changed.is_empty else sh.union_all(boxes)
    result=compare.check([allrows[i] for i in sorted(selected)],
        dict(id=who,date=day,revision=rev,tol=q.get('tol',.1),issues=True,compare=False),
        r.shape,r.payload,r.lakejs,r.original,
        comparison_paths=r.comparison_paths)
    # Reuse the same dated cell for inspection, recommendations and repair.
    # Re-intersecting two display polygons can lose cuts made by a third owner.
    pieces=[dict(kind='gap',**{k:g[k] for k in ('issueNumber','geometry','owners')}) for g in result['gapRepairs']]
    pieces.extend(dict(kind='overlap',owners=[who,p['peer']],geometry=p['geometry'],issueNumber=p['issueNumber'])
                  for p in result['overlaps'] if p['kind']==0)
    if repairs_only:return pieces
    peers=result['neighbors']
    shapes={i:r.original(live[i]) for i in [who,*peers]}
    issues=[]
    exceptions=[]
    def note(label,box,peer='',area=None,exception=False):
        entry=dict(label=label,peer=peer,bounds=list(box))
        if area is not None:entry['km2']=area
        (exceptions if exception else issues).append(entry)
    gap_repairs={e['areaIndex']:e for e in result.get('gapRepairs',[])}
    for index,(k,coords) in enumerate(result['areas']):
        if k in (0,5):continue
        poly=sh.Polygon(coords[0],coords[1:])
        if roi is not None and not poly.intersects(roi):continue
        if index in gap_repairs:
            gap=gap_repairs[index]
            issues.append(dict(kind='gap',label=compare._issue_labels[k],peer='',**{name:gap[name] for name in ('issueNumber','owners','bounds','polygons','km2','focusPoint','focusRadius')}))
        else:note(compare._issue_labels[k],poly.bounds,area=poly.area*r.U*r.U/1e6,exception=k in (4,5,6))
    for entry in result['overlaps']:
        bounds=sh.box(*entry['bounds'])
        if roi is not None and not bounds.intersects(roi):continue
        detail=dict(kind='overlap',label=compare._issue_labels[entry['kind']],peer=entry['peer'],
                    bounds=entry['bounds'],km2=entry['km2'],polygons=entry['polygons'],issueNumber=entry['issueNumber'],focusPoint=entry['focusPoint'],focusRadius=entry['focusRadius'])
        if entry['reason']:detail['reason']=entry['reason']
        (exceptions if entry['kind']==5 else issues).append(detail)
    for finding in result.get('interiorLines',[]):
        if roi is None or roi.intersects(sh.LineString(finding['line'])):issues.append(finding)
    for finding in result['precision']:
        if roi is not None and not sh.box(*finding['bounds']).intersects(roi):continue
        kind=finding['kind']
        entry=dict(finding,kind='exact-boundary',label=compare._issue_labels[kind]+' · 정밀 좌표 확인 필요',
                   peer=finding['owners'][1] if kind in (0,5) else '')
        (exceptions if kind==5 else issues).append(entry)
    for problem in checks(g,view):
        note(problem,view.bounds)
    for part in precision.collapsed_components(r,g):
        screen=projected(r,part)
        if roi is not None and not screen.intersects(roi):continue
        issues.append(dict(kind='collapsed-component',label='숫자 오차로 붕괴한 왕복 잔선',peer=who,
                           bounds=list(screen.bounds),issueNumber=compare.issue_number(part),
                           km2=compare._surface_area(part)/1e6,**compare.issue_focus(screen)))
    if progress and issues:
        progress(dict(issues=issues,exceptions=exceptions,neighbors=peers,arcs=[],partial=True))
    # Compare which side of a boundary is owned, not the arbitrary winding of
    # the stored exterior ring. Keep the original versions for edits and checks.
    oriented_owner=sh.orient_polygons(g)
    owner_edges=arcs.edges(oriented_owner)
    spurs=return_spur_edges(g)
    # A parent and child can share every vertex. Count distinct incident rays.
    rays={}
    today=sh.orient_polygons(r.original(modern[who])) if modern.get(who) else None
    extent=sh.total_bounds([g,today]) if today is not None else g.bounds
    today_edges=arcs.edges(today) if today is not None else set()
    for obj in shapes.values():
        for a,b in arcs.edges(obj,extent):
            rays.setdefault(a,set()).add(b)
            rays.setdefault(b,set()).add(a)
    stops={p for p,adj in rays.items() if len(adj)>2}
    inventory=[]
    shared=set()
    for peer in peers:
        other=shapes[peer]
        if roi is not None and not r.shape(live[peer])[0].intersects(roi):continue
        oriented_other=sh.orient_polygons(other)
        a,b=interval([dates[who],dates[peer]])
        versions=[(oriented_owner,oriented_other,h,live[peer],a,b,'shared',None)]
        current_edges=set()
        if modern.get(who) and modern.get(peer):
            right=sh.orient_polygons(r.original(modern[peer]))
            current_edges=today_edges & {(v,u) for u,v in arcs.edges(right,today.bounds)}
            versions.insert(0,(today,right,modern[who],modern[peer],'','','022:'+modern[who],current_edges))
        for left,right,u,v,start,end,source,opposite in versions:
            groups=(split_reference(run,current_edges) for run in arcs.runs(left,right,stops,opposite=opposite))
            for seq in chain.from_iterable(groups):
                if source=='shared':shared.update(zip(seq,seq[1:]))
                path=projected(r,sh.LineString(seq))
                if roi is not None and not path.intersects(roi):continue
                arc=arcs.register(db,seq,who,peer,start,end,u,v,source)
                if source!='shared':
                    continue
                matches=sum(edge in current_edges or edge[::-1] in current_edges for edge in zip(seq,seq[1:]))
                inventory.append(dict(arc=arc,peer=peer,start=start,end=end,edges=len(seq)-1,
                    modern=matches,source=source,geom=u,other=v,bounds=list(path.bounds)))
    modern_edges=arcs.edges(r.original(modern[who])) if modern.get(who) else set()
    eligible=[]
    blocked=[]
    for rule in rules:
        peer=rule['peer'] if rule['owner']==who else rule['owner']
        if peer not in shapes:continue
        if rule['basis']=='022' and (modern.get(rule['owner'])!=rule['geom'] or modern.get(rule['peer'])!=rule['other']):
            blocked.append((rule['arc'],'현대 기준 판본 변경'))
        else:eligible.append(rule)
    out,applied,conflicts=arcs.draft(db,shapes,day,eligible,stops)
    conflicts+=blocked
    confirmed={rule['arc']:rule for rule in eligible if rule['arc'] not in {x[0] for x in conflicts}}
    for item in inventory:
        if item['arc'] in confirmed:
            item['evidence']=confirmed[item['arc']]['evidence']
            item['basis']=confirmed[item['arc']]['basis']
        elif item['modern']==item['edges']:item['basis']='022-match'
        else:item['basis']='shared-only'
    for i in out:
        if out[i] is shapes[i]:continue
        screen=sh.transform(out[i],lambda xy:(np.column_stack(r.proj.transform(*xy.T))/r.U).astype('f').astype(float))
        for error in checks(out[i],screen):note(error,screen.bounds,i)
    common=sum(e in modern_edges or e[::-1] in modern_edges for e in owner_edges)
    result=dict(total=len(live),examined=len(selected),neighbors=peers,issues=issues,exceptions=exceptions,
        arcs=inventory,applied=applied,conflicts=conflicts,cached=False,modern=common,shared=len(shared),segments=len(owner_edges),
        changeCount=len(diff) if old is not None else None,source=context[who][-1],owner=who,
        summary=f'{len(selected)}/{len(live)}객체 · 공유선 {len(inventory)} · 현대 일치 {common}/{len(owner_edges)} · 적용 {len(applied)} · 후보 {len(issues)} · 예외 {len(exceptions)}')
    if old is not None:result['reversedCount']=reversed_count
    result['reused']=sum(i['basis']!='shared-only' for i in inventory)
    result['summary']+=f" · 근거 대조 {result['reused']} · 미확인 {len(inventory)-result['reused']}"
    result['generalization']={i['arc'][:12]:confirmed[i['arc']]['generalization'] for i in inventory if i['arc'] in confirmed and confirmed[i['arc']].get('generalization')} or '근거 미확인'
    if changed is not None:
        old_edges={tuple(sorted(edge)) for edge in arcs.edges(old)}
        old_only=(diff & old_edges)-return_spur_edges(old)
        new_only=(diff-old_edges)-spurs
        old_paths=projected(r,sh.multilinestrings(list(old_only))) if old_only else sh.GeometryCollection()
        new_paths=projected(r,sh.multilinestrings(list(new_only))) if new_only else sh.GeometryCollection()
        ink=visible_stroke_changes(old_paths,projected(r,g).boundary,r.U)
        ink+=visible_stroke_changes(new_paths,projected(r,old).boundary,r.U)
        result['changedPaths']=[list(line.coords) for line in ink]
    if applied:
        result['draftPaths']=[list(projected(r,sh.LineString(arcs.lookup(db,k))).coords) for k in applied]
    if not rules:
        store_scope()
        db.execute('INSERT OR REPLACE INTO audits VALUES (?,?)',(signature,zlib.compress(json.dumps(dict(result,repairPieces=pieces)).encode())))
    if q.get('draft'):
        result['draft']={i:sh.geometry.mapping(obj) for i,obj in out.items() if i==who or i in {n for rule in eligible if rule['arc'] in applied for n in (rule['owner'],rule['peer'])}}
    db.commit()
    return result
