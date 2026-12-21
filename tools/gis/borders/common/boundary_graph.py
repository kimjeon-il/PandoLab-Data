"""Lossless, dated boundary recipes for the authoring workbench.

Coordinates are interned without snapping. Each use records offsets into an
immutable WGS84 line; the same line can be used backwards or only in part.
The spatial index is disposable. Source identities and approvals are not.
"""
from dataclasses import dataclass
from calendar import monthrange
from datetime import date
from functools import lru_cache
import json
import zlib

import shapely as sh
import history_arcs
from history_sources import sha


def interval_dates(start, end):
    """Expand inclusive partial dates without changing the stored binding identity."""
    start = start or '0001-01-01'
    end = end or '9999-12-31'
    if len(start) == 4:
        start += '-01-01'
    elif len(start) == 7:
        start += '-01'
    if len(end) == 4:
        end += '-12-31'
    elif len(end) == 7:
        year, month = map(int, end.split('-'))
        end += f'-{monthrange(year, month)[1]:02d}'
    return date.fromisoformat(start), date.fromisoformat(end)


@dataclass(frozen=True)
class Binding:
    owner: str
    start: str
    end: str
    content: str

    def __post_init__(self):
        if not self.owner or not self.content:
            raise ValueError('Missing source identity')
        start, end = interval_dates(self.start, self.end)
        if start > end:
            raise ValueError('Inverted validity interval')


def schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS boundary_version(
        id TEXT NOT NULL, version TEXT PRIMARY KEY, evidence TEXT NOT NULL,
        certainty TEXT NOT NULL, kind TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS boundary_shape(
        content TEXT PRIMARY KEY, multi INTEGER NOT NULL, recipe BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS boundary_use(
        version TEXT NOT NULL, content TEXT NOT NULL, first INTEGER, last INTEGER,
        PRIMARY KEY(version,content,first,last)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS by_shape ON boundary_use(content);
    CREATE TABLE IF NOT EXISTS boundary_binding(
        edition TEXT, owner TEXT, start TEXT, end TEXT, content TEXT NOT NULL,
        PRIMARY KEY(edition,owner,start,end)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS by_content ON boundary_binding(content,edition);
    CREATE TABLE IF NOT EXISTS boundary_decision(
        owner TEXT, start TEXT, end TEXT, content TEXT, segment TEXT, version TEXT,
        kind TEXT NOT NULL, certainty TEXT NOT NULL, evidence TEXT NOT NULL,
        PRIMARY KEY(owner,start,end,content,segment)) WITHOUT ROWID;
    """)


def digest_geometry(geometry):
    return sha(sh.to_wkb(geometry, byte_order=1))


class Graph:
    def __init__(self, db):
        self.db = db
        self.line = lru_cache(4096)(self._line)

    def _line(self, version):
        row = self.db.execute('SELECT coordinates FROM arcs WHERE hash=?', (version,)).fetchone()
        if not row:
            raise ValueError('Missing boundary ' + version)
        raw = zlib.decompress(row[0])
        if sha(raw) != version:
            raise ValueError('Corrupt boundary ' + version)
        return tuple(sh.from_wkb(raw).coords)

    def register(self, points, evidence, *, identity=None, certainty='source', kind='outline'):
        if not evidence or not certainty or not kind or len(points) < 2:
            raise ValueError('Missing boundary evidence or path')
        seq = history_arcs.canonical(points)
        version = history_arcs.digest(seq)
        self.db.execute('INSERT OR IGNORE INTO arcs VALUES (?,?)',
                        (version, zlib.compress(sh.to_wkb(sh.LineString(seq),byte_order=1))))
        self.db.execute('INSERT OR IGNORE INTO boundary_version VALUES (?,?,?,?,?)',
                        (identity or version, version, evidence, certainty, kind))
        return version, tuple(points) != seq

    def recipe(self, content):
        row = self.db.execute('SELECT multi,recipe FROM boundary_shape WHERE content=?',(content,)).fetchone()
        if not row:
            raise ValueError('Unknown shape ' + content)
        return bool(row[0]), json.loads(zlib.decompress(row[1]))

    def compose(self, content, replacements=None):
        return self.assemble(*self.recipe(content), replacements)

    def assemble(self, multi, parts, replacements=None):
        polygons = []
        for part in parts:
            rings = []
            for ring in part:
                xy = []
                for version, first, last in ring:
                    line = self.line(version)
                    if first == last or min(first,last) < 0 or max(first,last) >= len(line):
                        raise ValueError('Invalid boundary span')
                    piece = line[min(first,last):max(first,last)+1]
                    if replacements and version in replacements:
                        piece = replacements[version](piece, min(first,last), max(first,last))
                    if first > last:
                        piece = piece[::-1]
                    if xy and xy[-1] != piece[0]:
                        raise ValueError('Disconnected boundary')
                    xy.extend(piece[1:] if xy else piece)
                if len(xy) < 4 or xy[0] != xy[-1]:
                    raise ValueError('Unclosed ring')
                rings.append(xy)
            polygons.append(sh.Polygon(rings[0],rings[1:]))
        return sh.MultiPolygon(polygons) if multi else polygons[0]

    def bind(self, edition, binding):
        if not self.db.execute('SELECT 1 FROM boundary_shape WHERE content=?',(binding.content,)).fetchone():
            raise ValueError('Missing shape recipe')
        self.db.execute('INSERT INTO boundary_binding VALUES (?,?,?,?,?)',
                        (edition,binding.owner,binding.start,binding.end,binding.content))

    def decision(self, binding, proof, revision):
        """Keep source decisions per use; a shared line can have different
        certainty in another century. Stable anchors identify the edited reach.
        """
        params=proof['parameters']
        version=proof['comparison']['arcSha256']
        anchors=proof.get('fixedAnchors',[])
        segment=version
        if len(anchors)>=2 and anchors[0]!=anchors[-1]:
            # The period and object qualify this ID. Separate alternative
            # paths between the same anchors retain distinct versions.
            segment=history_arcs.digest(anchors)
        certainty=params.get('boundaryCertainty','source')
        kind='shared' if proof.get('counterpartVersions') else params.get('oppositeSide','review')
        self.db.execute('INSERT OR REPLACE INTO boundary_decision VALUES (?,?,?,?,?,?,?,?,?)',
            (binding.owner,binding.start,binding.end,binding.content,segment,version,
             kind,certainty,revision))

    def uses(self, edition, version, start='', end=''):
        first, last = interval_dates(start, end)
        rows = self.db.execute("""
            SELECT b.owner,b.start,b.end,b.content,u.first,u.last FROM boundary_use u
            JOIN boundary_binding b USING(content)
            WHERE u.version=? AND b.edition=? AND b.start<=?
            ORDER BY b.owner,b.start
        """,(version,edition,last.isoformat()))
        return [(Binding(*row[:4]),row[4],row[5]) for row in rows
                if interval_dates(row[1], row[2])[1] >= first]

    def locate(self,content,points):
        """Locate a directed subpath, never coalescing approximate matches."""
        target=tuple(map(tuple,points))
        if len(target)<2 or target[0]==target[-1]:
            return None
        for version,i,j in self.db.execute(
                'SELECT version,first,last FROM boundary_use WHERE content=?',(content,)):
            lo,hi=sorted((i,j))
            if hi-lo+1<len(target):
                continue
            line=self.line(version)
            for seq,direction in ((target,1),(target[::-1],-1)):
                if seq[0] not in line:
                    continue
                offset=line.index(seq[0])
                stop=offset+len(seq)-1
                if lo<=offset and stop<=hi and line[offset:stop+1]==seq:
                    return version,offset,stop,direction
        return None

    def propose(self, edition, version, first, last, points, start, end, owners):
        """Return a paired draft. Only existing fixed endpoints may be joined."""
        old = self.line(version)
        if not 0 <= first < last < len(old) or len(points)<2 or (
                tuple(points[0]),tuple(points[-1])) != (old[first],old[last]):
            raise ValueError('Boundary endpoints changed')
        uses = [(b,i,j) for b,i,j in self.uses(edition,version,start,end)
                if min(i,j)<last and max(i,j)>first]
        if not uses or {b.owner for b,_,_ in uses} != set(owners):
            raise ValueError('Incomplete affected parties')
        def substitute(piece, lo, hi):
            if hi<=first or lo>=last:
                return piece
            if lo>first or hi<last:
                raise ValueError('Split at the intermediate junction first')
            return piece[:first-lo]+tuple(map(tuple,points))+piece[last-lo+1:]
        result = {}
        prepared = {}
        first_date, last_date = interval_dates(start, end)
        for binding,_,_ in uses:
            if binding in result:
                continue
            binding_start, binding_end = interval_dates(binding.start, binding.end)
            if first_date > binding_start or last_date < binding_end:
                raise ValueError('Split the affected time interval before editing')
            if binding.content not in prepared:
                recipe = self.recipe(binding.content)
                g = self.assemble(*recipe, {version:substitute})
                if not g.is_valid:
                    raise ValueError(sh.is_valid_reason(g))
                prepared[binding.content] = g
            result[binding] = prepared[binding.content]
        return result


class Compiler:
    """Build one regional batch at a time, keeping only the segment lookup in RAM."""
    def __init__(self,graph):
        self.graph = graph
        self.vertices = {}
        self.segments = {}
        self.versions = []

    def _token(self,p):
        return self.vertices.setdefault(p,len(self.vertices))

    def _index(self,version,points):
        n = len(self.versions)
        self.versions.append(version)
        a = self._token(points[0])
        for offset,point in enumerate(points[1:]):
            b = self._token(point)
            if a == b:
                # Preserve repeated source vertices, but never use them as a seam.
                continue
            key = (min(a,b)<<32) | max(a,b)
            self.segments.setdefault(key, ((n<<32)+offset+1) * (1 if a<b else -1))
            a = b

    def resume(self,edition,contents=None):
        if contents is not None:
            # An edit reuses the original rings of its participants, including
            # the peer's references. Do not read unrelated countries on save.
            versions=set()
            for content in contents:
                versions.update(v for v, in self.graph.db.execute(
                    'SELECT version FROM boundary_use WHERE content=?',(content,)))
            for version in sorted(versions):
                self._index(version,self.graph.line(version))
            return
        for version, in self.graph.db.execute("""
            SELECT DISTINCT u.version FROM boundary_binding b JOIN boundary_use u USING(content)
            WHERE b.edition=? ORDER BY u.version""",(edition,)):
            self._index(version,self.graph.line(version))

    def _ring(self,points,evidence):
        if len(points)<4 or points[0]!=points[-1]:
            raise ValueError('Invalid source ring')
        result = []
        def add_new(begin,end):
            path = points[begin:end+1]
            version, reverse = self.graph.register(path,evidence)
            self._index(version,path[::-1] if reverse else path)
            result.append([version,end-begin,0] if reverse else [version,0,end-begin])
        begin = None
        a = self._token(points[0])
        for i,point in enumerate(points[1:]):
            b = self._token(point)
            item = self.segments.get((min(a,b)<<32)|max(a,b))
            ascending = a<b
            a = b
            if item is None:
                if begin is None:
                    begin = i
                continue
            if begin is not None:
                add_new(begin,i)
                begin = None
            ordinal,offset = divmod(abs(item)-1,1<<32)
            version = self.versions[ordinal]
            first,last = (offset,offset+1) if ascending==(item>0) else (offset+1,offset)
            if result and result[-1][0]==version and result[-1][2]==first and (
                    result[-1][1]<first)==(first<last):
                result[-1][2]=last
            else:
                result.append([version,first,last])
        if begin is not None:
            add_new(begin,len(points)-1)
        return result

    def convert(self,content,geometry,evidence):
        if geometry.geom_type not in ('Polygon','MultiPolygon') or geometry.is_empty:
            raise ValueError('Expected territory polygons')
        db = self.graph.db
        parts = [[self._ring(list(ring.coords),evidence) for ring in sh.get_rings(poly)]
                 for poly in sh.get_parts(geometry)]
        db.execute('INSERT INTO boundary_shape VALUES (?,?,?)',
                   (content,geometry.geom_type=='MultiPolygon',zlib.compress(json.dumps(parts).encode())))
        db.executemany('INSERT OR IGNORE INTO boundary_use VALUES (?,?,?,?)',
                       ((v,content,i,j) for part in parts for ring in part for v,i,j in ring))
        if digest_geometry(self.graph.compose(content)) != digest_geometry(geometry):
            raise ValueError('Round-trip changed coordinates: '+content)
