"""Exact planar subdivision of the workbench's immutable WGS84 boundary runs."""
from collections import defaultdict
from fractions import Fraction
import math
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


def segment_parts(lines):
    # GEOS supplies the broad phase only. Distinct intersections may
    # project to the same double; retain rational positions until display.
    if not lines:
        return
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
    for i, (a,b) in enumerate(lines):
        points = [a,*sorted(cuts.get(i,())),b]
        for p,q in zip(points,points[1:]):
            yield (a,b), (p,q)


def split_segments(masks):
    result = defaultdict(int)
    for original, part in segment_parts(list(masks)):
        result[part] ^= masks[original]
    return {k:v for k,v in result.items() if v}


def signed_partition(layers):
    """Node dated face and review boundaries once, retaining directed winding.

    Each layer is a separate collection of (start, end, signed count).
    A review delta may subtract territory, so XOR alone cannot label cells.
    """
    source = defaultdict(lambda: defaultdict(int))
    for label, segments in layers.items():
        for a, b, count in segments:
            if type(count) is not int:
                raise ValueError('Invalid boundary multiplicity')
            if a != b:
                if a > b:
                    a,b,count = b,a,-count
                source[a,b][label] += count
    weights = defaultdict(lambda: defaultdict(int))
    for original, part in segment_parts([k for k,v in source.items() if any(v.values())]):
        for label, count in source[original].items():
            weights[part][label] += count
    weights = {k:{i:n for i,n in v.items() if n} for k,v in weights.items() if any(v.values())}
    if not weights:
        return [], {0:{}}
    # Zero parity is intentional for a pair of coincident, equally directed
    # edges. Keep it in the planar subdivision and resolve both uses below.
    lines, _ = segment_coverage({k:0 for k in weights})
    dual = defaultdict(list)
    for a,b,left,right in lines:
        dual[left].append((right,-1,weights[a,b]))
        dual[right].append((left,1,weights[a,b]))
    cells = {0:{}}
    pending = [0]
    while pending:
        face = pending.pop()
        for peer, sign, changes in dual[face]:
            value = cells[face].copy()
            for label, count in changes.items():
                n = value.get(label,0) + sign*count
                if n:
                    value[label] = n
                else:
                    value.pop(label,None)
            if peer not in cells:
                cells[peer] = value
                pending.append(peer)
            elif cells[peer] != value:
                raise ValueError('Open directed boundary in joint partition')
    return lines, cells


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


def shared_exterior_cuts(lines, cells, faces, *, apply=False):
    """Extend only a proven common exterior retreat down an owner chain.

    An interior cut, point contact or separately occupied peer cannot
    establish a common external border. A child review on the same cell
    must remain authoritative.
    """
    source = {}
    targets = {}
    for cell, coverage in cells.items():
        chains = [faces[f][0] for (kind,f),n in coverage.items() if kind=='face' and n]
        source[cell] = {owner for chain in chains for owner in chain}
        if len(chains)!=1:
            continue
        chain = chains[0]
        deltas = [coverage.get(('delta',owner),0) for owner in chain]
        if not deltas or deltas[0]!=-1:
            continue
        i = 1
        while i<len(chain) and deltas[i]==-1:
            i+=1
        if i<len(chain) and all(n==0 for n in deltas[i:]):
            targets[cell] = (tuple(chain),i)
    if not targets:
        return {}
    components = Components(len(cells))
    attached = set()
    for _,_,l,r in lines:
        if l in targets and targets[l]==targets.get(r):
            components.join(l,r)
        for cell,peer in ((l,r),(r,l)):
            if cell not in targets:
                continue
            chain,_ = targets[cell]
            if not source[peer] and not any(
                    cells[peer].get(('delta',owner),0) for owner in chain):
                attached.add(cell)
    proven = {components.find(cell) for cell in attached}
    if apply:
        # The retreat is a union of already noded cells. Applying it
        # changes only their labels; there are no new intersections.
        for cell,(chain,i) in targets.items():
            if components.find(cell) in proven:
                for owner in chain[i:]:
                    cells[cell]['delta',owner] = -1
    cuts = defaultdict(list)
    for a,b,l,r in lines:
        for cell,peer,sign in ((l,r,-1),(r,l,1)):
            if cell not in targets or components.find(cell) not in proven:
                continue
            if targets[cell]==targets.get(peer):
                continue
            chain,i = targets[cell]
            for owner in chain[i:]:
                cuts[owner].append((a,b,sign))
    return cuts


def dated_claims(intervals, approvals=None):
    """Resolve one noded cell. Dates are half-open and chains run parent to leaf.

    Each interval supplies the competing chains and the subset present in the
    source. Only independent decisions may bound a contiguous disputed run.
    """
    result = []
    for start, stop, claims, originals in intervals:
        if start >= stop or (result and result[-1][1] > start):
            raise ValueError("Unordered claim intervals")
        choices = frozenset(claims)
        owned = frozenset(originals)
        if not choices or not owned <= choices or any(not c for c in choices):
            raise ValueError("Invalid claim chains")
        approved = (approvals or {}).get((start, stop))
        if approved is not None:
            if approved not in choices:
                raise ValueError("Approved owner absent")
            winner, reason = approved, "approved"
        elif len(choices) == 1:
            winner, reason = next(iter(choices)), "one"
        elif len(owned) == 1:
            winner, reason = next(iter(owned)), "original"
        else:
            winner, reason = None, "both" if owned else "neither"
        result.append((start, stop, choices, winner, reason))

    anchors = tuple(result)
    i = 0
    while i < len(result):
        if anchors[i][3] or anchors[i][4] != "both":
            i += 1
            continue
        begin = i
        i += 1
        while (i < len(result) and anchors[i][4] == "both"
               and anchors[i-1][1] == anchors[i][0]):
            i += 1
        if not begin or i == len(result):
            continue
        left, right = anchors[begin-1], anchors[i]
        if (left[1] != anchors[begin][0] or right[0] != anchors[i-1][1]
                or not left[3] or not right[3] or left[3][-1] != right[3][-1]):
            continue
        matches = [[c for c in choices if c[-1] == left[3][-1]]
                   for _, _, choices, _, _ in anchors[begin:i]]
        if all(len(m) == 1 for m in matches):
            for j, match in enumerate(matches, begin):
                result[j] = (*anchors[j][:3], match[0], "surround")
    return [(winner, reason) for _, _, _, winner, reason in result]


def resolve_claims(lines, cells, faces, chains, inherited, decisions):
    '''Resolve only dated decisions or a provably sub-mm짼 disputed strip.'''
    claims = {}
    pending = {}
    outside = {}
    for cell, coverage in cells.items():
        members = defaultdict(int)
        originals = []
        for (kind,key),n in coverage.items():
            if kind=='face':
                originals.append(key)
                for name in faces[key][0]:
                    members[name]+=n
            else:
                members[key]+=n
        active = frozenset(k for k,n in members.items() if n)
        claims[cell] = active
        if cell and not originals and -1 in members.values() and all(n in (-1,0,1) for n in members.values()):
            pending[cell] = None
            outside[cell] = members
        elif (cell and active and active not in chains and len(originals)<=1 and
                all(n in (0,1) for n in members.values())):
            pending[cell] = originals[0] if originals else None
    if not pending:
        return
    border = defaultdict(list)
    for a,b,l,r in lines:
        if l in pending:
            border[l].append((a,b,r))
        if r in pending:
            border[r].append((b,a,l))
    parents = defaultdict(set)
    for chain in chains.values():
        for name in chain[1:]:
            parents[name].add(chain[0])
    full = defaultdict(set)
    for chain in chains.values():
        full[chain[-1]].add(chain)
    exchange = {}
    for cell,face in pending.items():
        if not face:
            continue
        prior = tuple(faces[face][0])
        delta = {k:v for (kind,k),v in cells[cell].items() if kind=='delta' and v}
        gains = [k for k,v in delta.items() if v==1]
        if len(delta)!=2 or len(gains)!=1 or delta.get(prior[-1])!=-1:
            continue
        choices = full[gains[0]]
        if len(choices)!=1:
            continue
        after, = choices
        if len(prior)==len(after) or max(len(prior),len(after))>2:
            continue
        exchange[cell] = (prior,after)
    # A peer-to-peer transfer on the very same noded cells proves the
    # shared exterior only when connected to the actual former border.
    propagated = set()
    todo = []
    for cell,(prior,after) in exchange.items():
        if any(any(t=='face' and v==1 and tuple(faces[n][0])==after
                   for (t,n),v in cells[peer].items()) for _,_,peer in border[cell]):
            todo.append(cell)
    while todo:
        cell=todo.pop()
        if cell in propagated:
            continue
        propagated.add(cell)
        todo.extend(n for _,_,n in border[cell] if exchange.get(n)==exchange[cell] and n not in propagated)
    for cell,face in pending.items():
        old = frozenset(faces[face][0]) if face else frozenset()
        active = claims[cell]
        target = decisions.get((face,active))
        edges = border[cell]
        if target is None and cell in propagated:
            target = frozenset(exchange[cell][1])
        if target is None:
            # Conservative upper bound for the area element in WGS84.
            area2 = abs(sum(cross(rational(a),rational(b)) for a,b,_ in edges))
            latitudes = [p[1] for a,b,_ in edges for p in (a,b)]
            nearest = max(0,min(latitudes),-max(latitudes))
            phi = math.radians(float(nearest))
            e2 = 0.0066943799901413165
            scale = (6378137*math.pi/180)**2*(1-e2)*math.cos(phi)/(1-e2*math.sin(phi)**2)**2
            # Bound the latitude-dependent area element away from the
            # threshold. Source coordinates and cuts stay rational.
            if not area2:
                continue
            tiny = area2*Fraction(scale+0.01)*1000000 < 2
            if not tiny:
                # A child gain has to border the original common exterior
                # along an edge and meet only that chain or the outside.
                if old or len(active)!=1 or cell in outside:
                    continue
                child, = active
                if len(full[child])!=1:
                    continue
                chain, = full[child]
                adjacent = [cells[n] for _,_,n in edges]
                if not any(not m for m in adjacent) or not any(adjacent):
                    continue
                if any(len(m)!=1 or any(kind!='face' or n!=1 or tuple(faces[f][0])!=chain
                                         for (kind,f),n in m.items()) for m in adjacent if m):
                    continue
            elif cell in outside:
                # A peer exchange cannot subtract from an unowned cell.
                # Preserve the empty source only on sub-mm² mismatches.
                for owner,n in outside[cell].items():
                    if n:
                        cells[cell].pop(('delta',owner))
                        inherited.setdefault(owner,[]).extend((a,b,-n) for a,b,_ in edges)
                continue
            if not tiny:
                target = frozenset(chain)
            elif old and old < active and all(parents[k]=={faces[face][0][0]} for k in active-old):
                target = old
            elif old and active < old and faces[face][0][0] not in active:
                # The parent withdrew; do not leave an isolated child
                # sliver outside its approved exterior.
                target = frozenset()
            elif len(active)==1 and not old:
                child, = active
                if len(parents[child])!=1:
                    continue
                parent, = parents[child]
                neighbors = [claims[n] for _,_,n in edges]
                touches = any({parent,child}<=s for s in neighbors) or any(
                    {parent,child}<=set(exchange[n][1]) for _,_,n in edges if n in propagated) or any(
                    any(kind=='face' and n==1 and {parent,child}<=set(faces[f][0])
                        for (kind,f),n in cells[peer].items()) for _,_,peer in edges)
                if not any(not s for s in neighbors) or not touches:
                    continue
                target = frozenset()
            else:
                continue
        if target and target not in chains:
            raise ValueError('Unrecognized approved ownership')
        for owner in active ^ target:
            sign = 1 if owner in target else -1
            key = ('delta',owner)
            cells[cell][key] = cells[cell].get(key,0)+sign
            inherited.setdefault(owner,[]).extend((a,b,sign) for a,b,_ in edges)


def repartition(faces, changes, *, inherited=None, decisions=None):
    """Apply directed boundary differences to a single constant ownership interval.

    faces maps persistent face number to (ordered owner chain, directed segments).
    changes maps each reviewed owner to signed additions less removals.
    Cell numbers are local graph labels only, never allocated source IDs.
    """
    layers = {('face', f): segments for f, (_, segments) in faces.items()}
    layers.update({('delta', owner): segments for owner, segments in changes.items()})
    lines, cells = signed_partition(layers)
    if inherited is not None:
        if inherited:
            raise ValueError('Expected empty exterior proof')
        inherited.update(shared_exterior_cuts(lines,cells,faces,apply=True))
    chains_by_members = {}
    for owners, _ in faces.values():
        for i in range(1,len(owners)+1):
            prefix = tuple(owners[:i])
            k = frozenset(prefix)
            if len(k) != i or chains_by_members.setdefault(k,prefix) != prefix:
                raise ValueError('Ambiguous administrative chain')
    if inherited is not None:
        resolve_claims(lines,cells,faces,chains_by_members,inherited,decisions or {})
    labels = {}
    for cell, coverage in cells.items():
        parents = []
        counts = defaultdict(int)
        for (kind, label), n in coverage.items():
            if kind == 'delta':
                counts[label] += n
            else:
                # Negative slivers may cancel with an exact reviewed cut
                # or a sibling. Only positive cells supply predecessors.
                if n != 1 and (n != -1 or inherited is None):
                    raise ValueError('Invalid source face winding')
                if n == 1:
                    parents.append(label)
                for owner in faces[label][0]:
                    counts[owner] += n
        if any(n not in (0,1) for n in counts.values()):
            raise ValueError('Unresolved directed ownership', cell, dict(counts), tuple(sorted(parents)))
        active = frozenset(k for k,v in counts.items() if v)
        if not active:
            labels[cell] = ((), ())
        elif active in chains_by_members:
            labels[cell] = (chains_by_members[active], tuple(sorted(parents)))
        else:
            raise ValueError('Conflicting peer or parent coverage', cell, tuple(sorted(active)), tuple(sorted(parents)))
    if labels[0] != ((), ()):
        raise ValueError('Unbounded territory')
    # Route a gain to its unique contiguous component, rather than minting
    # a new face for every crossing of the prior and revised outlines.
    # Point contacts do not qualify. Never bridge two source components.
    gains = Components(len(cells))
    for _,_,left,right in lines:
        chain, parents = labels[left]
        if chain and not parents and labels[right] == labels[left]:
            gains.join(left,right)
    adjacent = defaultdict(set)
    for _,_,left,right in lines:
        for cell,peer in ((left,right),(right,left)):
            chain, parents = labels[cell]
            other, sources = labels[peer]
            if chain and chain == other and not parents and sources:
                adjacent[gains.find(cell)].add(sources)
    for cell,(chain,parents) in labels.items():
        if chain and not parents:
            choices = adjacent[gains.find(cell)]
            if len(choices)==1:
                labels[cell] = (chain,next(iter(choices)))
    # Preserve existing internal boundaries between different source
    # components. Dissolve a seam only within a common resulting face.
    groups = Components(len(cells))
    for _,_,left,right in lines:
        if labels[left] == labels[right]:
            groups.join(left,right)
    def region(cell):
        return groups.find(cell)+1 if labels[cell][0] else 0
    parts = {}
    boundary = []
    for a,b,left,right in lines:
        l,r = region(left),region(right)
        if l == r:
            continue
        if l:
            parts[l] = labels[left]
        if r:
            parts[r] = labels[right]
        boundary.append((a,b,l,r))
    return parts, list(chains(boundary))


def reviewed_partition(paths, ownership, changes, *, inherited=None, decisions=None):
    """Build a common signed graph, then prove each resulting owner walk.

    Input edges point along the left face. Multiple uses of one physical
    line share its coordinates even when used by a different administration.
    """
    source = {f:(chain,[]) for f,chain in ownership.items()}
    for left,right,path in paths:
        if len(path)<2 or left == right:
            raise ValueError('Invalid input incidence')
        for face,sign in ((left,1),(right,-1)):
            if face in source:
                source[face][1].extend((a,b,sign) for a,b in zip(path,path[1:]))
    if any(not owners or not segments for owners,segments in source.values()):
        raise ValueError('Missing input ownership or path')
    if inherited:
        raise ValueError('Expected empty inherited proof')
    proof = {} if inherited is not None else None
    parts, arcs = repartition(source, changes, inherited=proof, decisions=decisions)
    # Compare exact directed counts after noding. Fractional points which
    # project to one pixel are still independent nodes of the graph.
    check = defaultdict(lambda: defaultdict(int))
    def add(owner, a, b, count):
        if a!=b:
            if a>b:
                a,b,count=b,a,-count
            check[owner][a,b] += count
    for owners,segments in source.values():
        for owner in owners:
            for a,b,n in segments:
                add(owner,a,b,n)
    for owner,segments in changes.items():
        for a,b,n in segments:
            add(owner,a,b,n)
    for owner,segments in (proof or {}).items():
        for a,b,n in segments:
            add(owner,a,b,n)
    for path,left,right in arcs:
        for cell,sign in ((left,-1),(right,1)):
            if cell:
                for owner in parts[cell][0]:
                    for a,b in zip(path,path[1:]):
                        add(owner,a,b,sign)
    for owner,edges in check.items():
        remaining = defaultdict(int)
        for edge,part in segment_parts([k for k,v in edges.items() if v]):
            remaining[part] += edges[edge]
        if any(remaining.values()):
            raise ValueError('Changed directed boundary '+owner)
    if inherited is not None:
        inherited.update(proof)
    return parts,arcs


def common_path_cuts(paths):
    """Insert exact junctions on both sides of a dated source seam."""
    segments=set()
    for path in paths.values():
        segments.update((min(a,b),max(a,b)) for a,b in zip(path,path[1:]) if a!=b)
    inserts=defaultdict(list)
    for original,(a,b) in segment_parts(list(segments)):
        if b!=original[1]:
            inserts[original].append(b)
    for key,path in paths.items():
        result=[path[0]]
        for a,b in zip(path,path[1:]):
            if a<b:
                result.extend(inserts.get((a,b),()))
            elif a>b:
                result.extend(reversed(inserts.get((b,a),())))
            result.append(b)
        if len(result)>len(path):
            yield key,result


def partition_holds(masks, originals, dependencies):
    """Cut only disputed interiors, keeping each prior claim independently.

    Keys in originals identify a specific dated boundary. A mask can cover
    both a prior overlap and an unowned gap. A single probe cannot tell them
    apart. Cancel seams only where the complete original membership agrees.
    """
    if set(masks) != set(dependencies):
        raise ValueError('Incomplete disputed boundary dependencies')
    for keys in dependencies.values():
        if not set(keys).issubset(originals):
            raise ValueError('Missing original boundary')
    layers = {(0, n): lines for n, lines in masks.items()}
    layers.update({(1, k): lines for k, lines in originals.items()})
    lines, cells = signed_partition(layers)
    regions = {}
    for cell, membership in cells.items():
        mask = [n for (kind,n) in membership if kind == 0]
        if not mask:
            continue
        n, = mask
        if membership[0,n] != 1:
            raise ValueError('Invalid disputed boundary winding')
        keys = frozenset(k for k in dependencies[n] if (1,k) in membership)
        if any(membership[1,k] != 1 for k in keys):
            raise ValueError('Invalid source winding inside disputed boundary')
        regions[cell] = (n,keys)
    if {n for n,_ in regions.values()} != set(masks):
        raise ValueError('Empty disputed region')
    groups = Components(len(cells))
    for _,_,l,r in lines:
        if regions.get(l) == regions.get(r):
            groups.join(l,r)
    def label(i):
        return groups.find(i)+1 if i in regions else 0
    parts = {label(i): row for i,row in regions.items()}
    edges = [(a,b,label(l),label(r)) for a,b,l,r in lines if label(l)!=label(r)]
    return parts, list(chains(edges))


def joint_windows(windows):
    """Overlay each distinct ring set once, preserving dated source ancestry."""
    reuse, paths, profiles, intern = {}, {}, defaultdict(list), {}
    def route(p):
        key = tuple(map(tuple,p))
        ref = intern.get(key)
        if ref is None:
            ref=len(paths)+1
            intern[key]=ref
            intern[key[::-1]]=-ref
            paths[ref]=key
        return ref
    for t,graph in enumerate(windows):
        boundary=defaultdict(list)
        for left,right,p in graph['arcs']:
            ref=route(p)
            if left:
                boundary[left].append(ref)
            if right:
                boundary[right].append(-ref)
        for cell,owners,parents in graph['parts']:
            key=tuple(sorted(boundary.pop(cell)))
            if not key:
                raise ValueError('Missing temporal boundary')
            label=reuse.setdefault(key,len(reuse))
            profiles[label].append((t,tuple(owners),tuple(parents)))
        if boundary:
            raise ValueError('Unknown temporal cell')
    def coord(p):
        return tuple(Fraction(v) if isinstance(v,str) else v for v in p)
    pieces={n:tuple(map(coord,line)) for n,line in paths.items()}
    def walk(refs):
        for ref in refs:
            path=pieces[abs(ref)]
            for a,b in zip(path,path[1:]):
                yield a,b,1 if ref>0 else -1
    lines,cells=signed_partition({label:walk(key) for key,label in reuse.items()})
    rows={}
    for cell,members in cells.items():
        if not members:
            continue
        dates={}
        for label,count in members.items():
            if count!=1:
                raise ValueError('Invalid dated cell',cell,label,count)
            for t,owners,parents in profiles[label]:
                if t in dates:
                    raise ValueError('Two dated owners',t,cell)
                dates[t]=(owners,parents)
        rows[cell]=tuple(sorted(dates.items()))
    groups=Components(len(cells))
    for a,b,l,r in lines:
        if rows.get(l)==rows.get(r):
            groups.join(l,r)
    def region(i):
        return groups.find(i)+1 if i in rows else 0
    if 0 in rows:
        raise ValueError('Unbounded dated cell')
    labels={region(i):row for i,row in rows.items()}
    borders=[(a,b,region(l),region(r)) for a,b,l,r in lines if region(l)!=region(r)]
    return labels,list(chains(borders))


def arc_predecessors(paths, arcs):
    """Identify positive-length common sections after exact intersection."""
    source, target = defaultdict(set), defaultdict(set)
    for table, lines in ((source,(path for _,_,path in paths)),
                         (target,(path for path,_,_ in arcs))):
        for index, line in enumerate(lines):
            for a,b in zip(line,line[1:]):
                if a!=b:
                    table[min(a,b),max(a,b)].add(index)
    overlap = defaultdict(set)
    # Node the union when either side introduced a new junction.
    result = [set() for _ in arcs]
    pending = []
    for edge,part in segment_parts(list(source.keys() | target.keys())):
        if edge in source:
            overlap[part].update(source[edge])
        if edge in target:
            pending.append((edge,part))
    for edge,part in pending:
        for index in target[edge]:
            result[index].update(overlap.get(part,()))
    return [sorted(row) for row in result]


def partition_request(request):
    """Transport for the authoring tools. Only exact cuts may become strings."""
    def coord(value):
        if isinstance(value, str):
            return Fraction(value)
        if type(value) not in (float, int) or not np.isfinite(value):
            raise ValueError('Invalid source coordinate')
        return value

    def point(pair):
        x, y = map(coord, pair)
        if abs(x)>180 or abs(y)>90:
            raise ValueError('Outside WGS84')
        return x,y

    def encode(v):
        return float(v) if float(v)==v else str(v)

    owners = {face:tuple(chain) for face,chain in request['faces']}
    if not owners or len(owners)!=len(request['faces']):
        raise ValueError('Missing or duplicate source face')
    paths = [(l,r,[point(p) for p in line]) for l,r,line in request['paths']]
    changes = {owner:[(point(a),point(b),n) for a,b,n in edges]
               for owner,edges in request['changes']}
    if len(changes)!=len(request['changes']):
        raise ValueError('Duplicate review layer')
    inherited = {} if request.get('sharedExterior') is True else None
    decisions = {(face,frozenset(active)):frozenset(target)
                 for face,active,target in request.get('decisions',[])}
    parts, arcs = reviewed_partition(paths,owners,changes,inherited=inherited,decisions=decisions)
    return dict(parts=[[key,*value] for key,value in parts.items()],
                predecessors=arc_predecessors(paths,arcs),
                inherited=[[owner,[[list(map(encode,a)),list(map(encode,b)),n] for a,b,n in segments]]
                           for owner,segments in (inherited or {}).items()],
                arcs=[[l,r,[[encode(x),encode(y)] for x,y in path]] for path,l,r in arcs])


if __name__=='__main__':
    import json
    import sys
    for packet in sys.stdin.buffer:
        try:
            result = partition_request(json.loads(packet))
        except ValueError as error:
            result = dict(conflict=error.args)
        print(json.dumps(result,allow_nan=False,separators=(',',':')),flush=True)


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
