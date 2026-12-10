"""Stage an LSIB-derived Viewer edition for explicit object and date scopes."""

import argparse
from collections import defaultdict
from contextlib import ExitStack, closing
from datetime import date, timedelta
from functools import cached_property, lru_cache
import gzip
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import urlparse

import shapely as sh
from shapely.geometry import shape
from shapely.strtree import STRtree

from importlib.util import module_from_spec, spec_from_file_location


def load_spline():
    spec = spec_from_file_location('display-boundary-spline', Path(__file__).with_name('display-boundary-spline.py'))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SPLINE = load_spline()
GEOMETRY = SPLINE.load_tool('boundary-edition-geometry')
HISTORY = SPLINE.load_tool('historical-display-edition')
GPKG = SPLINE.load_tool('ne-regional-reference')
ALIGNMENT = SPLINE.load_tool('lsib-ne-alignment')
MIN_DAY, MAX_DAY = -10**12, 10**12
ROLE_ORDER = ('mouth','reclamation','structure','lake','open-water','bridge')
OUTPUTS = ('review.gpkg','viewer-candidate.json','receipt.json')


def canonical(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')) + '\n').encode()


def digest(value):
    return sha256(canonical(value)).hexdigest()


def fingerprint(geometry):
    return digest(sh.geometry.mapping(sh.normalize(shape(geometry))))


def file_hash(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def day(value, last=False):
    if value is None:
        return MAX_DAY if last else MIN_DAY
    match = re.fullmatch(r'([+-]?\d{4,6})(?:-(\d{2})(?:-(\d{2}))?)?', value)
    if not match:
        raise ValueError(f'Invalid date {value!r}')
    text_year, month, d = match.groups()
    year = int(text_year)
    if year == 0 or (len(text_year) > 4 and text_year[0] not in '+-'):
        raise ValueError(f'Invalid calendar year {text_year!r}')
    cycle, safe_year = divmod(abs(year) - 1, 400)
    dt = date(safe_year + 1, int(month or (12 if last else 1)), int(d or 1))
    if last and not d:
        dt = (date(dt.year, dt.month + 1, 1) if dt.month < 12 else date(dt.year + 1, 1, 1)) - timedelta(days=1)
    if year < 0:
        return 1 - cycle * 146097 - date(dt.year,12,31).toordinal() + (dt - date(dt.year,1,1)).days
    return dt.toordinal() + cycle * 146097


def date_text(value):
    if value in (MIN_DAY, MAX_DAY):
        return None
    cycle, remainder = divmod(value-1 if value > 0 else -value, 146097)
    dt = date.fromordinal(remainder + 1)
    year = dt.year + cycle * 400
    if value <= 0:
        dt = date(dt.year,12,31) - (dt - date(dt.year,1,1))
    sign = '-' if value <= 0 else '+' if year > 9999 else ''
    return f'{sign}{year:04d}-{dt.month:02d}-{dt.day:02d}'


def period(row):
    start, end = day(row['validFrom']), day(row['validTo'], last=True)
    if start > end:
        raise ValueError('Invalid date interval')
    return start,end


def intersects(a, b):
    return max(a[0], b[0]) <= min(a[1], b[1])


def contains(a, b):
    return a[0] <= b[0] <= b[1] <= a[1]


def checked_path(root, spec):
    path = (root / spec['file']).resolve()
    if file_hash(path) != spec['sha256']:
        raise ValueError(f'Hash mismatch: {path}')
    return path


def source_path(root, spec):
    for field in ('edition','url','license'):
        if not isinstance(spec.get(field),str) or not spec[field].strip():
            raise ValueError(f'Source requires {field}')
    if spec.get('origin') != 'official' or urlparse(spec['url']).scheme != 'https':
        raise ValueError('An official source with an HTTPS provenance link is required')
    if re.search(r'openstreetmap|(?:^|\W)osm(?:$|\W)|overpass|odbl', canonical(spec).decode(), re.I):
        raise ValueError('OSM/ODbL inputs are excluded')
    return checked_path(root, spec)


def polygon(data, expected):
    value = shape(data)
    if (value.geom_type not in expected or value.is_empty or not value.is_valid or value.has_z
            or not all(-limit <= value.bounds[index] <= limit for index,limit in enumerate((180,90,180,90)))):
        raise ValueError(f'Invalid EPSG:4326 {value.geom_type} geometry')
    return value


def id_ref(ref):
    if not isinstance(ref['id'], str) or not ref['id'] or type(ref['version']) is not int or ref['version'] < 1:
        raise ValueError('Invalid geometry reference')
    return ref['id'], ref['version']


def source_independent_evidence(feature):
    if len({urlparse(url).hostname for url in feature.get('evidence',[])
            if urlparse(url).scheme == 'https' and urlparse(url).hostname}) < 2:
        return False
    return True


class Edition:
    def __init__(self, manifest):
        self.manifest = manifest.resolve()
        self.config = read_json(self.manifest)
        c, root = self.config, self.manifest.parent
        if c['schemaVersion'] != 1 or not re.fullmatch(r'[0-9a-f]{40}', c['revision']):
            raise ValueError('The manifest requires schemaVersion 1 and a full data revision')
        self.mode = c.get('mode','lsib')
        if self.mode not in ('lsib','historical-detail','inherit-modern'):
            raise ValueError('Unsupported boundary edition mode')
        self.coast_screen = None
        if 'coastScreen' in c:
            if self.mode != 'lsib':
                raise ValueError('coastScreen only applies in lsib mode')
            self.coast_screen = SPLINE.SCREEN.normalize_screen_profile(c['coastScreen'])
        self.viewer_path = checked_path(root,c['viewer'])
        self.source_files = [self.manifest,self.viewer_path]
        ne = checked_path(root,c['naturalEarth'])
        self.source_files.append(ne)
        self.ne = GEOMETRY.NaturalEarth(read_json(ne),SPLINE)
        if self.mode == 'lsib':
            self.lsib = source_path(root,c['lsib'])
            self.source_files.append(self.lsib)
            if c['lsib']['edition'] != '11.4':
                raise ValueError('LSIB and World Polygons shoreline must be from edition 11.4')
        elif any(c.get(key) for key in ('lsib','sources','historicalReferences')):
            raise ValueError('LSIB and supplemental sources only apply in lsib mode')
        self.historical = []
        for spec in c.get('historicalReferences',[]):
            span = period(spec)
            if None in (spec['validFrom'],spec['validTo']) or not source_independent_evidence(spec):
                raise ValueError('Historical reference requires a finite period and two independent source links')
            path = source_path(root,spec)
            self.source_files.append(path)
            owners = set(spec['owners'])
            if not owners or any(owners & previous and intersects(span, prior) for prior,previous,_,_ in self.historical):
                raise ValueError('Overlapping or missing historical reference scopes')
            self.historical.append((span,owners,path,spec))
        self.features = self.read_features(root,c.get('sources',[]))
        self.rows = self.read_viewer()
        self.scope = self.select_scope(c['scope'])
        self.revision = c['revision']
        self.replacement = self.read_replacement(root,c['replacement']) if self.mode == 'inherit-modern' else {}
        self.tool_hash = digest({name:file_hash(Path(__file__).with_name(name)) for name in (
            'boundary-edition.py','boundary-edition-geometry.py','display-boundary-spline.py',
            'historical-display-edition.py','ne-regional-reference.py','lsib-ne-alignment.py',
            'display_coast_screen.py')})

    def read_replacement(self, root, spec):
        path = checked_path(root,spec)
        self.source_files.append(path)
        receipt = read_json(path)
        if (receipt['schemaVersion'] != 1 or receipt['revision'] != self.revision or receipt['mode'] != 'lsib'
                or self.config['viewer']['sha256'] != receipt['sources']['viewer']['sha256']):
            raise ValueError('Replacement must be an LSIB receipt for the same pinned Viewer edition')
        by_geometry = defaultdict(list)
        for row in receipt['changes']:
            if row['validTo'] is not None or row['id'] not in self.rows:
                continue
            historical_start = period(row['preimage'])[0]
            original, _ = self.document_row(row['id'],historical_start)
            before = fingerprint(original['geometry'])
            if (period(original['row'])[1] != MAX_DAY or row['before'] != original['ref']
                    or row['beforeGeometrySha256'] != before
                    or row['beforeSha256'] != digest(original['geometry'])
                    or not contains(period(original['row']), period(row))):
                raise ValueError(f"Modern replacement preimage differs: {row['id']}")
            polygon(row['geometry'],('Polygon','MultiPolygon'))
            by_geometry[before].append(row)
        by_geometry = {key:rows for key,rows in by_geometry.items()
                       if len({fingerprint(row['geometry']) for row in rows}) == 1}
        if not by_geometry:
            raise ValueError('No unambiguous modern replacements in the receipt')
        return by_geometry

    def read_features(self, root, sources):
        seen_sources, seen_features = set(),set()
        output = []
        for spec in sources:
            role, ident = spec['role'],spec['id']
            if role not in GEOMETRY.ROLES or not ident or ident in seen_sources:
                raise ValueError(f'Invalid or duplicate supplement source {ident!r}')
            seen_sources.add(ident)
            path = source_path(root,spec)
            self.source_files.append(path)
            collection = read_json(path)
            if collection['type'] != 'FeatureCollection':
                raise ValueError(f'Expected an EPSG:4326 GeoJSON feature collection: {path}')
            if 'crs' in collection:
                raise ValueError('Supplementary GeoJSON must use RFC 7946 coordinates')
            for item in collection['features']:
                key, prop = item['id'],item['properties']
                if item['type'] != 'Feature' or not isinstance(key,str) or not key or key in seen_features:
                    raise ValueError(f'Invalid or duplicate feature ID {key!r}')
                seen_features.add(key)
                owners = prop['owners']
                if not isinstance(owners,list) or not owners or any(not isinstance(o,str) or not o for o in owners):
                    raise ValueError(f'Invalid owners for feature {key!r}')
                row = dict(feature=key,source=ident,role=role,owners=sorted(set(owners)),
                           validFrom=prop.get('validFrom'),validTo=prop.get('validTo'),
                           evidence=prop.get('evidence',[]),
                           geometry=polygon(item['geometry'],GEOMETRY.ROLES[role]))
                period(row)
                if not row['validFrom']:
                    row['reason'] = 'effective start is missing'
                elif role in ('reclamation','structure') and not re.fullmatch(r'[+-]?\d{4,}-\d{2}-\d{2}',row['validFrom']):
                    row['reason'] = 'effective start requires a documented day'
                elif prop.get('ambiguous'):
                    row['reason'] = 'the source marks this feature as ambiguous'
                output.append(row)
        return sorted(output,key=lambda row:(ROLE_ORDER.index(row['role']),row['feature']))

    def read_viewer(self):
        doc = read_json(self.viewer_path)
        if doc.get('schema') == 'pandolab-builtin-world':
            if doc['schemaVersion'] != 2 or doc['readIndex']['schemaVersion'] != 1:
                raise ValueError('Unsupported Viewer index')
            data = doc['readIndex']['records']['geometryBindings']
            self.assets = {id_ref(asset):asset for asset in doc['geometryAssets']}
            rows = [dict(id=r['objectRef']['id'], validFrom=r['validFrom'], validTo=r['validTo'],
                         geometryRef=r['geometryRef'],bindingId=r['id']) for r in data
                    if self.assets[id_ref(r['geometryRef'])]['type'] in ('Polygon','MultiPolygon')]
        else:
            if doc['revision'] != self.config['revision']:
                raise ValueError('Viewer snapshot does not match the data revision')
            rows = doc['objects']
        by_owner = defaultdict(list)
        for row in rows:
            id_ref(row['geometryRef'])
            by_owner[row['id']].append(row)
        for ident, group in by_owner.items():
            group.sort(key=period)
            if any(intersects(period(a),period(b)) for a,b in zip(group,group[1:])):
                raise ValueError(f'Overlapping Viewer geometry bindings for {ident!r}')
        return by_owner

    @lru_cache(maxsize=512)
    def asset(self, ident, version):
        spec = self.assets[ident, version]
        root = self.viewer_path.parent
        path = (root / spec['file']).resolve()
        if not path.is_relative_to(root):
            raise ValueError('Geometry asset leaves the pinned Viewer edition')
        stored = path.read_bytes()
        if len(stored) != spec['compressedBytes'] or sha256(stored).hexdigest() != spec['sha256']:
            raise ValueError(f'Viewer asset bytes differ: {ident}')
        content = gzip.decompress(stored)
        if len(content) != spec['decodedBytes'] or sha256(content).hexdigest() != spec['contentSha256']:
            raise ValueError(f'Viewer decoded asset bytes differ: {ident}')
        return json.loads(content)

    @lru_cache(maxsize=512)
    def document_row(self, owner, start):
        row = next(row for row in self.rows[owner] if period(row)[0] == start)
        data = row['geometry'] if 'geometry' in row else self.asset(*id_ref(row['geometryRef']))
        value = polygon(data, ('Polygon','MultiPolygon'))
        return dict(geometry=data,ref=row['geometryRef'],row=row), value

    def select_scope(self, entries):
        if not entries:
            raise ValueError('An explicit object and date scope is required')
        scope = defaultdict(list)
        for entry in entries:
            owner, span = entry['id'],period(entry)
            if owner not in self.rows or not any(intersects(span,period(row)) for row in self.rows[owner]):
                raise ValueError(f'Scope does not intersect a Viewer binding: {owner}')
            if self.mode == 'historical-detail' and not any(
                    row['validTo'] is not None and intersects(span,period(row)) for row in self.rows[owner]):
                raise ValueError(f'Scope requires a bounded historical binding: {owner}')
            if any(intersects(span,previous) for previous in scope[owner]):
                raise ValueError(f'Duplicate or overlapping scope: {owner}')
            scope[owner].append(span)
        return scope

    @cached_property
    def jobs(self):
        return list(self.dated_windows())

    def dated_windows(self):
        spans = [span for periods in self.scope.values() for span in periods]
        candidates = [(owner,period(row),row) for owner,rows in self.rows.items() for row in rows
                      if any(intersects(period(row),span) for span in spans)]
        geometries = [self.document_row(owner,span[0])[1] for owner,span,_ in candidates]
        index = STRtree(geometries)
        # Only dated neighbors of the requested geometries may participate in an edit.
        contexts = {}
        for i,(owner,span,_) in enumerate(candidates):
            if owner not in self.scope or not any(intersects(span,r) for r in self.scope[owner]):
                continue
            if self.mode == 'historical-detail' and span[1] == MAX_DAY:
                continue
            selected = {int(j) for part in GEOMETRY.parts(geometries[i])
                        for j in index.query(part.envelope.buffer(.02))}
            contexts[i] = {j for j in selected if intersects(candidates[j][1],span)}
        features_by_owner = defaultdict(list)
        for feature in self.features:
            for owner in feature['owners']:
                features_by_owner[owner].append(feature)
        cuts = set()
        for i,neighbors in contexts.items():
            owner, source_span, _ = candidates[i]
            for selection in self.scope[owner]:
                first,last = max(source_span[0],selection[0]),min(source_span[1],selection[1])
                if first > last:
                    continue
                cuts.update((first,last+1))
                bounds = [candidates[j][1] for j in neighbors]
                bounds.extend(period(f) for f in features_by_owner[owner] if not f.get('reason'))
                bounds.extend(span for span,owners,_,_ in self.historical if owner in owners)
                if self.mode == 'inherit-modern':
                    bounds.extend(period(row) for matches in self.replacement.values()
                                  for row in matches if row['id'] == owner)
                cuts.update(value for a,b in bounds for value in (a,b+1) if first < value <= last)
        ordered = sorted(cuts)
        for first,stop in zip(ordered,ordered[1:]):
            span = (first,stop-1)
            active = [i for i in contexts if contains(candidates[i][1],span)
                      and any(contains(r,span) for r in self.scope[candidates[i][0]])]
            if not active:
                continue
            selected = sorted({j for i in active for j in contexts[i] if contains(candidates[j][1],span)})
            document = {owner:self.document_row(owner,source_span[0])[0]
                        for owner,source_span,_ in (candidates[j] for j in selected)}
            targets = sorted(candidates[i][0] for i in active)
            features = []
            for feature in self.features:
                if not set(targets).intersection(feature['owners']) or not intersects(period(feature),span):
                    continue
                if (span[1] != MAX_DAY and not feature.get('reason') and
                        not source_independent_evidence(feature)):
                    feature = dict(feature,reason='historical application needs two independent dated references')
                features.append(feature)
            yield span, document, targets, features

    def source_for(self, owner, span, record):
        for interval,owners,path,spec in self.historical:
            if owner in owners and contains(interval,span):
                return path,spec
        if period(record['row'])[1] == MAX_DAY and span[1] == MAX_DAY:
            return self.lsib,self.config['lsib']
        return None,None

    def inventory(self):
        windows = []
        for span,document,targets,features in self.jobs:
            ownership = SPLINE.edges(document)
            rows = []
            for owner in targets:
                record = document[owner]
                counts, _, _ = self.ne.measure(record['geometry'],ownership,owner)
                rows.append(dict(id=owner,geometryRef=record['ref'],ne=counts))
            windows.append(dict(validFrom=date_text(span[0]),validTo=date_text(span[1]),objects=rows,
                                neighbors=sorted(set(document)-set(targets)),
                                supplements=[f['feature'] for f in features]))
        if not windows:
            raise ValueError('Scope did not produce any dated Viewer objects')
        return dict(schemaVersion=1,mode=self.mode,revision=self.revision,manifestSha256=digest(self.config),
                    toolSha256=self.tool_hash,windows=windows)

    def build(self, inventory):
        receipt = dict(schemaVersion=1,mode=self.mode,revision=self.revision,inventorySha256=digest(inventory),
                       toolSha256=self.tool_hash,sources=self.config,changes=[],operations=[])
        layers = []
        with ExitStack() as stack:
            databases = {}
            for span,original,targets,features in self.jobs:
                dates = dict(validFrom=date_text(span[0]),validTo=date_text(span[1]))
                if self.mode == 'historical-detail':
                    work,operations = HISTORY.generalize(original,targets,self.config.get('anchors',{}),
                                                         SPLINE,ALIGNMENT,GEOMETRY)
                    self.record_window(original,original,work,targets,features,operations,dates,receipt,layers)
                    continue
                if self.mode == 'inherit-modern':
                    matching_modern = {row['id'] for matches in self.replacement.values() for row in matches
                                       if contains(period(row),span)}
                    work,operations = HISTORY.propagate(original,targets,self.replacement,
                                                       fingerprint,GEOMETRY,matching_modern)
                    self.record_window(original,original,work,targets,features,operations,dates,receipt,layers)
                    continue
                baseline, supplement, protected, water = GEOMETRY.augment(original, targets, features,SPLINE)
                work, locked = baseline.copy(),set()
                operations = list(supplement)
                augmented = [owner for owner in targets if baseline[owner] is not original[owner]]
                if augmented:
                    pins = defaultdict(list)
                    for operation in supplement:
                        if operation.get('junctions'):
                            pins[operation['owners'][0]].extend((operation['junctions'][0],operation['junctions'][-1]))
                    display_edges = protected.copy()
                    for owner in augmented:
                        guards = water.get(owner,())
                        for a,b in GEOMETRY.edges(SPLINE,baseline[owner]['geometry']) & display_edges:
                            line = sh.LineString([a,b])
                            if any(line.intersection(guard.boundary).length > 1e-10 for guard in guards):
                                display_edges.discard((a,b))
                    work, display = HISTORY.generalize(baseline,augmented,pins,SPLINE,ALIGNMENT,GEOMETRY,
                                                       eligible=display_edges,water=water)
                    for operation in display:
                        protected.update(SPLINE.edge_key(a,b) for a,b in GEOMETRY.ring_edges(operation['after']))
                    operations.extend(display)
                for owner in targets:
                    self.fit_target(owner,span,work,original,protected,locked,databases,stack,operations,water)
                self.record_window(original,baseline,work,targets,features,operations,dates,receipt,layers)
        return receipt,layers

    def fit_target(self, owner, span, work, original, protected, locked, databases, stack, operations, water):
        record = work[owner]
        ownership = SPLINE.edges(work)
        counts, eligible, seam = self.ne.measure(record['geometry'],ownership,owner)
        if not counts['edges']:
            return
        path, spec = self.source_for(owner,span,original[owner])
        if not path:
            operations.append(dict(status='held',owners=[owner],role='lsib',reason='no dated boundary reference',ne=counts))
            return
        eligible -= protected | seam
        # A contemporary country pair may not be transferred into a historical binding.
        allowed = {peer for peer in work if self.source_for(peer,span,original[peer])[0] == path}
        eligible = {edge for edge in eligible if ownership[edge].issubset(allowed)}
        if path not in databases:
            databases[path] = stack.enter_context(GPKG.open_reference(path))
            srs = dict(databases[path].execute('SELECT table_name,srs_id FROM gpkg_geometry_columns'))
            if any(srs.get(layer) != 4326 for layer in (GPKG.LSIB,GPKG.SHORE)):
                raise ValueError('The boundary and shoreline layers must use EPSG:4326')
        db = databases[path]

        @lru_cache(maxsize=256)
        def read_layer(layer, fid):
            blob, = db.execute(f'SELECT geom FROM {layer} WHERE fid=?',(fid,)).fetchone()
            return GPKG.read_geometry(blob)

        # Use one local projection per selected polygon part. Date-line seams
        # remain identical, and a country's overseas islands are fitted locally.
        for part, face in enumerate(GEOMETRY.parts(shape(record['geometry']))):
            changes, edits, reviews, _ = SPLINE.country_edition(
                work,owner,db,ALIGNMENT,read_layer,locked,extent_bounds={'parts':[part]},
                projection=GEOMETRY.projection(face),eligible_edges=eligible,protected_edges=protected | seam,
                replace_matching=True,coast_screen=self.coast_screen)
            peers = {change['id']:shape(change['geometry']) for change in changes}
            if any(candidate.intersection(guard).area > 1e-12 for peer,candidate in peers.items()
                   for guard in water.get(peer,())):
                operations.append(dict(status='held',owners=[owner],role='lsib',reason='candidate would fill retained water'))
                continue
            work.update({r['id']:dict(work[r['id']],geometry=r['geometry']) for r in changes})
            operations.extend(dict(edit,status='candidate',role='lsib',source=spec['sha256']) for edit in edits)
            for review in reviews:
                if review['status'] in ('retained','held'):
                    owners = [owner]
                    if review['peer'] in work:
                        owners.append(review['peer'])
                    if review['status'] == 'held' and len(owners) == 2 and owners[1] < owner and owners[1] in allowed:
                        continue
                    operations.append(dict(review,owners=owners,role='lsib',source=spec['sha256']))

    def record_window(self, original, baseline, work, targets, features, operations, dates, receipt, layers):
        before_edges, after_edges = SPLINE.edges(original),SPLINE.edges(work)
        for owner, after in work.items():
            first, middle = original[owner],baseline[owner]
            changed = after is not first
            if owner not in targets and not changed:
                continue
            before, final = (self.ne.measure(record['geometry'],idx,owner)[0]
                             for record,idx in ((first,before_edges),(after,after_edges)))
            preimage = first['row']
            applied = dates.copy()
            for field, end in (('validFrom',False),('validTo',True)):
                if day(preimage[field],last=end) == day(dates[field],last=end):
                    applied[field] = preimage[field]
            details = dict(applied,id=owner,before=first['ref'],beforeSha256=digest(first['geometry']),
                           preimage={k:preimage[k] for k in ('validFrom','validTo','bindingId') if k in preimage})
            token = digest(details)
            if changed:
                geometry = after['geometry']
                receipt['changes'].append(dict(details,geometry=geometry,
                    geometryRef={'id':f'display-edition:{digest(geometry)}','version':1},
                    beforeGeometrySha256=fingerprint(first['geometry']),
                    verticesBefore=int(sh.get_num_coordinates(shape(first['geometry']))),
                    verticesAfter=int(sh.get_num_coordinates(shape(geometry))),neBefore=before,neAfter=final))
                if self.mode == 'lsib' and final['edges']:
                    operations.append(dict(status='held',owners=[owner],role='lsib-residue',ne=final,
                                           reason='coincident coordinates remain after fitting or protection'))
            elif self.mode == 'lsib' and final['edges'] and not any(
                    owner in op['owners'] and op['status'] == 'held' for op in operations):
                operations.append(dict(status='held',owners=[owner],role='lsib',
                                       reason='coincident edges remain without a distinct verified replacement'))
            for role,r in (('original',first),('baseline',middle),('candidate',after)):
                layers.append((role,owner,token,None,shape(r['geometry'])))
            if self.mode == 'historical-detail':
                for line in self.ne.reference_lines(shape(first['geometry'])):
                    layers.append(('ne-scale-reference',owner,token,None,line))
        by_feature = {feature['feature']:feature['geometry'] for feature in features}
        for record in operations:
            item = dict(record,window=dates)
            receipt['operations'].append(item)
            if record['status'] == 'held' and record.get('feature') in by_feature:
                layers.append(('review',','.join(record['owners']),digest(item),None,by_feature[record['feature']]))
            elif record['status'] == 'held' and record.get('from') != record.get('to'):
                layers.append(('review',','.join(record['owners']),digest(item),None,
                               sh.LineString([record['from'],record['to']])))


def write_atomic(path, data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(dir=path.parent,delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_package(path, layers, receipt):
    polygons = [geom for role,_,_,_,geom in layers if role == 'candidate']
    bounds = sh.GeometryCollection(polygons).bounds
    with closing(sqlite3.connect(path)) as db, db:
        GPKG.init_package(db,bounds,{'revision':receipt['revision'],'inventorySha256':receipt['inventorySha256']},
                          srs=4326,title='LSIB display edition review')
        db.execute("UPDATE gpkg_contents SET last_change='1980-01-01T00:00:00.000Z'")
        for row in layers:
            GPKG.insert(db,row,srs=4326)


def viewer_snapshot(receipt):
    return dict(revision=receipt['revision'],objects=receipt['changes'])


def checked_output(output, manifest):
    output = output.resolve()
    if any((output / name).is_symlink() or (output / name).resolve() in manifest.source_files for name in OUTPUTS):
        raise ValueError('Output aliases an input or a symbolic link')
    if output.exists():
        unfamiliar = set(p.name for p in output.iterdir()) - set(OUTPUTS)
        if unfamiliar:
            raise ValueError('Use a dedicated review output directory')
    return output


def build_output(edition, inventory, output):
    if (output/'receipt.json').exists():
        existing = read_json(output/'receipt.json')
        if existing.get('inventorySha256') == digest(inventory) and all(
                (output/name).exists() and file_hash(output/name) == existing.get('artifacts',{}).get(name)
                for name in OUTPUTS[:-1]):
            return 'reused'
    receipt,layers = edition.build(inventory)
    output.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=output.parent,prefix='.boundary-edition-') as directory:
        stage = Path(directory)
        write_package(stage/'review.gpkg',layers,receipt)
        (stage/'viewer-candidate.json').write_bytes(canonical(viewer_snapshot(receipt)))
        receipt['artifacts'] = {name:file_hash(stage/name) for name in OUTPUTS[:-1]}
        (stage/'receipt.json').write_bytes(canonical(receipt))
        for name in OUTPUTS:
            (stage/name).replace(output/name)
    return 'built'


def verify_output(edition, inventory, output):
    expected,layers = edition.build(inventory)
    actual = read_json(output/'receipt.json')
    if {k:v for k,v in actual.items() if k != 'artifacts'} != json.loads(canonical(expected)):
        raise ValueError('Receipt differs from the replay of the pinned inputs')
    if (output/'viewer-candidate.json').read_bytes() != canonical(viewer_snapshot(expected)):
        raise ValueError('Viewer candidate differs from the replay')
    with TemporaryDirectory(dir=output.parent,prefix='.boundary-verification-') as directory:
        package = Path(directory)/'review.gpkg'
        write_package(package,layers,expected)
        artifacts = {name:file_hash(output/name) for name in OUTPUTS[:-1]}
        if artifacts != actual['artifacts'] or file_hash(package) != artifacts['review.gpkg']:
            raise ValueError('Review package or candidate is not the replayed edition')


def main():
    parser = argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter,epilog="""
Manifest schemaVersion 1: revision (data commit), viewer and naturalEarth
(file, sha256), lsib (file, sha256, origin, url, edition, license), sources
(the same sourced file fields plus id and role), and nonempty scope entries
(id, validFrom, validTo). Dates are inclusive; null is unbounded.
Viewer input is a pinned builtin index.json or a snapshot with revision and
objects (id, validFrom, validTo, geometryRef {id, version}, geometry).
Supplement sources are RFC 7946 FeatureCollections with unique string feature
IDs. Feature properties: owners (Viewer IDs), validFrom, validTo, optional
evidence (independent source URLs), and optional ambiguous. Supported roles:
mouth (LineString bank-to-bank), bridge (line), reclamation, structure, lake,
open-water (polygon). Historical lines use optional historicalReferences:
same indexed GeoPackage layer names, plus owners, validFrom, validTo, evidence.
Optional mode historical-detail uses only viewer, naturalEarth and scope,
plus optional anchors (object IDs mapped to protected [longitude,latitude]
coordinates). Only bounded historical bindings are eligible.
Optional lsib-mode coastScreen is a trial vector display profile with
metresPerCssPixel, smoothingPx (list), maxSourceOffsetM and chordErrorPx.
It fits the unpruned source in screen coordinates. Only the output curve is
thinned. Without the profile the existing fitting path is used.
Mode inherit-modern uses viewer, naturalEarth, scope and replacement (file,
sha256 of a replay-verified lsib receipt). Include a modern binding in scope
to emit that replacement alongside the matching historical bindings.
Outputs are a review GeoPackage, scoped Viewer candidate and replay receipt.
""")
    parser.add_argument('command',choices=('inventory','build','verify'))
    parser.add_argument('--manifest',required=True,type=Path)
    parser.add_argument('--inventory',type=Path,help='Previously generated inventory JSON for build')
    parser.add_argument('--output',required=True,type=Path)
    args = parser.parse_args()
    try:
        edition = Edition(args.manifest)
        inventory = edition.inventory()
        if args.command == 'inventory':
            if args.output.is_symlink() or args.output.resolve() in edition.source_files:
                raise ValueError('Inventory output aliases an input')
            write_atomic(args.output,canonical(inventory))
            print(f"inventoried {len(inventory['windows'])} dated windows")
        elif args.command == 'build':
            if args.inventory is None or args.inventory.read_bytes() != canonical(inventory):
                raise ValueError('Build requires a current inventory from the exact same inputs and tool')
            print(build_output(edition,inventory,checked_output(args.output,edition)))
        else:
            verify_output(edition,inventory,checked_output(args.output,edition))
            print('verified')
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error,sh.GEOSException) as error:
        parser.exit(1,f'boundary-edition: {error}\n')


if __name__ == '__main__':
    main()
