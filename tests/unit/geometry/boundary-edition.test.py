import hashlib
from contextlib import closing
import json
import os
from math import sin
from pathlib import Path
import sqlite3
from struct import pack
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from shapely import to_wkb
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, mapping, shape


TOOL = Path(__file__).resolve().parents[3] / 'tools/gis/lsib/boundary-edition.py'
REVISION = 'a' * 40
MODERN = '2000-01-01'
OLD = '1900-01-01'


def save(path, content):
    path.write_text(json.dumps(content), encoding='utf-8')
    return {'file': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def geometry_row(owner, geom, start=MODERN, end=None):
    return {'id': owner, 'validFrom': start, 'validTo': end,
            'geometryRef': {'id': f'{owner}:{start}', 'version': 1}, 'geometry': mapping(geom)}


def feature(id, geom, owners, start=MODERN, end=None):
    return {'type': 'Feature', 'id': id, 'geometry': mapping(geom),
            'properties': {'owners': owners, 'validFrom': start, 'validTo': end}}


def archive(root, coast=(), borders=()):
    path = root / 'base.gpkg'
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE gpkg_geometry_columns(table_name TEXT, column_name TEXT, srs_id INTEGER);
            INSERT INTO gpkg_geometry_columns VALUES ('DoS_WP_Shoreline','geom',4326),('DoS_LSIB_11_4','geom',4326);
            CREATE TABLE DoS_WP_Shoreline (fid INTEGER PRIMARY KEY, geom BLOB);
            CREATE VIRTUAL TABLE rtree_DoS_WP_Shoreline_geom USING rtree(id,minx,maxx,miny,maxy);
            CREATE TABLE DoS_LSIB_11_4 (fid INTEGER PRIMARY KEY, geom BLOB, CC1_GENC3 TEXT, CC2_GENC3 TEXT, STATUS TEXT);
        """)
        for id, geom in enumerate(coast, 1):
            l,b,r,t = geom.bounds
            db.execute('INSERT INTO DoS_WP_Shoreline VALUES (?,?)', (id, blob(geom)))
            db.execute('INSERT INTO rtree_DoS_WP_Shoreline_geom VALUES (?,?,?,?,?)', (id,l,r,b,t))
        for id, (geom,a,b) in enumerate(borders, 1):
            db.execute('INSERT INTO DoS_LSIB_11_4 VALUES (?,?,?,?,?)',
                       (id, blob(geom), a,b,'International Boundary'))
    return {'file': path.name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'url': 'https://example.test/world.gpkg', 'edition': '11.4', 'license': 'public-domain',
            'origin': 'official'}


def blob(geom):
    return pack('<2sBBi', b'GP', 0, 1, 4326) + to_wkb(geom, byte_order=1)


class BoundaryEditionTest(unittest.TestCase):
    def setUp(self):
        self.work = TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)
        self.manifest = self.root / 'edition.json'
        self.inventory = self.root / 'inventory.json'
        self.output = self.root / 'review'

    def setup_package(self, rows, supplements, coast=(), borders=(), scope=None):
        viewer = save(self.root / 'viewer.json', {'revision': REVISION, 'objects': rows})
        ne = save(self.root / 'ne.json', {'type': 'FeatureCollection',
            'features': [{'type': 'Feature','geometry': row['geometry'],'properties': {}} for row in rows]})
        sources = []
        for role, features in supplements.items():
            file = save(self.root / f'{role}.geojson', {'type': 'FeatureCollection', 'features': features})
            sources.append({**file,'id': role,'role': role,'origin':'official',
                'url': f'https://example.test/{role}.geojson','edition': '2000-01-01','license':'CC BY 4.0'})
        save(self.manifest, {'schemaVersion':1,'revision':REVISION,'viewer': viewer,'naturalEarth': ne,
            'lsib':archive(self.root,coast,borders),'sources': sources,
            'scope': scope or [{k:row[k] for k in ('id','validFrom','validTo')} for row in rows]})

    def run_tool(self, command, *extra, ok=True):
        result = subprocess.run([sys.executable, str(TOOL), command, '--manifest', str(self.manifest),
           *map(str,extra)], cwd=self.root, capture_output=True, text=True, encoding='utf-8')
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def build(self):
        self.run_tool('inventory','--output',self.inventory)
        self.run_tool('build','--inventory',self.inventory,'--output',self.output)
        return json.loads((self.output/'receipt.json').read_bytes())

    def change_mode(self, mode, **settings):
        prior = json.loads(self.manifest.read_bytes())
        for field in ('lsib','sources'):
            del prior[field]
        save(self.manifest,dict(prior, mode=mode, **settings))
        self.output = self.root / mode

    def test_build_closes_confirmed_mouth_keeps_water_and_is_repeatable(self):
        mainland = Polygon([(0,0),(.02,0),(.02,.022),(.03,.022),(.03,0),(.07,0),(.07,.048),(0,.048)])
        mouth = feature('mouth-1',LineString([(.02,0),(.03,0)]),['AAA'])
        lake = feature('lake-1',Polygon([(.021,.005),(.029,.005),(.029,.021),(.021,.021)]),['AAA'])
        self.setup_package([geometry_row('AAA',mainland)], {'mouth':[mouth],'lake':[lake]},
            coast=[LineString([(0,0),(.07,0)])])
        result = self.build()
        self.assertEqual(len(result['changes']),1)
        final = shape(result['changes'][0]['geometry'])
        self.assertTrue(final.covers(Point(.025,.002)))
        self.assertFalse(final.covers(Point(.025,.013)))
        self.assertFalse(final.covers(Point(.025,-.004)))
        self.assertTrue(final.is_valid)
        self.assertEqual(len(final.interiors),1)
        statuses={r['feature']:r['status'] for r in result['operations'] if r.get('feature')}
        self.assertEqual(statuses,{'mouth-1':'candidate','lake-1':'candidate'})
        self.assertLess(result['changes'][0]['neAfter']['edges'],result['changes'][0]['neBefore']['edges'])
        self.run_tool('verify','--output',self.output)
        before=(self.output/'receipt.json').read_bytes()
        rebuilt = self.run_tool('build','--inventory',self.inventory,'--output',self.output)
        self.assertEqual(rebuilt.stdout.strip(),'reused')
        self.assertEqual((self.output/'receipt.json').read_bytes(),before)
        with closing(sqlite3.connect(self.output/'review.gpkg')) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertTrue({'original','baseline','candidate'}.issubset(
                {r[0] for r in db.execute('SELECT role FROM reference_features')}))
        (self.output/'receipt.json').write_text('{}',encoding='utf8')
        self.run_tool('verify','--output',self.output,ok=False)

    def test_reclamation_uses_effective_period_and_bridge_water_is_not_filled(self):
        shore = Polygon([(0,0),(.07,0),(.07,.05),(0,.05)])
        pier_edge=[(.02+i*.0005,-.017+.0003*sin(i/2)) for i in range(41)]
        land = feature('pier',Polygon([*pier_edge,(.04,.003),(.02,.003)]),['AAA'])
        bridge = feature('bridge',LineString([(.028,-.013),(.033,-.013)]),['AAA'])
        canal = feature('channel',Polygon([(.027,-.021),(.034,-.021),(.034,.006),(.027,.006)]),['AAA'])
        self.setup_package([geometry_row('AAA',shore,OLD,'1999-12-31'),geometry_row('AAA',shore)],
           {'reclamation':[land],'bridge':[bridge],'open-water':[canal]})
        result=self.build()
        self.assertEqual([row['validFrom'] for row in result['changes']],[MODERN])
        candidate=shape(result['changes'][0]['geometry'])
        self.assertTrue(candidate.covers(Point(.023,-.010)))
        self.assertFalse(candidate.covers(Point(.03,-.013)))
        self.assertTrue(any(r.get('feature')=='bridge' and r['status']=='retained' for r in result['operations']))
        self.assertTrue(any(r['role']=='augmented-detail' and len(r['after']) < len(r['before'])
                            for r in result['operations']))
        if os.environ.get('PANDO_CONSUMER_ROOT'):
            directory = self.root/'catalog'
            result = subprocess.run(['node',str(Path(__file__).with_name('boundary-edition-viewer.mjs')),
                str(self.root/'viewer.json'),str(self.output/'viewer-candidate.json'),str(directory)],
                capture_output=True,text=True,encoding='utf-8')
            self.assertEqual(result.returncode,0,result.stderr + result.stdout)
            index = directory/'index.json'
            manifest = json.loads(self.manifest.read_bytes())
            manifest['viewer'] = {'file':str(index),'sha256':hashlib.sha256(index.read_bytes()).hexdigest()}
            save(self.manifest,manifest)
            self.run_tool('inventory','--output',self.inventory)
            windows = json.loads(self.inventory.read_bytes())['windows']
            self.assertEqual(windows[-1]['objects'][0]['geometryRef']['id'].split(':')[0],'display-edition')

    def test_shared_line_is_replaced_reciprocally_in_one_operation(self):
        left=Polygon([(0,0),(.05,0),(.055,.025),(.05,.05),(0,.05)])
        right=Polygon([(.05,0),(.1,0),(.1,.05),(.05,.05),(.055,.025)])
        self.setup_package([geometry_row('AAA',left),geometry_row('BBB',right)],{},
             borders=[(LineString([(.05,0),(.05,.05)]),'AAA','BBB')],
             scope=[{'id':'AAA','validFrom':MODERN,'validTo':None}])
        result=self.build()
        self.assertEqual({row['id'] for row in result['changes']},{'AAA','BBB'})
        changes=[shape(row['geometry']) for row in result['changes']]
        self.assertAlmostEqual(changes[0].intersection(changes[1]).area,0)
        self.assertAlmostEqual(changes[0].boundary.intersection(changes[1].boundary).length,.05)
        edits=[row for row in result['operations'] if row['owners']==['AAA','BBB']]
        self.assertEqual(len(edits),1)
        rows=[list(zip(list(g.exterior.coords),list(g.exterior.coords)[1:])) for g in changes]
        after=list(map(tuple,edits[0]['after']))
        self.assertIn((after[0],after[-1]),rows[0])
        self.assertIn((after[-1],after[0]),rows[1])

    def test_ambiguous_and_unknown_dates_end_up_held(self):
        mainland=Polygon([(0,0),(.02,0),(.02,.02),(.03,.02),(.03,0),(.07,0),(.07,.05),(0,.05)])
        mouths=[feature('a',LineString([(.02,.002),(.03,.002)]),['AAA']),
                feature('b',LineString([(.02,.010),(.03,.010)]),['AAA'])]
        land=feature('undated',Polygon([(.045,-.01),(.046,-.01),(.046,.001),(.045,.001)]),['AAA'], start=None)
        self.setup_package([geometry_row('AAA',mainland)],{'mouth':mouths,'reclamation':[land]})
        result=self.build()
        self.assertFalse(result['changes'])
        self.assertEqual({r['feature'] for r in result['operations'] if r['status']=='held' and r.get('feature')},
                         {'a','b','undated'})

    def test_dated_reclamation_splits_a_binding_and_keeps_the_date_line(self):
        east=Polygon([(179.91,0),(180,0),(180,.05),(179.91,.05)])
        west=Polygon([(-180,0),(-179.91,0),(-179.91,.05),(-180,.05)])
        land=feature('phase-1',Polygon([(179.92,-.009),(179.94,-.009),(179.94,.003),
                                      (179.92,.003)]),['AAA'],'1965-07-22','1983-02-14')
        land['properties']['evidence']=['https://a.example.test/survey','https://b.example.test/record']
        original=MultiPolygon([east,west])
        self.setup_package([geometry_row('AAA',original,OLD,'1999-12-31')],{'reclamation':[land]})
        result=self.build()
        self.assertEqual([(r['validFrom'],r['validTo']) for r in result['changes']],
                         [('1965-07-22','1983-02-14')])
        candidate=shape(result['changes'][0]['geometry'])
        self.assertTrue(candidate.covers(Point(179.93,-.006)))
        self.assertTrue(any(island.equals(west) for island in candidate.geoms))
        for x in (-180,180):
            seam=LineString([(x,0),(x,.05)])
            self.assertTrue(candidate.boundary.covers(seam))
        sources=json.loads(self.manifest.read_bytes())
        (self.root/sources['sources'][0]['file']).write_text('{}',encoding='utf8')
        self.run_tool('verify','--output',self.output,ok=False)

    def test_historical_detail_reduces_vertices_without_moving_shared_edge_or_losing_island(self):
        coast=[(i*.002,.0015*sin(i/2)) for i in range(61)]
        first=Polygon([*coast,(.12,.12),(0,.12)], holes=[
            [(.045,.06),(.045,.07),(.055,.07),(.055,.06)]])
        island=Polygon([(.02,-.02),(.02,-.01),(.03,-.01),(.03,-.02)])
        shape_a=MultiPolygon([first,island])
        modern_neighbor=Polygon([coast[-1],(.20,coast[-1][1]),(.20,.12),(.12,.12)])
        self.setup_package([geometry_row('AAA',shape_a,OLD,'1999-12-31'),
                            geometry_row('AAA',shape_a),geometry_row('BBB',modern_neighbor,OLD)],{},
                           scope=[{'id':'AAA','validFrom':OLD,'validTo':None}])
        self.change_mode('historical-detail', anchors={'AAA':[list(coast[30])]})
        result=self.build()
        [change]=result['changes']
        self.assertEqual(change['validTo'],'1999-12-31')
        self.assertLess(change['verticesAfter'], change['verticesBefore'])
        candidate=shape(change['geometry'])
        self.assertTrue(candidate.boundary.covers(Point(coast[30])))
        self.assertTrue(any(part.equals(island) for part in candidate.geoms))
        self.assertFalse(candidate.covers(Point(.05,.065)))
        self.assertAlmostEqual(candidate.boundary.intersection(modern_neighbor.boundary).length,
                               shape_a.boundary.intersection(modern_neighbor.boundary).length)
        self.run_tool('verify','--output',self.output)

    def test_inherit_modern_matches_exact_history_with_rotated_ring_and_emits_modern_in_same_batch(self):
        coast=[(0,0),(.02,0),(.02,.02),(.03,.02),(.03,0),(.07,0),(.07,.05),(0,.05)]
        original=Polygon(coast)
        same=Polygon(coast[3:]+coast[:3])
        other=Polygon(coast[:-1]+[(0,.049)])
        mouth=feature('cap',LineString([(.02,0),(.03,0)]),['AAA'])
        self.setup_package([geometry_row('AAA',other,'1890-01-01','1899-12-31'),
                           geometry_row('AAA',original,OLD,'1920-01-01'),
                           geometry_row('AAA',same,'1920-01-02','1999-12-31'),
                           geometry_row('AAA',original)],
                           {'mouth':[mouth]})
        self.build()
        self.run_tool('verify','--output',self.output)
        replacement=self.output/'receipt.json'
        self.change_mode('inherit-modern', replacement={'file':str(replacement),
                         'sha256':hashlib.sha256(replacement.read_bytes()).hexdigest()})
        result=self.build()
        self.assertEqual([(r['id'],r['validFrom']) for r in result['changes']],
                         [('AAA',OLD),('AAA','1920-01-02'),('AAA',MODERN)])
        self.assertTrue(all(shape(r['geometry']).covers(Point(.025,.005))
                            for r in result['changes']))
        self.run_tool('verify','--output',self.output)


if __name__ == '__main__':
    unittest.main()
