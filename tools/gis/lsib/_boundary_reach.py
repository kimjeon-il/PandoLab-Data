"""Fit an anchored mainland reach once; emit coast or synchronized shared-boundary previews."""
import argparse
from copy import deepcopy
import importlib.util
from datetime import date
from hashlib import sha256
import json
from math import cos,radians
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse
import numpy as np
from shapely import hausdorff_distance, union_all
from shapely.geometry import LineString, Point, mapping, shape
from display_coast_screen import (CSS_PX_M, NOMINAL_SCALE, fit_screen_arc, metres_per_css_pixel,
                                  TO_SCREEN_M, require_unbroken_coast, freeze_path, write_fixed, write_screen_svg, CHORD_PX)

p=Path(__file__).with_name("display-boundary-spline.py")
spec=importlib.util.spec_from_file_location("display_boundary_spline",p)
BASE=importlib.util.module_from_spec(spec)
spec.loader.exec_module(BASE)


def split_protected(coords, fixed):
    coords=list(map(tuple,coords))
    cuts=[0,len(coords)-1]
    for a in map(tuple,fixed):
        if coords.count(a)!=1:
            raise ValueError("Protected anchor is missing or ambiguous")
        cuts.append(coords.index(a))
    cuts=sorted(set(cuts))
    return [coords[a:b+1] for a,b in zip(cuts,cuts[1:])]


def apply_once(countries, owners, old, new):
    if len(owners) not in (1,2) or len(set(owners))!=len(owners):
        raise ValueError("Provide one coast owner or two reciprocal border owners")
    old,new=list(map(tuple,old)),list(map(tuple,new))
    if len(old)<2 or len(new)<2 or old[0]==old[-1] or [old[0],old[-1]]!=[new[0],new[-1]]:
        raise ValueError("Open reach needs distinct, exact unchanged endpoints")
    index=BASE.edges(countries)
    if any(index.get(BASE.edge_key(a,b),set())!=set(owners) for a,b in zip(old,old[1:])):
        raise ValueError("Existing reach is not exactly shared by the specified owners")
    work={k:json.loads(json.dumps(r["geometry"])) for k,r in countries.items()}
    peers=set(owners)
    for k,v in work.items():
        if k not in peers and shape(v).envelope.intersects(LineString(new).envelope):
            peers.add(k)
    changed=BASE.replace_geometry(work,owners,old,new)
    if not BASE.topology_ok(work,changed,peers):
        raise ValueError("Candidate would produce invalid coverage or overlaps")
    if len(owners)==2:
        a,b=[shape(changed[k]) for k in owners]
        shared=a.boundary.intersection(b.boundary)
        if not shared.covers(LineString(new)):
            raise ValueError("Both owners must contain the exact same new arc")
        initial=union_all([shape(work[k]) for k in owners])
        final=union_all([a,b])
        if initial.symmetric_difference(final).area>1e-10:
            raise ValueError("Shared edit would change the combined footprint")
    return changed


def normalized(c):
    return json.dumps(c,sort_keys=True,separators=(",",":"),ensure_ascii=True)


def has_source_edition(case):
    s=case["source"]
    if not s.get("edition") or not s.get("refs") or any(
        urlparse(x).scheme!="https" or not urlparse(x).hostname for x in s["refs"]
    ):
        raise ValueError("Source edition and HTTPS evidence required")
    period=case.get("historicalPeriod")
    if period:
        domain={urlparse(x).hostname.lower().removeprefix("www.") for x in s["refs"]}
        if len(domain)<2 or not s.get("validFrom") or not s.get("validTo"):
            raise ValueError("Changed historical boundary requires dated source and two independent publications")
        d=lambda z:date.fromisoformat(z)
        a,b=d(period["validFrom"]),d(period["validTo"])
        if not (d(s["validFrom"])<=a<=b<=d(s["validTo"])):
            raise ValueError("Dated source does not cover the historical case")


def local_crs(old):
    lon,lat=old[0]
    if any(not -180<=x<=180 or not -82<y<82 or abs(x-lon)>3 or abs(y-lat)>3 for x,y in old):
        raise ValueError("Use shorter local anchored reaches; no date-line crossing")
    mx=111195*cos(radians(lat))
    return lambda pt:((pt[0]-lon)*mx,(pt[1]-lat)*111195)


# One versioned fill profile for newly drawn shared land borders, independent
# of the date or country. Evidence/matching tolerances remain separate.
LAND_PROFILE_ID="shared-land-10m-v2"
COAST_REACH_PROFILE_ID="anchored-coast-10m-v2"
LAND_SIMPLIFY_PX=.18
LAND_SMOOTH_PX=.18
LAND_SOURCE_OFFSET_PX=.30


def pinned_modern_receipt(case_path, spec):
    p=(case_path.parent/spec["file"]).resolve()
    raw=p.read_bytes()
    if sha256(raw).hexdigest()!=spec["sha256"]:
        raise ValueError("Modern reach receipt SHA-256 mismatch")
    return json.loads(raw.decode("utf-8-sig"))


def fit_reach(case, modern_receipt=None, *, svg_paths=None):
    if modern_receipt is None:
        has_source_edition(case)
    elif not case.get("historicalPeriod"):
        raise ValueError("Modern reach reuse requires a dated historical reach")
    if modern_receipt is not None:
        d=case["historicalPeriod"]
        if date.fromisoformat(d["validFrom"])>date.fromisoformat(d["validTo"]):
            raise ValueError("Invalid historical period")
    before=list(map(tuple,case["before"]))
    raw=list(map(tuple,case.get("reference",before) if modern_receipt is not None else case["reference"]))
    if len(before)<2 or len(raw)<2:
        raise ValueError("Both reaches need at least two coordinates")
    require_unbroken_coast(before)
    require_unbroken_coast(raw)
    to_m=local_crs(before+raw)
    p=case["profile"]
    fixed=case.get("fixed",[])
    oldsegments=split_protected(before,fixed)
    refsegments=split_protected(raw,fixed)
    if len(oldsegments)!=len(refsegments) or [s[-1] for s in oldsegments[:-1]]!=[s[-1] for s in refsegments[:-1]]:
        raise ValueError("Protected anchors occur in different order")
    if any(np.linalg.norm(np.subtract(to_m(x),to_m(y)))>p["maxAnchorOffsetM"] for x,y in ((before[0],raw[0]),(before[-1],raw[-1]))):
        raise ValueError("Reference endpoint is outside verified anchor tolerance")
    oldline=LineString([to_m(a) for a in before])
    rawline=LineString([to_m(a) for a in raw])
    if not 50<=oldline.length<=200000 or not .4<=rawline.length/oldline.length<=2.75:
        raise ValueError("Implausible source reach length for the matched corridor")
    if modern_receipt is None and hausdorff_distance(oldline,rawline,densify=.25)>p["maxMatchOffsetM"]:
        raise ValueError("Source reach correspondence exceeds the matching corridor")
    shared=len(case["owners"])==2
    profile_id=LAND_PROFILE_ID if shared else COAST_REACH_PROFILE_ID
    profile=dict(metresPerCssPixel=metres_per_css_pixel(),
                 smoothingPx=[LAND_SMOOTH_PX],chordErrorPx=CHORD_PX,
                 maxSourceOffsetM=metres_per_css_pixel()*LAND_SOURCE_OFFSET_PX)
    fit_to=lambda v:TO_SCREEN_M.transform(*v)
    variants=[("primary",case["countries"],case["owners"],case.get("geometryBindings",{}))]
    variants.extend((v["id"],v["countries"],v["owners"],v.get("geometryBindings",{})) for v in case.get("unchangedVariants",[]))
    if len(set(v[0] for v in variants))!=len(variants):
        raise ValueError("Duplicate historical variant label")
    strength=profile["smoothingPx"][0]
    coords=[]; fallbacks=0
    if modern_receipt is not None:
        if (modern_receipt.get("kind")!=("shared" if shared else "coast") or modern_receipt.get("historicalPeriod") is not None
            or modern_receipt.get("displayProfileId")!=profile_id or modern_receipt.get("status")!="review-only"):
            raise ValueError("Reuse requires a modern receipt of the same boundary type and profile")
        old=list(map(tuple,modern_receipt["previousReach"]))
        new=list(map(tuple,modern_receipt["newReach"]))
        for old1,new1 in [(old,new),(old[::-1],new[::-1])]:
            if before in (old1,new1):
                coords=new1;break
        if not coords or any(tuple(k) not in coords for k in fixed):
            raise ValueError("Historical reach must exactly match the modern original or final line")
    else:
        for a,b in zip(oldsegments,refsegments):
            aa,bb=fit_to(a[0]),fit_to(a[-1])
            ref=list(map(fit_to,b))
            chord=LineString([ref[0],ref[-1]])
            source=LineString(ref)
            if hausdorff_distance(source,chord,densify=.25)<=4:
                fit=[aa,bb]
            else:
                coarse=list(source.simplify(LAND_SIMPLIFY_PX*profile["metresPerCssPixel"],
                                           preserve_topology=True).coords)
                limit=profile["maxSourceOffsetM"]
                def acceptable(new):
                    line=LineString(new)
                    return line.is_simple and hausdorff_distance(source,line,densify=.25)<=limit
                try:
                    candidate=fit_screen_arc(coarse,aa,bb,strength,profile,enforce_source_offset=False)
                except ValueError:
                    candidate=None
                if candidate is not None and acceptable(candidate):
                    fit=candidate
                else:
                    fit=[aa,*coarse[1:-1],bb];fallbacks+=1
                    if not acceptable(fit):
                        raise ValueError("Anchored fitting would exceed the source corridor")
            seq=freeze_path(fit,endpoints=(a[0],a[-1]),svg_paths=svg_paths)
            coords.extend(seq if not coords else seq[1:])
    result={}
    for name,countries,owners,bindings in variants:
        changed=apply_once(countries,owners,before,coords)
        for guard in case.get("protectedWater",[]):
            water=shape(guard)
            for owner,g in changed.items():
                previous=shape(countries[owner]["geometry"])
                if shape(g).difference(previous).intersection(water).area>1e-12:
                    raise ValueError("The proposed coast would fill protected water")
        for probe in case.get("protectedPoints",[]):
            z=Point(*probe)
            if any(shape(g).covers(z)!=shape(countries[owner]["geometry"]).covers(z) for owner,g in changed.items()):
                raise ValueError("A protected land/water point changes class")
        result[name]=dict(geometries=changed,bindings=bindings)
    enc=LineString([to_m(a) for a in coords])
    hd=hausdorff_distance(enc,rawline,densify=.25)
    notes=dict(status="review-only",kind="shared" if len(case["owners"])==2 else "coast",
          scope=case.get("id"),source=case.get("source") if modern_receipt is None else modern_receipt["source"],
          owners=case["owners"],historicalPeriod=case.get("historicalPeriod"),
          reusedModern=modern_receipt is not None, previousReach=before, displayProfileId=profile_id,
          projection="EPSG:8857",coordinateSpace="EPSG:4326",
          simplifiedPx=LAND_SIMPLIFY_PX,curveFallbackReaches=fallbacks,
          variants=list(result),oldVertices=len(before),newVertices=len(coords),worstSourceOffsetM=hd,
          chosenSmoothingPx=strength,method="scale-first-vector-spline",
          metresPerCssPixel=profile["metresPerCssPixel"],scaleDenominator=profile["metresPerCssPixel"]/CSS_PX_M,cssDpi=96,protectedAnchors=len(fixed)+2,profile=profile,newReach=coords)
    return result,notes,(oldline,rawline,enc)


def svg(lines,receipt):
    vertices=np.asarray([p for l in lines for p in l.coords])
    mid=(vertices.min(0)+vertices.max(0))/2
    scale=min(870/max(np.ptp(vertices[:,0]),1),400/max(np.ptp(vertices[:,1]),1))
    def points(l):
        return ' '.join(f'{510+(x-mid[0])*scale:.2f},{290-(y-mid[1])*scale:.2f}' for x,y in l.coords)
    s='<svg xmlns="http://www.w3.org/2000/svg" width="1020" height="550"><rect width="100%" height="100%" fill="#e7f1f6"/><text x="40" y="45" font-family="sans-serif" font-size="22">Mainland review | old (brown), source (gray), candidate (blue)</text>'
    for l,c in ((lines[1],'#9aacb4'),(lines[0],'#a6532f'),(lines[2],'#185aba')):
        s+=f'<polyline points="{points(l)}" fill="none" stroke="{c}" stroke-width="4" stroke-linejoin="round"/>'
    s+=f'<text x="40" y="528" font-family="sans-serif" font-size="18">Fit: 1:{receipt["scaleDenominator"]:,.0f} at 96 CSS dpi | {receipt["metresPerCssPixel"]:,.2f} m/CSS px | preview enlarged as needed</text>'
    return s+'</svg>'


def run_candidate(argv):
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--case",type=Path,required=True)
    ap.add_argument("--scale-denominator",type=float,default=NOMINAL_SCALE,help="Nominal display scale at 96 CSS dpi (default: 10000000)")
    ap.add_argument("--out",type=Path,required=True)
    a=ap.parse_args(argv)
    try:
        if a.out.exists():
            raise ValueError("Output directory already exists")
        raw=a.case.read_bytes()
        case=json.loads(raw.decode("utf-8-sig"))
        if a.scale_denominator!=NOMINAL_SCALE:
            raise ValueError("Anchored reach profile is fixed at 1:10000000")
        modern=pinned_modern_receipt(a.case,case["reuseModern"]) if "reuseModern" in case else None
        paths=[]
        result,receipt,lines=fit_reach(case,modern,svg_paths=paths)
        if modern is not None:receipt["modernReceiptSha256"]=case["reuseModern"]["sha256"]
        receipt["caseSha256"]=sha256(raw).hexdigest()
        a.out.parent.mkdir(parents=True,exist_ok=True)
        with TemporaryDirectory(dir=a.out.parent) as d:
            p=Path(d)/"result"
            p.mkdir()
            if paths:
                write_screen_svg(p,paths)
            write_fixed(p/"candidate.json",result)
            (p/"receipt.json").write_text(normalized(receipt)+"\n",encoding="utf8")
            (p/"comparison.svg").write_text(svg(lines,receipt),encoding="utf8")
            p.rename(a.out)
        print(normalized({k:receipt[k] for k in ["status","kind","newVertices","variants","scaleDenominator","metresPerCssPixel"]}))
    except (OSError,ValueError,KeyError,TypeError) as exc:
        ap.exit(2,f"Held: {exc}\n")
