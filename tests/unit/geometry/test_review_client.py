import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

workbench = Path(__file__).resolve().parents[3] / "tools/gis/borders/common/workbench"
sys.path.insert(0, str(workbench))
from client import Workbench, toolkit_export, source_plan, align_source_line, prepare_source_focus, reserve_grid_checks


class ReviewClientTests(unittest.TestCase):
    def test_batch_uses_existing_recommendations_and_keeps_unresolved(self):
        client = Workbench()
        client.catalog = Mock(return_value={"rev": "abc:abc", "rows": [
            {"id": "a", "life": [["1900-01-01", ""]],
             "geo": [["1900-01-01", "2020-12", "h"]]},
            {"id": "b", "life": [["1900-01-01", ""]],
             "geo": [["1900-01-01", "", "k"]]},
        ]})
        gap = {"kind": "gap", "peer": "b", "issueNumber": "g"}
        overlap = {"kind": "overlap", "peer": "b", "issueNumber": "o"}
        client.call = Mock(side_effect=[
            {"issues": [gap, gap, overlap]}, [{"recommended": "a"}, {"blocked": "ambiguous"}],
        ])
        target = {"id": "a", "date": "2020-12-31"}
        result = client.batch([target, target], recommend=True)
        self.assertEqual(client.call.call_count, 2)
        self.assertEqual(len(result["repairs"]), 1)
        self.assertEqual(result["repairs"][0]["issueNumber"], "g")
        self.assertEqual(result["results"][0]["unresolved"][0]["reason"], "ambiguous")
        self.assertEqual(result["revision"], "abc:abc")

    def test_source_plan_uses_one_range_with_fixed_anchors(self):
        client=Workbench()
        client.catalog=Mock(return_value={"rev":"abc:abc","rows":[{"id":"a","life":[["1900-01-01",""]],
                            "geo":[["1900-01-01","","hash"]]}]})
        client.call=Mock(side_effect=[{"coordinates":[[10,50],[11,50],[12,50]],
                                      "fixedAnchors":[[10,50],[11,50],[12,50]]},
                                     {"sources":[{"path":"reports/source.png"}]}])
        plan=source_plan(client,{"id":"a","date":"1956-01-01","boundary":{"edge":"1"},"section":[[10,50],[11,50],[12,50]]})
        self.assertEqual(plan["fixedAnchors"][1],[11,50])
        self.assertEqual(client.call.call_count,2)
        self.assertEqual(client.call.call_args.args[1]["bbox"],[10,50,12,50])

    def test_reconstructions_rank_by_depicted_date_and_independent_origin(self):
        sys.path.insert(0,str(workbench.parent))
        self.addCleanup(sys.path.pop,0)
        from history_sources import database, describe, search
        db=database(":memory:")
        self.addCleanup(db.close)
        for name,kind,year,family in [
            ("atlas.png","historical-atlas",1820,"atlas"),
            ("copy.png","reconstruction",1820,"atlas"),
            ("later.geojson","historical-gis",1900,"other"),
            ("survey.geojson","contemporary",1820,"survey")]:
            body,meta=describe(dict(sourceType=kind,depictedYear=year,sourceFamily=family,publicationYear=1820))
            db.execute("INSERT INTO documents VALUES (?,?,?)",(name,body,meta))
            db.execute("INSERT INTO locations VALUES (?,?,?,?,?)",("working","danube/"+name,name,"rev",1))
        early=search(db,["danube"],"1820-10-01",limit=2)
        self.assertEqual([row["path"] for row in early],["danube/atlas.png","danube/survey.geojson"])
        self.assertEqual(search(db,["danube"],"1900-01-01")[0]["path"],"danube/later.geojson")

    def test_world_source_plan_retains_the_selected_snapshot(self):
        client=Workbench()
        client.catalog=Mock(return_value={"worldFaces":True,"rev":"abc:abc","rows":[{"id":"a",
            "life":[["1800-01-01",""]],"geo":[["1800-01-01","","hash"]]}]})
        client.call=Mock(side_effect=[{"generation":3},{"coordinates":[[1,2],[3,4]],
            "fixedAnchors":[[1,2],[3,4]]},{"sources":[]},{"generation":4},{"coordinates":[[1,2],[3,4]],"fixedAnchors":[[1,2],[3,4]]},{"sources":[]},{"generation":4}])
        q=dict(id="a",date="1820-10-01",boundary={"edge":"10"},section=[[0,0],[1,1]])
        self.assertEqual(source_plan(client,q)["request"]["faceGeneration"],3)
        self.assertEqual(source_plan(client,dict(q,faceGeneration=3))["request"]["faceGeneration"],3)
        with self.assertRaisesRegex(ValueError,"generation"):
            source_plan(client,dict(q,faceGeneration=5))

    def test_grid_observations_are_reserved_before_fit(self):
        points=[{"id":str(i),"image":[x,y],"coordinate":[10+x,50-y]}
                for i,(x,y) in enumerate((x,y) for x in (.1,.4,.6,.9) for y in (.1,.5,.9))]
        fit,checks=reserve_grid_checks(points,[[.1,.5],[.9,.5]],1000,1000,12)
        self.assertEqual(len(checks),3)
        self.assertEqual(len(fit),9)
        self.assertFalse({p["id"] for p in fit}&{p["id"] for p in checks})
        with self.assertRaises(ValueError):
            reserve_grid_checks(points,[[.1,.2],[.15,.2]],1000,1000,12)

    def test_reversed_source_is_sectioned_at_exact_pins(self):
        from unittest.mock import patch
        anchors=[[10,50],[10.01,50],[10.02,50]]
        coords=[[10.021,50],[10.015,50.0001],[10.01,50.0002],[10.005,50.0001],[9.999,50]]
        with patch("client.prepare_line",side_effect=lambda coords,crs,kind:{"displayCoordinates":coords,"diagnostics":[]}) as fit:
            result=align_source_line(coords,anchors,"EPSG:32632","land",100)
        self.assertEqual(fit.call_count,2)
        self.assertEqual(result["displayCoordinates"][0],anchors[0])
        self.assertIn(anchors[1],result["displayCoordinates"])
        self.assertEqual(result["displayCoordinates"][-1],anchors[-1])
        with self.assertRaisesRegex(ValueError,"junctions"):
            align_source_line(coords,anchors,"EPSG:32632","land",1)

    def test_existing_preview_stamp_required_for_save(self):
        client = Workbench()
        client.call = Mock(return_value={"localSaved": True})
        draft = {"request": {"rev": "abc:abc", "repairs": []}, "preview": {"stamp": "accepted"}}
        with self.assertRaises(ValueError):
            client.save(draft, {"confirmed": True, "stamp": "old"}, "reviewed")
        client.call.assert_not_called()
        self.assertTrue(client.save(draft, {"confirmed": True, "stamp": "accepted"}, "reviewed")["localSaved"])
        self.assertEqual(client.call.call_args.args[0], "save")

    def test_toolkit_export_is_read_without_reanalysis_and_detects_changes(self):
        with tempfile.TemporaryDirectory(prefix="pando-review-client-") as temp:
            directory = Path(temp)
            source = "a" * 64
            job = {"id": "job", "revision": 2, "source": {"sha256": source},
                   "review": {"revision": 2, "georeference": True, "boundaries": True,
                              "selectedIds": ["line:1"]}}
            feature = {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[1, 2], [3, 4]]},
                       "properties": {"source": {"details": {"candidateId": "line:1", "imageSha256": source,
                                                             "jobId": "job", "revision": 2}}}}
            files = {"analysis.json": json.dumps(job).encode(),
                     "features.geojson": json.dumps({"features": [feature]}).encode(),
                     "preview.png": b"preview", "report.md": b"source evidence"}
            for name, data in files.items():
                (directory / name).write_bytes(data)
            (directory / "complete.json").write_text(json.dumps({
                "jobId": "job", "revision": 2,
                "hashes": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
            }), encoding="utf-8")
            self.assertEqual(toolkit_export(directory)["features"], [feature])
            (directory / "features.geojson").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "export changed"):
                toolkit_export(directory)


if __name__ == "__main__":
    unittest.main()
