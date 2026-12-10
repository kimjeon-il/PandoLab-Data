"""Fit full vector coastlines at a specified display scale; never rasterize."""
from math import ceil, isfinite
import numpy as np
from scipy.interpolate import make_splprep
from shapely import affinity, hausdorff_distance
from shapely.geometry import LineString, Polygon

_KEYS = {"metresPerCssPixel", "maxSourceOffsetM", "chordErrorPx", "smoothingPx"}


NOMINAL_SCALE = 10_000_000
CSS_PX_M = .0254 / 96


def metres_per_css_pixel(scale_denominator=NOMINAL_SCALE):
    if not isfinite(scale_denominator) or scale_denominator <= 0:
        raise ValueError("Expected a positive scale denominator")
    return scale_denominator * CSS_PX_M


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
    """Trace a connected exterior after vector close/open in CSS pixel space."""
    if polygon.geom_type!="Polygon" or polygon.is_empty or not polygon.is_valid:
        raise ValueError("Expected a valid polygon to trace")
    ox,oy=polygon.exterior.coords[0]
    px=affinity.scale(affinity.translate(polygon,-ox,-oy),
                      1/metres_per_px,1/metres_per_px,origin=(0,0))
    # A subpixel neighborhood suppresses notches/spikes without walking their
    # source vertices in order. Shorter islands retain their connected core.
    r=min(.5, px.representative_point().distance(px.boundary)*.40)
    if r>0:
        for opat in ((r,-r),(-r,r)):
            trial=px.buffer(opat[0],quad_segs=4).buffer(opat[1],quad_segs=4)
            if trial.geom_type=="Polygon" and not trial.is_empty and trial.is_valid:
                px=trial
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
