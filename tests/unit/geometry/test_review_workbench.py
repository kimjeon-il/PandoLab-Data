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
    def test_whole_outline_moves_both_arms_of_a_junction(self):
        import shapely as sh
        old=Polygon([(0,0),(1,0),(1,1),(1,2),(0,2)])
        modern=Polygon([(0,0),(1,0),(1.002,1),(1,2),(0,2)])
        raw=dict(a=old,b=sh.box(1,0,2,1),c=sh.box(1,1,2,2))
        rows=[dict(id=k,geo=[['1900','1910',k]]) for k in raw]
        with patch.object(editing,'nearby',return_value=set(raw)):
            draft=editing.connected_outline_plan(SimpleNamespace(original=raw.get),rows,dict(id='a',hash='a'),old,modern)
        a,b,c=[shape(draft['shapes'][k]) for k in 'abc']
        self.assertTrue(a.equals(modern))
        self.assertTrue(b.boundary.intersection(c.boundary).covers(sh.Point(1.002,1)))
        self.assertTrue(sh.union_all([a,b,c]).equals(sh.box(0,0,2,2)))
        self.assertAlmostEqual(a.area+b.area+c.area,4)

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
            rows=[dict(id=h,geo=[['1900','1909',h],['1910','',h]]) for h in shapes]
            planned=editing.scope(reader,a,rows,{**q,'position':[1,.62],'sourceRange':True})
            self.assertEqual(planned['fixedAnchors'],[(1.,0.),(1.,2.)])
            self.assertEqual(planned['coordinates'],original)
            self.assertEqual(len(planned['targets']),4)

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


    def test_independent_saved_edits_survive_conflict_and_restart(self):
        import tempfile
        import publication
        with tempfile.TemporaryDirectory() as directory:
            reader=SimpleNamespace(git=['git','-C',directory])
            draft=dict(selected=[],shapes={})
            with patch.object(editing,'kick'):
                first=editing.publish(reader,'base',draft,'fixture',{})['record']
                second=editing.publish(reader,'base',draft,'other',{})['record']
                self.assertNotEqual(first,second)
                self.assertEqual(first,editing.publish(reader,'base',draft,'fixture',{})['record'])
            blocked=SimpleNamespace(returncode=1,stderr=b'Error: Changed binding')
            with patch.object(editing,'git',return_value=''),patch.object(editing.subprocess,'run',return_value=blocked):
                self.assertEqual(editing.apply_queue(reader.git),'conflict')
            self.assertEqual(editing.queued(reader.git,ready=True)['record'],second)
            with patch.object(editing,'git',return_value='committed'),patch.object(editing.subprocess,'run') as node:
                self.assertEqual(editing.apply_queue(reader.git),'applied')
                node.assert_not_called()
            items=publication.catalog(reader.git)['items']
            self.assertEqual(len(items),2)
            self.assertIn('Changed binding',items[0]['error'])
            self.assertEqual(items[1]['revision'],'committed')

    def test_remote_divergence_recovers_only_conflicting_record_after_restart(self):
        import subprocess
        import tempfile
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory, patch.object(editing,'queue_path',return_value=Path(directory)/'queue.sqlite'):
            cmd=['git','-C',directory,'-c','user.name=fixture','-c','user.email=test@example.org']
            def git(*args):return editing.git(cmd,*args)
            git('init','--quiet')
            tree=subprocess.check_output(cmd+['mktree'],input=b'').decode().strip()
            root=git('commit-tree',tree,'-m','base')
            remote=git('commit-tree',tree,'-p',root,'-m','other editor')
            local=root
            keys=[]
            for name in ('A','B'):
                item=dict(id=name,key=name,hash='a'*64,start='1910',end='1911')
                key,=editing.save_locally(cmd,dict(base=root,changes=[item],reason=name,shapes={},evidence={}))
                keys.append(key)
                local=git('commit-tree',tree,'-p',local,'-m','Review record: '+key)
                git('update-ref','refs/pando/review/records/'+key,local)
                with closing(editing.journal(cmd)) as db,db:
                    db.execute('UPDATE changesets SET revision=? WHERE record=?',(local,key))
            for ref in (editing.BRANCH,editing.PENDING):git('update-ref',ref,local)
            replayed=git('commit-tree',tree,'-p',remote,'-m','approved B')
            with patch.object(editing,'replay_change',side_effect=[dict(conflict='changed arc'),dict(revision=replayed)]):
                merged=editing.reconcile(cmd,local,remote)
            self.assertEqual(git('rev-parse',merged+'^1'),remote)
            self.assertEqual(git('rev-parse',merged+'^2'),local)
            self.assertEqual(editing.pending(cmd),merged)
            self.assertIn('Review record: '+keys[1],git('show','-s','--format=%B',merged))
            editing.recover_conflicts(cmd)
            editing.recover_conflicts(cmd)
            self.assertEqual(editing.queued(cmd)['record'],keys[0])
            self.assertIsNone(editing.queued(cmd,ready=True))
            with closing(editing.journal(cmd)) as db:
                self.assertEqual(db.execute('SELECT revision FROM changesets WHERE record=?',(keys[1],)).fetchone()[0],local)

    def test_review_claims_and_disjoint_edits(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            command=['git','-C',directory]
            for name in ('Ottoman','Brazil'):
                editing.save_locally(command,dict(reason=name,changes=[],evidence={}))
            first=editing.queued(command,ready=True,owner='one')
            second=editing.queued(command,ready=True,owner='two')
            self.assertEqual(first['payload']['reason'],'Ottoman')
            self.assertEqual(second['payload']['reason'],'Brazil')
            self.assertIsNone(editing.queued(command,ready=True,owner='three'))
        reader=SimpleNamespace(proj=Transformer.from_crs(4326,8857,always_xy=True),U=254000/96)
        arc=dict(before=[[0,0],[2,0]],after=[[0,0],[1,-.1],[2,0]])
        approved=Polygon([(0,0),(1,-.1),(2,0),(2,2),(0,2)])
        latest=Polygon([(0,0),(2,0),(2,2),(1,2.1),(0,2)])
        result=editing.replay_arc(reader,arc,latest,approved)
        self.assertTrue(result.equals(approved.union(latest)))
        self.assertIs(editing.replay_arc(reader,arc,result,approved),result)
        conflict=Polygon([(0,0),(1,-.2),(2,0),(2,2),(0,2)])
        with self.assertRaises(ValueError):
            editing.replay_arc(reader,arc,conflict,approved)

    def test_selective_publication_and_restore(self):
        import publication
        changes={k:dict(reason=k,changes=[dict(id=k[0],start='1900',end='1910')]) for k in ('a','b','a2','c')}
        first=dict(records=['a','b'],event='1')
        latest=dict(records=['a','b','c'],event='2')
        self.assertEqual(publication.plan('publish',['c'],[first],changes)[0],latest['records'])
        self.assertEqual(publication.plan('undo',['a'],[latest],changes)[0],['b','c'])
        self.assertEqual(publication.plan('restore',[],[latest,first],changes,'1')[0],['a','b'])
        with self.assertRaisesRegex(ValueError,'후속 수정'):
            publication.plan('undo',['a'],[dict(records=['a','b','a2'])],changes)
        changes['a']['arc']=dict(before=[[0,0],[1,0]],after=[[0,0],[.5,.1],[1,0]])
        changes['a2']['arc']=dict(before=[[0,2],[1,2]],after=[[0,2],[.5,2.1],[1,2]])
        self.assertEqual(publication.plan('undo',['a'],[dict(records=['a','b','a2'])],changes)[0],['b','a2'])
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            command=['git','-C',directory]
            self.assertFalse(publication.touch(command,dict(actor='A',targets=[dict(hash='x')]))['shared'])
            self.assertTrue(publication.touch(command,dict(actor='B',targets=[dict(hash='x')]))['shared'])

    def test_modern_path_combines_two_contiguous_reference_rings(self):
        shapes={
            'left':Polygon([(0,0),(.5,.08),(1,0),(1,1),(0,1)]),
            'right':Polygon([(1,0),(1.5,.12),(2,0),(2,1),(1,1)])
        }
        rows=[dict(id=h,geo=[['1911','',h]]) for h in shapes]
        reader=SimpleNamespace(original=shapes.get,proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        old=[(0,0),(1,0),(2,0)]
        with patch.object(editing,'nearby',return_value=set(shapes)) as lookup:
            path,ref=editing.modern_path(reader,rows,old,pins=[(1,0)])
            self.assertEqual(path,[(0,0),(.5,.08),(1,0),(1.5,.12),(2,0)])
            self.assertEqual(len(ref['parts']),2)
            self.assertEqual(lookup.call_count,1)
            self.assertEqual(editing.modern_path(reader,rows,old,ref)[0],path)
            self.assertEqual(lookup.call_count,2)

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

    def test_only_invalid_geometry_is_reported_for_duplicate_vertices(self):
        import history_review as scoped
        duplicate=Polygon([(0,0),(1,0),(1,0),(1,1),(0,1)])
        invalid=Polygon([(0,0),(1,1),(0,1),(1,0)])
        self.assertTrue(duplicate.is_valid)
        self.assertEqual(scoped.checks(duplicate,duplicate),[])
        self.assertTrue(any('Self-intersection' in error for error in scoped.checks(invalid,invalid)))

    def test_display_only_gap_and_direct_parent_land_are_not_errors(self):
        import compare
        import shapely as sh
        rows=[dict(id=k,base=k,life=[['1900','']],geo=[['1900','',k]],parents=[]) for k in ('A','B','C','D','E')]
        raw=dict(A=sh.box(0,0,1,3),B=sh.box(1,0,2,1),C=sh.box(2,0,3,3),D=sh.box(1,2,2,3),E=sh.box(1,1,2,2))
        view=dict(raw,E=sh.box(1.1,1.1,1.9,1.9))
        def inspect():
            return compare.check(rows,dict(id='A',date='1914-07-31',issues=True),lambda h:(view[h],None),[],None,raw.get,lambda *args:None)
        with patch.object(compare,'water',sh.STRtree([])):
            self.assertFalse(any(kind==1 for kind,_ in inspect()['areas']))
            rows.pop()
            self.assertTrue(any(kind==1 for kind,_ in inspect()['areas']))
        rows=[dict(id='P',base='P',life=[['1900','']],geo=[['1900','','P']],parents=[]),
              dict(id='K',base='K',life=[['1900','']],geo=[['1900','','K']],parents=[['1900','','P','explicit']])]
        raw=dict(P=sh.box(0,0,3,3),K=sh.box(1,1,2,2))
        view=dict(P=raw['P'],K=sh.box(2,2,4,4))
        def coverage():
            return compare.check(rows,dict(id='P',date='1914-07-31',issues=True,coverageOnly=True),lambda h:(view[h],None),[],None,raw.get,lambda *args:None)
        self.assertEqual(coverage()['coverageBoxes'],[])
        raw['K']=sh.box(2,2,4,4)
        self.assertEqual(len(coverage()['coverageBoxes']),1)

    def test_modern_border_recommendation_requires_exact_improvement(self):
        import compare
        import shapely as sh
        raw=dict(a=sh.box(0,0,1.01,1),b=sh.box(1,0,2,1),ma=sh.box(0,0,1,1),mb=sh.box(1,0,2,1))
        rows=[dict(id='A',base='A',life=[['1900','']],parents=[],geo=[['1900','1999','a'],['2000','','ma']]),
              dict(id='B',base='B',life=[['1900','']],parents=[],geo=[['1900','1999','b'],['2000','','mb']])]
        reader=SimpleNamespace(original=raw.get)
        piece=raw['a'].intersection(raw['b'])
        q=dict(id='A',peer='B',date='1901-01-01',kind='overlap',pieceKey=compare.overlap_piece_key(piece))
        with patch.object(editing,'nearby',return_value={'ma','mb'}),patch.object(editing,'batch_repair_plan'):
            result=editing.recommend_repair(reader,rows,q,'rev')
            self.assertEqual(result['recommended'],'A')
            batch=editing.recommend_batch(reader,rows,dict(id='A',date=q['date'],items=[q,dict(q,pieceKey='stale')]),'rev')
            self.assertEqual([v['recommended'] for v in batch],['A',None])
            self.assertGreater(result['scores'][0]['addedMetres'],0)
            self.assertGreater(result['scores'][1]['lostMetres'],0)
        with patch.object(editing,'nearby',return_value={'ma','mb'}),patch.object(editing,'batch_repair_plan',side_effect=ValueError('conflicting historical ownership')):
            result=editing.recommend_repair(reader,rows,q,'rev')
            self.assertIsNone(result['recommended'])
            self.assertEqual(result['coordinateMatch'],'A')
            self.assertEqual(result['blocked'],'conflicting historical ownership')
        raw['ma']=sh.box(0,0,.9,1);raw['mb']=sh.box(.9,0,2,1)
        with patch.object(editing,'nearby',return_value={'ma','mb'}),patch.object(editing,'batch_repair_plan') as plan:
            self.assertIsNone(editing.recommend_repair(reader,rows,q,'rev')['recommended'])
            plan.assert_not_called()
        # The Ottoman overlap contained coincident segments plus isolated
        # contact points. Contacts alone must not enter line differences.
        mixed=sh.MultiLineString([[(1,0),(1,1)],[(0,0),(-1,-1)]])
        scores=editing.score_repair_candidates(piece,{'A':raw['a']},mixed,'overlap')
        self.assertTrue(scores[0]['matches'])
        self.assertEqual(scores[0]['lostMetres'],0)
        gap=sh.box(.99,0,1,1)
        scores=editing.score_repair_candidates(gap,{'A':sh.box(0,0,.99,1),'B':sh.box(1,0,2,1)},sh.LineString([(1,0),(1,1)]),'gap')
        self.assertEqual([score['id'] for score in scores if score['matches']],['A'])

    def test_mixed_gap_and_overlap_repairs_save_once(self):
        import compare
        import shapely as sh
        raw=dict(A=sh.box(0,0,1,3),B=sh.box(.5,0,2,1),C=sh.box(2,0,3,3),D=sh.box(1,2,2,3))
        rows=[dict(id=k,base=k,life=[['1900','']],geo=[['1900','1909',k],['1910','',k]],parents=[],sources=[]) for k in raw]
        reader=SimpleNamespace(original=raw.get,shape=lambda h:(raw[h],None),payload=[],lakejs='',edition=lambda *args:None,
                               git=['git','-C','library'],proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        day='1901-01-01';retained=raw['A'].intersection(raw['B']);gap=sh.box(1,1,2,2)
        repairs=[dict(kind='subtract',id='A',hash='A',source='A',peer='B',date=day,pieceKey=compare.overlap_piece_key(retained)),
                 dict(kind='fill',id='A',hash='A',source='A',date=day,pieceKey=compare.overlap_piece_key(gap))]
        q=dict(repairs=repairs,display=True)
        with patch.object(compare,'water',sh.STRtree([])),patch.object(editing,'nearby',return_value=set(raw)),patch.object(editing,'physical_coast',return_value=('c'*64,sh.box(-1,-1,4,4))):
            result=compare.check(rows,dict(id='A',date=day,issues=True),reader.shape,[],None,reader.original,reader.edition)
            self.assertEqual(len(result['gapRepairs']),1)
            preview=editing.handle(reader,'/preview',q,rows,'rev','rev')
            self.assertEqual(len(preview['targets']),2)
            self.assertEqual(len(preview['repairAreas']),2)
            draft=editing.batch_repair_plan(reader,rows,q,'rev')
            self.assertTrue(shape(draft['shapes']['A']).equals(raw['A'].difference(retained).union(gap)))
            with patch.object(editing,'publish',return_value={'localSaved':True}) as publish:
                save=dict(q,stamp=preview['stamp'],reason='review',approval=dict(confirmed=True,stamp=preview['stamp'],visual=dict(reference='frame',sha256='d'*64)))
                self.assertTrue(editing.handle(reader,'/save',save,rows,'rev','rev')['localSaved'])
                publish.assert_called_once()
                self.assertEqual(len(publish.call_args.args[2]['selected']),2)
                self.assertEqual(len(publish.call_args.args[4]),2)

    def test_coast_fit_reuses_dated_reference_coordinates(self):
        old = Polygon([(0,0),(1,0),(2,0),(2,1),(0,1)])
        land = Polygon([(0,0),(.4,.07),(1.1,.11),(2,0),(2,1),(0,1)])
        reader = SimpleNamespace(git=['git','-C','library'],proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        q = dict(rev='edition',date='1901-01-01',ring=0,start=0,end=2)
        with patch.object(editing,'physical_coast',return_value=('hash',land)) as coast:
            result,ref = editing.coast_path(reader,q,[(0,0),(1,0),(2,0)])
            self.assertEqual(result,[(0,0),(.4,.07),(1.1,.11),(2,0)])
            self.assertTrue(ref['coast'])
            self.assertEqual(editing.projected_edit(reader,old,dict(q,modern=ref),[])[1],result)
            coast.assert_called_with('library','edition','1901-01-01')

    def test_subtract_one_overlap_from_selected_owner_and_shared_periods(self):
        import compare
        import shapely as sh
        g=sh.box(0,0,3,3)
        other=sh.MultiPolygon([sh.box(2,0,4,1),sh.box(2,2,4,3)])
        pieces=list(compare.polygons(g.intersection(other)))
        piece=pieces[0]
        reader=SimpleNamespace(original={'a':g,'b':other}.get)
        rows=[dict(id='A',geo=[['1900','1909','a'],['1910','','a']],life=[['1900','']]),
              dict(id='B',geo=[['1900','','b']],life=[['1900','']])]
        q=dict(id='A',date='1901-01-01',hash='a',subtract=dict(peer='B',pieceKey=compare.overlap_piece_key(piece)))
        draft,_=editing.subtraction_plan(reader,rows,q,g)
        self.assertEqual(len(draft['targets']),2)
        self.assertEqual(set(draft['shapes']),{'a'})
        changed=shape(draft['shapes']['a'])
        self.assertTrue(changed.equals(g.difference(piece)))
        self.assertEqual(changed.intersection(other).area,pieces[1].area)
        reverse,_=editing.subtraction_plan(reader,rows,dict(q,id='B',hash='b',subtract=dict(peer='A',pieceKey=q['subtract']['pieceKey'])),other)
        self.assertTrue(shape(reverse['shapes']['b']).equals(other.difference(piece)))
        with self.assertRaisesRegex(ValueError,'모든 사용 기간'):
            editing.subtraction_plan(reader,rows,dict(q,selected=[draft['targets'][0]['key']]),g)


if __name__ == '__main__':
    unittest.main()
