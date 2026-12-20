"""Local, source-preserving repair of display coordinate degeneracies."""
import re
import numpy as np
import shapely as sh
from shapely.geometry import Polygon, MultiPolygon


def display(r, geometry):
    return sh.transform(geometry, lambda xy: (np.column_stack(r.proj.transform(*xy.T))/r.U).astype('f').astype(float))


def issue(r, geometry):
    projected = display(r, geometry)
    if projected.is_valid:
        return None
    reason = sh.is_valid_reason(projected)
    match = re.search(r'\[([^ ]+) ([^\]]+)\]', reason)
    point = [float(match[1]), float(match[2])] if match else None
    return dict(reason=reason, position=point)


def ring_path(ring):
    return [tuple(p) for p in ring.coords[:-1]]


def canonical(path):
    path = tuple(path)
    return min(path, path[::-1])


def replace_paths(geometry, replacements):
    """Replace only exact coordinate runs, in either stored direction."""
    lookup={}
    for old,new in replacements:
        if old==new or len(old)<2 or len(new)<2:continue
        for source,target in ((old,new),(old[::-1],new[::-1])):
            lookup.setdefault(source[0],[]).append((source,target))
    if not lookup:return geometry

    def ring(ring):
        points=ring_path(ring)
        # Match a complete pass before editing, avoiding a full ring rebuild
        # for each of many shared repairs in the same historical coastline.
        for _ in range(16):
            n=len(points)
            matches=[]
            for k,a in enumerate(points):
                for source,target in lookup.get(a,()):
                    if len(source)<n and tuple(points[(k+j)%n] for j in range(len(source)))==source:
                        matches.append((k,len(source)-1,target))
            if not matches:break
            chosen={};occupied=set()
            for k,count,target in sorted(matches,key=lambda m:(-m[1],m[0])):
                edges={(k+j)%n for j in range(count)}
                if occupied&edges:continue
                occupied.update(edges);chosen[k]=(count,target)
            if not chosen:break
            start=0 if 0 not in occupied or 0 in chosen else min(chosen)
            walked=0;out=[]
            while walked<n:
                k=(start+walked)%n
                if k in chosen:
                    count,target=chosen[k];out.extend(target[:-1]);walked+=count
                else:
                    out.append(points[k]);walked+=1
            if walked!=n or len(out)<3:break
            if out==points:break
            points=out
        return points+[points[0]]
    parts = [Polygon(ring(p.exterior), [ring(h) for h in p.interiors]) for p in sh.get_parts(geometry)]
    return MultiPolygon(parts) if geometry.geom_type == 'MultiPolygon' else parts[0]


def retraced(path):
    """Nearly identical out-and-back arms caused by numeric overlay remnants."""
    p=np.asarray(path)
    return len(p)>=3 and np.max(np.linalg.norm(p-p[::-1],axis=1))<=1e-7


def allowed_delta(path):
    # An exactly retraced arm is not a genuine narrow polygon. Bound the
    # area by its own measured numeric separation and length.
    return max(1e-12, sh.LineString(path).length*1e-7) if retraced(path) or retraced(path[1:-1]) else 1e-12

def local_candidates(r, raw_ring, location):
    points = ring_path(raw_ring)
    coords = np.asarray(points)
    view = (np.column_stack(r.proj.transform(*coords.T))/r.U).astype('f').astype(float)
    segment = np.roll(view, -1, axis=0) - view
    delta = np.asarray(location) - view
    fraction = np.clip(np.sum(delta*segment,axis=1)/np.maximum(np.sum(segment*segment,axis=1),1e-100),0,1)
    distances = np.linalg.norm(delta-fraction[:,None]*segment,axis=1)
    eps = max(np.spacing(np.float32(abs(v))) for v in location)*4
    near = np.flatnonzero(distances <= max(eps, 1e-9))
    ends = {int((k+d)%len(points)) for k in near for d in range(-1,3)}
    found = []
    for start in ends:
        for length in range(3, min(10,len(points))):
            path = tuple(points[(start+k)%len(points)] for k in range(length))
            if (start+length-1)%len(points) not in ends:continue
            a, b = np.array(path[0]), np.array(path[-1]);v = b-a
            if retraced(path) and path[0]!=path[-1]:
                expanded=(points[(start-1)%len(points)],*path,points[(start+length)%len(points)])
                if len(expanded)<len(points):found.append((expanded,(expanded[0],path[0],expanded[-1])))
                found.append((path,(path[0],path[-1])));continue
            if np.linalg.norm(v)==0:continue
            offsets = np.array(path[1:-1])-a
            # A retraced collinear excursion is safe to remove even when long.
            # This is a numerical tolerance in degrees, not a map simplification threshold.
            perpendicular=np.abs(offsets[:,0]*v[1]-offsets[:,1]*v[0])/np.linalg.norm(v)
            if np.max(perpendicular)>1e-10:
                # A serialized duplicate may differ by a tiny amount in WGS84.
                # Only accept a three-point edit with negligible enclosed area.
                if length!=3 or abs(offsets[0,0]*v[1]-offsets[0,1]*v[0])/2>1e-12:continue
                if min(np.linalg.norm(offsets[0]),np.linalg.norm(np.array(path[1])-b))>1e-5:continue
            new=(path[0],path[-1])
            found.append((path,new))
    return sorted(found,key=lambda p:len(p[0]))


def repair_paths(r, geometry):
    """Return conservative exact-path edits and localized unresolved issues."""
    current=geometry
    replacements=[]
    for _ in range(16):
        error=issue(r,current)
        if error is None:return current,replacements,None
        if error['position'] is None or not current.is_valid:break
        options=[]
        for part in sh.get_parts(current):
            part_error=issue(r,part)
            if not part_error or part_error['position'] is None:continue
            for ring in [part.exterior,*part.interiors]:
                options.extend(local_candidates(r,ring,part_error['position']))
        accepted=False
        for old,new in options:
            candidate=replace_paths(current,[(old,new)])
            if not candidate.is_valid or candidate.equals_exact(current,0):continue
            limit=allowed_delta(old)
            if abs(candidate.area-current.area)>limit or candidate.symmetric_difference(current).area>limit:continue
            next_error=issue(r,candidate)
            if next_error==error:continue
            current=candidate;replacements.append((old,new));accepted=True;break
        if not accepted:break
    return current,replacements,issue(r,current)







