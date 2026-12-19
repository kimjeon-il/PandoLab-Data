"""Spatially scoped review for the existing history-review reader, without publishing edits."""
import json
import zlib
from datetime import date, timedelta
from itertools import chain
from pathlib import Path
import shapely as sh
import numpy as np
import history_arcs as arcs
from history_sources import sha, database, index_sources, search, git


def key(data):
    return sha(json.dumps(data,sort_keys=True,ensure_ascii=False).encode())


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


def bounds_index(db,r,live):
    known=dict(db.execute('SELECT hash,boxes FROM footprints'))
    boxes=[]
    ids=[]
    for name,h in live.items():
        if h not in known:
            # Only envelope metadata, no validity or shape tests for unrelated countries.
            items=[p.bounds for p in sh.get_parts(r.shape(h)[0]) if not p.is_empty]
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
        if any(a==b for ring in arcs.rings(obj) for a,b in zip(ring,ring[1:])):
            problems.append(label+' duplicate')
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


def load_rules(r,db):
    path=r.HERE/'boundary-approvals.json'
    if not path.exists():return []
    rules=json.loads(path.read_text(encoding='utf8'))
    if rules:index_sources(db,r.head())
    for rule in rules:
        if 'line' not in rule:continue
        seq=list(map(tuple,rule['line']))
        if arcs.digest(seq)!=rule['arc']:raise ValueError('Edited approval path')
        arcs.register(db,seq,rule['owner'],rule['peer'],rule['start'],rule['end'],rule['geom'],rule['other'],rule['source'])
    return rules

def quality_notes(r,rev,h):
    path=r.HERE/'quality-audit.json'
    if not path.exists():return []
    import history_quality as quality
    data=quality.read_inventory(path,path.stat().st_mtime_ns)
    if data['revision']!=rev:return []
    labels={'lake-hole':'영토 호수 공백','angular-or-dense':'굴곡·정점 밀도 이상 후보',
            'coastal-lake-gap':'해안 연결 수면 공백 후보', 'invalid':'유효성 오류','legacy-modern':'구판 현대선 일치 후보'}
    groups={}
    for entry in data['results'].get(h,{}).get('issues',[]):
        bounds=projected(r,sh.box(*entry['bounds'])).bounds
        x,y,X,Y=bounds
        key=(entry['kind'],int((x+X)/32),int((y+Y)/32))
        if key not in groups:
            groups[key]=[bounds,0]
        old, count = groups[key]
        groups[key]=[(min(x,old[0]),min(y,old[1]),max(X,old[2]),max(Y,old[3])),count+1]
    return [dict(label=labels.get(kind,kind)+f' ({count})',peer='',bounds=list(bounds))
            for (kind,_,_),(bounds,count) in groups.items()]

def query(r,compare,rev,rows,q,db):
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
    view=r.shape(h)[0]
    before=q.get('before',day)
    date.fromisoformat(before)
    prior=q.get('referenceRevision') or rev
    old=r.edition(prior,who,before) if (prior,before)!=(rev,day) else None
    changed=None
    if old is not None:
        g=r.original(h)
        diff,reversed_count=changed_edges(old,g)
        if diff:
            changed=projected(r,sh.multilinestrings(list(diff)))
        elif q.get('changedOnly'):
            changed=sh.GeometryCollection()
    tree,ids=bounds_index(db,r,live)
    # Query each changed segment separately so distant islands never produce a world-sized window.
    extent=changed if changed is not None and not changed.is_empty else view
    parts=sh.get_parts(extent)
    boxes=sh.box(*(sh.bounds(parts)+[-3,-3,3,3]).T)
    selected={ids[i] for i in np.unique(tree.query(boxes)[1])}|{who}
    def ancestors(i):
        found=set()
        while i in live and i not in found:
            found.add(i)
            i=(active(allrows[i]['parents'],day) or ['','',''])[2]
        return found
    selected.update(set.union(*(ancestors(i) for i in list(selected))))
    context={i:[live[i],active(allrows[i]['parents'],day),allrows[i].get('occupation',[]),
                active(allrows[i].get('sources',[]),day)] for i in sorted(selected)}
    rules=[x for x in q.get('rules',[]) if who in (x['owner'],x['peer']) and x['start']<=day<=x['end']]
    approved=rev
    modern_rows=r.base_catalog(approved)[0]['rows']
    pinned={o['id']:a[2] for o in modern_rows for a in o['geo'] if not a[1] and o['id']!='ATA'}
    from boundary_migration import modern_reference, active_geometry
    modern={i:modern_reference(r,i,v) for i,v in pinned.items() if i in selected}
    def modern_shape(i):
        if modern[i]!=pinned[i]:
            return active_geometry(modern[i])
        return r.original(modern[i]) if modern[i] in r.assets else r.edition(approved,i,'2026-12-31')
    epoch=tuple((x[0],x[1]<=day<=x[2]) for x in compare._zones)
    dates={i:interval([active(allrows[i]['geo'],day),active(allrows[i]['life'],day)]) for i in selected}
    signature=key(['original-overlap-display-v4',who,context,dates,modern,epoch,r.digest,[(i,p['sourceId']) for i in sorted(selected) for p in allrows[i].get('occupation',[]) if p['validFrom']<=day<=p['validTo']],
                   q.get('tol',.1),rules,sha(old.wkb) if old is not None else None,
                   [sha(Path(x).read_bytes()) for x in (__file__,arcs.__file__,compare.__file__,r.__file__)]])
    cached=db.execute('SELECT result FROM audits WHERE hash=?',(signature,)).fetchone()
    if cached and not rules and not q.get('draft') and not q.get('fresh'):
        result=json.loads(zlib.decompress(cached[0]))
        result.update(cached=True,total=len(live))
        quality=quality_notes(r,rev,h)
        result['issues']+=quality
        if quality:result['summary']+=f' · 일괄 품질 후보 {len(quality)}구역'
        return result
    g=r.original(h)
    roi=None if changed is None or changed.is_empty else sh.union_all(boxes)
    result=compare.check([allrows[i] for i in sorted(selected)],
        dict(id=who,date=day,tol=q.get('tol',.1),issues=True,compare=False),
        r.shape,r.payload,r.lakejs,r.original,r.edition)
    peers=result['neighbors']
    shapes={i:r.original(live[i]) for i in [who,*peers]}
    # Compare which side of a boundary is owned, not the arbitrary winding of
    # the stored exterior ring. Keep the original versions for edits and checks.
    oriented_owner=sh.orient_polygons(g)
    owner_edges=arcs.edges(oriented_owner)
    spurs=return_spur_edges(g)
    # A parent and child can share every vertex. Count distinct incident rays.
    rays={}
    for obj in shapes.values():
        for a,b in arcs.edges(obj):
            rays.setdefault(a,set()).add(b)
            rays.setdefault(b,set()).add(a)
    stops={p for p,adj in rays.items() if len(adj)>2}
    issues=[]
    exceptions=[]
    def note(label,box,peer='',area=None,exception=False):
        entry=dict(label=label,peer=peer,bounds=list(box))
        if area is not None:entry['km2']=round(area,6)
        (exceptions if exception else issues).append(entry)
    for k,coords in result['areas']:
        if k in (0,5):continue
        poly=sh.Polygon(coords[0],coords[1:])
        if roi is not None and not poly.intersects(roi):continue
        note(compare._issue_labels[k],poly.bounds,area=poly.area*r.U*r.U/1e6,exception=k in (4,5,6))
    for entry in result['overlaps']:
        bounds=sh.box(*entry['bounds'])
        if roi is not None and not bounds.intersects(roi):continue
        detail=dict(kind='overlap',label=compare._issue_labels[entry['kind']],peer=entry['peer'],
                    bounds=entry['bounds'],km2=entry['km2'],polygons=entry['polygons'])
        if entry['reason']:detail['reason']=entry['reason']
        (exceptions if entry['kind']==5 else issues).append(detail)
    for problem in checks(g,view):
        locate=view if 'Float32' in problem else projected(r,g)
        if 'duplicate' in problem:
            positions=[a for ring in arcs.rings(locate) for a,b in zip(ring,ring[1:]) if a==b]
            if roi is not None:positions=[p for p in positions if roi.intersects(sh.Point(p))]
            if positions:
                note(problem+' '+str(len(positions)),sh.Point(positions[0]).buffer(.2).bounds)
        else:note(problem,view.bounds)
    if spurs:
        branches=projected(r,sh.multilinestrings(list(spurs)))
        if roi is None or branches.intersects(roi):
            note('면적 없는 왕복 잔선',branches.bounds,who)
    inventory=[]
    shared=set()
    for peer in peers:
        other=shapes[peer]
        if roi is not None and not r.shape(live[peer])[0].intersects(roi):continue
        oriented_other=sh.orient_polygons(other)
        directed=arcs.edges(oriented_other)
        same=owner_edges&directed
        if same:
            bad=projected(r,sh.multilinestrings(list(same)))
            if roi is None or bad.intersects(roi):note('동일 방향 '+str(len(same)),bad.bounds,peer)
        a,b=interval([dates[who],dates[peer]])
        versions=[(oriented_owner,oriented_other,h,live[peer],a,b,'shared')]
        current_edges=set()
        if who in modern and peer in modern:
            left,right=(sh.orient_polygons(modern_shape(id)) for id in (who,peer))
            current_edges=arcs.edges(left)&{(v,u) for u,v in arcs.edges(right)}
            versions.insert(0,(left,right,modern[who],modern[peer],'','','022:'+modern[who]))
        for left,right,u,v,start,end,source in versions:
            groups=(split_reference(run,current_edges) for run in arcs.runs(left,right,stops))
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
    # Compare original words, not pixels, with the two known legacy editions.
    modern_edges=arcs.edges(modern_shape(who)) if who in modern else set()
    prior_edges=set()
    for version in ('9f86a305d','678f0e5dc^'):
        prev=r.edition(version,who,'2026-01-01')
        if prev is not None:prior_edges.update(arcs.edges(prev))
    old_edges={e for e in owner_edges if e not in modern_edges and e[::-1] not in modern_edges
               and (e in prior_edges or e[::-1] in prior_edges)}
    if changed is not None:old_edges={e for e in old_edges if tuple(sorted(e)) in diff}
    if old_edges:
        note('구판 일치 후보 '+str(len(old_edges)),projected(r,sh.multilinestrings(list(old_edges))).bounds)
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
    for arc,why in conflicts:note('재사용 보류 '+why,view.bounds,arc[:10])
    for i in out:
        if out[i] is shapes[i]:continue
        screen=sh.transform(out[i],lambda xy:(np.column_stack(r.proj.transform(*xy.T))/r.U).astype('f').astype(float))
        for error in checks(out[i],screen):note(error,screen.bounds,i)
    common=sum(e in modern_edges or e[::-1] in modern_edges for e in owner_edges)
    result=dict(total=len(live),examined=len(selected),neighbors=peers,issues=issues,exceptions=exceptions,
        arcs=inventory,applied=applied,cached=False,modern=common,shared=len(shared),segments=len(owner_edges),
        changeCount=len(diff) if old is not None else None,source=context[who][-1],owner=who,
        summary=f'{len(selected)}/{len(live)}객체 · 공유선 {len(inventory)} · 현대 일치 {common}/{len(owner_edges)} · 적용 {len(applied)} · 후보 {len(issues)} · 예외 {len(exceptions)}')
    if old is not None:
        result['reversedCount']=reversed_count
        if reversed_count:
            # Check direction independently, without expanding polygon intersection work.
            for peer in set(ids[j] for j in tree.query(view.envelope.buffer(2)))-selected:
                if peer in ancestors(who) or who in ancestors(peer):continue
                if not sh.dwithin(view,r.shape(live[peer])[0],2):continue
                wrong=owner_edges & arcs.edges(sh.orient_polygons(r.original(live[peer])))
                if wrong:note('동일 방향 '+str(len(wrong)),projected(r,sh.multilinestrings(list(wrong))).bounds,peer)
            result['summary']=result['summary'].split(' · 후보')[0]+f' · 후보 {len(issues)} · 예외 {len(exceptions)} · 방향 전환 {reversed_count}'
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
        db.execute('INSERT OR REPLACE INTO audits VALUES (?,?)',(signature,zlib.compress(json.dumps(result).encode())))
    if q.get('draft'):
        result['draft']={i:sh.geometry.mapping(obj) for i,obj in out.items() if i==who or i in {n for rule in eligible if rule['arc'] in applied for n in (rule['owner'],rule['peer'])}}
    db.commit()
    quality=quality_notes(r,rev,h)
    result['issues']+=quality
    if quality:result['summary']+=f' · 일괄 품질 후보 {len(quality)}구역'
    return result
