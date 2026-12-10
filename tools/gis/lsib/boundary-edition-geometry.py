"""Geometry operations for the staged LSIB display edition."""

from collections import defaultdict
from functools import lru_cache

from pyproj import Geod
from shapely.geometry import LineString, Point, box, mapping, shape
from shapely.geometry.polygon import orient
from shapely.ops import nearest_points, polygonize, snap, unary_union
from shapely.strtree import STRtree

ROLES = {
    'mouth': {'LineString'}, 'bridge': {'LineString', 'MultiLineString'},
    'reclamation': {'Polygon', 'MultiPolygon'}, 'structure': {'Polygon', 'MultiPolygon'},
    'lake': {'Polygon', 'MultiPolygon'}, 'open-water': {'Polygon', 'MultiPolygon'},
}
BANK_TOLERANCE_M = 500
GEOD = Geod(ellps='WGS84')


def parts(geometry):
    return list(geometry.geoms) if geometry.geom_type == 'MultiPolygon' else [geometry]


def geojson(geometry):
    def coordinates(part):
        oriented = orient(part, sign=1)
        return [[list(point) for point in ring.coords] for ring in (oriented.exterior,*oriented.interiors)]

    if geometry.geom_type == 'MultiPolygon':
        return dict(type='MultiPolygon',coordinates=[coordinates(part) for part in geometry.geoms])
    return dict(type='Polygon',coordinates=coordinates(geometry))


def distance(a, b):
    return GEOD.inv(*a, *b)[2]


def projection(polygon):
    center = max(parts(polygon), key=lambda part: part.area).representative_point()
    return f'+proj=aeqd +lat_0={center.y} +lon_0={center.x} +datum=WGS84 +units=m +type=crs'


def ring_edges(coordinates):
    return zip(map(tuple, coordinates), map(tuple, coordinates[1:]))


def edges(spline, geometry):
    return {spline.edge_key(a, b) for _, ring in spline.rings(geometry) for a, b in ring_edges(ring)}


def ne_key(a, b):
    return tuple(sorted(tuple(round(value, 6) for value in point[:2]) for point in (a, b)))


def seam(a, b):
    return abs(a[0] - b[0]) > 180 or (abs(a[0]) == 180 and a[0] == b[0])


class NaturalEarth:
    def __init__(self, collection, spline):
        geometries = [shape(feature['geometry']) for feature in collection['features']]
        self.parts = [part for polygon in geometries for part in parts(polygon)]
        self.index = STRtree(self.parts)
        self.spline = spline

    @lru_cache(maxsize=128)
    def part_keys(self, index):
        return {ne_key(a, b) for _, ring in self.spline.rings(mapping(self.parts[index]))
                for a, b in ring_edges(ring)}

    def keys(self, geometry):
        indices = {int(i) for part in parts(shape(geometry)) for i in self.index.query(part.envelope)}
        return set().union(*(self.part_keys(i) for i in indices))

    def reference_lines(self, geometry):
        for part in parts(geometry):
            bounds = box(*part.bounds).buffer(.05)
            for index in sorted(self.index.query(bounds)):
                yield from self.spline.line_parts(self.parts[index].boundary.intersection(bounds))

    def measure(self, geometry, ownership, owner):
        eligible, protected = set(), set()
        counts = dict(edges=0, landEdges=0, coastEdges=0, inlandWaterEdges=0,
                      landMetres=0, coastMetres=0, inlandWaterMetres=0)
        reference = self.keys(geometry)
        for (_, hole), ring in self.spline.rings(geometry):
            for a, b in ring_edges(ring):
                edge = self.spline.edge_key(a, b)
                if seam(a,b):
                    protected.add(edge)
                if ne_key(a,b) not in reference:
                    continue
                kind = 'inlandWater' if hole else ('land' if ownership[edge] - {owner} else 'coast')
                counts['edges'] += 1
                counts[kind + 'Edges'] += 1
                counts[kind + 'Metres'] += distance(a, b)
                eligible.add(edge)
        return {k: round(v, 3) for k,v in counts.items()}, eligible, protected


def close_mouth(land, guide):
    source = list(guide.coords)
    if not guide.is_simple or any(seam(a,b) for a,b in ring_edges(source)):
        raise ValueError('mouth reference crosses an unresolved seam or itself')
    shoreline = unary_union([part.exterior for part in parts(land)])
    banks = [nearest_points(Point(end), shoreline)[1].coords[0] for end in (source[0], source[-1])]
    moves = [distance(a,b) for a,b in zip((source[0],source[-1]),banks)]
    if banks[0] == banks[1] or max(moves) > BANK_TOLERANCE_M:
        raise ValueError('the two bank junctions cannot be located within 500 m')
    closure = LineString([banks[0], *source[1:-1], banks[1]])
    if land.covers(closure):
        return land, closure, moves
    if not closure.is_simple or closure.length == 0:
        raise ValueError('invalid closure after bank matching')
    # The official cap must enclose exactly one finite sea-facing indentation.
    noded_shore = snap(shoreline, closure, 1e-9)
    faces = polygonize(unary_union([noded_shore, closure]))
    missing = [face for face in faces if face.area > 1e-14
               and not land.covers(face.representative_point())
               and face.boundary.intersection(closure).length >= closure.length * .999999]
    if len(missing) != 1:
        raise ValueError('the bank junctions do not enclose a single indentation')
    fill = missing[0]
    # A line across an ocean or the space between peninsulas is not a river-mouth cap.
    if not closure.envelope.buffer(closure.length * 12).covers(fill):
        raise ValueError('the enclosed face extends beyond the local mouth')
    return land.union(fill), closure, moves


def augment(document, targets, features, spline):
    original = {owner: shape(row['geometry']) for owner,row in document.items()}
    work = original.copy()
    operations = []
    protected = set()
    mouths = defaultdict(dict)
    water_guards = defaultdict(list)
    for feature in features:
        if feature['role'] != 'mouth' or feature.get('reason') or len(feature['owners']) != 1:
            continue
        owner = feature['owners'][0]
        if owner in targets:
            try:
                candidate, closure, distances = close_mouth(original[owner], feature['geometry'])
                mouths[owner][feature['feature']] = (candidate.difference(original[owner]), closure, distances)
            except ValueError as error:
                mouths[owner][feature['feature']] = str(error)
    conflicts = set()
    for values in mouths.values():
        openings = [(key, value[0]) for key,value in values.items() if not isinstance(value,str) and not value[0].is_empty]
        search = STRtree([geom for _,geom in openings])
        for i, (left, fill) in enumerate(openings):
            for j in search.query(fill):
                if j > i and fill.intersection(openings[j][1]).area > 1e-14:
                    conflicts.update((left, openings[j][0]))

    for feature in features:
        row = {k:v for k,v in feature.items() if k != 'geometry'}
        role, owners, source = row['role'], row['owners'], feature['geometry']
        if not set(owners).intersection(targets):
            continue
        row['status'] = 'held'
        operations.append(row)
        if row.get('reason'):
            continue
        if len(owners) != 1:
            row['reason'] = 'supplemental footprint requires a verified territorial division'
            continue
        owner = owners[0]
        before = work[owner]
        after = before
        water_guard = None
        try:
            if not before.envelope.buffer(.1).intersects(source):
                raise ValueError('feature is not near its registered owner')
            if role == 'mouth':
                found = mouths[owner][row['feature']]
                if isinstance(found,str):
                    raise ValueError(found)
                if row['feature'] in conflicts:
                    raise ValueError('competing mouth references enclose overlapping water')
                fill, closure, distances = found
                after = before.union(fill)
                row['junctions'] = list(closure.coords)
                row['bankOffsetsMetres'] = [round(value, 3) for value in distances]
            elif role in ('reclamation','structure'):
                if not before.intersects(source):
                    raise ValueError('source footprint is detached from the verified shoreline')
                after = before.union(source)
            elif role == 'lake':
                if not before.covers(source) and not before.disjoint(source):
                    raise ValueError('lake intersects the shoreline and needs a verified connection')
                after = before.difference(source)
                water_guard = source
            elif role == 'open-water':
                # Preserve the official channel through newly added land.
                water_guard = source.difference(original[owner])
                after = before.difference(water_guard)
            if after.geom_type not in ('Polygon','MultiPolygon') or after.is_empty or not after.is_valid:
                raise ValueError('augmentation does not produce a valid land polygon')
            if any(after.intersection(other).difference(before).area > 1e-12
                   for key,other in work.items() if key != owner and other.envelope.intersects(after.envelope)):
                raise ValueError('augmentation overlaps another territory')
            for peer, other in original.items():
                if peer != owner and original[owner].envelope.intersects(other.envelope):
                    common = original[owner].boundary.intersection(other.boundary)
                    if common.length > 0 and common.difference(after.boundary).length > 1e-10:
                        raise ValueError('augmentation changes a shared land boundary')
            if water_guard is not None:
                water_guards[owner].append(water_guard)
            if not after.equals(before):
                work[owner] = after
                protected.update(edges(spline,geojson(after)) - edges(spline,geojson(before)))
                row['status'] = 'candidate'
            else:
                row['status'] = 'retained'
                if role == 'bridge':
                    row['reason'] = 'bridge is a reference only and does not create land'
        except ValueError as error:
            row['reason'] = str(error)
    return ({owner: document[owner] if geom is original[owner] else
             dict(document[owner], geometry=geojson(geom)) for owner,geom in work.items()},
            operations, protected, water_guards)
