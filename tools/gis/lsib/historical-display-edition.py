"""Generalize the dated master geometry while preserving its shared topology."""

from itertools import groupby

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString, Polygon, shape


def historical_shape_ok(previous, current, geometry):
    if current.is_empty or not current.is_valid or current.geom_type != previous.geom_type:
        return False
    past, candidate = geometry.parts(previous), geometry.parts(current)
    if len(past) != len(candidate):
        return False
    for old, new in zip(past,candidate):
        if not new.covers(old.representative_point()) or len(old.interiors) != len(new.interiors):
            return False
        if any(new.covers(Polygon(hole).representative_point()) for hole in old.interiors):
            return False
        if old.symmetric_difference(new).area > .10 * old.union(new).area:
            return False
    return True


def neighbors_ok(original, work, changes):
    for owner, candidate in changes.items():
        previous = original[owner]
        for other, previous_peer in original.items():
            if owner == other or not previous.envelope.union(candidate.envelope).intersects(previous_peer.envelope):
                continue
            peer = changes.get(other, work[other])
            previous_overlap = previous.intersection(previous_peer).area
            if candidate.intersection(peer).area > previous_overlap + 1e-12:
                return False
            shared = previous.boundary.intersection(previous_peer.boundary)
            if shared.length > 1e-10:
                if (other not in changes and shared.difference(candidate.boundary).length > 1e-10):
                    return False
                if other in changes and candidate.boundary.intersection(peer.boundary).length < .85 * shared.length:
                    return False
            elif previous.distance(previous_peer) > 1e-10 and candidate.intersects(peer):
                return False
    return True


def reaches(ring, owner, recipients, ownership, pins, spline, geometry, eligible=None):
    coords = list(map(tuple,ring))
    if any(geometry.seam(a,b) and abs(a[0]-b[0]) > 180 for a,b in geometry.ring_edges(coords)):
        return
    labels = []
    elapsed = 0
    for a,b in geometry.ring_edges(coords):
        key = spline.edge_key(a,b)
        others = ownership[key] - {owner}
        if ((eligible is not None and key not in eligible) or geometry.seam(a,b)
                or len(others) > 1 or not others.issubset(recipients)):
            peer = 'LOCKED'
        else:
            peer = next(iter(others), None)
        if a in pins or elapsed >= 250000:
            # A new label cuts between consecutive reaches of the same ownership.
            elapsed = 0
            split = len(labels)
        elif labels:
            split = labels[-1][1]
        else:
            split = 0
        labels.append((peer,split))
        elapsed += geometry.distance(a,b)
    index = 0
    for (peer,_), group in groupby(labels):
        start = index
        index += sum(1 for _ in group)
        if peer != 'LOCKED' and index - start > 1:
            yield peer,coords[start:index+1]


def fit_reach(before, shared, transform, inverse, spline, helper):
    raw = spline.project_boundary(LineString(before),transform)
    reference = helper.IndexedBoundary(raw)
    fixed = tuple(raw.coords[0]),tuple(raw.coords[-1])
    for strength in reversed(spline.STRENGTHS):
        try:
            fit = spline.fit_land_arc if shared else spline.fit_arc
            projected = fit(list(raw.coords),*fixed,strength)
        except ValueError:
            continue
        if len(projected) >= len(before):
            continue
        xx,yy = inverse.transform(*np.asarray(projected).T)
        after = [(round(x,10),round(y,10)) for x,y in zip(xx,yy)]
        after[0],after[-1] = before[0],before[-1]
        if not LineString(after).is_simple:
            continue
        measured = spline.project_boundary(LineString(after),transform)
        metrics = spline.reach_metrics(helper,list(measured.coords),reference)
        if spline.acceptable(metrics):
            yield after,metrics


def generalize(document, targets, anchors, spline, helper, geometry, *, eligible=None, water=None):
    ownership = spline.edges(document)
    original = {key:shape(row['geometry']) for key,row in document.items()}
    staged = {key:row['geometry'] for key,row in document.items()}
    geoms = original.copy()
    operations, handled = [],set()
    role = 'historical-detail' if eligible is None else 'augmented-detail'
    historical = {key for key,row in document.items() if row['row']['validTo'] is not None}
    if eligible is not None:
        # Artificial coastal shapes were admitted for one owner; shared edges
        # use the official land-boundary fit later in the pipeline.
        historical.clear()
    peer_shapes = {owner:[other for peer,other in original.items()
                          if peer != owner and original[owner].envelope.intersects(other.envelope)]
                   for owner in targets}
    pinset = {key:{tuple(point) for point in anchors.get(key,[])} for key in document}
    for owner in targets:
        # Shared junctions must agree on either side of the arc.
        peers = {peer for edge,keys in ownership.items() if owner in keys for peer in keys}
        pins = set().union(*(pinset[peer] for peer in peers))
        for (part,hole), ring in spline.rings(document[owner]['geometry']):
            face = geometry.parts(original[owner])[part]
            proj = geometry.projection(face)
            transform = Transformer.from_crs(4326,proj,always_xy=True)
            inverse = Transformer.from_crs(proj,4326,always_xy=True)
            for peer,before in reaches(ring,owner,historical,ownership,pins,spline,geometry,eligible):
                edges = {spline.edge_key(a,b) for a,b in geometry.ring_edges(before)}
                if handled & edges:
                    continue
                recipients = [owner,peer] if peer else [owner]
                before_line = LineString(before)
                # Differently segmented coincident boundaries require an explicit shared cut.
                if not peer and any(before_line.intersection(other.boundary).length > 1e-10
                                    for other in peer_shapes[owner]):
                    continue
                for after,metrics in fit_reach(before,bool(peer) or eligible is not None,transform,inverse,spline,helper):
                    if eligible is not None and any(r['p95'] > 500 for r in metrics):
                        continue
                    try:
                        replacements = spline.replace_geometry(staged,recipients,before,after)
                    except ValueError:
                        continue
                    shapes = {key:shape(value) for key,value in replacements.items()}
                    if (not all(historical_shape_ok(original[key],value,geometry) for key,value in shapes.items())
                            or (water and any(value.intersection(guard).area > 1e-12 for key,value in shapes.items()
                                              for guard in water.get(key,())))
                            or not neighbors_ok(original,geoms,shapes)):
                        continue
                    staged.update(replacements)
                    geoms.update(shapes)
                    handled.update(edges)
                    operations.append(dict(role=role,status='candidate',owners=recipients,
                                           ring=(part,hole),before=before,after=after,metricsAfter=metrics))
                    break
    modified = {key for key in staged if staged[key] is not document[key]['geometry']}
    if eligible is None:
        for owner in targets:
            if owner not in modified:
                operations.append(dict(role=role,status='retained',owners=[owner],
                                       reason='no lower-detail fit passed the geometry and topology checks'))
    return {key:dict(record,geometry=staged[key]) if key in modified else record
            for key,record in document.items()}, operations


def propagate(document, targets, pairs, fingerprint, geometry, matching_modern):
    work = document.copy()
    original = {key:shape(row['geometry']) for key,row in document.items()}
    trial, operations = {},{}
    for owner in sorted(document):
        record = document[owner]
        modern = record['row']['validTo'] is None
        matches = pairs.get(fingerprint(record['geometry']),())
        match = next((row for row in matches if not modern
                      or (owner in matching_modern and row['id'] == owner)),None)
        op = dict(role='modern-replacement',owners=[owner],status='held')
        if match:
            candidate = shape(match['geometry'])
            # Date-line clipping and polygon validity must match the accepted modern output.
            old_seam = seam_edges(record['geometry'],geometry)
            new_seam = seam_edges(match['geometry'],geometry)
            if candidate.is_valid and old_seam == new_seam:
                trial[owner] = candidate
                op.update(status='candidate',modernOwner=match['id'],modernBefore=match['before'])
            else:
                op['reason'] = 'the modern candidate changes a protected date-line seam or is invalid'
        else:
            op['reason'] = 'no unique exact coordinate match with a modern preimage'
        operations[owner] = op
    relevant = set(targets)
    for key in set(targets) & trial.keys():
        relevant.update(peer for peer in trial if peer != key and
                        original[key].boundary.intersection(original[peer].boundary).length > 1e-10)
    trial = {key:value for key,value in trial.items() if key in relevant}
    # Check tentative reciprocal substitutions together. A failed pair is held
    # on both sides so no single-side gap survives the iteration.
    while failed := {key for key in trial if not neighbors_ok(
            original,original,{member:trial[member] for member in trial if member == key or
                               original[key].boundary.intersection(original[member].boundary).length > 1e-10})}:
        for key in failed:
            del trial[key]
            operations[key].update(status='held',reason='replacement changes topology against the dated neighbors')
    for owner, candidate in trial.items():
        work[owner] = dict(work[owner],geometry=geometry.geojson(candidate))
    return work,[op for key,op in operations.items() if key in targets or key in trial]


def seam_edges(data, geometry):
    return {tuple(sorted((a,b))) for part in geometry.parts(shape(data))
            for ring in (part.exterior,*part.interiors)
            for a,b in geometry.ring_edges(list(ring.coords)) if geometry.seam(a,b)}
