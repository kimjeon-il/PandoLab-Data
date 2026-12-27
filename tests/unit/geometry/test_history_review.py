import sys
import unittest
from pathlib import Path
from shapely.geometry import Polygon

sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'tools/gis/borders/common'))
from history_sources import database, search
from history_arcs import register,draft,edges,digest,runs


class RegionalSources(unittest.TestCase):
    def test_shared_sources_and_conflicting_editions(self):
        from geography import region,write_catalog
        from tempfile import TemporaryDirectory
        import json
        coast='reports/borders/history/caspian-aral-shorelines/caspian-historical-shorelines.json'
        soviet='reports/borders/reconstruction/ussr-1922/summary.json'
        self.assertEqual(region(coast),'transregional/caspian-sea')
        self.assertEqual(region(soviet),'transregional/soviet-union')
        with TemporaryDirectory() as d:
            entry={'sha256':'a'*64,'bytes':123}
            write_catalog(d,'b'*40,{coast:entry,soviet:entry})
            data=json.loads((Path(d)/'geography/transregional/soviet-union/index.json').read_bytes())
            self.assertEqual(list(data['files']),[soviet])
            with self.assertRaises(ValueError):
                write_catalog(d,'b'*40,{'reports/../escape':entry})
            with self.assertRaises(ValueError):
                write_catalog(d,'b'*40,{soviet:entry,soviet.replace('1922/','1922-20261227/'):entry})


class BoundaryReview(unittest.TestCase):
    def setUp(self):
        self.db=database(':memory:')
        self.addCleanup(self.db.close)
        self.line=[(1.,0.),(1.2,.5),(1.,1.)]
        self.original={'A':Polygon([(0,0),(1,0),(1,1),(0,1)]),
                       'B':Polygon([(1,0),(2,0),(2,1),(1,1)])}
        old=next(runs(self.original['A'],self.original['B']))
        self.assertEqual(digest(old),digest(old[::-1]))
        arc=register(self.db,self.line,'A','B','1900','1905','g','h','shared')
        self.rule=dict(approved=True,basis='historical',start='1900-01-01',end='1905-12-31',
                       owner='A',peer='B',geom='g',other='h',arc=arc,source='shared',
                       replace=[digest(old)],independent=True,evidence=['first','second'])
        for h in self.rule['evidence']:
            self.db.execute('INSERT INTO locations VALUES (?,?,?,?,?)',('working','reports/borders/'+h+'.json',h,'rev',25))
            self.db.execute('INSERT INTO documents VALUES (?,?,?)',(h,'river 1904','{"status":"approved"}'))

    def test_paired_draft_preserves_exterior_and_source(self):
        out,applied,issues=draft(self.db,self.original,'1904-01-01',[self.rule],set())
        self.assertEqual(applied,[self.rule['arc']])
        self.assertFalse(issues)
        self.assertEqual(out['A'].intersection(out['B']).area,0)
        self.assertEqual(self.original['A'].area,1)
        self.assertTrue(out['A'].union(out['B']).equals(self.original['A'].union(self.original['B'])))
        self.assertTrue(set(zip(self.line,self.line[1:]))<=edges(out['A']))
        self.assertTrue(set(zip(self.line[1:],self.line))<=edges(out['B']))
        self.assertEqual(draft(self.db,out,'1904-01-01',[self.rule],set())[1],[])

    def test_period_or_evidence_or_unknown_path_prevents_replacement(self):
        for day,rule in [('1906-01-01',self.rule),('1904-01-01',dict(self.rule,replace=[])),
                         ('1904-01-01',dict(self.rule,evidence=['first','first']))]:
            out,applied,_=draft(self.db,self.original,day,[rule],set())
            self.assertFalse(applied)
            self.assertEqual(out,self.original)
        self.db.execute("UPDATE documents SET description='{\"status\":\"provisional\"}'")
        self.assertTrue(draft(self.db,self.original,'1904-01-01',[self.rule],set())[2])

    def test_direction_and_mixed_modern_segments(self):
        from history_review import changed_edges,split_reference
        from shapely import reverse
        points=[(0.,0.),(1.,0.),(2.,0.),(3.,0.)]
        self.assertEqual(list(split_reference(points,{(points[2],points[1])})),[points[:2],points[1:3],points[2:]])
        left=self.original['A']
        self.assertEqual(changed_edges(left,reverse(left)),(set(),4))

    def test_edition_deduplication(self):
        self.db.execute("INSERT INTO locations SELECT 'published',path,hash,rev,bytes FROM locations")
        self.assertEqual(len(search(self.db,['river'],'1904-01-01')),2)


class HistoricalQuality(unittest.TestCase):
    def test_lake_hole_before_water_masking(self):
        from history_quality import lake_holes
        from shapely import STRtree
        outer = [(0,0),(5,0),(5,5),(0,5)]
        hole = [(1,1),(2,1),(2,2),(1,2)]
        territory = Polygon(outer,[hole])
        found = list(lake_holes(territory,territory,STRtree([Polygon(hole)])))
        self.assertEqual(len(found),1)
        self.assertEqual(found[0][1],1)
        self.assertTrue(found[0][0].equals(Polygon(hole)))
        self.assertEqual(list(lake_holes(Polygon(outer),Polygon(outer),STRtree([Polygon(hole)]))),[])

    def test_residual_paths_split_at_consumers_and_junctions(self):
        from history_quality_residual import split_chains, edge
        a,b,c,d=(0.,0.),(1.,0.),(2.,0.),(3.,0.)
        eligible={edge(a,b),edge(b,c),edge(c,d)}
        membership={edge(a,b):{'A','B'},edge(b,c):{'A','B'},edge(c,d):{'A'}}
        neighbors={a:{b},b:{a,c},c:{b,d},d:{c}}
        paths=list(split_chains(eligible,membership,neighbors))
        self.assertEqual({frozenset(p) for p in paths},{frozenset((a,b,c)),frozenset((c,d))})
        neighbors[b].add((1.,1.))
        self.assertEqual(len(list(split_chains(eligible,membership,neighbors))),3)

    def test_residual_tight_spike_respects_display_scale(self):
        import numpy as np
        from history_quality_residual import tight_spike
        points=[(0.,0.),(.5,0.),(.35,.002),(1.,0.)]
        self.assertEqual(tight_spike(points,lambda a:np.asarray(a)),[points[0],points[-1]])
        legal=[(0.,0.),(.5,0.),(.5,.5)]
        self.assertIsNone(tight_spike(legal,lambda a:np.asarray(a)))

    def test_residual_rebuild_reuses_reversed_path(self):
        from history_quality_residual import rebuild
        old=[(1.,0.),(1.1,.5),(1.,1.)]
        new=[(1.,0.),(1.05,.25),(1.05,.75),(1.,1.)]
        a=Polygon([(0.,0.),*old,(0.,1.)])
        b=Polygon([old[0],(2.,0.),(2.,1.),*old[:0:-1]])
        aa=rebuild(a,[(old,new)])
        bb=rebuild(b,[(old,new)])
        self.assertTrue(aa.is_valid and bb.is_valid)
        self.assertEqual(aa.intersection(bb).area,0)
        self.assertTrue(aa.union(bb).equals(a.union(b)))

    def test_exact_anchors_for_modern_reuse(self):
        import numpy as np
        from history_quality import aligned_paths
        old=Polygon([(0,0),(1,.02),(2,0),(2,2),(0,2)])
        modern=Polygon([(0,0),(1,0),(2,0),(2,2),(0,2)])
        replacements=list(aligned_paths(old,modern,lambda a:np.asarray(a)))
        self.assertEqual(len(replacements),1)
        a,b=replacements[0]
        self.assertEqual(a[0],b[0])
        self.assertEqual(a[-1],b[-1])
        self.assertNotEqual(a,b)

    def test_verified_modern_path_is_filtered(self):
        import numpy as np
        from history_quality import defects, bindings
        from history_arcs import edges
        g = Polygon([(0,0),(2,0),(2,2),(1.1,2),(1,2.1),(.9,2),(0,2)])
        modern = {tuple(sorted(e)) for e in edges(g)}
        self.assertTrue(list(defects(g,lambda a:np.asarray(a),set())))
        self.assertFalse(list(defects(g,lambda a:np.asarray(a),modern)))
        self.assertEqual(list(bindings([{'id':'X','geo':[['1900','1910','a'],['1911','','b']]}])),['a'])


class HistoricalRetry(unittest.TestCase):
    def test_reference_island_stays_independent(self):
        from shapely.geometry import box
        from history_quality_residual import add_independent_components
        mainland=box(0,0,2,2); island=box(3,0,4,1)
        result=add_independent_components(mainland,[island])
        self.assertTrue(result.is_valid)
        self.assertEqual(len(result.geoms),2)
        self.assertEqual(result.geoms[1],island)
        with self.assertRaises(ValueError):add_independent_components(mainland,[box(2,0,3,1)])

    def test_parent_direct_area_and_real_shared_exterior(self):
        from shapely.geometry import box
        from history_quality_residual import shared_parent_gap
        local=box(-1,-1,5,5)
        parent=box(0,0,4,4)
        child=box(1,1,2,2)
        # A directly administered remainder is not a missing child.
        self.assertTrue(shared_parent_gap(child,parent,box(1,1,1.9,2),parent,local).is_empty)
        self.assertTrue(shared_parent_gap(child,parent,child,box(0,0,4.1,4),local).is_empty)
        coastal=box(0,1,2,2)
        self.assertAlmostEqual(shared_parent_gap(coastal,parent,box(.1,1,2,2),parent,local).area,.1)
        self.assertTrue(shared_parent_gap(coastal,parent,box(-.1,1,2,2),box(-.1,0,4,4),local).is_empty)
        # Clipping both geometries at the same tile edge must not create an
        # artificial shared parent/child boundary.
        self.assertTrue(shared_parent_gap(box(1,1,2,2),box(0,1,4,4),box(1,1.1,2,2),box(0,1,4,4),box(0,1,4,4)).is_empty)

    def test_longer_counterpart_keeps_external_anchors(self):
        import numpy as np
        from history_quality_retry import matching_route, anchored_replacement
        from history_quality_residual import rebuild
        original=Polygon([(0,0),(2,0),(2,2),(0,2)])
        old=[(.5,0),(1,.02),(1.5,0)]
        shared=[(.5,0),(1,.01),(1.5,0)]
        route=matching_route(original,old,lambda a:np.asarray(a))
        self.assertEqual(route,[(0.,0.),(2.,0.)])
        new=anchored_replacement(route,shared)
        result=rebuild(original,[(route,new)])
        self.assertTrue(result.is_valid)
        self.assertTrue(set(zip(shared,shared[1:]))<=edges(result))
        self.assertIn((2.,2.),list(result.exterior.coords))

if __name__=='__main__':unittest.main()
