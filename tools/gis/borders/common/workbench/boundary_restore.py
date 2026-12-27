"""Resolve a displayed delta against both dated, original shared paths."""
from datetime import date
from fractions import Fraction
import numpy as np
import shapely as sh


def contiguous(ranges, owner, when):
    """Only the connected component of this run's ownership at the target date."""
    periods = sorted((r['start'], r['end']) for r in ranges if owner in r['owners'])
    spans = []
    for first, last in periods:
        if spans and (date.fromisoformat(first)-date.fromisoformat(spans[-1][1])).days <= 1:
            spans[-1][1] = max(last, spans[-1][1])
        else:
            spans.append([first, last])
    for first, last in spans:
        if first <= when <= last:
            return [first, last]
    raise ValueError('선택한 시점의 소유 경계를 찾을 수 없습니다.')


def display_coordinates(path):
    return [[float(Fraction(x)), float(Fraction(y))] for x, y in path]


def sections(paths, project, ring):
    indices = {p:i for i,p in enumerate(ring)}
    for run, path in paths:
        points = [tuple(p) for p in np.asarray(project(display_coordinates(path)), dtype=np.float32).astype(float)]
        start = None
        for i, (a, b) in enumerate(zip(points, points[1:])):
            shared = a in indices and b in indices and (indices[a]-indices[b]) % len(ring) in (1,len(ring)-1)
            if shared and start is None:
                start = i
            if start is not None and (not shared or i == len(points)-2):
                end = i+int(shared)
                yield run,start,end,path[start:end+1],points[start:end+1]
                start = None


def joined(paths):
    # Only join an unbranched chain, preserving every original WGS84 vertex.
    if not paths:
        return None
    ends = {}
    for i,(_,_,_,line,_) in enumerate(paths):
        for pt in (line[0],line[-1]):
            ends.setdefault(tuple(pt),[]).append(i)
    terminals = [pt for pt,refs in ends.items() if len(refs)==1]
    if len(terminals)!=2 or any(len(v)>2 for v in ends.values()):
        return None
    line,screen,seen = [],[],set()
    pt = terminals[0]
    while pt != terminals[1]:
        options = [i for i in ends[pt] if i not in seen]
        if len(options)!=1:
            return None
        i = options[0]
        seen.add(i)
        _,_,_,segment,pixels = paths[i]
        if tuple(segment[0])!=pt:
            segment,pixels = segment[::-1],pixels[::-1]
        line.extend(segment[1:] if line else segment)
        screen.extend(pixels[1:] if screen else pixels)
        pt = tuple(line[-1])
    return (line,screen) if len(seen)==len(paths) else None


def match(target, source, project, polygon):
    if not polygon.is_valid or polygon.interiors or polygon.is_empty:
        raise ValueError('복합 증감은 직접 편집하세요.')
    ring = list(polygon.exterior.coords)[:-1]
    target_parts = list(sections(target,project,ring))
    prior = joined(target_parts)
    donor = joined(list(sections(source,project,ring)))
    if not prior or not donor:
        raise ValueError('분기점이나 분리된 조각은 직접 검수하세요.')
    old,screen = prior
    new,other = donor
    if new[-1]==old[0]:
        new,other = new[::-1],other[::-1]
    if new[0]!=old[0] or new[-1]!=old[-1] or old==new:
        raise ValueError('실제 양 끝점이 일치하지 않습니다.')
    loop = sh.Polygon(screen + other[-2::-1])
    master = sh.Polygon(display_coordinates(old + new[-2::-1]))
    if not loop.is_valid or not master.is_valid or not loop.equals(polygon):
        raise ValueError('선택한 구역 밖의 변경은 허용되지 않습니다.')
    single = None
    if len(target_parts)==1:
        run,start,end,path,_ = target_parts[0]
        oriented = new if path[0]==new[0] else new[::-1]
        single = dict(boundary=run,start=start,end=end,inside=oriented[1:-1])
    return old,new,single


def paired_intervals(lookup, day, limit):
    from datetime import timedelta
    lo,hi = limit or ['0001-01-01','9999-12-31']
    if not lo<=day<=hi:
        raise ValueError('선택 날짜를 포함하는 기간을 지정하세요.')
    def span(d):
        pair = lookup(d)
        if not pair:
            return None
        a = max(lo,*(item[1] for item in pair))
        b = min(hi,*(item[2] for item in pair))
        if not a<=d<=b:
            raise ValueError('불연속 적용 기간')
        return [dict(id=item[0],start=a,end=b) for item in pair]
    first = span(day)
    if not first:
        return []
    result = list(first)
    for step,field,until in [(-1,'start',lo),(1,'end',hi)]:
        edge = first[0][field]
        while edge!=until:
            next_day = (date.fromisoformat(edge)+timedelta(days=step)).isoformat()
            other = span(next_day)
            if not other:
                break
            if other[0]['end' if step<0 else 'start']!=next_day:
                raise ValueError('중복 적용 기간')
            result.extend(other)
            edge = other[0][field]
    return sorted(result,key=lambda x:(x['start'],x['id']))


def resolve(r, rev, edits, q):
    import world_faces as faces
    from pyproj.enums import TransformDirection
    polygon = sh.Polygon(q['piece'])
    xy = sh.get_coordinates(polygon)
    lon,lat = r.proj.transform(*(xy*r.U).T,direction=TransformDirection.INVERSE,errcheck=True)
    box = [min(lon)-.001,min(lat)-.001,max(lon)+.001,max(lat)+.001]
    def exact_face(day):
        matches = []
        for item in faces.call(rev,'deltaFaces',edits=edits,date=day,box=box):
            g = sh.geometry.shape(item['geometry'])
            if not g.is_valid:
                continue
            pixels = sh.transform(g,lambda points:faces.project(r,points).astype('f').astype(float))
            if pixels.is_valid and polygon.equals(pixels):
                matches.append((item,g))
        if len(matches)>1:
            raise ValueError('동일 위치에 중첩된 귀속을 확인하세요.')
        return matches[0] if matches else None
    target,source = exact_face(q['date']),exact_face(q['sourceDay'])
    if target and source and target[1].equals(source[1]):
        current,donor = target[0],source[0]
        if current['owner']==donor['owner'] or q['id'] not in (current['owner'],donor['owner']):
            raise ValueError('선택한 국가의 귀속 변화가 아닙니다.')
        ranges = [dict(start=r['from'],end=r['to'],owners=r['ids']) for r in current['owners'] if len(r['ids'])==1]
        start,end = contiguous(ranges,current['owner'],q['date'])
        lo,hi = q.get('periodRange') or ['0001-01-01','9999-12-31']
        start,end = max(start,current['from'],lo),min(end,current['to'],hi)
        if not start<=q['date']<=end:
            raise ValueError('대상 날짜를 확인하세요.')
        return {'face':current['face'],'from':current['owner'],'owner':donor['owner'],'start':start,'end':end}
    def nearby(day):
        return faces.call(rev,'near',edits=edits,id=q['id'],date=day,box=box,exact=True)
    old,new,single = match(nearby(q['date']),nearby(q['sourceDay']),lambda path:faces.project(r,path),polygon)
    def lookup(day):
        return faces.call(rev,'boundaryContext',edits=edits,id=q['id'],date=day,box=box,line=old)
    intervals = paired_intervals(lookup,q['date'],q.get('periodRange'))
    if intervals:
        return dict(restore=dict(current=old,original=new,intervals=intervals))
    if not single:
        raise ValueError('공유선 양쪽의 소유 기간을 확인할 수 없습니다.')
    single.update(date=q['date'],id=q['id'])
    return single


def limit(faces, rev, edits, request, override=None):
    # Read the shared run's dated owners before checking the narrowed neighbourhood.
    ranges = faces.call(rev,'boundaryRanges',edits=edits,request=request)
    start,end = contiguous(ranges,request['id'],request['date'])
    if override:
        lo,hi = override
        start,end = max(start,lo),min(end,hi)
    if not start <= request['date'] <= end:
        raise ValueError('선택한 날짜를 포함하는 기간을 지정하세요.')
    request['periodRange'] = [start,end]
