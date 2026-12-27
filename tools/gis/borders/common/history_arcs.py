"""Exact directed boundary runs and non-destructive paired draft editing."""
import json
import zlib
from datetime import date
import numpy as np
import shapely as sh
from history_sources import sha


def rings(g):
    for part in sh.get_parts(g):
        for ring in sh.get_rings(part):
            yield list(ring.coords)


def canonical(points):
    a=tuple(map(tuple,points))
    return min(a,a[::-1])


def digest(points):
    return sha(sh.to_wkb(sh.LineString(canonical(points)),byte_order=1))


def edges(g,extent=None):
    if extent is None or sh.get_num_coordinates(g)<2048:
        return {(a,b) for ring in rings(g) for a,b in zip(ring,ring[1:]) if a!=b}
    # A shared edge needs identical endpoints. A junction needs only one,
    # so retain incident rays across the box and never clip a coordinate.
    xy,r=sh.get_coordinates(sh.get_rings(sh.get_parts(g)),return_index=True)
    x,y=xy.T
    a,b,c,d=extent
    inside=(x>=a)&(y>=b)&(x<=c)&(y<=d)
    start=np.flatnonzero((inside[:-1]|inside[1:])&(r[:-1]==r[1:]))
    return {(tuple(u),tuple(v)) for u,v in zip(xy[start].tolist(),xy[start+1].tolist()) if u!=v}


def runs(g,peer,stops=(),*,opposite=None):
    # Split at third-party junctions, never at the arbitrary ring origin.
    if opposite is None:opposite={(b,a) for a,b in edges(peer,g.bounds)}
    for ring in rings(g):
        mask=[(a,b) in opposite for a,b in zip(ring,ring[1:])]
        if not any(mask):continue
        start=next((i for i,v in enumerate(mask) if v and (not mask[i-1] or ring[i] in stops)),0)
        run=[]
        for j in range(len(mask)):
            i=(start+j)%len(mask)
            if run and (not mask[i] or ring[i] in stops):
                yield run
                run=[]
            if mask[i]:
                if not run:run=[ring[i]]
                run.append(ring[i+1])
        if run:yield run


def register(db,points,owner,peer,start,end,h,k,source):
    key=digest(points)
    seq=canonical(points)
    db.execute('INSERT OR IGNORE INTO arcs VALUES (?,?)',(key,zlib.compress(sh.to_wkb(sh.LineString(seq)))))
    direction=1 if tuple(points)==seq else -1
    for a,b,x,y,sign in [(owner,peer,h,k,direction),(peer,owner,k,h,-direction)]:
        db.execute('INSERT OR REPLACE INTO uses_of_arc VALUES (?,?,?,?,?,?,?,?,?)',
            (key,a,b,start,end,x,y,sign,source))
    return key


def lookup(db,key):
    found=db.execute('SELECT coordinates FROM arcs WHERE hash=?',(key,)).fetchone()
    if not found:raise ValueError('Unregistered path')
    points=list(sh.from_wkb(zlib.decompress(found[0])).coords)
    if digest(points)!=key:raise ValueError('Corrupt path')
    return points


def replace(g,points,allowed,stops):
    a,b=points[0],points[-1]
    if a==b:raise ValueError('Closed path requires manual review')
    parts=[]
    hits=0
    for poly in sh.get_parts(g):
        lines=[]
        for line in rings(poly):
            seq=line[:-1]
            if a in seq and b in seq:
                i=seq.index(a)
                seq=seq[i:]+seq[:i]+[a]
                j=seq.index(b)
                old=seq[:j+1]
                if digest(old) in allowed:
                    if any(p in stops for p in old[1:-1]):raise ValueError('Protected junction')
                    line=points+seq[j+1:]
                    hits+=1
            lines.append(line)
        parts.append(sh.Polygon(lines[0],lines[1:]))
    out=sh.MultiPolygon(parts) if g.geom_type=='MultiPolygon' else parts[0]
    if hits!=1 or not out.is_valid:raise ValueError('Ambiguous endpoints or invalid draft')
    return out


def paired(left,right,points,allowed,stops=()):
    a=replace(left,points,allowed,stops)
    b=replace(right,points[::-1],allowed,stops)
    if sh.intersection(a,b).area>0 or not sh.equals(left.union(right),a.union(b)):
        raise ValueError('Overlap or changed exterior')
    return a,b


def approve(db,rule):
    """Register a deliberate source decision. Proximity/confidence never grants approval."""
    if rule['basis'] not in ('022','historical') or rule.get('approved') is not True:
        raise ValueError('Explicit historical applicability required')
    if date.fromisoformat(rule['start'])>date.fromisoformat(rule['end']):raise ValueError('Invalid dates')
    evidence=rule['evidence']
    if not rule.get('owner') or not rule.get('peer') or rule['owner']==rule['peer']:raise ValueError('Two parties required')
    if len(set(evidence))<2 or rule.get('independent') is not True:raise ValueError('Two independent sources required')
    for h in evidence:
        row=db.execute('SELECT path,body,description FROM locations LEFT JOIN documents USING(hash) WHERE hash=? ORDER BY path LIMIT 1',(h,)).fetchone()
        if not row or not row[2] or json.loads(row[2]).get('status') in ('provisional','rejected'):
            raise ValueError('Source not verified')
        import re
        if re.search(r'\bosm\b|openstreetmap|odbl',' '.join(row).casefold()):raise ValueError('Restricted source')
    points=lookup(db,rule['arc'])
    rec=db.execute('SELECT direction,source FROM uses_of_arc WHERE hash=? AND owner=? AND peer=? AND geom=? AND other=?',
        (rule['arc'],rule['owner'],rule['peer'],rule['geom'],rule['other'])).fetchone()
    if not rec or rec[1]!=rule['source']:raise ValueError('Missing reference geometry')
    if (rule['basis']=='022')!=rec[1].startswith('022:'):raise ValueError('Reference type mismatch')
    return points[::rec[0]]


def draft(db,shapes,day,rules,stops):
    result=dict(shapes)
    applied=[]
    conflicts=[]
    for rule in rules:
        a,b=rule['owner'],rule['peer']
        if not rule['start']<=day<=rule['end'] or a not in shapes or b not in shapes:continue
        try:
            line=approve(db,rule)
            allowed={rule['arc'],*rule.get('replace',[])}
            if any(other['arc']!=rule['arc'] and {a,b}=={other['owner'],other['peer']}
                   and other['start']<=day<=other['end'] and allowed.intersection([other['arc'],*other.get('replace',[])])
                   for other in rules):raise ValueError('Conflicting sources')
            if set(zip(line,line[1:]))<=edges(result[a]) and set(zip(line[1:],line))<=edges(result[b]):
                continue
            result[a],result[b]=paired(result[a],result[b],line,allowed,stops)
            applied.append(rule['arc'])
        except (KeyError,ValueError,sh.errors.GEOSException) as exc:
            conflicts.append([rule['arc'],str(exc)])
    return result,applied,conflicts
