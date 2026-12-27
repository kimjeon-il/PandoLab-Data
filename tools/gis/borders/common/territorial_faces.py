"""Exact planar subdivision of the workbench's immutable WGS84 boundary runs."""
from collections import defaultdict
from fractions import Fraction
from functools import cmp_to_key, lru_cache
import numpy as np
import shapely as sh

from federation_boundary import endpoints


def source_segments(graph, contents):
    # A bit identifies an input coverage, not a country. A seam toggles
    # all coverages using it. Cut at every offset used by any period.
    runs = defaultdict(lambda: defaultdict(int))
    for i, content in enumerate(contents):
        for v, pos in endpoints(graph.recipe(content)[1]):
            runs[v][pos] ^= 1 << i
    masks = defaultdict(int)
    for v, cuts in runs.items():
        line = graph.line(v)
        mask = 0
        last = 0
        for pos, change in sorted(cuts.items()):
            if mask:
                for a, b in zip(line[last:pos], line[last+1:pos+1]):
                    if a != b:
                        masks[(a,b) if a < b else (b,a)] ^= mask
            mask ^= change
            last = pos
        if mask:
            raise ValueError('Incomplete source edge')
    return {k:v for k,v in masks.items() if v}


def cross(a, b):
    return a[0]*b[1]-a[1]*b[0]


def minus(a, b):
    return a[0]-b[0], a[1]-b[1]


def rational(p):
    return tuple(map(Fraction, p))


def split_segments(masks):
    # GEOS supplies the broad phase only. Distinct intersections may
    # project to the same double; retain rational positions until display.
    lines = list(masks)
    if not lines:
        return {}
    # Only the spatial index is approximate. Keep original fractions for
    # intersections, including cuts which coincide in the double projection.
    tree = sh.STRtree(sh.linestrings(np.asarray(lines, dtype=float)))
    left, right = tree.query(tree.geometries)
    cuts = defaultdict(set)
    exact = lru_cache(None)(rational)
    for i, j in zip(left[left<right].tolist(), right[left<right].tolist()):
        a,b = lines[i]
        c,d = lines[j]
        if a == d or b == c:
            continue
        if b < c or d < a:
            continue
        a,b,c,d = map(exact, (a,b,c,d))
        u,v,w = minus(b,a),minus(d,c),minus(c,a)
        det = cross(u,v)
        if det and (a == c or b == d):
            continue
        if not det:
            if not cross(w,u):
                cuts[i].update(p for p in (c,d) if a<p<b)
                cuts[j].update(p for p in (a,b) if c<p<d)
            continue
        t,s = cross(w,v)/det, cross(w,u)/det
        if 0 <= t <= 1 and 0 <= s <= 1:
            p = a[0]+t*u[0], a[1]+t*u[1]
            if 0<t<1:
                cuts[i].add(p)
            if 0<s<1:
                cuts[j].add(p)
    result = defaultdict(int)
    for i, (a,b) in enumerate(lines):
        points = [a,*sorted(cuts.get(i,())),b]
        for p,q in zip(points,points[1:]):
            result[p,q] ^= masks[a,b]
    return {k:v for k,v in result.items() if v}


class Components:
    def __init__(self, n):
        self.root = list(range(n))

    def find(self, x):
        while x != self.root[x]:
            self.root[x] = self.root[self.root[x]]
            x = self.root[x]
        return x

    def join(self, a, b):
        self.root[self.find(a)] = self.find(b)


def angle(a, b):
    upper = lambda v: v[1]>0 or v[1]==0 and v[0]>0
    if upper(a) != upper(b):
        return -1 if upper(a) else 1
    value = cross(a,b)
    if not value:
        raise ValueError('Overlapping rays in subdivision')
    return -1 if value>0 else 1


def subdivision(graph, contents):
    return segment_coverage(split_segments(source_segments(graph,contents)))


def segment_coverage(edges):
    """Label faces of a noded graph by XOR of their boundary coverage bits."""
    lines = list(edges)
    rays = defaultdict(list)
    sides = Components(2*len(lines)+1)
    islands = Components(len(lines))
    for i,(a,b) in enumerate(lines):
        rays[a].append(2*i)
        rays[b].append(2*i+1)
    def vector(p, k):
        return minus(rational(lines[k//2][1-k%2]), rational(p))
    for p, incident in rays.items():
        if len(incident)<2:
            raise ValueError('Dangling edge in subdivision')
        if len(incident)>2:
            incident.sort(key=cmp_to_key(lambda a,b:angle(vector(p,a),vector(p,b))))
        for i,k in enumerate(incident):
            prior=incident[i-1]
            sides.join(prior,k^1)
            islands.join(prior//2,k//2)
    # Connect disconnected rings (islands and holes) by tracing due west
    # just above their leftmost vertex. A slope tie would imply overlap.
    roots={}
    for p,incident in rays.items():
        key=islands.find(incident[0]//2)
        if key not in roots or p<roots[key]:
            roots[key]=p
    index=sh.STRtree(sh.linestrings(np.asarray(lines,dtype=float)))
    for p in roots.values():
        x,y=rational(p)
        incident=sorted(rays[p],key=cmp_to_key(lambda a,b:angle(vector(p,a),vector(p,b))))
        above=[k for k in incident if vector(p,k)[1]>=0]
        west=above[-1] if above else incident[-1]
        best=None
        other=2*len(lines)
        for i in index.query(sh.box(-181,float(y),float(x),float(y))).tolist():
            a,b=lines[i]
            if not min(a[1],b[1])<=y<max(a[1],b[1]):
                continue
            a,b=rational(a),rational(b)
            slope=(b[0]-a[0])/(b[1]-a[1])
            at=a[0]+(y-a[1])*slope
            if at<x and (best is None or (at,slope)>best):
                best=(at,slope)
                other=2*i+int(b[1]>a[1])
        sides.join(west,other)
    outside=sides.find(2*len(lines))
    ids={outside:0}
    dual=defaultdict(dict)
    result=[]
    for i,((a,b),mask) in enumerate(edges.items()):
        l,r=[ids.setdefault(sides.find(k),len(ids)) for k in (2*i,2*i+1)]
        if l==r or dual[l].get(r,mask)!=mask:
            raise ValueError('Inconsistent shared edge')
        dual[l][r]=dual[r][l]=mask
        result.append((a,b,l,r))
    coverage={0:0}
    todo=[0]
    while todo:
        face=todo.pop()
        for neighbor,mask in dual[face].items():
            value=coverage[face]^mask
            if neighbor not in coverage:
                coverage[neighbor]=value
                todo.append(neighbor)
            elif coverage[neighbor]!=value:
                raise ValueError('Conflicting face ownership')
    if len(coverage)!=len(ids) or len(ids)!=len(lines)-len(rays)+len(roots)+1:
        raise ValueError('Incomplete planar subdivision')
    return result, coverage

def chains(lines):
    # Join degree-two vertices once; no arc crosses a junction.
    adjacent=defaultdict(list)
    for i,(a,b,l,r) in enumerate(lines):
        adjacent[a].append(i)
        adjacent[b].append(i)
    used=set()
    for start, incident in sorted(adjacent.items(),key=lambda item:len(item[1])==2):
        for first in incident:
            if first in used:
                continue
            path=[start]
            i=first
            while i not in used:
                used.add(i)
                a,b,l,r=lines[i]
                if path[-1]==b:
                    a,b,l,r=b,a,r,l
                if i==first:
                    pair=l,r
                elif pair!=(l,r):
                    raise ValueError('Ownership changes inside arc')
                path.append(b)
                if len(adjacent[b])!=2:
                    break
                j,k=adjacent[b]
                i=j if k==i else k
            yield path,*pair


def locate(lines, point):
    # Trace due east, breaking vertex ties by the slope just above the ray.
    x,y=rational(point)
    best=None
    hit={0}
    on=set()
    for a,b,l,r in lines:
        if not min(a[1],b[1])<=y<=max(a[1],b[1]) or max(a[0],b[0])<x:
            continue
        a,b=rational(a),rational(b)
        if a[1]==b[1]:
            if min(a[0],b[0])<=x:
                on.update((l,r))
            continue
        slope=(b[0]-a[0])/(b[1]-a[1])
        at=a[0]+(y-a[1])*slope
        if at==x:
            on.update((l,r))
        if at>x and y<max(a[1],b[1]) and (best is None or (at,slope)<best):
            best=at,slope
            hit={l if b[1]>a[1] else r}
    return on or hit
