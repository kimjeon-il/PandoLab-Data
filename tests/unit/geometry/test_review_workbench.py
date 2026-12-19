import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shapely.geometry import Polygon, shape
from pyproj import Transformer

common = Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'
sys.path[:0] = [str(common), str(common / 'workbench')]
import editing


class ReviewWorkbench(unittest.TestCase):
    def test_shared_segment_across_periods(self):
        shapes = {
            'a': Polygon([(1,0),(1,1),(1,2),(0,2),(0,0)]),
            'b': Polygon([(1,2),(1,0),(2,0),(2,2)]),
            'near': Polygon([(.999,0),(.999,2),(0,2),(0,0)]),
        }
        rows = [dict(id=h, geo=[['1900','1909',h],['1910','',h]]) for h in shapes]
        args = (SimpleNamespace(original=shapes.get), rows, [(1,0),(1,1),(1,2)], [(1,0),(1.1,1),(1,2)])
        with patch.object(editing, 'nearby', return_value=set(shapes)):
            result = editing.plan(*args)
            self.assertEqual(len(result['selected']), 4)
            self.assertEqual(set(result['shapes']), {'a','b'})
            a,b = (shape(result['shapes'][k]) for k in ('a','b'))
            self.assertTrue(a.union(b).equals(shapes['a'].union(shapes['b'])))
            self.assertEqual(a.intersection(b).area, 0)
            with self.assertRaisesRegex(ValueError, '공유 객체'):
                editing.plan(*args, [result['selected'][0]['key']])
            shapes['near'] = Polygon([(1,1),(1,2),(0,2)])
            with self.assertRaisesRegex(ValueError, '삼중점'):
                editing.plan(*args)
            shapes['b'] = Polygon([(1,1),(1,0),(2,0),(2,1)])
            shapes['near'] = Polygon([(1,2),(1,1),(2,1),(2,2)])
            result = editing.plan(*args[:3], [(1,0),(1.1,.5),(1,1),(.9,1.5),(1,2)])
            self.assertEqual(result['anchors'], [(1,1)])
            self.assertEqual(len(result['segments']), 2)
            self.assertEqual(len(result['selected']), 6)
            a,b,c = (shape(result['shapes'][k]) for k in ('a','b','near'))
            self.assertTrue(a.union(b).union(c).equals(Polygon([(0,0),(2,0),(2,2),(0,2)])))
            self.assertAlmostEqual(a.area+b.area+c.area, 4)

    def test_click_selects_shared_path_even_when_it_has_most_vertices(self):
        a = Polygon([(1,0),(1,.25),(1,.5),(1,.75),(1,1),(1,1.5),(1,2),(0,2),(0,0)])
        b = Polygon([(1,2),(1,0),(2,0),(2,2)])
        shapes = {'a': a, 'b': b}
        reader = SimpleNamespace(original=shapes.get, proj=Transformer.from_crs(4326,4326,always_xy=True), U=1)
        with patch.object(editing, 'nearby', return_value=set(shapes)):
            result = editing.scope(reader,a,[],{'position':[1,.62],'radius':.1})
            self.assertEqual((result['start'],result['end']),(0,6))
            q = dict(ring=result['ring'],start=0,end=6,inside=[[1.05,1]])
            original,changed = editing.projected_edit(reader,a,q)
            self.assertEqual(len(original),7)
            self.assertEqual(changed,[(1.,0.),(1.05,1.),(1.,2.)])
            pins=editing.scope(reader,a,[],{**q,'position':[1,.62]})
            self.assertEqual(pins['pins'],[])

    def test_modern_boundary_uses_exact_reference_vertices(self):
        old = Polygon([(0,0),(1,0),(2,0),(2,1),(0,1)])
        modern = Polygon([(0,0),(.4,.07),(1.1,.11),(2,0),(2,1),(0,1)])
        shapes={'old':old,'modern':modern}
        rows=[dict(id='a',geo=[['1900','1910','old'],['1911','','modern']])]
        reader=SimpleNamespace(original=shapes.get,proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        with patch.object(editing,'nearby',return_value=set(shapes)):
            original=[(0,0),(1,0),(2,0)]
            result,reference=editing.modern_path(reader,rows,original)
            self.assertEqual(result,[(0,0),(.4,.07),(1.1,.11),(2,0)])
            self.assertEqual(reference['hash'],'modern')
            q=dict(ring=0,start=0,end=2,inside=[],modern=reference)
            self.assertEqual(editing.projected_edit(reader,old,q,rows)[1],result)
            self.assertEqual(editing.junctions(editing.sh.LineString(original),shapes,rows),[])
            rows[0]['sources']=[['1900','1910','old-version'],['1911','','modern-version']]
            draft=editing.plan(reader,rows,original,result)
            form=dict(confirmed=True,stamp='preview',sameHistoricalRoute=True,
                      visual=dict(reference='reviewed frame',sha256='a'*64))
            ref=dict(hash='b'*64,path=reference['path'],connected=False)
            evidence=editing.approval(reader,'edition',rows,draft,result,'preview',form,ref)
            receipt=next(iter(evidence.values()))
            self.assertEqual(receipt['comparison']['reference']['sha256'],'b'*64)
            self.assertEqual(receipt['parameters']['modernReference'],ref)
            self.assertEqual(receipt['parameters']['attributionBasis'],'existing historical binding')
            with self.assertRaisesRegex(ValueError,'동일한 경로'):
                editing.approval(reader,'edition',rows,draft,result,'preview',dict(form,sameHistoricalRoute=False),ref)


    def test_save_persists_approved_draft_before_acquiring_library_lock(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            reader=SimpleNamespace(git=['git','-C',directory])
            draft=dict(selected=[],shapes={})
            blocked=SimpleNamespace(returncode=1,stderr=b'Error: Library preparation is already running; retry after it finishes.')
            with patch.object(editing,'kick'):
                receipt=editing.publish(reader,'base',draft,'fixture',{})
                self.assertTrue(receipt['localSaved'])
                self.assertEqual(editing.queued(reader.git)['payload']['reason'],'fixture')
                with self.assertRaisesRegex(ValueError,'이전에 로컬 저장한'):
                    editing.publish(reader,'base',draft,'other',{})
            with patch.object(editing,'git',side_effect=['local','old commit']),patch.object(editing.subprocess,'run',return_value=blocked):
                self.assertEqual(editing.apply_queue(reader.git),'waiting')
            self.assertIsNotNone(editing.queued(reader.git))
            blocked.stderr=b'Error: Review sync already pending'
            with patch.object(editing,'git',side_effect=['local','old commit']),patch.object(editing.subprocess,'run',return_value=blocked):
                self.assertEqual(editing.apply_queue(reader.git),'conflict')
            self.assertIn('Review sync already pending',editing.queued(reader.git)['error'])
            saved=editing.queued(reader.git)
            with patch.object(editing,'git',side_effect=['committed','Review record: '+saved['record']]),patch.object(editing.subprocess,'run') as node:
                self.assertEqual(editing.apply_queue(reader.git),'applied')
                node.assert_not_called()
            self.assertIsNone(editing.queued(reader.git))


    def test_modern_path_combines_two_contiguous_reference_rings(self):
        shapes={
            'left':Polygon([(0,0),(.5,.08),(1,0),(1,1),(0,1)]),
            'right':Polygon([(1,0),(1.5,.12),(2,0),(2,1),(1,1)])
        }
        rows=[dict(id=h,geo=[['1911','',h]]) for h in shapes]
        reader=SimpleNamespace(original=shapes.get,proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        old=[(0,0),(1,0),(2,0)]
        with patch.object(editing,'nearby',return_value=set(shapes)):
            path,ref=editing.modern_path(reader,rows,old,pins=[(1,0)])
            self.assertEqual(path,[(0,0),(.5,.08),(1,0),(1.5,.12),(2,0)])
            self.assertEqual(len(ref['parts']),2)
            self.assertEqual(editing.modern_path(reader,rows,old,ref)[0],path)

    def test_overlap_is_measured_per_original_polygon_not_display(self):
        import compare
        import shapely as sh
        rows=[dict(id=k,base=k,life=[['1900','']],geo=[['1900','',k]],parents=[]) for k in ('AAA','BBB')]
        raw={'AAA':sh.box(0,0,1,1),'BBB':sh.box(1,0,2,1)}
        view={'AAA':sh.box(0,0,1,1),'BBB':sh.box(.9999,0,2,1)}
        q=dict(id='AAA',date='1914-07-31',issues=True)
        def inspect():
            return compare.check(rows,q,lambda h:(view[h],None),[],None,raw.get,lambda *args:None)
        with patch.object(compare,'water',sh.STRtree([])):
            self.assertEqual(inspect()['overlaps'],[])
            raw['BBB']=sh.MultiPolygon([sh.box(1,0,2,.4),sh.box(.9999,.6,2,1)])
            view['BBB']=sh.MultiPolygon([sh.box(.9999,0,2,.4),sh.box(.9999,.6,2,1)])
            actual=inspect()['overlaps']
            self.assertEqual(len(actual),1)
            self.assertEqual(actual[0]['peer'],'BBB')
            self.assertGreater(actual[0]['km2'],0)
            self.assertEqual(len(actual[0]['polygons']),1)
            # Coincident/contained polygons also have positive intersection area,
            # even though the Shapely overlaps predicate would return false.
            raw['BBB']=sh.box(.2,.2,.3,.3)
            view['BBB']=sh.box(10,10,11,11)
            self.assertEqual(len(inspect()['overlaps']),1)
            rows[1]['parents']=[['1900','','AAA']]
            self.assertEqual(inspect()['overlaps'],[])


if __name__ == '__main__':
    unittest.main()
