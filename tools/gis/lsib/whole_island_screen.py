"""Generate a review-only full coastal-island candidate from World Polygons 11.4."""
import argparse
from contextlib import closing
from copy import deepcopy
from hashlib import file_digest, sha256
import json
from math import cos, isfinite, radians
from pathlib import Path
import re
import sqlite3

import numpy as np
from shapely import from_wkb, hausdorff_distance
from shapely.geometry import MultiPolygon, Point, Polygon, mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import transform

from display_coast_screen import (CSS_PX_M, NOMINAL_SCALE, fit_screen_arc, metres_per_css_pixel, normalize_screen_profile, trace_visible_outline)

SHORE_OWNER = "DoS_WP_11_4"
TRIAL = dict(metresPerCssPixel=metres_per_css_pixel(), smoothingPx=[.38,.42,.45,.48,.51,.54,.57,.60,.63,.66,.69,.72],
             chordErrorsPx=[.22,.26,.32,.38,.44,.50], maxSourceOffsetM=300, maxVertices=45,
             minOverlap=.8, maxAreaChangeFraction=.06, maxAreaKm2=2500)


def parts(g):
    if g.geom_type == "MultiPolygon":
        return list(g.geoms)
    if g.geom_type == "Polygon":
        return [g]
    raise ValueError("A Polygon or MultiPolygon is required")


def choose_part(g, p):
    matches = [(i, q) for i,q in enumerate(parts(g)) if q.contains(p)]
    if len(matches) != 1:
        raise ValueError("The probe must be strictly inside exactly one island")
    return matches[0]


def check_identity(a, b, floor):
    if a.is_empty or b.is_empty or not a.is_valid or not b.is_valid:
        raise ValueError("Original and source island must be valid polygon components")
    overlap = a.intersection(b).area / a.union(b).area
    if not a.intersects(b) or overlap < floor:
        raise ValueError(f"Whole-ring correspondence not verified: overlap {overlap:.3f}")
    return overlap


def replace_part(geometry, index, fitted):
    # JSON geometry inspection is isolated from the unchanged stored coordinates.
    if not fitted.is_valid or fitted.is_empty:
        raise ValueError("Proposed island is not a valid polygon")
    document = deepcopy(geometry)
    before = parts(shape(geometry))
    if any(p.intersects(fitted) for i,p in enumerate(before) if i != index):
        raise ValueError("Proposed island touches or overlaps another polygon")
    if geometry["type"] == "Polygon":
        document["coordinates"] = mapping(fitted)["coordinates"]
    else:
        document["coordinates"][index] = mapping(fitted)["coordinates"]
    return document


def read_json(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def original_geometry(doc):
    return doc["geometry"] if doc.get("type") == "Feature" else doc


def _read_gpkg(blob):
    if blob[:2] != b"GP":
        raise ValueError("Not a GeoPackage geometry")
    n = {0:0,1:32,2:48,3:48,4:64}[(blob[3]>>1)&7]
    return from_wkb(blob[8+n:])


def blocked_by_shared_border(db, g):
    xmin,ymin,xmax,ymax = g.bounds
    rows=db.execute("""SELECT b.geom FROM DoS_LSIB_11_4 AS b
      JOIN rtree_DoS_LSIB_11_4_geom AS r ON r.id=b.fid
      WHERE r.maxx>=? AND r.maxy>=? AND r.minx<=? AND r.miny<=?""",
      (xmin,ymin,xmax,ymax))
    return any(g.intersects(_read_gpkg(blob)) for blob, in rows)


def metrics(p, reference):
    q=np.asarray(p.exterior.coords[:-1])
    a=q-np.roll(q,1,axis=0); b=np.roll(q,-1,axis=0)-q
    angles=np.degrees(np.abs(np.arctan2(a[:,0]*b[:,1]-a[:,1]*b[:,0],(a*b).sum(axis=1))))
    return dict(vertices=len(q), worstOffsetM=float(hausdorff_distance(p.boundary, reference.boundary, densify=.25)),
                p90Turn=float(np.quantile(angles,.9)), turnsOver55=int(sum(angles>55)),
                areaKm2=p.area/1e6)


def _profile(user):
    if set(user) - set(TRIAL):
        raise ValueError("Unknown whole-island profile field")
    p={**TRIAL,**user}
    if type(p["maxVertices"]) is not int or not 3<=p["maxVertices"]<=500:
        raise ValueError("maxVertices must be an integer from 3 to 500")
    for k in ("metresPerCssPixel","maxSourceOffsetM","maxAreaKm2","maxAreaChangeFraction","minOverlap"):
        if type(p[k]) not in (float,int) or not isfinite(p[k]) or p[k]<=0:
            raise ValueError("Nonpositive or invalid profile value: "+k)
    if p["maxAreaChangeFraction"]>=1 or p["minOverlap"]>1:
        raise ValueError("Invalid area or identity fraction")
    for k in ("chordErrorsPx","smoothingPx"):
        if not isinstance(p[k],list) or not 1<=len(p[k])<=16 or any(
                type(v) not in (float,int) or not isfinite(v) or v<=0 for v in p[k]):
            raise ValueError("Invalid trial grid: "+k)
    return p


def fit_island(ref,p):
    # Trace full source shape in screen space before fitting its exterior.
    mpp=p["metresPerCssPixel"]
    visible=trace_visible_outline(ref,mpp)
    r=list(visible.exterior.coords)
    smoothing=p["smoothingPx"][0]
    chord=p["chordErrorsPx"][0]
    o=normalize_screen_profile(dict(
        metresPerCssPixel=mpp, maxSourceOffsetM=mpp*chord,
        smoothingPx=[smoothing], chordErrorPx=chord))
    representation="visible-outline"
    try:
        trial=Polygon(fit_screen_arc(r,r[0],r[-1],smoothing,o))
        if trial.is_valid and not trial.is_empty:
            representation="visible-outline-spline"
    except ValueError:
        trial=visible
    if representation=="visible-outline":
        trial=visible
    return trial,dict(metrics(trial,ref),representation=representation,smoothingPx=smoothing,chordErrorPx=chord,
                      metresPerCssPixel=p["metresPerCssPixel"],
                      scaleDenominator=p["metresPerCssPixel"]/CSS_PX_M)


def review_svg(ref, baselines, candidate, chosen):
    views=baselines+[("Automatic whole island",candidate,"#1759ad")]
    vertices=[v for _,g,_ in views for v in g.exterior.coords]
    v=np.asarray(vertices+list(ref.exterior.coords))
    mid=(v.max(axis=0)+v.min(axis=0))/2
    s=min(340/max(1,np.ptp(v[:,0])),245/max(1,np.ptp(v[:,1])))
    step=390
    chunks=[f'<svg xmlns="http://www.w3.org/2000/svg" width="{40+step*len(views)}" height="425">',
            '<rect width="100%" height="100%" fill="white"/>',
            '<g font-family="sans-serif" font-size="17" fill="#173449">']
    for j,(title,g,color) in enumerate(views):
        x=20+j*step
        chunks+= [f'<text x="{x}" y="35">{title}</text>',
                  f'<rect x="{x}" y="52" width="370" height="280" rx="8" fill="#e7f1f5"/>']
        for geo,stroke in ((ref,"#94aab4"),(g,color)):
            pts=" ".join(f"{x+185+(a-mid[0])*s:.2f},{192-(b-mid[1])*s:.2f}" for a,b in geo.exterior.coords)
            chunks.append(f'<polyline points="{pts}" fill="none" stroke="{stroke}" stroke-width="2.5" stroke-linejoin="round"/>')
        stat=chosen if g is candidate else metrics(g,ref)
        chunks.append(f'<text x="{x}" y="360">{stat["vertices"]} vertices | max {stat["worstOffsetM"]:.0f} m from WP 11.4</text>')
    chunks.append(f'<text x="20" y="396">Fit: 1:{chosen["scaleDenominator"]:,.0f} at 96 CSS dpi | {chosen["metresPerCssPixel"]:,.2f} m/CSS px | preview enlarged as needed</text>')
    return "".join(chunks)+"</g></svg>\n"


def digest(p):
    with p.open("rb") as f:
        return file_digest(f,"sha256").hexdigest()


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--viewer",type=Path,required=True,help="Current WGS84 country Polygon or MultiPolygon; Feature also accepted")
    ap.add_argument("--gpkg",type=Path,required=True,help="Pinned original World Polygons and LSIB 11.4 GeoPackage")
    ap.add_argument("--owner",required=True,help="Three-letter GENC code in the source layer")
    ap.add_argument("--point",nargs=2,type=float,required=True,metavar=("LON","LAT"),help="Verified interior point shared by both versions")
    ap.add_argument("--compare",type=Path,help="Optional earlier review candidate GeoJSON")
    ap.add_argument("--scale-denominator",type=float,default=NOMINAL_SCALE,help="Nominal display scale at 96 CSS dpi (default: 10000000)")
    ap.add_argument("--profile",type=Path,help="Overrides documented experimental profile values")
    ap.add_argument("--variants",type=Path,help="Historic bindings to reuse only when the island coordinates match exactly")
    ap.add_argument("--out",type=Path,required=True,help="New output directory; never overwrites prior runs")
    a=ap.parse_args()
    try:
        if a.out.exists():
            raise ValueError("Output directory already exists")
        lon,lat=a.point
        if not re.fullmatch('[A-Z]{3}',a.owner) or not (-180<lon<180 and -82<lat<82):
            raise ValueError("Invalid owner or point outside supported local projection range")
        p=_profile({**(read_json(a.profile) if a.profile else {}),"metresPerCssPixel":metres_per_css_pixel(a.scale_denominator)})
        probe=Point(lon,lat)
        viewer=read_json(a.viewer)
        g=original_geometry(viewer)
        index,before=choose_part(shape(g),probe)
        with closing(sqlite3.connect(a.gpkg.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            layers=dict(db.execute("SELECT table_name,srs_id FROM gpkg_geometry_columns"))
            if layers.get(SHORE_OWNER)!=4326 or layers.get("DoS_LSIB_11_4")!=4326:
                raise ValueError("Expected World Polygons and LSIB 11.4 layers in WGS84")
            source=[]
            for fid,blob in db.execute(f"SELECT fid,geom FROM {SHORE_OWNER} WHERE GENC_3=?",(a.owner,)):
                for i,q in enumerate(parts(_read_gpkg(blob))):
                    if q.contains(probe):
                        source.append((fid,i,q,sha256(blob).hexdigest()))
            if len(source)!=1:
                raise ValueError("Source island membership is ambiguous or not found")
            fid,pid,ref,feature_hash=source[0]
            if (not ref.is_valid or not before.is_valid or any(t.interiors for t in (before,ref))
                or any(q.bounds[2]-q.bounds[0]>2 or q.bounds[3]-q.bounds[1]>2 for q in (ref,before))):
                raise ValueError("Whole-island mode only accepts valid local, hole-free island polygons")
            if blocked_by_shared_border(db,ref.union(before)):
                raise ValueError("A shared LSIB boundary touches the component; use the shared-edge workflow")
            mx=111195*cos(radians(lat)); my=111195
            def to_m(x,y,z=None):return (x-lon)*mx,(y-lat)*my
            def from_m(x,y,z=None):return x/mx+lon,y/my+lat
            src=transform(to_m,ref); old=transform(to_m,before)
            overlap=check_identity(old,src,p["minOverlap"])
            fitted,chosen=fit_island(src,p)
            geographic=orient(transform(from_m,fitted),sign=1 if before.exterior.is_ccw else -1)
            if blocked_by_shared_border(db,geographic):
                raise ValueError("Candidate would touch a shared boundary")
        newg=replace_part(g,index,geographic)
        result={**viewer,"geometry":newg} if viewer.get("type")=="Feature" else newg
        baselines=[("Current geometry",old,"#607784")]
        if a.compare:
            _,previous=choose_part(shape(original_geometry(read_json(a.compare))),probe)
            baselines.append(("Earlier candidate",transform(to_m,previous),"#a74b25"))
        variants={}
        if a.variants:
            import datetime
            for v in read_json(a.variants):
                ident=v['id']
                if not ident or ident in variants:
                    raise ValueError("Missing or duplicate historic island binding identifier")
                if datetime.date.fromisoformat(v['validFrom'])>datetime.date.fromisoformat(v['validTo']):
                    raise ValueError("Invalid historic binding interval")
                vp=(a.variants.parent/v['viewer']).resolve()
                if digest(vp)!=v['viewerSha256']:
                    raise ValueError("Historical viewer input hash differs")
                vg=original_geometry(read_json(vp))
                j,old_historical=choose_part(shape(vg),probe)
                if not old_historical.equals_exact(before,0,normalize=True):
                    raise ValueError("Historic island does not match the untouched modern coordinates")
                variants[ident]=dict(geometry=replace_part(vg,j,geographic),validFrom=v['validFrom'],
                                     validTo=v['validTo'],viewerSha256=v['viewerSha256'])
        svg=review_svg(src,baselines,fitted,chosen)
        receipt=dict(status="review-only",method="scale-first-visible-vector-outline",scaleDenominator=a.scale_denominator,
                     metresPerCssPixel=p["metresPerCssPixel"],cssDpi=96,profile=p,point=a.point,owner=a.owner,viewerPart=index,
                     sourcePart=pid,sourceFID=fid,sourceFeatureSha256=feature_hash,
                     viewerSha256=digest(a.viewer), geopackageSha256=digest(a.gpkg), sourceOverlap=overlap,
                     current=metrics(old,src), proposed=chosen,
                     earlier=metrics(baselines[-1][1],src) if a.compare else None)
        if a.compare:
            receipt["previousToProposedMaxM"]=hausdorff_distance(baselines[-1][1].boundary,fitted.boundary,densify=.25)
            receipt["compareSha256"]=digest(a.compare)
        receipt["unchangedHistoricalVariants"]=list(variants)
        a.out.mkdir(parents=True,exist_ok=False)
        if variants:
            (a.out/"historical-candidates.json").write_text(json.dumps(variants,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
        for name,x in (("candidate.geojson",result),("receipt.json",receipt)):
            (a.out/name).write_text(json.dumps(x,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
        (a.out/"comparison.svg").write_text(svg,encoding="utf8")
        print(json.dumps({"status":"review-only","vertices":chosen["vertices"],"scaleDenominator":a.scale_denominator,"metresPerCssPixel":p["metresPerCssPixel"],"maximumSourceOffsetM":chosen["worstOffsetM"]}))
    except (OSError,KeyError,ValueError,sqlite3.Error) as exc:
        ap.exit(2,f"Held: {exc}\n")


if __name__=="__main__":
    main()
