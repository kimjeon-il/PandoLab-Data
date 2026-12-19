import json
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from shapely import to_wkb
from shapely.geometry import MultiLineString


TOOL = Path(__file__).resolve().parents[3] / "tools/gis/lsib/modern-coast-screen.py"


class ModernCoastScreenTest(unittest.TestCase):
    def test_scores_a_dense_donor_at_the_display_scale_and_records_missing_owner(self):
        ring = [[0, 0], [.05, 0], [.1, 0], [.1, .1], [0, .1], [0, 0]]
        dense = [[i / 1000, -.001 + (.002 if i % 2 else 0)] for i in range(101)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'reviews').mkdir()
            source = root / 'shoreline.gpkg'
            with closing(sqlite3.connect(source)) as db:
                db.execute('CREATE TABLE gpkg_geometry_columns(table_name TEXT, srs_id INTEGER)')
                db.execute("INSERT INTO gpkg_geometry_columns VALUES ('DoS_WP_Shoreline', 4326)")
                db.execute('CREATE TABLE DoS_WP_Shoreline(fid INTEGER PRIMARY KEY, geom BLOB)')
                geometry = b'GP' + bytes([0, 1]) + struct.pack('<i', 4326) + to_wkb(MultiLineString([dense]))
                db.execute('INSERT INTO DoS_WP_Shoreline VALUES (1, ?)', (geometry,))
                db.commit()
            physical = {'type': 'Polygon', 'coordinates': [ring]}
            for label, entities in [('owned', {'AAA': {'geometry': physical}}), ('unowned', {})]:
                snapshot = root / f'{label}.json'
                snapshot.write_text(json.dumps({'baseline': 'a'*40, 'physical': physical, 'entities': entities}), encoding='utf8')
                output = root / label
                result = subprocess.run([sys.executable, str(TOOL), '--world', str(snapshot), '--source', str(source),
                    '--reviews', str(root / 'reviews'), '--output', str(output)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                [bottom] = [json.loads(line) for line in (output / 'screen.jsonl').read_text(encoding='utf8').splitlines()
                    if json.loads(line).get('startEdge') == 0]
                self.assertEqual(bottom['routeStatus'], 'candidate')
                self.assertEqual(bottom['status'], 'candidate' if entities else 'generation-constraint')
                if entities:
                    [candidate] = [json.loads(line) for line in (output / 'candidate.jsonl').read_text(encoding='utf8').splitlines()]
                    self.assertEqual(candidate['sourceParts'], [{'fid': 1, 'part': 0}])
                    self.assertGreater(len(candidate['route']), 90)
            with closing(sqlite3.connect(source)) as db:
                alternate = [[x, y+.0005] for x, y in dense]
                geometry = b'GP' + bytes([0, 1]) + struct.pack('<i', 4326) + to_wkb(MultiLineString([alternate]))
                db.execute('INSERT INTO DoS_WP_Shoreline VALUES (2, ?)', (geometry,))
                db.commit()
            output = root / 'competing'
            result = subprocess.run([sys.executable, str(TOOL), '--world', str(root / 'owned.json'), '--source', str(source),
                '--reviews', str(root / 'reviews'), '--output', str(output)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Competing continuous source alignments.', (output / 'screen.jsonl').read_text(encoding='utf8'))
            self.assertEqual((output / 'candidate.jsonl').read_text(encoding='utf8'), '')

    def test_compares_a_closed_ocean_ring_and_excludes_inland_edges(self):
        ocean = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]
        lake = [[.1, .1], [.4, .1], [.4, .4], [.1, .4], [.1, .1]]
        island = [[.2, .2], [.3, .2], [.3, .3], [.2, .3], [.2, .2]]
        enclave = [[.6, .6], [.8, .6], [.8, .8], [.6, .8], [.6, .6]]
        world = {
            "baseline": "a" * 40,
            "physical": {"type": "MultiPolygon", "coordinates": [[ocean, lake], [island], [enclave]]},
            "entities": {
                name: {"geometry": {"type": "Polygon", "coordinates": [ring]}}
                for name, ring in [("AAA", ocean), ("BBB", island), ("CCC", enclave)]
            },
        }

        with tempfile.TemporaryDirectory(prefix="pando-coast-screen-test-") as directory:
            root = Path(directory)
            (root / "reviews").mkdir()
            snapshot = root / "world.json"
            snapshot.write_text(json.dumps(world), encoding="utf8")
            source = root / "shoreline.gpkg"
            with closing(sqlite3.connect(source)) as database:
                database.execute("CREATE TABLE gpkg_geometry_columns(table_name TEXT, srs_id INTEGER)")
                database.execute("INSERT INTO gpkg_geometry_columns VALUES ('DoS_WP_Shoreline', 4326)")
                database.execute("CREATE TABLE DoS_WP_Shoreline(fid INTEGER PRIMARY KEY, geom BLOB)")
                shoreline = MultiLineString([
                    [[0, -.0000004], [.5, -.008], [1, 0]],
                    [[1, 0], [1, .5], [1, 1]],
                ])
                geometry = b"GP" + bytes([0, 1]) + struct.pack("<i", 4326) + to_wkb(shoreline)
                database.execute("INSERT INTO DoS_WP_Shoreline VALUES (?, ?)", (1, geometry))
                database.commit()

            output = root / "output"
            result = subprocess.run([
                sys.executable, str(TOOL), "--world", str(snapshot), "--source", str(source),
                "--reviews", str(root / "reviews"), "--output", str(output),
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            ranges = json.loads((output / "inventory.json").read_text(encoding="utf8"))["ranges"]
            coast = [row for row in ranges if row["owner"] == "AAA"]
            self.assertEqual([(row["firstEdge"], row["pastEdge"]) for row in coast], [(0, 2), (2, 4)])
            self.assertTrue(all(row["start"] != row["end"] for row in coast))
            self.assertEqual([row["status"] for row in ranges if row["owner"] != "AAA"], ["inland", "inland"])

            candidates = (output / "candidate.jsonl").read_text(encoding="utf8").splitlines()
            [candidate] = [json.loads(row) for row in candidates]
            self.assertEqual(candidate["code"], "AAA")
            self.assertCountEqual(candidate["sourceParts"], [{"fid": 1, "part": 0}, {"fid": 1, "part": 1}])
            self.assertEqual(candidate["after"][0], ocean[0])
            self.assertEqual(candidate["after"][-1], ocean[2])
            self.assertNotIn([0, -.0000004], candidate["after"])


if __name__ == "__main__":
    unittest.main()
