import calendar, functools, gzip, json
from fractions import Fraction
from dataclasses import dataclass, field
import numpy as np
import shapely as s
from history_review import visible_stroke_changes
U=254000/96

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
    if dry.is_empty or dry.equals(panel):return dry
    # The lake stream stores projected Float32 vertices. Check complete
    # coverage at that precision only for a matching shoreline. Keep the
    # original double-precision difference for any partly dry opening.
    screen=s.transform(panel,lambda xy:xy.astype('<f4').astype(float))
    if screen.is_valid and not screen.is_empty and screen.area>0:
        for lake in lakes:
            if lake.covers(screen) and lake.boundary.intersection(screen.boundary).length>0:
                return s.Polygon()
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

def issue_number(piece):
    # Issues have no territorial face yet. Use a separate local number
    # space, checking the exact normalized polygon, never a digest prefix.
    from contextlib import closing
    import world_faces
    raw=s.to_wkb(s.normalize(piece),byte_order=1)
    with closing(world_faces.journal()) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS review_issue(number INTEGER PRIMARY KEY AUTOINCREMENT, polygon BLOB NOT NULL UNIQUE)')
        query='SELECT number FROM review_issue WHERE polygon=?'
        found=db.execute(query,(raw,)).fetchone()
        if not found:
            db.execute('INSERT OR IGNORE INTO review_issue(polygon) VALUES(?)',(raw,))
            found=db.execute(query,(raw,)).fetchone()
        return str(found[0])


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
def _screen(g):
    return valid(s.transform(g,lambda xy:(np.column_stack(_projection.transform(*xy.T))/U).astype('f').astype(float)))

@functools.lru_cache(12)
def _review_mask(index,revision,edition):
    kind,_,_,_,sources,point,_=_zones[index]
    if not revision:return None
    originals=[edition(revision,key,day) for key,day in sources]
    if any(g is None for g in originals):return None
    shapes=[_screen(g) for g in originals]
    union=s.union_all(shapes)
    seed=_screen(s.Point(point))
    for land in polygons(union):
        for ring in land.interiors:
            boundary=s.Polygon(ring)
            if boundary.contains(seed):return boundary.difference(union)
    return None

def classify_area(who,day,kind,poly,owner,revision,edition):
    for index,(category,start,end,entities,sources,point,reason) in enumerate(_zones):
        if who not in entities or not start<=day<=end:continue
        if kind==0:continue
        mask=_review_mask(index,revision,edition)
        if mask is None or not mask.intersects(poly):continue
        yield category,poly.intersection(mask),reason
        poly=poly.difference(mask)
        if poly.is_empty:return
    yield kind,poly,''

def comparison_outline(geometry, vertices):
    """Drop only proven straight subdivisions in the overlay operand.

    Rounding an exact intersection independently can bow a single straight
    edge in GEOS. Keep the stored ring, unknown points and ambiguous XYs intact.
    """
    if not vertices or geometry.is_empty or not geometry.is_valid:
        return geometry
    exact={}
    for xy,source in vertices:
        key=tuple(xy)
        point=tuple(map(Fraction,source))
        exact[key]=point if exact.get(key,point)==point else None

    def ring(line):
        coords=list(line.coords)[:-1]
        points=[exact.get(p) for p in coords]
        kept=[]
        for i,b in enumerate(points):
            a,c=points[i-1],points[(i+1)%len(points)]
            if a and b and c and min(a,c)<b<max(a,c):
                if (b[0]-a[0])*(c[1]-a[1])==(b[1]-a[1])*(c[0]-a[0]):
                    continue
            kept.append(coords[i])
        return kept if len(kept)>=3 else coords

    parts=[s.Polygon(ring(p.exterior),[ring(h) for h in p.interiors])
           for p in s.get_parts(geometry)]
    result=parts[0] if geometry.geom_type=='Polygon' else s.MultiPolygon(parts)
    return result if result.is_valid else geometry


def check(rows,q,shape,payload,html,original,edition,*,comparison_vertices=None):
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
    result=dict(neighbors=[],areas=[],overlaps=[],gapRepairs=[],lines=[],summary='',coverageBoxes=[])
    if q.get('coverageOnly'):
        children=[i for i in live if (active(live[i]['parents'],d) or ['','',''])[2]==who]
        parent=original(active(live[who]['geo'],d)[2])
        if children and parent.is_valid:
            child_geometries=[original(active(live[i]['geo'],d)[2]) for i in children]
            excess=s.union_all([obj.difference(parent) for obj in child_geometries if obj.is_valid])
            geodesic=Geod(ellps='WGS84')
            for part in polygons(excess):
                if part.area<=0:continue
                panel=s.transform(part,lambda xy:np.column_stack(_projection.transform(*xy.T))/U)
                area=abs(geodesic.geometry_area_perimeter(s.orient_polygons(part))[0])/1e6
                result['areas'].append([3,s.geometry.mapping(panel)['coordinates']])
                result['coverageBoxes'].append(dict(bounds=list(panel.bounds),km2=area))
        return result
    target=valid(g)
    source=original(active(live[who]['geo'],d)[2]) if q['issues'] else None
    for i in live:
        if i in ancestors(who) or who in ancestors(i):continue
        other=get(i)
        near=s.dwithin(target.envelope,other.envelope,2) and s.dwithin(target,other,2)
        if not near:
            if source is None or not source.is_valid:continue
            candidate=original(active(live[i]['geo'],d)[2])
            if not candidate.is_valid or not source.envelope.intersects(candidate.envelope) or not source.intersects(candidate):continue
        result['neighbors'].append(i)
    if q['issues']:
        if water is None:water=fixed_water(payload[1],html)
        notes={}
        result['diagnostics']=[]
        def occupation_reason(owner):
            for admin,base in ((who,owner),(owner,who)):
                for period in live[admin].get('occupation',[]):
                    if (period['phase']=='wartime' and period['territorialOwnerId'] in (base,(active(live[base].get('origins',[]),d) or ['','',''])[2])
                        and period['validFrom']<=d<=period['validTo']):
                        return live[admin]['base']+' · 전시 점령행정 · '+period['sourceId']
            return ''
        def add(kind,geom,owner=None):
            if geom.is_empty:return
            for k,portion,reason in classify_area(who,d,kind,geom,owner,revision,edition):
                if reason and portion.area>1e-9:notes[k]=reason
                append_area(k,portion,owner)
        def append_area(k,geom,owner):
            for p in polygons(geom):
                if p.area<=1e-9:continue
                result['areas'].append([k,s.geometry.mapping(p)['coordinates']])
        raw_neighbors={i:original(active(live[i]['geo'],d)[2]) for i in result['neighbors']}
        if comparison_vertices and source.is_valid and not source.is_empty:
            vertices=dict(comparison_vertices([who,*raw_neighbors],source.bounds))
            source=comparison_outline(source,vertices[who])
            raw_neighbors={i:comparison_outline(g,vertices[i]) for i,g in raw_neighbors.items()}
        geodesic=Geod(ellps='WGS84')
        if source.is_valid:
            for name,raw in raw_neighbors.items():
                if not raw.is_valid:continue
                reason=occupation_reason(name)
                kind=5 if reason else 0
                for piece in polygons(source.intersection(raw)):
                    if piece.area<=0:continue
                    # Keep all positive-area intersections, however small; never
                    # infer territorial overlap from projected/Float32 geometry.
                    area=abs(geodesic.geometry_area_perimeter(s.orient_polygons(piece))[0])/1e6
                    panel=s.transform(piece,lambda xy:np.column_stack(_projection.transform(*xy.T))/U)
                    if panel.is_empty:continue
                    coords=[list(r.coords) for r in s.get_rings(panel)]
                    result['overlaps'].append(dict(kind=kind,peer=name,issueNumber=issue_number(piece),bounds=list(panel.bounds),
                                                   polygons=[coords],km2=area,reason=reason,**issue_focus(panel)))
                    result['areas'].append([kind,coords])
                    if reason:notes[kind]=reason
        # A projected gap is a display artifact unless the original WGS84
        # polygons enclose an actual uncovered area. Exclude existing water and
        # all other owners in the selected date.
        if source.is_valid:
            adjacent=[obj for obj in raw_neighbors.values() if obj.is_valid]
            if adjacent:
                union=s.union_all([source,*adjacent])
                for part in polygons(union):
                    for ring in part.interiors:
                        hole=s.Polygon(ring)
                        if hole.boundary.intersection(source.boundary).length<=0:continue
                        if not any(hole.boundary.intersection(obj.boundary).length>0 for obj in adjacent):continue
                        hole=hole.difference(union)
                        if any(not obj.is_valid and obj.envelope.intersects(hole.envelope) for obj in raw_neighbors.values()):continue
                        panel_bounds=s.transform(hole,lambda xy:np.column_stack(_projection.transform(*xy.T))/U).envelope
                        for i in live:
                            if hole.is_empty:break
                            if i==who or i in result['neighbors']:continue
                            if not get(i).envelope.intersects(panel_bounds.buffer(.001)):continue
                            obj=original(active(live[i]['geo'],d)[2])
                            if not obj.envelope.intersects(hole.envelope):continue
                            if not obj.is_valid:
                                # Cannot establish uncovered territory against an invalid owner.
                                hole=s.Polygon();break
                            if hole.intersects(obj):hole=hole.difference(obj)
                        for piece in polygons(hole):
                            panel=s.transform(piece,lambda xy:np.column_stack(_projection.transform(*xy.T))/U)
                            if not panel.is_valid:continue
                            dry=dry_panel(panel,water)
                            first_area=len(result['areas'])
                            add(1,dry)
                            if not panel.equals(dry) or len(result['areas'])!=first_area+1 or result['areas'][first_area][0]!=1:continue
                            owners=[i for i,obj in {who:source,**raw_neighbors}.items() if obj.is_valid and piece.boundary.intersection(obj.boundary).length>0]
                            if len(owners)<2:continue
                            coords=result['areas'][first_area][1]
                            result['gapRepairs'].append(dict(areaIndex=first_area,issueNumber=issue_number(piece),
                                owners=owners,geometry=s.geometry.mapping(piece),bounds=list(panel.bounds),polygons=[coords],
                                km2=abs(geodesic.geometry_area_perimeter(s.orient_polygons(piece))[0])/1e6,**issue_focus(panel)))
        # A clipped neighbor may open a reviewed interior ring on one side.
        # Inspect only the portion still unassigned on the selected date.
        for index,(category,start,end,entities,sources,point,reason) in enumerate(_zones):
            if category!=4 or who not in entities or not start<=d<=end or category in notes:continue
            footprint=_review_mask(index,revision,edition)
            if footprint is None or not target.intersects(footprint):continue
            missing=footprint
            for name in live:
                obj=get(name)
                if missing.intersects(obj):missing=missing.difference(valid(obj))
                if missing.is_empty:break
            if missing.area>1e-9:
                notes[category]=reason
                append_area(category,missing,None)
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


def _changed_edges(old,new):
    # An undirected edge toggles membership. Duplicate seams within an
    # owner cancel. Masks 1 and 2 are old and new, mask 3 is a shared line.
    from territorial_faces import rational,split_segments
    masks={}
    for bit,paths in ((1,old),(2,new)):
        for path in paths:
            points=list(map(rational,path))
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
    edges=_changed_edges(old,new)
    if all(mask==3 for mask in edges.values()):return empty
    # Even an unchanged edge can separate a gain from a loss (for example,
    # an enclave). Resolve both sides before dropping any common edges.
    lines,coverage=segment_coverage(edges)
    out=[]
    sizes=[]
    for kind,side in enumerate((2,1)):
        border=[(a,b) for a,b,l,r in lines if (coverage[l]==side)!=(coverage[r]==side)]
        area=0.
        if border:
            boundary=_lines(border)
            region=s.build_area(boundary)
            if region.is_empty or not region.is_valid or not region.boundary.equals(boundary):
                raise ValueError('Cannot represent the exact change boundary in WGS84')
            for piece in polygons(region):
                area+=_surface_area(piece)
                panel=_panel(piece)
                # Restoration matches the displayed vertex stream. Never
                # use rounded coordinates to decide if a change exists.
                screen=s.transform(panel,lambda xy:xy.astype('f').astype(float))
                if screen.is_valid and screen.area>0:panel=screen
                out.append([kind,s.geometry.mapping(panel)['coordinates']])
        sizes.append(area/1e6)
    removed=[e for e,mask in edges.items() if mask==1]
    retained=[e for e,mask in edges.items() if mask&2]
    ink=visible_stroke_changes(_panel(_lines(removed)),_panel(_lines(retained)),U)
    return dict(areas=out,gained=sizes[0],lost=sizes[1],paths=[list(p.coords) for p in ink])
