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
    def test_shared_content_resolves_only_through_bound_territory(self):
        import review
        bound=dict(id='registered',version=1,contentSha256='same',topology=True)
        orphan=dict(bound,id='unused')
        binding=dict(objectRef=dict(domain='territorial'),geometryRef=dict(id='registered',version=1))
        for assets in ([orphan,bound],[bound,orphan]):
            _,by_hash=review.territorial_assets(dict(geometryAssets=assets,
                readIndex=dict(records=dict(geometryBindings=[binding]))))
            self.assertEqual(by_hash['same'],bound)

    def test_shoreline_round_trip_preserves_real_dry_gap(self):
        import compare
        import shapely as sh
        lake=sh.box(1,1,2,2)
        water=sh.STRtree([lake])
        self.assertTrue(compare.dry_panel(sh.box(1,1,2.00000001,2),water).is_empty)
        panel=sh.box(1,1,2.000001,2)
        self.assertTrue(compare.dry_panel(panel,water).equals(panel.difference(lake)))
        thin=sh.box(1.99999999,1,2.00000001,2)
        self.assertTrue(compare.dry_panel(thin,water).equals(thin.difference(lake)))

    def test_concurrent_reviews_keep_their_own_edition(self):
        import review
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier=Barrier(2,timeout=5)
        def check(rev,rows,q):
            with review.reading('other',{}):
                barrier.wait()
            return review.display.reader.assets['owner'],review.display.reader.rev
        def load(rev):
            return review.request('/review',dict(mode='changes',rev=f'{rev}:{rev}',revision=rev))
        with patch.object(review,'heads',return_value=('head',{})), \
             patch.object(review,'reference_revision',side_effect=lambda _,rev:rev), \
             patch.object(review,'base_catalog',side_effect=lambda rev:({'rows':[]},{'owner':rev})), \
             patch.object(review,'analysis_request',side_effect=check),ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(load,['A','B'])),[('A','A'),('B','B')])

    def test_audit_lookup_proves_neighborhood_before_loading_geometry(self):
        import compare
        import history_review as scoped
        import shapely as sh
        from history_sources import database
        from contextlib import closing
        raw={'a':sh.box(0,0,1,1),'b':sh.box(1,0,2,1),'far':sh.box(40,0,41,1)}
        def row(owner,h):
            return dict(id=owner,life=[['1900','']],geo=[['1900','',h]],parents=[],sources=[])
        rows=[row('A','a'),row('B','b'),row('C','far')]
        reader=SimpleNamespace(__file__=__file__,CACHE_FORMAT='projection',digest='reference',U=1,
            proj=Transformer.from_crs(4326,4326,always_xy=True),shape=lambda h:(raw[h],None),
            original=raw.get,assets=raw,payload=[],lakejs='',edition=lambda *args:None)
        q=dict(id='A',date='1910-01-01',tol=.25)
        with closing(database(':memory:')) as db,patch.object(compare,'water',sh.STRtree([])):
            first=scoped.query(reader,compare,'one',rows,q,db)
            self.assertFalse(first['cached'])
            self.assertEqual(first['neighbors'],['B'])
            def lookup(**kwargs):
                return scoped.query(reader,compare,'two',rows,dict(q,**kwargs),db,lookup_only=True)
            with patch.object(reader,'shape',side_effect=AssertionError('unnecessary projected shape')), \
                 patch.object(reader,'original',side_effect=AssertionError('unnecessary raw shape')), \
                 patch.object(scoped,'bounds_index',side_effect=AssertionError('unnecessary spatial index')):
                self.assertTrue(lookup(date='1910-01-02')['cached'])
                self.assertIsNone(lookup(tol=.3))
                self.assertIsNone(lookup(fresh=True))
                self.assertIsNone(lookup(draft=True))
                self.assertIsNone(lookup(rules=[dict(owner='A',peer='B',start='1900',end='2000')]))
                rows.pop()
                self.assertEqual(lookup()['total'],2)
                rows.append(row('D','far'))
                self.assertTrue(lookup()['cached'])
                rows[-1]=row('D','b')
                self.assertIsNone(lookup())
                rows.pop()
                rows[1]['parents']=[['1900','','A']]
                self.assertIsNone(lookup())
                rows[1]=row('B','moved')
                db.execute('INSERT INTO footprints VALUES (?,?)',('moved','[[1,0,2,2]]'))
                self.assertIsNone(lookup())
                rows[1]=row('B','b')
                rows.append(row('E','new'))
                self.assertIsNone(lookup())
                db.execute('INSERT INTO footprints VALUES (?,?)',('new','[[50,0,51,1]]'))
                self.assertTrue(lookup()['cached'])

    def test_projection_eviction_never_blocks_catalog_reads(self):
        import review
        from contextlib import ExitStack
        from tempfile import TemporaryDirectory
        from threading import Event
        from concurrent.futures import ThreadPoolExecutor
        entered,release,finished=Event(),Event(),Event()
        trim=review._trim_prepared
        def pause():
            entered.set()
            try:
                if release.wait(4):trim()
            finally:finished.set()
        with TemporaryDirectory() as temp,ExitStack() as stack:
            metadata,geometry=review.PreparedReader(),review.PreparedReader()
            stack.enter_context(patch.multiple(review,LOCAL=Path(temp),CACHE_LIMIT=40,
                _metadata=metadata,_projection=geometry,_trim_added=0,_trim_remaining=0,
                _trim_running=False,_recent={},_trim_prepared=pause))
            review.cache_put('projected','path',bytes(range(128)))
            review.cache_put('territory-catalog','catalog',b'current')
            stack.callback(metadata.db.close)
            stack.callback(geometry.db.close)
            with ThreadPoolExecutor(max_workers=2) as pool:
                task=pool.submit(review.trim_cache)
                try:
                    self.assertTrue(entered.wait(2))
                    task.result(timeout=1)
                    self.assertEqual(pool.submit(review.cache_get,'territory-catalog','catalog').result(timeout=1),b'current')
                finally:
                    release.set()
                    self.assertTrue(finished.wait(3))
            self.assertIsNone(review.cache_get('projected','path'))
            self.assertEqual(review.cache_get('territory-catalog','catalog'),b'current')

    def test_shared_edit_payload_preserves_revisions_and_pending_on_restart(self):
        import json
        import sqlite3
        import tempfile
        import world_faces as faces
        from contextlib import closing
        with tempfile.TemporaryDirectory() as temp, patch.object(faces,'JOURNAL',Path(temp)/'active.sqlite'):
            record=dict(stamp='one',request={'outlineRepairs':'X'*72000},ranges=[])
            with closing(sqlite3.connect(faces.JOURNAL)) as db,db:
                db.execute('CREATE TABLE edits(rev TEXT,generation INTEGER,body TEXT,PRIMARY KEY(rev,generation))')
                db.execute('INSERT INTO edits VALUES (?,?,?)',('old',1,json.dumps(record)))
            with closing(faces.journal()) as db:
                self.assertTrue(faces.append_record(db,'new',0,record))
                self.assertEqual(db.execute('SELECT count(*) FROM edit_blocks').fetchone(),(2,))
                self.assertEqual(db.execute('SELECT body FROM edits UNION SELECT body FROM pending_edits').fetchall(),
                                 [(db.execute('SELECT body FROM edits LIMIT 1').fetchone()[0],)])
                with self.assertRaises(RuntimeError),db:
                    db.execute('BEGIN IMMEDIATE')
                    faces.edit_payloads.store(db,'interrupted')
                    raise RuntimeError('abort')
            with closing(faces.journal()) as db:
                self.assertEqual(faces.records(db,'old'),[record])
                self.assertEqual(faces.records(db,'new'),[record])
                self.assertEqual(db.execute('SELECT count(*) FROM edit_blocks').fetchone(),(2,))
                key,=db.execute('SELECT body FROM pending_edits').fetchone()
                db.execute('DELETE FROM edit_blocks')
                with self.assertRaises(ValueError):
                    faces.edit_payloads.read(db,key)

    def test_catalog_snapshot_is_incremental_during_a_write(self):
        import json
        import tempfile
        import world_faces as faces
        from contextlib import closing
        from concurrent.futures import ThreadPoolExecutor
        def edit(key,who):
            return dict(stamp=key,request={'outlineRepairs':'X'*8192},
                        ranges=[dict(owners=who,start='1900',end='1910')])
        with tempfile.TemporaryDirectory() as temp, patch.object(faces,'JOURNAL',Path(temp)/'active.sqlite'):
            with closing(faces.journal()) as db:
                # A missing range entry must be reconstructed from the stored edit.
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    key=faces.edit_payloads.store(db,json.dumps(edit('a',['A','B'])))
                    db.execute('INSERT INTO edits VALUES (?,?,?)',('rev',1,key))
                self.assertTrue(faces.append_record(db,'other',0,edit('c',['C'])))
                before=faces.snapshot('rev',True)
                self.assertEqual(before['waiting'],{'C':[['1900','1910','c']]})
                self.assertEqual(before['stamps'],['a'])
                def read():
                    return faces.snapshot('rev',True)
                with patch.object(faces,'current_records',side_effect=AssertionError('read moved edits')), \
                     patch.object(faces,'records',side_effect=AssertionError('read decoded repairs')), \
                     ThreadPoolExecutor(max_workers=6) as pool:
                    self.assertEqual(faces.display(None,'rev','1905',['D'],latest=True)['paths'],{})
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        futures=[pool.submit(read) for _ in range(6)]
                        for result in futures:self.assertEqual(result.result(timeout=4),before)
                    finally:db.rollback()
                    self.assertTrue(faces.append_record(db,'rev',1,edit('b',['B'])))
                    delta=faces.snapshot('rev',True,after=1)
                    self.assertEqual(delta['ranges'],{'B':[['1900','1910',2]]})
                    self.assertEqual(delta['stamps'],['b'])
                    self.assertEqual(delta['after'],1)
                    self.assertEqual(faces.snapshot('rev',False)['stamps'],['a','b'])

    def test_catalog_reuses_verified_content_and_sends_only_changed_rows(self):
        import review
        import world_faces
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        started=Event()
        ready=Event()
        def read(rev,oid):
            started.set()
            self.assertTrue(ready.wait(4))
            return dict(rows=[dict(id='A'),dict(id='B',geo=[oid])]),{}
        def objects(root,rev):
            return 'root',('x' if rev in ('first','second') else 'y'),'tree'
        review.base_catalog.cache_clear()
        self.addCleanup(review.base_catalog.cache_clear)
        with patch.object(review,'_catalog_versions',{}),patch.object(review,'cache_get',return_value=None), \
             patch.object(review,'cache_put'),patch.object(review,'read_catalog',side_effect=read) as load, \
             patch.object(world_faces,'catalog_objects',side_effect=objects),ThreadPoolExecutor(max_workers=6) as pool:
            requests=[pool.submit(review.base_catalog,'first') for _ in range(6)]
            self.assertTrue(started.wait(3))
            ready.set()
            versions=[f.result()[0] for f in requests]
            same=review.base_catalog('second')[0]
            self.assertEqual(load.call_count,1)
            self.assertEqual(same['rev'],'second')
            self.assertIs(same['rows'],versions[0]['rows'])
            self.assertNotIn('rows',review.catalog_response(same,'x'))
            changed=review.base_catalog('third')[0]
            delta=review.catalog_response(changed,'x')
            self.assertEqual(delta['changes'],[dict(id='B',geo=['y'])])
            self.assertEqual(delta['order'],['A','B'])
            self.assertEqual(review.catalog_response(changed,'missing'),changed)

    def test_workbench_generation_is_revision_scoped_and_append_only(self):
        import tempfile
        import world_faces as faces
        from contextlib import closing
        with tempfile.TemporaryDirectory() as temp, patch.object(faces,'JOURNAL',Path(temp)/'journal.sqlite'):
            with closing(faces.journal()) as a, closing(faces.journal()) as b:
                item=dict(stamp='one',ranges=[dict(owners=['A','B'],start='1900-01-01',end='1910-01-01')])
                self.assertEqual(faces.snapshot('rev',False),dict(generation=0,ranges={}))
                self.assertTrue(faces.append_record(a,'rev',0,item))
                self.assertFalse(faces.append_record(b,'rev',0,dict(item,stamp='two')))
                self.assertTrue(faces.append_record(b,'rev',1,dict(item,stamp='two')))
                self.assertEqual(faces.generation(a,'rev'),2)
                self.assertEqual(faces.snapshot('other',False),dict(generation=0,ranges={}))
                state=faces.snapshot('rev',False)
                self.assertEqual(state['ranges']['B'],state['ranges']['A'])
                self.assertEqual(state['ranges']['A'][-1],['1900-01-01','1910-01-01',2])
                self.assertEqual(faces.display(None,'rev','2020-01-01',['B'])['paths'],{})

    def test_new_outline_preview_pins_generation_without_manual_hash(self):
        import client
        work=client.Workbench()
        wire='a'*40+':'+'a'*40
        calls=[]
        def endpoint(route,q=None):
            calls.append(route)
            if route=='head':return dict(rev=wire)
            self.assertEqual(q['rev'],wire)
            if route=='faces':
                self.assertEqual((q['date'],q['ids']),('1910-01-01',[]))
                return dict(generation=7)
            self.assertEqual(q['faceGeneration'],7)
            return dict(stamp='approved')
        q=dict(id='A',date='1910-01-01',faceAction='territories',territories=[dict(id='A')])
        with patch.object(work,'call',side_effect=endpoint):
            draft=work.preview(q)
            work.save(draft,dict(stamp='approved',confirmed=True),'fixture')
            with self.assertRaises(ValueError):work.preview(dict(q,territories=[dict(id='A',sourceFace=9)]))
            with patch.object(work,'catalog',return_value={}) as catalog, \
                 patch.object(work,'binding',return_value=['start','end','original']):
                path=work.preview(dict(rev=wire,faceGeneration=7,id='A',date=q['date'],ring=8))
                catalog.assert_called_once_with(wire)
                self.assertEqual(path['request']['hash'],'original')
        self.assertEqual(calls,['head','faces','preview','save','preview'])
        self.assertNotIn('rev',q)

    def test_approved_face_save_replays_only_on_verified_descendants(self):
        import review, world_faces as faces
        from contextlib import closing
        from tempfile import TemporaryDirectory
        first,second='a'*40,'b'*40
        current=[first]
        q=dict(rev=f'{first}:{first}',faceGeneration=0,faceAction='ownership',
               id='A',date='1910-01-01',transfer=dict(face=1,start='1900-01-01',end='1920-01-01',
                                                      owner='B',**{'from':'A'}))
        boundary=['unchanged']
        def service(rev,action,**params):
            if action=='publishedStamps':return []
            self.assertEqual(action,'preview')
            return dict(ids=['B'],previous=['A'],boundary=boundary[0] if rev==second else 'unchanged')
        def source(op,**fields):
            if op=='ancestor':return fields==dict(record=first,revision=second)
            self.assertEqual(op,'catalog')
            return ['source/','same',fields['revision']]
        proof=dict(reference='fixture',sha256='c'*64)
        faces.edit_base.cache_clear()
        faces.cached_preview.cache_clear()
        faces.topology_tree.cache_clear()
        self.addCleanup(faces.edit_base.cache_clear)
        self.addCleanup(faces.cached_preview.cache_clear)
        self.addCleanup(faces.topology_tree.cache_clear)
        self.addCleanup(faces.catalog_objects.cache_clear)
        with TemporaryDirectory() as root,patch.object(faces,'JOURNAL',Path(root)/'edits.sqlite'), \
             patch.object(review,'heads',side_effect=lambda:(current[0],None)), \
             patch.object(faces,'remote',side_effect=source),patch.object(faces,'call',side_effect=service):
            stamp=review.request('/preview',q)['stamp']
            approval=dict(confirmed=True,stamp=stamp,sources=[proof],reference=proof,visual=proof)
            save=dict(q,reason='fixture',stamp=stamp,approval=approval)
            current[0]=second
            with self.assertRaises(ValueError):review.request('/save',dict(save,rev='d'*40+':'+'d'*40))
            with self.assertRaises(ValueError):review.request('/save',dict(save,revision=second))
            boundary[0]='changed'
            with self.assertRaises(ValueError):review.request('/save',save)
            with closing(faces.journal()) as db:self.assertEqual(faces.generation(db,second),0)
            boundary[0]='unchanged'
            result=review.request('/save',save)
            self.assertEqual((result['revision'],result['generation']),(second,1))
            self.assertTrue(review.request('/save',save)['duplicate'])
            with closing(faces.journal()) as db:
                self.assertEqual([e['origin'] for e in faces.records(db,second)],[first])
            faces.catalog_objects.cache_clear()
            with patch.object(faces,'remote',side_effect=AssertionError('catalog reread')):
                self.assertEqual(faces.catalog_objects(str(faces.JOURNAL.parent.parent),first)[2],first)

    def test_publish_snapshot_keeps_later_edits_pending(self):
        import world_faces as faces
        from contextlib import closing
        from tempfile import TemporaryDirectory
        proof=dict(reference='fixture',sha256='b'*64)
        def edit(owner):
            return dict(reason=owner,stamp=owner,request=dict(id=owner),ranges=[],
                        approval=dict(confirmed=True,stamp=owner,visual=proof,reference=proof,sources=[proof]))
        def add(n,owner):
            with closing(faces.journal()) as db:
                self.assertTrue(faces.append_record(db,'base',n,edit(owner)))
        def prepare(base,action,edits):
            self.assertEqual((base,action,edits),('base','prepare',[edit('A')]))
            add(2,'C')
            return dict(revision='candidate')
        with TemporaryDirectory() as root,patch.object(faces,'JOURNAL',Path(root)/'changes.sqlite'):
            add(0,'A')
            token=faces.publication_list('base')['token']
            add(1,'B')
            with patch.object(faces,'call',side_effect=prepare),patch.object(
                    faces,'publish_candidate',return_value=dict(revision='published')) as publish:
                with self.assertRaises(ValueError):faces.store('base',True,token+'x')
                faces.store('base',True,token)
                publish.assert_called_once_with('base','candidate')
            with closing(faces.journal()) as db:
                self.assertEqual(db.execute('SELECT stamp FROM pending_edits ORDER BY stamp').fetchall(),
                                 [('B',),('C',)])

    def test_shared_path_replay_tracks_vertices_and_dated_owners(self):
        import world_faces as faces
        before=[[0,0],[1,0],[2,0]]
        request=dict(id='A',date='1910-01-01',run=3,start=0,end=2,inside=[1,[1.5,.1]])
        scope=[dict(start='1900',end='1920',owners=[owner]) for owner in ('A','B')]
        result=dict(source='forward',reversedSource='backward',ranges=scope,
                    line=[[0,0],[1,0],[1.5,.1],[2,0]])
        record=dict(request=request,before=before,stamp=faces.approval_key(request,result))
        shifted=[[3,3],*before[::-1]]
        current=dict(result,source='backward',reversedSource='forward',line=result['line'][::-1],
                     ranges=scope[::-1],before=before[::-1])
        with patch.object(faces,'call',return_value=[[97,shifted]]) as near, patch.object(
                faces,'preview',side_effect=lambda rev,edits,q:(current,faces.approval_key(q,current))):
            moved=faces.replay('latest',[],record)
            self.assertEqual(moved['request'],dict(request,run=97,start=1,end=3,inside=[[1.5,.1],2]))
            current['ranges']=scope[:1]
            with self.assertRaises(ValueError):faces.replay('latest',[],record)
            for paths in ([],[[97,shifted],[98,before]]):
                near.return_value=paths
                with self.assertRaises(ValueError):faces.relocate('latest',[],request,before)

    def test_explicit_historical_period_filters_out_unrelated_shapes(self):
        rows=[dict(id='A',geo=[['1800','1918-03','old'],['1918-04','1940-06','historic'],['1940-07','','modern']]),
              dict(id='B',geo=[['1950','','later']])]
        q=dict(date='1937-01-01',periodRange=['1918-04-09','1940-06-27'])
        scoped=editing.period_rows(rows,q)
        self.assertEqual(list(editing.periods(scoped)),[dict(id='A',start='1918-04',end='1940-06',hash='historic')])
        with self.assertRaises(ValueError):editing.period_rows(rows,{**q,'date':'1940-07-01'})

    def test_reviewed_wgs84_path_preserves_exact_coordinates(self):
        g=Polygon([(0,0),(1,0),(1,1),(0,1)])
        p=(.516238097610773,-.012345678901234)
        q=dict(ring=0,start=0,end=1,insideWgs84=[list(p)])
        old,new=editing.projected_edit(SimpleNamespace(),g,q)
        self.assertEqual(old,[(0,0),(1,0)])
        self.assertEqual(new,[(0,0),p,(1,0)])
        with self.assertRaises(ValueError):
            editing.projected_edit(SimpleNamespace(),g,{**q,'inside':[]})

    def test_modern_reference_checks_only_the_boundary_in_the_gap(self):
        import shapely as sh
        raw={'left':sh.box(0,0,1,1),'right':sh.box(1,0,2,1),'far':sh.box(5,5,6,6)}
        rows=[dict(id=h,geo=[['1900','',h]],life=[['1900','']],parents=[]) for h in raw]
        with patch.object(editing,'nearby',return_value=set(raw)),patch.object(editing,'require_reference') as require:
            line,refs=editing.modern_shared_reference(SimpleNamespace(original=raw.get),rows,sh.box(.9,.2,1.1,.8),{})
        self.assertAlmostEqual(line.length,.6)
        self.assertEqual({entry[0] for entry in refs},{'left','right'})
        self.assertEqual({call.args[1] for call in require.call_args_list},{'left','right'})

    def test_shared_edit_preserves_unrelated_existing_overlap(self):
        import shapely as sh
        left=Polygon([(0,0),(1,0),(1,1),(1,2),(1,3),(0,3)])
        right=Polygon([(1,0),(2,0),(2,3),(.9,3),(.9,2),(1,2),(1,1)])
        rows=[dict(id=h,geo=[['1900','',h]]) for h in ('left','right')]
        draft=editing.single(rows,[(1,0),(1,1)],[(1,0),(1.1,.5),(1,1)],None,dict(left=left,right=right))
        a,b=[shape(draft['shapes'][h]) for h in ('left','right')]
        self.assertTrue(a.union(b).equals(left.union(right)))
        self.assertEqual(a.intersection(b).symmetric_difference(left.intersection(right)).area,0)

    def test_numerically_coincident_densified_seam_moves_both_sides(self):
        import shapely as sh
        left=sh.box(0,0,1,1)
        right=Polygon([(1,0),(2,0),(2,1),(1,1),(1+2e-15,.5)])
        raw=dict(left=left,right=right)
        rows=[dict(id=h,geo=[['1900','',h]]) for h in raw]
        old=[(1,0),(1,1)]; new=[(1,0),(1.05,.5),(1,1)]
        reader=SimpleNamespace(original=raw.__getitem__)
        with patch.object(editing,'nearby',return_value=set(raw)):
            draft=editing.plan(reader,rows,old,new)
        a,b=[shape(draft['shapes'][h]) for h in raw]
        self.assertTrue(a.is_valid and b.is_valid)
        self.assertTrue(a.boundary.intersection(b.boundary).equals(sh.LineString(new)))
        self.assertEqual(a.intersection(b).area,0)
        self.assertLess(a.union(b).symmetric_difference(left.union(right)).area,1e-12)

    def test_parent_and_child_with_reversed_rings_share_the_same_side(self):
        import shapely as sh
        child=Polygon([(0,0),(1,0),(1,1),(0,1)])
        parent=Polygon(list(sh.box(-1,0,1,1).exterior.coords)[::-1])
        right=sh.box(1,0,2,1)
        raw=dict(child=child,parent=parent,right=right)
        rows=[dict(id=h,geo=[['1900','',h]]) for h in raw]
        draft=editing.single(rows,[(1,0),(1,1)],[(1,0),(1.1,.5),(1,1)],None,raw)
        c,p,r=[shape(draft['shapes'][h]) for h in ('child','parent','right')]
        self.assertTrue(p.covers(c))
        self.assertEqual(c.intersection(r).area,0)
        self.assertEqual(p.intersection(r).area,0)
        self.assertTrue(p.union(r).equals(parent.union(right)))

    def test_restore_explicit_parent_extent_preserves_later_direct_growth(self):
        import shapely as sh
        import compare
        direct=sh.box(10,50,11,51)
        child=sh.box(11,50,12,51)
        later=sh.box(10,51,11,52)
        raw=dict(before=direct,first=direct.union(child),later=direct.union(child).union(later),child=child)
        rows=[dict(id='parent',life=[['1900','']],geo=[['1900','1939-03-15','before'],['1939-03-16','1939-03-21','first'],['1939-03-22','1945-05-07','later']],parents=[]),
              dict(id='child',life=[['1939-03-14','1945-05-07']],geo=[['1939-03-14','1945-05-07','child']],parents=[['1939-03-16','1945-05-07','parent','explicit']])]
        reader=SimpleNamespace(original=raw.get,proj=Transformer.from_crs(4326,8857,always_xy=True),U=2645.8333333333335)
        operations=[dict(kind='restore-parent-extent',source='parent',id='parent',peer='child',hash=h,date=day,
                         transitionDate='1939-03-16',pieceKey=compare.overlap_piece_key(child))
                    for h,day in [('first','1939-03-16'),('later','1939-03-22')]]
        draft=editing.batch_repair_plan(reader,rows,dict(repairs=operations),'rev')
        self.assertEqual(set(draft['shapes']),{'first','later'})
        self.assertTrue(shape(draft['shapes']['first']).equals(direct))
        self.assertTrue(shape(draft['shapes']['later']).equals(direct.union(later)))
        self.assertTrue(raw['child'].equals(child))
        rows[1]['parents'][0][3]='partition'
        with self.assertRaises(ValueError):editing.batch_repair_plan(reader,rows,dict(repairs=operations),'rev')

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
            with patch.object(editing,'recorded',return_value=''),patch.object(editing.subprocess,'run',return_value=blocked):
                self.assertEqual(editing.apply_queue(reader.git),'conflict')
            self.assertEqual(editing.queued(reader.git,ready=True)['record'],second)
            with patch.object(editing,'recorded',return_value='committed'),patch.object(editing.subprocess,'run') as node:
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

    def test_arc_batch_preserves_each_approved_record(self):
        import json
        import tempfile
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory:
            command=['git','-C',directory]
            records=[]
            for start,end,h in [('1900','1909','a'),('1910','1919','b')]:
                change=dict(id='A',start=start,end=end,hash=h,key=h)
                records.extend(editing.save_locally(command,dict(base='base',changes=[change],shapes={h:{}},
                    evidence={h:{}},reason='approved',arc={'before':[[0,0],[1,0]],'after':[[0,0],[.5,.1],[1,0]]})))
            result=SimpleNamespace(returncode=0,stdout=b'{"revision":"saved"}',stderr=b'')
            with patch.object(editing,'recorded',return_value=False),patch.object(editing.subprocess,'run',return_value=result) as run:
                self.assertEqual(editing.apply_arc_batch(command,records),records)
            body=json.loads(run.call_args.kwargs['input'])
            self.assertEqual(body['reviewRecords'],records)
            self.assertEqual(len(body['changes']),2)
            with closing(editing.journal(command)) as db:
                self.assertEqual(db.execute('SELECT revision FROM changesets ORDER BY created').fetchall(),[('saved',),('saved',)])

    def test_single_shared_arc_publishes_as_one_review_record(self):
        r=SimpleNamespace(git=['git','-C','dummy'])
        draft=dict(selected=[],shapes={},arc={'before':[[0,0],[1,0]],'after':[[0,0],[.5,.1],[1,0]]},precision={'issues':[]})
        with patch.object(editing,'save_locally',return_value=['record']) as save,patch.object(editing,'kick'):
            result=editing.publish(r,'revision',draft,'approved',{})
        self.assertEqual(result['records'],['record'])
        self.assertTrue(save.call_args.args[1]['connected'])

    def test_retry_claims_only_the_exact_failed_record(self):
        import tempfile
        from contextlib import closing
        with tempfile.TemporaryDirectory() as directory:
            cmd=['git','-C',directory]
            one=editing.save_locally(cmd,dict(reason='one',changes=[],evidence={}))[0]
            two=editing.save_locally(cmd,dict(reason='two',changes=[],evidence={}))[0]
            with closing(editing.journal(cmd)) as db,db:
                db.execute('UPDATE changesets SET error=? WHERE record=?',('old code',two))
            claim=editing.queued(cmd,ready=True,owner='retry',record=two,retry=True)
            self.assertEqual(claim['record'],two)
            self.assertIsNone(editing.queued(cmd,ready=True,owner='other',record=two,retry=True))
            self.assertEqual(editing.queued(cmd,ready=True,owner='other')['record'],one)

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

    def test_exact_subdivision_does_not_create_a_territorial_sliver(self):
        import compare
        import shapely as sh
        a,b,c=(0,0),(1,1/3),(3,1)
        upper=sh.Polygon([a,b,c,(0,2)])
        lower=sh.Polygon([a,c,(3,0)])
        self.assertGreater(upper.intersection(lower).area,0)
        vertices=[(a,a),(b,(1,'1/3')),(c,c)]
        aligned=compare.comparison_outline(upper,vertices)
        self.assertEqual(aligned.intersection(lower).area,0)
        self.assertTrue(aligned.boundary.covers(sh.LineString([a,c])))
        # Same displayed vertex, but a different exact source must survive.
        self.assertTrue(compare.comparison_outline(upper,[(a,a),(b,b),(c,c)]).equals_exact(upper,0))
        self.assertTrue(compare.comparison_outline(upper,vertices+[(b,b)]).equals_exact(upper,0))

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
            with patch.object(editing,'publish',return_value={'localSaved':True}) as publish,patch.object(editing,'batch_repair_plan',side_effect=AssertionError('approved preview must be reused')):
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
