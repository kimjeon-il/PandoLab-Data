"""Fit full vector coastlines at a specified display scale; never rasterize."""
from math import ceil, isfinite
import numpy as np
import json
from pyproj import Transformer
from shapely import affinity, hausdorff_distance
from shapely.geometry import LineString, Polygon

_KEYS = {"metresPerCssPixel", "maxSourceOffsetM", "chordErrorPx", "smoothingPx"}


NOMINAL_SCALE = 10_000_000
CSS_PX_M = .0254 / 96
TO_SCREEN_M = Transformer.from_crs(4326, 8857, always_xy=True)
TO_WGS84 = Transformer.from_crs(8857, 4326, always_xy=True)
CHORD_PX = .03


def metres_per_css_pixel(scale_denominator=NOMINAL_SCALE):
    if scale_denominator != NOMINAL_SCALE:
        raise ValueError("Display geometry requires 1:10000000 at 96 CSS dpi")
    return scale_denominator * CSS_PX_M


def write_screen_svg(folder, paths):
    """Full-precision accepted paths, separate from the enlarged review image."""
    xy=np.concatenate(paths)
    x,y=xy.min(axis=0)-.1
    w,h=np.ptp(xy,axis=0)+.2
    commands=[]
    for points in paths:
        d="M"+" L".join(f"{a!r},{-b!r}" for a,b in points)
        commands.append(d+(" Z" if points[0]==points[-1] else ""))
    svg=(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x} {-y-h} {w} {h}" '
         f'width="{w}" height="{h}" data-crs="EPSG:8857" data-scale="{NOMINAL_SCALE}" '
         f'data-css-dpi="96"><path d="{" ".join(commands)}" fill="none" stroke="black" stroke-width=".05"/></svg>')
    (folder/"display.svg").write_text(svg,encoding="utf8")


def require_unbroken_coast(coords):
    """Fit only real coasts. Split open paths at the meridian before fitting."""
    if (any(abs(x) == 180 for x, _ in coords[1:-1])
            or any(abs(x-u) > 180 or (abs(x) == 180 and x == u)
                   for (x, _), (u, _) in zip(coords, coords[1:]))):
        raise ValueError("Split the coast at the date-line seam and keep both endpoints fixed")


def freeze_path(path, *, endpoints=None, unit=1, anchors=None, svg_paths=None):
    """Encode an approved EPSG:8857 path, preserving its direction and anchors."""
    mpp = metres_per_css_pixel()
    tolerance = CHORD_PX * mpp
    screen = [(x*unit, y*unit) for x,y in path]
    if svg_paths is not None:
        svg_paths.append([(float(x/mpp),float(y/mpp)) for x,y in screen])
    def inverse(point):
        lon, lat = TO_WGS84.transform(*point)
        # Equal Earth can wrap the inverse of the right cut to the left cut.
        # Resolve only projection roundoff, never move a nearby real shoreline.
        if abs(abs(lon)-180) < 1e-10:
            lon = 180.0 if point[0] > 0 else -180.0
        return lon, lat

    geo = list(anchors) if anchors is not None else [inverse(p) for p in screen]
    if len(geo)!=len(screen) or len(screen)<2:
        raise ValueError("Missing display path vertices")
    if endpoints:
        geo[0],geo[-1] = endpoints
    out = [geo[0]]

    def distance(point, target):
        x,y = TO_SCREEN_M.transform(*point)
        return np.hypot(x-target[0], y-target[1])

    def segment(a,b,p,q,depth=0):
        if not (distance(p,a)<=tolerance and distance(q,b)<=tolerance) or abs(p[0]-q[0])>180:
            raise ValueError("Outside projection domain or fixed endpoint moved")
        # The cut closes a polygon, it is not a straight projected coast.
        # Sampling its projected chord would create a wedge inside the land.
        if abs(p[0]) == 180 and p[0] == q[0]:
            out.append(q)
            return
        # Test the actual geographic chord, not just its projected endpoints.
        for i in (2,1,3):
            interp=lambda u,v: tuple(((4-i)*x+i*y)/4 for x,y in zip(u,v))
            if distance(interp(p,q),interp(a,b)) > tolerance/2:
                if depth>=16 or abs(p[0]-q[0])>180:
                    raise ValueError("Split the reach at the projection seam before export")
                mid=tuple((x+y)/2 for x,y in zip(a,b))
                g=inverse(mid)
                segment(a,mid,p,g,depth+1)
                segment(mid,b,g,q,depth+1)
                return
        out.append(q)
    for a,b,p,q in zip(screen,screen[1:],geo,geo[1:]):
        segment(a,b,p,q)
    return out


def freeze_geometry(g, unit=1, *, svg_paths=None):
    from shapely.geometry import shape, mapping
    def convert(coords):
        if isinstance(coords[0][0], (int,float)):
            return freeze_path(coords,unit=unit,svg_paths=svg_paths)
        return [convert(part) for part in coords]
    saved=shape(dict(type=g["type"],coordinates=convert(g["coordinates"])))
    if saved.is_empty or not saved.is_valid:
        raise ValueError("Invalid topology after WGS 84 conversion")
    return mapping(saved)


def write_fixed(path, value):
    """Read the actual saved coordinates back before accepting a candidate."""
    payload=json.dumps(value,sort_keys=True,separators=(",",":"),allow_nan=False)
    path.write_text(payload+"\n",encoding="utf8")
    if json.loads(path.read_text(encoding="utf8"))!=json.loads(payload):
        raise ValueError("Saved display coordinates differ from the verified path")


def verify_water_candidate(source, candidate):
    """Admit a topology-constrained native result only at the common scale.

    Preserve its exact junctions and coordinates. If any chord needs extra
    points, hold the entire network rather than resampling one side alone.
    """
    from shapely.geometry import shape
    from shapely.ops import transform
    mpp=metres_per_css_pixel()
    def projected(geometry):
        g=shape(geometry)
        if not g.is_valid or g.is_empty:
            raise ValueError("Invalid historical water geometry")
        return transform(TO_SCREEN_M.transform,g)
    before=projected(source["water"])
    after=projected(candidate["water"])
    limit=COAST_COVERAGE_PROFILE["sourceOffsetPx"]
    def check_path(coords):
        path=[TO_SCREEN_M.transform(*v) for v in coords]
        if freeze_path(path,anchors=coords)!=coords:
            raise ValueError("Historical network requires shared subdivision")
    def check_offset(a,b):
        # Vertex distances plus half a sample interval bound both directions.
        if a.equals_exact(b,0):
            return
        if _offset_bound(_distance_index(a),_distance_index(b),step=.05*mpp)>limit*mpp:
            raise ValueError("Historical water exceeds the 1:10M source corridor")
    check_offset(before,after)
    for polygon in candidate["water"]["coordinates"]:
        for ring in polygon:
            check_path(ring)
    for a,b in zip(source["network"]["features"],candidate["network"]["features"],strict=True):
        check_path(b["geometry"]["coordinates"])
        check_offset(projected(a["geometry"]),projected(b["geometry"]))
    return dict(scaleDenominator=NOMINAL_SCALE,cssDpi=96,projection="EPSG:8857",
                coordinateSpace="EPSG:4326",chordErrorPx=CHORD_PX,sourceOffsetPx=limit)


def normalize_screen_profile(profile):
    if not isinstance(profile, dict) or set(profile) != _KEYS:
        raise ValueError("coastScreen requires " + ", ".join(sorted(_KEYS)))
    strengths = profile["smoothingPx"]
    positive = lambda n: type(n) in (int, float) and isfinite(n) and n > 0
    if not isinstance(strengths, (tuple, list)) or not 1 <= len(strengths) <= 8:
        raise ValueError("smoothingPx requires one to eight trial strengths")
    if not all(positive(x) for x in strengths) or not all(
        positive(profile[k]) for k in _KEYS - {"smoothingPx"}
    ):
        raise ValueError("coastScreen values must be finite positive numbers")
    return {**profile, "smoothingPx": tuple(sorted(set(strengths), reverse=True))}


def screen_coordinates(coords, metres_per_px, *, origin):
    return (np.asarray(coords, dtype=float) - np.asarray(origin)) / metres_per_px


def trace_visible_outline(polygon, metres_per_px):
    """Reduce short notches using the original contour, without buffer arcs."""
    if polygon.geom_type!="Polygon" or polygon.is_empty or not polygon.is_valid:
        raise ValueError("Expected a valid polygon to trace")
    ox,oy=polygon.exterior.coords[0]
    px=affinity.scale(affinity.translate(polygon,-ox,-oy),
                      1/metres_per_px,1/metres_per_px,origin=(0,0))
    px=px.simplify(.25,preserve_topology=True)
    return affinity.translate(affinity.scale(px,metres_per_px,metres_per_px,origin=(0,0)),ox,oy)


def _peak_turn(line):
    a = np.diff(np.asarray(line.coords), axis=0)
    a = a[np.linalg.norm(a, axis=1) > 1e-9]
    if a.shape[0] < 2:
        return 0.
    if line.is_ring:
        a = np.vstack((a, a[0]))
    d, e = a[:-1], a[1:]
    return float(np.degrees(np.abs(np.arctan2(d[:,0]*e[:,1] - d[:,1]*e[:,0],np.sum(d*e,axis=1)))).max())


def fit_screen_arc(raw, begin, end, strength_px, profile, *, enforce_source_offset=True):
    o = normalize_screen_profile(profile)
    mpp, cap = o["metresPerCssPixel"], o["maxSourceOffsetM"]
    origin = np.asarray(raw[0], dtype=float)
    vector = screen_coordinates(raw, mpp, origin=origin)
    source = LineString(raw)
    # Trace the unpruned vector by cumulative arc length so dense raw vertices
    # do not receive extra fitting weight. The scale is independent of monitor DPR.
    distance = np.r_[0, np.cumsum(np.linalg.norm(np.diff(vector,axis=0),axis=1))]
    if distance[-1] <= 0 or not source.is_simple:
        raise ValueError("Invalid vector source for screen fit")
    divisions = max(8,ceil(distance[-1] / .25))
    if divisions > 12000:
        raise ValueError("Split long coast at verified anchors before screen fitting")
    parameter = np.linspace(0, 1, divisions+1)
    samples = np.column_stack([np.interp(parameter*distance[-1], distance, dim) for dim in vector.T])
    samples[0], samples[-1] = screen_coordinates([begin, end], mpp, origin=origin)
    closed = tuple(begin) == tuple(end)
    weights = None if closed else np.r_[1000,np.ones(divisions-1),1000]
    from scipy.interpolate import make_splprep
    spline, _ = make_splprep(samples.T, u=parameter, w=weights, s=len(samples)*strength_px**2,
                            bc_type="periodic" if closed else None)
    epsilon = o["chordErrorPx"]
    steps = max(16,ceil(distance[-1] / min(.125,epsilon/3)))
    if steps>48000:
        raise ValueError("Requested screen output error requires smaller anchored reaches")
    fitted = spline(np.linspace(0,1,steps+1)).T
    fitted[0], fitted[-1] = samples[0],samples[-1]
    dense = LineString(fitted)
    if not dense.is_simple or (closed and not Polygon(dense).is_valid):
        raise ValueError("Screen curve crosses or collapses the source")
    limit = max(30, _peak_turn(dense)+8)
    for tolerance in (epsilon, epsilon/2, epsilon/4, epsilon/8, 0):
        line = dense.simplify(tolerance,preserve_topology=True) if tolerance else dense
        if not line.is_simple or (closed and (not line.is_ring or not Polygon(line).is_valid)):
            continue
        if _peak_turn(line)>limit or hausdorff_distance(dense,line,densify=.25)>epsilon:
            continue
        coordinates = [tuple(p) for p in np.asarray(line.coords)*mpp+origin]
        coordinates[0],coordinates[-1] = tuple(begin),tuple(end)
        meters = LineString(coordinates)
        if not enforce_source_offset or hausdorff_distance(meters,source,densify=.25) <= cap:
            return coordinates
    raise ValueError("No screen curve within source displacement and output limits")

# Worldwide coast preview profile. All tolerances below are CSS pixels in an
# EPSG:8857 view, at 1:10M and 96 CSS dpi. Reach/historical settings are separate.
COAST_COVERAGE_PROFILE = dict(scaleDenominator=NOMINAL_SCALE, cssDpi=96,
    islandAreaPx2=.20, islandSpanPx=.70, spurNeckPx=.25, spurDepthPx=.50,
    simplifyPx=.18, cornerTurnDegrees=35, cornerOffsetPx=.08,
    sourceOffsetPx=.30, chordErrorPx=CHORD_PX)


def _polygons(value):
    if value.geom_type=="Polygon":
        return [] if value.is_empty else [value]
    if value.geom_type=="MultiPolygon":
        return list(value.geoms)
    raise ValueError("Expected a valid polygon or multipolygon")


def _span(p, cap):
    x,y,z,w=p.bounds
    if max(z-x,w-y)>=cap:
        return False
    if np.hypot(z-x,w-y)<cap:
        return True
    hull=np.array(p.convex_hull.exterior.coords[:-1])
    return not any(np.max(np.sum((hull-v)**2,axis=1))>=cap**2 for v in hull)


def _cubic_points(p, tol, depth=0):
    # The two control points' distance to the finite endpoint chord bounds
    # the curve's excursion from it by convexity. Subdivide only where needed.
    chord=LineString([p[0],p[3]])
    from shapely.geometry import Point
    if max(chord.distance(Point(p[1])),chord.distance(Point(p[2])))<=tol:
        return [tuple(p[0]),tuple(p[3])]
    if depth>=16:
        raise ValueError("Cannot linearize coast curve under the chord limit")
    a,b,c=(p[:-1]+p[1:])/2
    d,e=(a+b)/2,(b+c)/2
    m=(d+e)/2
    return _cubic_points(np.array([p[0],a,d,m]),tol,depth+1)[:-1]+_cubic_points(
        np.array([m,e,c,p[3]]),tol,depth+1)


def _prepare_ring(ring, guard, *, spurs, curve, closed=True):
    from shapely.geometry import Point
    p=np.array(ring.coords[:-1] if closed else ring.coords[:])
    rules=COAST_COVERAGE_PROFILE
    count=len(p); flags={}; removed=0
    if count<4:
        spurs=False
    if spurs:
        # Geometry-only terminal test: a tight U-turn between close base
        # points, with a real narrow neck and a short single tip. Do not
        # cut buffer-shaped patches from either side of the coastline.
        drop=set()
        for i in (range(count) if closed else range(1,count-1)):
            v=p[i]
            a,b=p[(i-1)%count],p[(i+1)%count]
            neck=np.linalg.norm(a-b); u=v-a; w=b-v
            un,wn=np.linalg.norm(u),np.linalg.norm(w)
            if not 1e-9<neck<rules["spurNeckPx"] or min(un,wn)<=0:
                continue
            if max(un,wn)>=rules["spurDepthPx"] or float(u@w)/(un*wn)>-.5:
                continue
            if (i-1)%count in drop or (i+1)%count in drop or len(drop)>=count-3:
                continue
            wedge=Polygon([a,v,b])
            if not wedge.is_valid or wedge.is_empty or wedge.intersects(guard):
                continue
            drop.add(i)
        p=np.array([v for i,v in enumerate(p) if i not in drop]);removed=len(drop)
    if curve:
        for i in (range(len(p)) if closed else range(1,len(p)-1)):
            v=p[i]
            a,b=p[(i-1)%len(p)],p[(i+1)%len(p)]
            u,w=v-a,b-v; un,wn=np.linalg.norm(u),np.linalg.norm(w)
            if min(un,wn)<=1e-8:
                continue
            turn=np.degrees(np.arccos(np.clip((u@w)/(un*wn),-1,1)))
            if not rules["cornerTurnDegrees"]<=turn<150:
                continue
            d=min(.14,.28*min(un,wn))
            if d<=rules["chordErrorPx"]:
                continue
            start,end=v-d*u/un,v+d*w/wn
            wedge=Polygon([start,v,end])
            if wedge.is_empty or not wedge.is_valid or wedge.intersects(guard):
                continue
            c=np.array([start,start+2*(v-start)/3,end+2*(v-end)/3,end])
            new=_cubic_points(c,rules["chordErrorPx"])
            prior=LineString([start,v,end])
            if hausdorff_distance(prior,LineString(new),densify=.25)<=rules["cornerOffsetPx"]:
                flags[i]=new
    seq=[xy for i,v in enumerate(p) for xy in flags.get(i,[tuple(v)])]
    return (seq+[seq[0]] if closed else seq),removed,len(flags),len(p)


def _remake(g,guard,*,spurs=False,curve=False):
    from shapely.geometry import MultiPolygon
    parts=[];removed=curves=anchors=0
    for p in _polygons(g):
        rings=[]
        for r in [p.exterior,*p.interiors]:
            seq,a,b,c=_prepare_ring(r,guard,spurs=spurs,curve=curve)
            rings.append(seq);removed+=a;curves+=b;anchors+=c
        parts.append(Polygon(rings[0],rings[1:]))
    if len(parts)==1:
        return parts[0],removed,curves,anchors
    return MultiPolygon(parts),removed,curves,anchors


def _distance_index(g):
    from shapely import linestrings, STRtree
    segments=[]
    paths=[g] if g.geom_type=="LineString" else (
        r for p in _polygons(g) for r in [p.exterior,*p.interiors])
    for r in paths:
        a=np.asarray(r.coords)
        segments.append(np.stack((a[:-1],a[1:]),axis=1))
    xy=np.concatenate(segments)
    return xy,STRtree(linestrings(xy))


def _offset_bound(source, target, step=.05):
    # Distance is 1-Lipschitz along the line. Every point is at most half
    # the sampling step from a queried point, including each segment end.
    from shapely import points
    def direction(segments, index):
        lengths=np.linalg.norm(segments[:,1]-segments[:,0],axis=1)
        steps=np.maximum(1,np.ceil(lengths/step).astype(int))
        if sum(steps)>4_000_000:
            raise ValueError("Coastal coverage offset check exceeds segment budget")
        pos=np.repeat(np.arange(len(steps)),steps)
        local=np.arange(len(pos))-np.repeat(np.cumsum(steps)-steps,steps)
        t=local/steps[pos]
        a,b=segments[pos,0],segments[pos,1]
        samples=a+(b-a)*t[:,None]
        if not np.array_equal(segments[-1,1],segments[0,0]):
            samples=np.vstack((samples,segments[-1,1]))
        _,d=index.query_nearest(points(samples),all_matches=False,return_distance=True)
        return float(np.max(d))
    a,ia=source
    b,ib=target
    return max(direction(a,ib),direction(b,ia))+step/2


def _simplify_joint_spans(base, guard, valid_or_reason):
    """Propose independent open coast arcs without moving common junctions."""
    from shapely import intersects, linestrings
    from shapely.geometry import MultiPolygon

    rules=COAST_COVERAGE_PROFILE
    layout=[]; source=[]; proposals={}; stats={}; accepted={}
    protected=0
    for poly in _polygons(base):
        rings=[]
        for ring in (poly.exterior,*poly.interiors):
            pts=list(ring.coords)
            n=len(pts)-1
            flags=intersects(linestrings(np.stack((pts[:-1],pts[1:]),axis=1)),guard)
            cuts=sorted({0,n,*range(64,n,64),*(i for i in range(1,n) if flags[i]!=flags[i-1])})
            indexes=[]
            for lo,hi in zip(cuts,cuts[1:]):
                arc=pts[lo:hi+1];idx=len(source)
                indexes.append(idx);source.append(arc)
                if flags[lo] or len(arc)<3:
                    protected+=bool(flags[lo])
                    continue
                reduced=list(LineString(arc).simplify(rules["simplifyPx"],preserve_topology=False).coords)
                if len(reduced)>=len(arc) or LineString(reduced).intersects(guard):
                    continue
                trimmed,spurs,_,_=_prepare_ring(LineString(reduced),guard,spurs=True,curve=False,closed=False)
                rounded,_,corners,anchors=_prepare_ring(LineString(trimmed),guard,spurs=False,curve=True,closed=False)
                fitted=len(rounded)<len(arc)
                proposals[idx]=(rounded if fitted else trimmed,trimmed)
                stats[idx]=(spurs,corners if fitted else 0,anchors)
            rings.append(indexes)
        layout.append(rings)

    def rebuild(extra):
        parts=[]
        for rings in layout:
            built=[]
            for ids in rings:
                coords=[]
                for i in ids:
                    coords.extend(extra.get(i,accepted.get(i,source[i]))[:-1])
                if len(coords)<3:
                    return None
                built.append(coords+[coords[0]])
            parts.append(Polygon(built[0],built[1:]))
        return parts[0] if len(parts)==1 else MultiPolygon(parts)

    rejected=[]; rounded_result={}; checks=0
    def try_group(ids):
        nonlocal checks
        if not ids:return
        for variant in (0,1):
            if variant and all(proposals[i][0]==proposals[i][1] for i in ids):break
            edit={i:proposals[i][variant] for i in ids}
            candidate=rebuild(edit)
            checks+=1
            reason=valid_or_reason(candidate) if candidate is not None else "ring collapsed"
            if reason is None:
                accepted.update(edit);rounded_result.update({i:variant==0 for i in ids})
                return
        if len(ids)==1:
            rejected.append(reason)
        else:
            m=len(ids)//2
            try_group(ids[:m]);try_group(ids[m:])

    try_group(list(proposals))
    out=rebuild({}) if accepted else base
    info=dict(protectedSpans=protected,acceptedSpans=len(accepted),rejectedSpans=len(rejected),spanValidationPasses=checks)
    notes=["spans kept without rounding: "+", ".join(sorted(set(rejected)))] if rejected else []
    return out,sum(stats[i][0] for i in accepted),sum(stats[i][1] for i in accepted if rounded_result[i]),sum(stats[i][2] for i in accepted),info,notes


def _joint_source(spec, source, frame, review_crop):
    from shapely import get_parts
    from shapely.geometry import LineString, Point
    from shapely.ops import split

    seam = LineString(spec["coordinates"])
    if seam.is_empty or not seam.is_simple or seam.is_closed or not spec.get("coastContactEvidence"):
        raise ValueError("Joint coast requires an open simple border and source evidence")
    ends = (seam.coords[0], seam.coords[-1])
    if review_crop and any(frame.boundary.distance(Point(p)) <= 1e-8 for p in ends):
        raise ValueError("A crop edge cannot be an approved source coast contact")
    owners = spec["owners"]
    if len(owners) != 2 or any(not r["id"] for r in owners) or owners[0]["id"] == owners[1]["id"]:
        raise ValueError("Joint coast requires two distinct owners")

    def assemble(land, label):
        parts = [p for p in _polygons(land) if p.covers(seam)]
        if len(parts) != 1:
            raise ValueError(f"Border is not contained in one {label} mainland")
        mainland = parts[0]
        exterior = set(mainland.exterior.coords)
        hits = list(get_parts(seam.intersection(mainland.boundary)))
        if not set(ends) <= exterior or any(p.geom_type != "Point" for p in hits) or {
            tuple(p.coords[0]) for p in hits
        } != set(ends):
            raise ValueError(f"Border must meet {label} coast at exactly the two approved vertices")
        faces = list(get_parts(split(mainland, seam)))
        if (len(faces) != 2 or any(p.geom_type != "Polygon" or not p.is_valid for p in faces)
                or not faces[0].union(faces[1]).equals(mainland)
                or not faces[0].intersection(faces[1]).equals(seam)):
            raise ValueError(f"Joint {label} coast and border do not close two mainland faces")
        matched = []
        for owner in owners:
            hit = [p for p in faces if p.contains(Point(owner["probe"]))]
            if len(hit) != 1 or hit[0] in matched:
                raise ValueError(f"Owner probes do not identify opposite sides of the {label} border")
            matched.append(hit[0])
        return matched

    assemble(source, "source")
    return seam, ends, owners, assemble


def prepare_coast_coverage(case):
    from shapely import coverage_simplify, get_parts
    from shapely.geometry import MultiPolygon, Point, box, mapping, shape
    from shapely.ops import unary_union
    rules=COAST_COVERAGE_PROFILE
    if case.get("surface","land") not in ("land","water"):
        raise ValueError("Expected land or water coverage")
    if case.get("coordinateSpace")!="EPSG:8857-css-px":
        raise ValueError("Coast coverage requires explicit EPSG:8857-css-px geometry")
    if case.get("scaleDenominator")!=rules["scaleDenominator"]:
        raise ValueError("Coast coverage profile is fixed at 1:10000000")
    if case.get("historicalPeriod"):
        from datetime import date
        from urllib.parse import urlparse
        period=case["historicalPeriod"]; evidence=case["source"]
        links=[urlparse(uri) for uri in evidence.get("refs",[])]
        domains={u.hostname.lower().removeprefix("www.") for u in links if u.scheme=="https" and u.hostname}
        d=date.fromisoformat
        if not evidence.get("edition") or len(domains)<2 or not (
            d(evidence["validFrom"])<=d(period["validFrom"])<=d(period["validTo"])<=d(evidence["validTo"])
        ):
            raise ValueError("Historical coastline requires dated source and two independent publications")
    source=shape(case["geometry"]);frame=box(*case["frame"])
    if not source.is_valid or source.is_empty or not frame.covers(source):
        raise ValueError("Invalid source coastline or frame")
    guards=[shape(g) for g in case.get("protectedAreas",[])]
    points=[Point(x) for x in case.get("fixedPoints",[])]
    # Only edit islands that are present in their entirety. Never work on
    # a cutout to be spliced back: crop edges may be used for diagnostics only.
    frame_guard=frame.boundary.buffer(.08)
    review_crop=case.get("reviewCrop",False)
    if type(review_crop) is not bool:raise ValueError("reviewCrop must be boolean")
    if not review_crop and source.intersects(frame.boundary):
        raise ValueError("Coast touches the frame; supply whole rings or mark this reviewCrop")
    joint = _joint_source(case["sharedBorder"],source,frame,review_crop) if "sharedBorder" in case else None
    joint_points = [Point(c) for c in joint[1]] if joint else []
    tests=[]
    for v in case.get("connections",[]):
        if v["kind"] not in ("water","land"):
            raise ValueError("Connection kind must be water or land")
        corridor=shape(v["corridor"])
        a,b=map(Point,v["points"])
        if not corridor.is_valid or not frame.covers(corridor) or not corridor.covers(a) or not corridor.covers(b):
            raise ValueError("Connection corridor or witness is outside the source domain")
        guards.append(corridor)
        tests.append((v["kind"],corridor,a,b))
    inland=[Point(x) for x in case.get("isolatedWaterPoints",[])]
    guard=unary_union([frame_guard,*guards,*[x.buffer(.08) for x in points]])
    kept=[];islands=0
    for part in _polygons(source):
        if (case.get("surface","land")=="land" and not part.interiors and part.area<rules["islandAreaPx2"]
            and not part.intersects(guard) and _span(part,rules["islandSpanPx"])):
            islands+=1
        else:
            kept.append(part)
    if not kept:
        raise ValueError("All source land is below display scale; specify protected objects")
    base=MultiPolygon(kept) if len(kept)>1 else kept[0]
    if joint:
        points.extend(joint_points)
        guard=guard.union(unary_union([p.buffer(.08) for p in joint_points]))
    census=lambda g: sorted(len(p.interiors) for p in _polygons(g))
    def checks(candidate):
        if not candidate.is_valid or not frame.buffer(1e-8).covers(candidate) or census(candidate)!=census(base):
            return "invalid, changed number of parts/holes, or left its source frame"
        if any(p.distance(candidate.boundary)>1e-8 for p in points):
            return "moved a fixed coast point"
        if joint:
            try:
                joint[3](candidate,"candidate")
            except ValueError as error:
                return str(error)
        if any(candidate.symmetric_difference(base).intersection(g).area>1e-9
               for g in (shape(x) for x in case.get("protectedAreas",[]))):
            return "changed a protected area"
        if not review_crop and candidate.intersection(frame.boundary).symmetric_difference(base.intersection(frame.boundary)).length>1e-8:
            return "changed a crop edge"
        other=frame.difference(candidate) if tests or inland else None
        wet,dry=(candidate,other) if case.get("surface")=="water" else (other,candidate)
        for kind,corridor,a,b in tests:
            x=wet if kind=="water" else dry
            core=x.intersection(corridor).buffer(-.02,quad_segs=6)
            if not any(p.geom_type=="Polygon" and p.covers(a) and p.covers(b) for p in
                       ([core] if core.geom_type=="Polygon" else getattr(core,"geoms",[]))):
                return f"closed an original {kind} corridor"
        for probe in inland:
            cells=[g for g in get_parts(wet) if g.geom_type=="Polygon" and g.covers(probe)]
            if len(cells)!=1 or cells[0].intersects(frame.boundary):
                return "lost or opened a protected lake"
        return None
    source_index=None
    offset_cache={}
    def offset(g):
        nonlocal source_index
        if g.equals_exact(base,0):
            return 0.
        key=g.wkb
        if key not in offset_cache:
            if source_index is None:source_index=_distance_index(base)
            offset_cache[key]=_offset_bound(source_index,_distance_index(g))
        return offset_cache[key]
    def valid_or_reason(g):
        reason=checks(g)
        if reason:return reason
        bound=offset(g)
        if not isfinite(bound) or bound>rules["sourceOffsetPx"]:
            return "retained-source deviation exceeded 0.30px"
        return None
    if (reason:=checks(base)):
        raise ValueError("Source constraint fails: "+reason)
    n=lambda g: sum(len(r.coords)-1 for p in _polygons(g) for r in [p.exterior,*p.interiors])
    if joint:
        result,spurs,corner,anchors,span_info,warnings=_simplify_joint_spans(base,guard,valid_or_reason)
        simplifier="protected-spans"
    else:
        # Simplify once across the land coverage; any failed stage stays visible
        # in the receipt and cannot be silently accepted as a fitted result.
        simplified=coverage_simplify(base,rules["simplifyPx"])
        spurs=corner=0
        spine=simplified
        warnings=[]
        simplifier="effective-area"
        if (reason:=valid_or_reason(spine)):
            # Area-based thinning does not promise a maximum position error.
            # Keep the user profile constant; use its same .18px as a distance
            # tolerance before deciding whether to retain the source.
            simplifier="topology-preserving-distance"
            spine=base.simplify(rules["simplifyPx"],preserve_topology=True)
            if (fallback_reason:=valid_or_reason(spine)):
                warnings.append("simplification: "+reason+"; "+fallback_reason)
                simplifier="source-retained"
                spine=base
        if simplifier!="source-retained":
            trimmed,k,_,_=_remake(spine,guard,spurs=True)
            if (reason:=valid_or_reason(trimmed)):
                warnings.append("terminal bends: "+reason)
            else:
                spine=trimmed;spurs=k
        result,_,corner,anchors=_remake(spine,guard,curve=True)
        if (reason:=valid_or_reason(result)):
            warnings.append("rounding: "+reason)
            result=spine;corner=0
    receipt=dict(status="review-only", reviewCrop=review_crop, profile=rules.copy(),
        historicalPeriod=case.get("historicalPeriod"), source=case.get("source"), sourceVertices=n(source),
        retainedSourceVertices=n(base), omittedIslands=islands, omittedTerminalBends=spurs,
        roundedCorners=corner, curveAnchorVertices=anchors, storedVertices=n(result),
        sourceOffsetCssPx=offset(result),sourceOffsetIsConservativeBound=True,
        testedCorridors=len(tests), testedIsolatedWater=len(inland), simplifier=simplifier, heldStages=warnings)
    if joint:
        from shapely.geometry.polygon import orient
        seam,_,owners,assemble = joint
        # Return the ring with the exact common coordinate run, oriented
        # oppositely for the two sides. Detached components are not reassigned.
        ordered = [orient(p,sign=1) for p in assemble(result,"output")]
        coords = list(seam.coords)
        def direction(face):
            ring = list(face.exterior.coords)[:-1]
            cyclic = ring + ring[:len(coords)-1]
            for i in range(len(ring)):
                run = cyclic[i:i+len(coords)]
                if run == coords: return 1
                if run == coords[::-1]: return -1
            raise ValueError("Output rings lost the exact approved border coordinate run")
        directions = [direction(p) for p in ordered]
        if directions[0] != -directions[1]:
            raise ValueError("Output rings do not traverse the approved border in opposite directions")
        receipt["sharedBorder"] = dict(coordinates=[list(c) for c in coords],
            coastContactEvidence=case["sharedBorder"]["coastContactEvidence"],
            owners=[dict(id=o["id"],geometry=mapping(g),borderDirection=d)
                    for o,g,d in zip(owners,ordered,directions)])
        receipt.update(span_info)
    return mapping(result),receipt


def run_coast_coverage(argv):
    import argparse,json
    from pathlib import Path
    a=argparse.ArgumentParser(description="Internal coast coverage review")
    a.add_argument("--case",type=Path,required=True);a.add_argument("--out",type=Path,required=True)
    x=a.parse_args(argv)
    try:
        if x.out.exists():raise ValueError("Output directory already exists")
        case=json.loads(x.case.read_text(encoding="utf-8-sig"))
        g,receipt=prepare_coast_coverage(case)
        write=write_fixed
        unit=metres_per_css_pixel()
        paths=[]
        frozen=freeze_geometry(g,unit,svg_paths=paths)
        from shapely.geometry import shape
        receipt.update(coordinateSpace="EPSG:4326",projection="EPSG:8857",
                       scaleDenominator=NOMINAL_SCALE,cssDpi=96,chordErrorPx=CHORD_PX,
                       storedVertices=sum(len(r.coords)-1 for p in _polygons(shape(frozen))
                                          for r in [p.exterior,*p.interiors]))
        if receipt["heldStages"]:
            receipt["status"]="held"
        elif receipt["reviewCrop"]:
            receipt["status"]="diagnostic-only"
        seam=receipt.get("sharedBorder")
        if seam:
            features = [dict(type="Feature",geometry=dict(type="LineString",coordinates=seam["coordinates"]),
                             properties=dict(role="sharedBorder",evidence=seam["coastContactEvidence"]))]
            for owner in seam["owners"]:
                features.append(dict(type="Feature",geometry=owner.pop("geometry"),properties=dict(role="mainland",**owner)))
            for f in features:
                f["geometry"]=freeze_geometry(f["geometry"],unit)
            seam.pop("coordinates")
            seam["file"] = "shared-mainland.geojson"
        x.out.mkdir(parents=True,exist_ok=False)
        write_screen_svg(x.out,paths)
        write(x.out/"candidate.geojson",dict(type="Feature",geometry=frozen,properties={
            "coordinateSpace":"EPSG:4326","reviewOnly":True,"surface":case.get("surface","land")}))
        if seam:
            write(x.out/"shared-mainland.geojson",dict(type="FeatureCollection",features=features))
        write(x.out/"receipt.json",receipt)
        print(json.dumps(receipt,sort_keys=True))
    except (OSError,KeyError,TypeError,ValueError) as error:
        a.exit(2,f"Held: {error}\n")


if __name__=="__main__":
    import argparse
    from pathlib import Path
    parser=argparse.ArgumentParser(description="Verify a saved native water candidate at 1:10M")
    parser.add_argument("source",type=Path)
    parser.add_argument("candidate",type=Path)
    args=parser.parse_args()
    print(json.dumps(verify_water_candidate(json.loads(args.source.read_text(encoding="utf8")),
                                            json.loads(args.candidate.read_text(encoding="utf8")))))
