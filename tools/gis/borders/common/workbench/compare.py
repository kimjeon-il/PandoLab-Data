import calendar, functools, gzip, json
from fractions import Fraction
from dataclasses import dataclass, field
import numpy as np
import shapely as s
from history_review import visible_stroke_changes
U=254000/96

def occupation_link(admin, owner, day):
    """Classify just the active intersection of this administration and owner."""
    for period in admin.get('occupation', []):
        if period['phase']!='wartime' or not period['validFrom']<=day<=(period['validTo'] or '9999-12-31'):
            continue
        for region in period.get('regionalOwners', []):
            if region['territorialOwnerId']==owner['id'] and region['validFrom']<=day<=region['validTo']:
                return region
        if period['territorialOwnerId'] in (owner['id'],(active(owner.get('origins',[]),day) or ['','',''])[2]):
            return period
    return None

def rings(blob):
    data=np.frombuffer(gzip.decompress(blob),'<f4')
    i=0
    while i<len(data):
        n=int(data[i]);i+=1
        poly=[]
        for _ in range(n):
            count=int(data[i]);i+=1
            poly.append(data[i:i+2*count].reshape(-1,2))
            i+=2*count
        yield poly

def dry_panel(panel,water):
    lakes=water.geometries[water.query(panel)]
    dry=panel
    for lake in lakes:dry=dry.difference(lake)
    return dry

def fixed_water(data,html):
    def read(start):
        return json.JSONDecoder().raw_decode(html.split(start,1)[1])[0]
    override=dict(read('const finalLakeOverrides = new Map('))
    great=read('const greatLakesDisplay = ')
    box=s.box(*great['bounds'])
    water=[]
    for i,p in enumerate(rings(data)):
        for r in override.get(i,[p]):
            lake=valid(s.Polygon(r[0],r[1:]))
            water.append(lake.difference(box) if lake.intersects(box) else lake)
    for r in great['outlines']:water.append(valid(s.Polygon(r[0],r[1:])).intersection(box))
    for o in read('const coastalLagoonWater = '):
        for r in o['rings']:water.append(valid(s.Polygon(r[0],r[1:])))
    return s.STRtree(water)

def valid(g):
    return g if g.is_valid else s.make_valid(g)

def _cell_identity(piece,edges):
    # Keep the existing normalized WKB for exactly representable coordinates.
    # Two different rational cells can otherwise receive the same repair ID.
    if all(v==float(v) for e in edges for p in e for v in p):return piece
    exact=sorted((min(a,b),max(a,b)) for a,b in edges)
    return b'Q'+json.dumps([[[str(Fraction(v)) for v in p] for p in e] for e in exact],
                           separators=(',',':')).encode('ascii')


def issue_numbers(pieces):
    # Issues have no territorial face yet. Use a separate local number
    # space, checking the exact normalized polygon, never a digest prefix.
    from contextlib import closing
    import world_faces
    numbers=[]
    with closing(world_faces.journal()) as db, db:
        # Even conditional DDL can contend with the topology writer. Known
        # findings must stay readable from a WAL snapshot during publication.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_issue'").fetchone():
            db.execute('CREATE TABLE IF NOT EXISTS review_issue(number INTEGER PRIMARY KEY AUTOINCREMENT, polygon BLOB NOT NULL UNIQUE)')
        query='SELECT number FROM review_issue WHERE polygon=?'
        for piece in pieces:
            raw=piece if isinstance(piece,bytes) else s.to_wkb(s.normalize(piece),byte_order=1)
            found=db.execute(query,(raw,)).fetchone()
            if not found:
                db.execute('INSERT OR IGNORE INTO review_issue(polygon) VALUES(?)',(raw,))
                found=db.execute(query,(raw,)).fetchone()
            numbers.append(str(found[0]))
    return numbers


def issue_number(piece):
    return issue_numbers([piece])[0]


def issue_focus(panel):
    point=panel.representative_point()
    return dict(focusPoint=list(point.coords[0]),focusRadius=float(point.distance(panel.boundary)))


def polygons(g):
    if g.is_empty:return
    if g.geom_type=='Polygon':yield g
    elif hasattr(g,'geoms'):
        for p in g.geoms:yield from polygons(p)

def active(records,d):
    for row in records:
        a,b=row[:2]
        if len(b)==4:b+='-12-31'
        if len(b)==7:b+='-%02d'%calendar.monthrange(*map(int,b.split('-')))[1]
        if a<=d and (not b or b>=d):return row
    return None

water=None
# Diagnostic masks use dated footprints from the reviewed edition. Only their
# intersection is exempt; missing footprints leave the candidate unresolved.
from pyproj import Transformer, Geod
_projection=Transformer.from_crs(4326,8857,always_xy=True)
_EMPIRE='state:russian-empire'
_AH='state:austro-hungarian-empire'
_SU='state:soviet-union'
_issue_labels={0:'실제 영토 겹침',1:'틈 후보',4:'의도된 공백',5:'점령 행정 중첩',6:'수역',7:'역사 형상 누락 후보',8:'귀속 미확인'}
# (kind, start, end, participating entities, pinned sources, control point, explanation)
_zones=[
 (4,'1947-08-15','1984-04-12',{'IND','PAK','CHN'},
  [('IND','1984-04-12'),('PAK','1984-04-12'),('CHN','1984-04-12')],(77.1663,35.3672),
  '시아첸 · 실효 지배 표시 전 미획정지'),
 (6,'1917-01-01','1929-12-31',{_EMPIRE,'RUS',_SU,'IRN','TKM','AZE','KAZ'},
  [(_EMPIRE,'1917-03-01'),('IRN','1917-03-01')],(50.45,41.91),
  '카스피해 · 1930년 이전 수역 · ussr-1922-caspian-application')]
@functools.lru_cache(12)
def _review_mask(index,revision,load):
    _,_,_,_,sources,point,_=_zones[index]
    if not revision:return None
    paths=[load(revision,key,day) for key,day in sources]
    if not all(paths):return None
    lines,coverage=_boundary_graph(paths)
    seed=s.Point(point)
    from collections import defaultdict
    borders=defaultdict(list)
    for a,b,l,r in lines:
        if l and not coverage[l]:borders[l].append((a,b))
        if r and not coverage[r]:borders[r].append((a,b))
    for border in borders.values():
        if not _lines(border).envelope.covers(seed):continue
        region=_region(border)
        if region.contains(seed):return _panel(region)
    return None


def classify_gap(who,day,poly,revision,load):
    for index,(category,start,end,entities,sources,point,reason) in enumerate(_zones):
        if who not in entities or not start<=day<=end:continue
        mask=_review_mask(index,revision,load)
        if mask is None or not mask.intersects(poly):continue
        yield category,poly.intersection(mask),reason
        poly=poly.difference(mask)
        if poly.is_empty:return
    yield 1,poly,''

def _boundary_graph(paths):
    from territorial_faces import segment_coverage
    groups=list(paths)
    if not groups or not all(groups):raise ValueError('Missing canonical boundary')
    edges=_coverage_edges(groups)
    if not edges:raise ValueError('Missing canonical boundary edges')
    return segment_coverage(edges)


def _region(edges):
    boundary=_lines(edges)
    region=s.build_area(boundary)
    if region.is_empty or not region.is_valid or not region.boundary.equals(boundary):
        raise ValueError('Cannot represent the exact boundary in WGS84')
    return region


def _owners(bits,names):
    while bits:
        bit=bits&-bits
        yield names[bit.bit_length()-1]
        bits^=bit


def _audit_cells(paths,peers):
    """The first bit is the selected owner. Other land can close a gap
    without becoming an overlap peer (e.g. a direct parent or child)."""
    from collections import defaultdict
    from territorial_faces import Components
    names=list(paths)
    bits={name:1<<i for i,name in enumerate(names)}
    lines,coverage=_boundary_graph(paths.values())
    peer_bits=sum(bits[name] for name in peers)
    components={}
    cuts=defaultdict(list)
    holes=defaultdict(list)
    adjacent=defaultdict(int)
    for a,b,l,r in lines:
        left,right=coverage[l],coverage[r]
        # Merge adjacent cells only within the same pair's intersection.
        # Separate components must survive even if one cannot be displayed.
        x=left&peer_bits if left&1 else 0
        y=right&peer_bits if right&1 else 0
        for name in _owners(x|y,names):
            if name not in components:components[name]=Components(len(coverage))
            bit=bits[name]
            if x&y&bit:components[name].join(l,r)
            elif x&bit:cuts[name].append((l,a,b))
            else:cuts[name].append((r,b,a))
        # Face zero is the unbounded exterior. Contacts at a single
        # vertex do not contribute a side of an enclosed opening.
        if l and not left:
            holes[l].append((a,b))
            adjacent[l]|=right
        if r and not right:
            holes[r].append((b,a))
            adjacent[r]|=left
    overlaps=defaultdict(list)
    for name,edges in cuts.items():
        for face,a,b in edges:
            overlaps[name,components[name].find(face)].append((a,b))
    gaps=[(edges,list(_owners(adjacent[face],names))) for face,edges in holes.items()
          if adjacent[face]&1 and adjacent[face]&peer_bits]
    return [(name,edges) for (name,_),edges in overlaps.items()],gaps


def _audit_geometry(edges,result,kind,owners,reason=''):
    # Only after exact classification may we materialize a repair polygon.
    # Distinct rational vertices can have identical binary64 coordinates.
    # Keep these conflicts inspectable without inventing a rounded repair.
    from territorial_faces import rational,cross
    points={p for edge in edges for p in edge}
    if len({tuple(map(float,p)) for p in points})==len(points):
        try:
            region=_region(edges)
        except ValueError:
            pass
        else:
            if region.geom_type=='Polygon' and _panel(region).is_valid:return region
    exact=[(rational(a),rational(b)) for a,b in edges]
    area=sum(cross(a,b) for a,b in exact)/2
    if area<=0:raise ValueError('Invalid oriented cell in exact subdivision')
    result['precision'].append(dict(kind=kind,owners=owners,reason=reason,
        bounds=list(_panel(_lines(edges)).bounds),areaDegrees2=str(area),
        exactEdges=[[list(map(str,a)),list(map(str,b))] for a,b in exact]))


def check(rows,q,shape,payload,html,original,*,comparison_paths):
    global water
    d=q['date'];who=q['id'];revision=q.get('revision')
    live={r['id']:r for r in rows if active(r['life'],d) and active(r['geo'],d)}
    def ancestors(i):
        found=set()
        while i in live and i not in found:
            found.add(i)
            i=(active(live[i]['parents'],d) or ['','',''])[2]
        return found
    def get(i):return shape(active(live[i]['geo'],d)[2])[0]
    g=get(who)
    result=dict(neighbors=[],areas=[],overlaps=[],gapRepairs=[],precision=[],lines=[],summary='',coverageBoxes=[])
    if q.get('coverageOnly'):
        children=[i for i in live if (active(live[i]['parents'],d) or ['','',''])[2]==who]
        parent=original(active(live[who]['geo'],d)[2])
        if children and parent.is_valid:
            children=[i for i in children if original(active(live[i]['geo'],d)[2]).is_valid]
            if not children:return result
            lines,coverage=_boundary_graph(comparison_paths(revision,i,d) for i in [who,*children])
            outside={face for face,mask in coverage.items() if mask and not mask&1}
            border=[(a,b) for a,b,l,r in lines if (l in outside)!=(r in outside)]
            if not border:return result
            for part in polygons(_region(border)):
                panel=_panel(part)
                area=_surface_area(part)/1e6
                result['areas'].append([3,s.geometry.mapping(panel)['coordinates']])
                result['coverageBoxes'].append(dict(bounds=list(panel.bounds),km2=area))
        return result
    target=valid(g)
    source=original(active(live[who]['geo'],d)[2]) if q['issues'] else None
    source_valid=source is not None and source.is_valid
    parents=ancestors(who)
    for i in live:
        if i in parents or who in ancestors(i):continue
        other=get(i)
        near=s.dwithin(target.envelope,other.envelope,2)
        if near:
            # Distance to a collection is the minimum distance to its parts.
            # An index avoids testing every faraway island and edge.
            if s.get_num_geometries(other)>8:
                near=bool(s.STRtree(s.get_parts(other)).query(target,predicate='dwithin',distance=2).size)
            else:near=s.dwithin(target,other,2)
        if not near:
            if not source_valid:continue
            candidate=original(active(live[i]['geo'],d)[2])
            if not source.envelope.intersects(candidate.envelope) or not candidate.is_valid or not source.intersects(candidate):continue
        result['neighbors'].append(i)
    if q['issues']:
        notes={}
        result['diagnostics']=[]
        def occupation_reason(owner):
            for admin,base in ((who,owner),(owner,who)):
                link=occupation_link(live[admin],live[base],d)
                if link:
                    return live[admin]['base']+' · 전시 점령행정 · '+link['sourceId']
            return ''
        def add_gap(geom):
            if geom.is_empty:return
            for k,portion,reason in classify_gap(who,d,geom,revision,comparison_paths):
                if reason and portion.area>0:notes[k]=reason
                append_area(k,portion)
        def append_area(k,geom):
            for p in polygons(geom):
                if p.area<=0:continue
                result['areas'].append([k,s.geometry.mapping(p)['coordinates']])
        owner_paths=comparison_paths(revision,who,d) if source_valid else []
        result['interiorLines']=interior_lines(owner_paths,source) if source_valid else []
        if result['interiorLines']:
            children={i:get(i).boundary for i in live if i!=who and who in ancestors(i)}
            start,end=active(live[who]['geo'],d)[:2]
            for finding in result['interiorLines']:
                line=s.LineString(finding['line'])
                finding['owners']=[who,*sorted(i for i,b in children.items() if line.intersection(b).length>0)]
                finding['reason']=f"형상 구간 {start} ~ {end or '현재'} · "+finding['reason']
        if source_valid and result['neighbors']:
            def raw(i):return original(active(live[i]['geo'],d)[2])
            neighbors={i for i in result['neighbors'] if raw(i).is_valid}
            paths={who:owner_paths,**{i:comparison_paths(revision,i,d) for i in result['neighbors'] if i in neighbors}}
            overlaps,gaps=_audit_cells(paths,neighbors)
            for name,edges in overlaps:
                reason=occupation_reason(name)
                kind=5 if reason else 0
                piece=_audit_geometry(edges,result,kind,[who,name],reason)
                if piece is not None:
                    panel=_panel(piece)
                    coords=[list(r.coords) for r in s.get_rings(panel)]
                    result['overlaps'].append(dict(kind=kind,peer=name,_piece=_cell_identity(piece,edges),bounds=list(panel.bounds),
                                                   geometry=s.geometry.mapping(piece),polygons=[coords],km2=_surface_area(piece)/1e6,reason=reason,**issue_focus(panel)))
                    result['areas'].append([kind,coords])
                    if reason:notes[kind]=reason
            # A parent, enclave or more distant owner can occupy an apparent
            # opening. Only fetch those extra runs if a bounded void exists.
            if gaps:
                boxes=[_lines(edges).envelope for edges,_ in gaps]
                invalid=[]
                others={}
                for i in live:
                    if i in paths:continue
                    candidate=raw(i)
                    envelope=candidate.envelope
                    if not any(envelope.intersects(box) for box in boxes):continue
                    if not candidate.is_valid:
                        invalid.append(envelope)
                        continue
                    # A remote mainland or archipelago can span the entire
                    # query in its bounding box. Only land reaching an opening
                    # can close it. Keep the final test on exact dated runs.
                    if any(candidate.intersects(box) for box in boxes):
                        others[i]=comparison_paths(revision,i,d)
                if others:
                    _,gaps=_audit_cells({**paths,**others},neighbors)
                for edges,owners in gaps:
                    if any(box.intersects(_lines(edges).envelope) for box in invalid):continue
                    piece=_audit_geometry(edges,result,1,owners)
                    if piece is None:continue
                    panel=_panel(piece)
                    if water is None:water=fixed_water(payload[1],html)
                    dry=dry_panel(panel,water)
                    first_area=len(result['areas'])
                    add_gap(dry)
                    if not panel.equals(dry) or len(result['areas'])!=first_area+1 or result['areas'][first_area][0]!=1:continue
                    coords=result['areas'][first_area][1]
                    result['gapRepairs'].append(dict(areaIndex=first_area,_piece=_cell_identity(piece,edges),
                        owners=owners,geometry=s.geometry.mapping(piece),bounds=list(panel.bounds),polygons=[coords],
                        km2=_surface_area(piece)/1e6,**issue_focus(panel)))
        findings=result['overlaps']+result['gapRepairs']
        if findings:
            numbers=issue_numbers(item.pop('_piece') for item in findings)
            for item,number in zip(findings,numbers):item['issueNumber']=number
        # A clipped neighbor may open a reviewed interior ring on one side.
        # Inspect only the portion still unassigned on the selected date.
        for index,(category,start,end,entities,sources,point,reason) in enumerate(_zones):
            if category!=4 or who not in entities or not start<=d<=end or category in notes:continue
            footprint=_review_mask(index,revision,comparison_paths)
            if footprint is None or not target.intersects(footprint):continue
            missing=footprint
            for name in live:
                obj=get(name)
                if missing.intersects(obj):missing=missing.difference(valid(obj))
                if missing.is_empty:break
            if missing.area>0:
                notes[category]=reason
                append_area(category,missing)
        from collections import Counter
        counts=Counter(k for k,_ in result['areas'])
        result['diagnostics']=[dict(kind=k,label=_issue_labels[k],count=counts[k],reason=notes.get(k,''))
                               for k in (0,1,4,5,6,7,8) if k<2 or counts[k]]
        result['summary']+='\n'+' · '.join(f"{t['label']} {t['count']}" for t in result['diagnostics'])
    return result


@dataclass(frozen=True)
class Boundary:
    # The day selects the actual shared runs on a miss. Moving within a
    # verified binding must not discard the prepared comparison.
    content: str
    day: str = field(compare=False)
    revision: str = field(compare=False)


def geometry_key(rows,who,date,revision):
    row=next((r for r in rows if r['id']==who),None)
    ref=active(row['geo'],date) if row and active(row['life'],date) else None
    return Boundary(ref[2],date,revision) if ref else None


def _panel(geometry):
    return s.transform(geometry,lambda xy:np.column_stack(_projection.transform(*xy.T))/U)


# WGS84 source edges are straight in longitude/latitude. Joining their ends
# with geodesics instead makes area depend on where an edge was subdivided.
# Integrate x * surface_density(latitude) dy around each oriented ring.
_nodes,_weights=np.polynomial.legendre.leggauss(12)
_earth=Geod(ellps='WGS84')


def _surface_area(piece):
    from math import fsum
    def ring_area(ring):
        xy=s.get_coordinates(ring)
        x,y=np.deg2rad(xy-[xy[0,0],0]).T
        dx,dy=np.diff(x),np.diff(y)
        total=np.zeros_like(dy)
        for u,w in zip((_nodes+1)/2,_weights/2):
            lat=y[:-1]+dy*u
            density=np.cos(lat)/(1-_earth.es*np.sin(lat)**2)**2
            total+=w*(x[:-1]+dx*u)*density
        return abs(fsum(total*dy))
    return (ring_area(piece.exterior)-fsum(map(ring_area,piece.interiors)))*_earth.a**2*(1-_earth.es)


def interior_lines(paths,source):
    """Inspect exterior incidences before parity erases duplicated segments."""
    seen=set()
    repeated=set()
    for path in paths:
        points=[tuple(Fraction(c) if isinstance(c,str) else c for c in p) for p in path]
        for a,b in zip(points,points[1:]):
            if a==b:continue
            key=(a,b) if a<b else (b,a)
            if key in seen:repeated.add(key)
            seen.add(key)
    if not repeated:return []
    lines=s.line_merge(_lines(sorted(repeated)))
    findings=[]
    for part in s.get_parts(lines):
        if not part.length or not source.contains(part):continue
        panel=_panel(part)
        findings.append(dict(kind='interior-line',label='내부 중복 외곽선',peer='',
            bounds=list(panel.bounds),line=list(panel.coords),meters=_earth.geometry_length(part),
            focusPoint=list(panel.interpolate(.5,normalized=True).coords[0]),
            reason='양쪽 면의 귀속을 확인하고 중복 외곽선을 공유경계로 연결하세요.'))
    return findings


def _coverage_edges(groups):
    # Undirected runs toggle ownership. Cancel internal seams before
    # noding. Floats retain their exact binary value, rational cuts retain
    # their source fractions. split_segments promotes operands before math.
    from territorial_faces import split_segments
    masks={}
    for i,paths in enumerate(groups):
        bit=1<<i
        for path in paths:
            points=[tuple(Fraction(c) if isinstance(c,str) else c for c in p) for p in path]
            for a,b in zip(points,points[1:]):
                if a==b:continue
                key=(a,b) if a<b else (b,a)
                masks[key]=masks.get(key,0)^bit
    return split_segments({k:v for k,v in masks.items() if v})


def _lines(edges):
    return s.multilinestrings(np.asarray(edges,dtype=float)) if edges else s.MultiLineString([])


@functools.lru_cache(12)
def difference(who,before,current,projection,load):
    """Resolve territorial change on the two dated WGS84 boundary graphs."""
    from territorial_faces import segment_coverage
    empty=dict(areas=[],gained=0.,lost=0.,paths=[])
    if before==current:return empty
    old,new=[load(ref.revision,who,ref.day) if ref else [] for ref in (before,current)]
    if (before and not old) or (current and not new):
        raise ValueError('Missing canonical boundary for '+who)
    edges=_coverage_edges((old,new))
    if all(mask==3 for mask in edges.values()):return empty
    # Even an unchanged edge can separate a gain from a loss (for example,
    # an enclave). Resolve both sides before dropping any common edges.
    lines,coverage=segment_coverage(edges)
    out=[]
    sizes=[]
    for kind,side in enumerate((2,1)):
        border=[(a,b) for a,b,l,r in lines if (coverage[l]==side)!=(coverage[r]==side)]
        area=0.
        for piece in polygons(_region(border) if border else s.Polygon()):
            area+=_surface_area(piece)
            panel=_panel(piece)
            out.append([kind,s.geometry.mapping(panel)['coordinates']])
        sizes.append(area/1e6)
    removed=[e for e,mask in edges.items() if mask==1]
    retained=[e for e,mask in edges.items() if mask&2]
    ink=visible_stroke_changes(_panel(_lines(removed)),_panel(_lines(retained)),U)
    return dict(areas=out,gained=sizes[0],lost=sizes[1],paths=[list(p.coords) for p in ink])
