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


def fixture_paths(raw):
    import shapely as sh
    def load(rev,owner,day):
        return [list(ring.coords) for part in sh.get_parts(raw[owner]) for ring in sh.get_rings(part)]
    return load


class ReviewWorkbench(unittest.TestCase):
    def test_retention_snapshot_replays_concurrent_journal_and_only_evicts_verified_blocks(self):
        import hashlib, sqlite3
        from contextlib import closing
        from tempfile import TemporaryDirectory
        import territory_retention as retention
        with TemporaryDirectory() as directory, closing(sqlite3.connect(':memory:')) as src:
            target = Path(directory)/'snapshot.sqlite'
            src.executescript("""
                CREATE TABLE block(id INTEGER PRIMARY KEY,sha,size,packed,body);
                CREATE TABLE edge(block,number,l,r,refs);
                CREATE TABLE ownership(block,face,first,last,chain);
                CREATE TABLE archived_block(block INTEGER PRIMARY KEY REFERENCES block);
                CREATE TABLE block_restore(sha PRIMARY KEY,size,encoding,verified,source,object,offset,length);
                CREATE TABLE encoded_restore(sha PRIMARY KEY,encoded);
                CREATE TABLE prepared_slice(edition,object,offset,block);
                CREATE TABLE prepared_pack(edition,object,body,PRIMARY KEY(edition,object));
                CREATE TABLE pending_edits(stamp PRIMARY KEY,rev,body,error);
                CREATE TABLE edition(id INTEGER PRIMARY KEY,revision,created);
                INSERT INTO edition VALUES(1,'work','today');
                INSERT INTO pending_edits(rowid,stamp,rev,body) VALUES(9,'old','work',x'01');
                INSERT INTO prepared_slice VALUES(1,'exact',0,4);
            """)
            for block in range(1,5):
                payload=bytes([block])
                digest=hashlib.sha256(payload).hexdigest()
                src.execute('INSERT INTO block VALUES(?,?,?,?,?)',(block,digest,1,0,payload))
                src.execute("INSERT INTO edge VALUES(?,1,2,3,'[]')",(block,))
                if block!=3:
                    src.execute("INSERT INTO block_restore VALUES(?,?,?,1,'recovery','pack',0,1)",
                                (digest,1,'gzip' if block==4 else 'identity'))
            src.commit()
            schema=retention.catalog(src)
            tables={name:sql for kind,name,_,sql in schema if kind=='table'}
            retention.tracker(src,tables,True)
            with closing(sqlite3.connect(target)) as out,out:
                cold=retention.copy_snapshot(src,out,schema,dict(blocks=[1],editions=[1]))
                self.assertEqual(cold,{2})
                self.assertEqual(list(out.execute('SELECT block FROM edge')),[(1,),(3,),(4,)])
            src.execute("INSERT INTO pending_edits VALUES('new','work',x'02','conflict')")
            src.commit()
            retention.refresh(src,target,tables,cold)
            retention.repin(src,target,cold,dict(blocks=[1,2]))
            with closing(sqlite3.connect(target)) as out:
                self.assertEqual(list(out.execute('SELECT rowid,* FROM pending_edits ORDER BY rowid')),
                                 list(src.execute('SELECT rowid,* FROM pending_edits ORDER BY rowid')))
                self.assertEqual(out.execute('SELECT count(*) FROM archived_block').fetchone(),(0,))
                self.assertEqual(out.execute('SELECT body FROM block WHERE id=2').fetchone(),(b'\x02',))
            retention.tracker(src,tables,False)

    def test_interior_outline_before_area_cancellation(self):
        import compare
        shape=Polygon([(0,0),(2,0),(2,2),(0,2)])
        coast=[(0,0),(2,0)]
        seam=[(1,0),(1,'1/3'),(1,2)]
        self.assertFalse(compare.interior_lines([coast,coast,seam],shape))
        issue,=compare.interior_lines([coast,seam,seam[::-1]],shape)
        self.assertEqual(issue['kind'],'interior-line')
        self.assertEqual(len(issue['line']),3)
        self.assertGreater(issue['meters'],200000)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows SQLite handles')
    def test_journal_switch_preserves_concurrent_saves(self):
        from contextlib import closing
        import sqlite3, storage_limits as limits
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as directory:
            path = Path(directory)/'.pando-store'/'world-face-edits.sqlite'
            path.parent.mkdir()
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE edition(id,revision);
                    CREATE TABLE active(edition);
                    CREATE TABLE pending_edits(stamp PRIMARY KEY,rev,body,error);
                    CREATE TABLE edits(rev,generation);
                    CREATE TABLE pending_viewer(stamp TEXT PRIMARY KEY,body BLOB NOT NULL,edition TEXT NOT NULL) WITHOUT ROWID;
                    INSERT INTO pending_viewer VALUES('awaiting',x'02','base');
                    CREATE TABLE counter(id);
                    INSERT INTO pending_edits VALUES('first','base',x'01',NULL);
                    CREATE TABLE cache(body);
                    INSERT INTO cache VALUES(zeroblob(262144));
                    DELETE FROM cache;
                """)
                self.assertIn('deferred',limits.compact_journal(path,min_free=1))
            original=limits._receipt
            def concurrent(db):
                with closing(sqlite3.connect(path)) as other, other:
                    other.execute("INSERT OR IGNORE INTO pending_edits VALUES('second','base',x'02',NULL)")
                return original(db)
            with patch.object(limits,'_receipt',concurrent):
                self.assertIn('deferred',limits.compact_journal(path,min_free=1))
            self.assertEqual(limits.compact_journal(path,min_free=1),'compacted')
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT stamp,body FROM pending_edits ORDER BY rowid').fetchall(),
                                 [('first',b'\x01'),('second',b'\x02')])
                self.assertEqual(db.execute('PRAGMA auto_vacuum').fetchone()[0],2)

    def setUp(self):
        import tempfile, world_faces
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(world_faces,'JOURNAL',Path(temp.name)/'edits.sqlite'))

    def repair_reader(self,raw):
        import compare
        import shapely as sh
        make_db=editing.sources.database
        self.enterContext(patch.object(editing.sources,'database',side_effect=lambda:make_db(':memory:')))
        self.enterContext(patch.object(compare,'water',sh.STRtree([])))
        return SimpleNamespace(__file__=__file__,PROJECTION_FORMAT='fixture',digest='test',
            shape=lambda h:(raw[h],None),payload=[],lakejs='',original=raw.get,
            comparison_paths=fixture_paths({'A':raw['a'],'B':raw['b']}))

    def test_issue_lookup_during_another_publication(self):
        import compare,world_faces
        from contextlib import closing
        piece=Polygon([(0,0),(1,0),(1,1)])
        number=compare.issue_number(piece)
        with closing(world_faces.journal()) as writer:
            writer.execute('BEGIN IMMEDIATE')
            self.assertEqual(compare.issue_numbers([piece,piece]),[number,number])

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
        self.assertTrue(compare.dry_panel(lake,water).is_empty)
        tiny=sh.box(1,1,2.00000001,2)
        self.assertTrue(compare.dry_panel(tiny,water).equals(tiny.difference(lake)))
        panel=sh.box(1,1,2.000001,2)
        self.assertTrue(compare.dry_panel(panel,water).equals(panel.difference(lake)))
        thin=sh.box(1.99999999,1,2.00000001,2)
        self.assertTrue(compare.dry_panel(thin,water).equals(thin.difference(lake)))

    def test_registered_outline_does_not_wait_for_busy_inspections(self):
        import threading,world_faces
        from concurrent.futures import ThreadPoolExecutor
        busy=threading.Barrier(3)
        release=threading.Event()
        def respond(rev,action,params):
            if action=='geometry':return params['ref']
            busy.wait(timeout=3)
            release.wait(timeout=5)
        with patch.object(world_faces.FaceWorker,'request',side_effect=respond), ThreadPoolExecutor(3) as pool:
            checks=[pool.submit(world_faces.call,'rev','comparisonPaths') for _ in range(2)]
            try:
                busy.wait(timeout=3)
                outline=pool.submit(world_faces.call,'rev','geometry',ref='selected')
                self.assertEqual(outline.result(timeout=2),'selected')
            finally:release.set()
            for check in checks:check.result()

    def test_journal_io_retry_only_for_reads(self):
        import review,sqlite3
        error=sqlite3.OperationalError('disk I/O error')
        error.sqlite_errorcode=sqlite3.SQLITE_IOERR_SHMOPEN
        with review.ReviewServer(('127.0.0.1',0),review.Handler) as server:
            server.reset_anchor(None)
            old=server.anchor
            with patch.object(review,'request',side_effect=[error,{'ok':True}]) as call:
                self.assertEqual(server.dispatch('/head',{},None),{'ok':True})
                self.assertEqual(call.call_count,2)
            with self.assertRaises(sqlite3.ProgrammingError):old.execute('SELECT 1')
            for path,count in [('/catalog',2),('/save',1),('/release',1)]:
                with patch.object(review,'request',side_effect=error) as call:
                    with self.assertRaises(sqlite3.OperationalError):server.dispatch(path,{},None)
                    self.assertEqual(call.call_count,count)

    def test_concurrent_launch_reuses_the_listening_workbench_offline(self):
        import review, threading, world_faces
        with review.ReviewServer(('127.0.0.1',0),review.Handler) as server, \
             patch.object(review.endpoint,'ADDRESS',server.server_address), \
             patch.object(review,'heads',side_effect=AssertionError('unexpected remote lookup')), \
             patch.object(world_faces,'journal',side_effect=AssertionError('second workbench started')):
            worker=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.02})
            worker.start()
            try:
                self.assertTrue(review.endpoint.running())
                review.serve()
                self.assertTrue(review.endpoint.running())
            finally:
                server.shutdown()
                worker.join()

    def test_concurrent_reviews_keep_their_own_edition(self):
        import review
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier=Barrier(2,timeout=5)
        def check(rev,rows,q,progress=None):
            self.assertIsNone(progress)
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
        reader=SimpleNamespace(__file__=__file__,PROJECTION_FORMAT='projection',digest='reference',U=1,
            comparison_paths=fixture_paths({'A':raw['a'],'B':raw['b'],'C':raw['far']}),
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
                 patch.object(reader,'comparison_paths',side_effect=AssertionError('unnecessary shared runs')), \
                 patch.object(scoped,'bounds_index',side_effect=AssertionError('unnecessary spatial index')):
                self.assertTrue(lookup(date='1910-01-02')['cached'])
                self.assertNotIn('repairPieces',first)
                self.assertEqual(scoped.query(reader,compare,'two',rows,q,db,lookup_only=True,repairs_only=True),[])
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

    def test_journal_reopens_shared_range_projection(self):
        import sqlite3,world_faces as faces
        from contextlib import closing
        with closing(sqlite3.connect(faces.JOURNAL)) as db:
            db.execute("""CREATE VIEW edit_ranges AS
                SELECT 'edition' AS rev,1 AS generation,'approved' AS stamp,'[]' AS ranges""")
        with closing(faces.journal()) as db:
            self.assertEqual(db.execute('SELECT stamp FROM edit_ranges').fetchone(),('approved',))

    def test_prepared_cache_only_refreshes_dependent_outputs(self):
        import review
        from contextlib import ExitStack
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder,ExitStack() as stack:
            meta,paths=review.PreparedReader(),review.PreparedReader()
            stack.enter_context(patch.multiple(review,LOCAL=Path(folder),_metadata=meta,
                _projection=paths,_trim_added=0,_recent={}))
            for kind in review.PREPARED:
                review.cache_put(kind,'unchanged',kind.encode())
            stack.callback(meta.db.close)
            stack.callback(paths.db.close)
            def check(missing):
                with patch.object(review,'PREPARED',review.prepared_formats()):
                    for kind in review.PREPARED:
                        expected=None if kind in missing else kind.encode()
                        self.assertEqual(review.cache_get(kind,'unchanged'),expected)
                        self.assertEqual(review.cache_keys(kind),set() if expected is None else {'unchanged'})
                        self.assertIsNone(review.cache_get(kind,'changed'))
            with patch.object(review,'read_catalog',side_effect=AssertionError('unexpected I/O')):
                check(set())
            with patch.object(review,'U',review.U*2):
                check({'projected'})
            with patch.object(review,'catalog_row',review.span):
                check({'descriptor','territory-catalog'})
            with patch.object(review,'territorial_assets',review.key):
                check({'territory-catalog'})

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

    def test_reapproval_retires_only_matching_conflict_and_preserves_history(self):
        import world_faces as faces
        from contextlib import closing
        proof=dict(reference='map',sha256='a'*64)
        def save(db,rev,key,owner):
            row=dict(id=owner,start='1960-01-01',end='1961-05-31')
            record=dict(stamp=key,reason='review',request=dict(territories=[row]),
                approval=dict(confirmed=True,stamp=key,sources=[proof],reference=proof,visual=proof),
                ranges=[dict(start=row['start'],end=row['end'],owners=[owner])])
            self.assertTrue(faces.append_record(db,rev,faces.generation(db,rev),record))
        with closing(faces.journal()) as db:
            save(db,'old','stale','A')
            with db:db.execute("UPDATE pending_edits SET error='changed' WHERE stamp='stale'")
            save(db,'new','other','B')
            with self.assertRaisesRegex(ValueError,'Changed territory'):
                faces.resolve_territory_conflict('new','stale','other')
            save(db,'new','approved','A')
            faces.resolve_territory_conflict('new','stale','approved')
            self.assertEqual([r[0] for r in db.execute('SELECT stamp FROM pending_edits ORDER BY stamp')],['approved','other'])
            self.assertEqual(faces.records(db,'old')[0]['stamp'],'stale')

    def test_published_conflict_review_preserves_failed_saves_and_checks_evidence(self):
        import hashlib,json,review,world_faces as faces
        from contextlib import closing
        proof=dict(reference='map',sha256='a'*64)
        def approved(stamp,ref):
            return dict(stamp=stamp,reason='shoreline comparison',approval=dict(
                confirmed=True,stamp=stamp,sources=[proof],reference=ref,visual=proof))
        source=dict(id='A',start='1917-01-01',end='1917-12-31')
        catalog=dict(rows=[dict(id='A',geo=[['1917-01-01','1917-05-31','a'*64],
                                          ['1917-06-01','1917-12-31','b'*64]])])
        self.enterContext(patch.object(review,'base_catalog',return_value=(catalog,{})))
        def remote(op,**kwargs):
            if op=='read':return data
            return {'head':'current','ancestor':True,'reports':'reports-revision'}[op]
        self.enterContext(patch.object(faces,'remote',side_effect=remote))
        with closing(faces.journal()) as db:
            for key in ('first','other'):
                old=dict(approved(key,proof),request=dict(territories=[source]),
                         ranges=[dict(start=source['start'],end=source['end'],owners=['A'])])
                with db:faces.edit_payloads.queue(db,key,'old',json.dumps(old),'changed')
            rb=faces.conflict_readback('current',['first'])
            self.assertEqual(len(rb['outlines']),2)
            data=json.dumps(dict(readback=rb,findings={'first':'both periods reviewed'})).encode()
            ref=dict(reference='reports/borders/validation/test/readback.json',revision='reports-revision',
                     sha256=hashlib.sha256(data).hexdigest())
            approval=approved(faces.digest(rb),ref)
            data+=b' '
            with self.assertRaisesRegex(ValueError,'evidence changed'):
                faces.resolve_published_conflicts('current',['first'],approval)
            data=data[:-1]
            faces.resolve_published_conflicts('current',['first'],approval)
            self.assertEqual(db.execute('SELECT stamp FROM pending_edits').fetchall(),[('other',)])
            body,=db.execute('SELECT body FROM resolved_conflicts').fetchone()
            self.assertEqual(json.loads(faces.edit_payloads.read(db,body))['stamp'],'first')
            old['request']=dict(id='old-A',boundary=1,date=source['start'],inside=[],
                                periodRange=True,section=[[0,0],[1,1]])
            old['ranges'][0]['owners']=['old-A']
            old.update(approved('shore',proof))
            with db:faces.edit_payloads.queue(db,'shore','old',json.dumps(old),'changed')
            with self.assertRaisesRegex(ValueError,'Ambiguous'):
                faces.conflict_readback('current',['shore'],identities={'old-A':'missing'})
            bound=faces.conflict_readback('current',['shore'],identities={'old-A':'A'})
            self.assertEqual(bound['outlines'],rb['outlines'])
            self.assertEqual(bound['identities'],{'old-A':'A'})
            with patch.object(faces,'call',return_value=[]),self.assertRaisesRegex(ValueError,'published replacement'):
                faces.conflict_readback('current',['other'],replacements={'other':'pending'})

    def test_shared_edit_payload_preserves_revisions_and_pending_on_restart(self):
        import json
        import sqlite3
        import tempfile
        import world_faces as faces
        from contextlib import closing
        with tempfile.TemporaryDirectory() as temp, patch.object(faces,'JOURNAL',Path(temp)/'active.sqlite'):
            record=dict(stamp='one',request={'territories':[{'id':'A','notes':'X'*72000}]},ranges=[])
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
                    faces.edit_payloads.store(db,faces.edit_payloads.prepare('interrupted'))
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
            return dict(stamp=key,request={'territories':[{'id':who[0],'notes':'X'*8192}]},
                        ranges=[dict(owners=who,start='1900',end='1910')])
        with tempfile.TemporaryDirectory() as temp, patch.object(faces,'JOURNAL',Path(temp)/'active.sqlite'):
            with closing(faces.journal()) as db:
                # A missing range entry must be reconstructed from the stored edit.
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    key=faces.edit_payloads.store(db,faces.edit_payloads.prepare(json.dumps(edit('a',['A','B']))))
                    db.execute('INSERT INTO edits VALUES (?,?,?)',('rev',1,key))
                self.assertTrue(faces.append_record(db,'other',0,edit('c',['C'])))
                before=faces.snapshot('rev',True)
                self.assertEqual(before['waiting'],{'C':[['1900','1910','c']]})
                self.assertEqual(before['stamps'],['a'])
                def read():
                    return faces.snapshot('rev',True)
                with patch.object(faces,'current_records',side_effect=AssertionError('read moved edits')), \
                     patch.object(faces,'records',side_effect=AssertionError('read decoded edits')), \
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
            self.assertNotIn('rows',review.catalog_response(same,same['catalogId']))
            changed=review.base_catalog('third')[0]
            delta=review.catalog_response(changed,same['catalogId'])
            self.assertEqual(delta['changes'],[dict(id='B',geo=['y'])])
            self.assertEqual(delta['order'],['A','B'])
            self.assertEqual(review.catalog_response(changed,'missing'),changed)

    def test_save_waits_before_append_without_blocking_other_readers(self):
        import threading,world_faces as faces
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        waiting=threading.Event()
        item=dict(stamp='one',ranges=[])
        def save():
            with closing(faces.journal()) as db:
                db.execute('PRAGMA busy_timeout=1')
                db.set_trace_callback(lambda sql:waiting.set() if sql=='BEGIN IMMEDIATE' else None)
                compress=faces.edit_payloads.zlib.compress
                def pack(*args):
                    self.assertFalse(db.in_transaction)
                    return compress(*args)
                with patch.object(faces.edit_payloads.zlib,'compress',side_effect=pack):
                    self.assertTrue(faces.append_record(db,'rev',0,item))
                self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone(),(1,))
        with closing(faces.journal()) as writer,ThreadPoolExecutor(1) as pool:
            writer.execute('BEGIN IMMEDIATE')
            task=pool.submit(save)
            try:
                self.assertTrue(waiting.wait(3))
                self.assertEqual(faces.snapshot('rev',False)['generation'],0)
                self.assertFalse(task.done())
            finally:writer.rollback()
            task.result(timeout=3)
            self.assertEqual(faces.records(writer,'rev'),[item])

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

    def test_partition_checks_footprint_and_empty_projection(self):
        import shapely as sh, world_faces as faces
        from shapely.geometry import mapping
        def box(a,b):return mapping(sh.box(a,0,b,1))
        rows=[dict(id=key,start='1976-11-10',end='1979-08-14',geometry=g)
              for key,g in zip('ABC',[box(0,1.5),None,box(1.5,3)])]
        projected=[row['geometry'] for row in rows]
        def call(rev,action,**kwargs):
            if action=='preview':return dict(ranges=[])
            if action=='drafts':return [(key,box(i,i+1),[]) for i,key in enumerate('ABC')]
            self.assertEqual(action,'draftTerritories')
            return projected
        with patch.object(faces,'call',side_effect=call):
            request=dict(territories=rows)
            faces.preview('rev',[],request)
            projected[1]=box(1,2)
            with self.assertRaisesRegex(ValueError,'still has visible'):faces.preview('rev',[],request)
            rows[0]['geometry']=box(0,1)
            with self.assertRaisesRegex(ValueError,'outer footprint'):faces.preview('rev',[],request)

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
                path=work.preview(dict(rev=wire,faceGeneration=7,id='A',date=q['date'],boundary={'edge':'8'}))
                catalog.assert_not_called()
                self.assertNotIn('hash',path['request'])
        self.assertEqual(calls,['head','faces','preview','save','preview'])
        self.assertNotIn('rev',q)

    def test_changed_shared_edge_holds_its_dependents_only(self):
        import world_faces as faces
        from contextlib import closing
        from tempfile import TemporaryDirectory
        def fake(rev,prior,record):
            if record['stamp']=='first':raise faces.ChangedSelection('changed')
            return record
        with TemporaryDirectory() as root,patch.object(faces,'JOURNAL',Path(root)/'edits.sqlite'), \
             patch.object(faces.map_sync,'WORK','fixture'),patch.object(faces.map_sync,'resume'), \
             patch.object(faces,'call',return_value=[dict(face=1,owners=['A']),dict(face=2,owners=['B'])]), \
             patch.object(faces,'replay',side_effect=fake),closing(faces.journal()) as db:
            for i,(key,owner,year) in enumerate([('first','A','1930'),('peer','B','1930'),
                                                   ('later','B','1950'),('other','D','1930')]):
                request=dict(id=owner)
                if key in ('peer','later'):request['boundary']=dict(edge=14)
                record=dict(request=request,stamp=key,operationId=key,
                            ranges=[dict(owners=[owner],start=year+'-01-01',end=year+'-12-31')])
                self.assertTrue(faces.append_record(db,'old',i,record))
            rows,records=faces.publication_selection(db,'old',None)
            rest,approved,edits,held=faces.revalidate_selection(db,'new',rows,records,{})
            self.assertEqual(held,['first','peer'])
            self.assertEqual([e['stamp'] for e in edits],['later','other'])
            self.assertEqual(db.execute('SELECT count(*) FROM pending_edits').fetchone()[0],4)
            self.assertEqual(db.execute('SELECT count(*) FROM pending_edits WHERE error IS NOT NULL').fetchone()[0],2)

    def test_independent_work_reopens_accepted_edit_after_a_held_attempt(self):
        import world_faces as faces
        from contextlib import closing
        from tempfile import TemporaryDirectory
        from uuid import UUID
        sync=faces.map_sync
        items=[]
        def transport(action,**params):
            if action=='restore':return items
            self.assertEqual(action,'queue')
            items.append(dict(params,work=sync.WORK))
            return params
        with patch.object(sync,'WORK','fixture'),patch.object(sync,'resume'), \
             patch.object(sync,'_sending',set()),patch.object(sync,'_ranges',[]), \
             patch.object(sync,'command',side_effect=transport):
            self.test_approved_face_save_replays_only_on_verified_descendants()
            self.assertEqual(len(items),2)
            operation=str(UUID(items[1]['edit']))
            self.assertEqual(items[0]['edit'],'held-'+operation)
            self.assertEqual(items[1]['body']['record']['stamp'],operation)
            with TemporaryDirectory() as root,patch.object(faces,'JOURNAL',Path(root)/'cold.sqlite'), \
                 patch.object(faces,'call',return_value=[]):
                rev=items[1]['base']
                self.assertEqual(faces.restore_work(rev)['restored'],1)
                self.assertEqual(faces.restore_work(rev)['existing'],1)
                with closing(faces.journal()) as db:
                    self.assertEqual(faces.generation(db,rev),1)
                    self.assertEqual(faces.records(db,rev)[0]['operationId'],operation)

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
            if action=='publishedOperations':return []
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

    def test_prepared_territory_checks_the_later_leaf_and_keeps_superseding_dates(self):
        import world_faces as faces
        first='1815-01-01'
        second='1815-06-09'
        end='1815-12-31'
        whole=Polygon([(0,0),(2,0),(2,1),(0,1)]).__geo_interface__
        lost=Polygon([(0,0),(1,0),(1,1),(0,1)]).__geo_interface__
        def approval(start,g):
            return dict(request=dict(territories=[dict(id='AUT',start=start,end=end,geometry=g)]))
        def read(rev,action,*,edits,ids,date,sharedRuns):
            self.assertEqual((rev,action,edits,ids,sharedRuns),('stored','drafts',[],['AUT'],True))
            return [('AUT',whole,(first,'1815-06-08'))] if date==first else [('AUT',lost,(second,end))]
        with patch.object(faces,'call',side_effect=read):
            with self.assertRaisesRegex(ValueError,'AUT.*1815-06-09'):
                faces.verify_prepared_territories('stored',[approval(first,whole)])
            faces.verify_prepared_territories('stored',[approval(first,whole),approval(second,lost)])

    def test_stored_outline_includes_only_the_dated_followup_boundary(self):
        import world_faces as faces
        start,change,end='1912-03-15','1912-03-16','1912-03-17'
        original=Polygon([(0,0),(1,0),(1,1),(0,1)]).__geo_interface__
        revised=Polygon([(0,0),(2,0),(1,1),(0,1)]).__geo_interface__
        batch=[dict(request=dict(territories=[dict(id='A',start=start,end=end,geometry=original)]))]
        batch.extend(dict(request=dict(boundary={'edge':edge}),
                          ranges=[dict(start=change,end=change,owners=['A'])])
                     for edge in ('1','2','3'))
        intermediate=original
        stored={start:original,change:revised,end:original}
        def read(rev,action,*,edits,ids,date,sharedRuns):
            if rev=='base':
                geom=revised if edits==batch and date==change else intermediate
                return [('A',geom,(date,date))]
            return [('A',stored[date],(start,end))]
        with patch.object(faces,'call',side_effect=read):
            faces.verify_prepared_territories('stored',batch,base='base')
            for day,bad in [(change,original),(end,revised)]:
                with patch.dict(stored,{day:bad}),self.assertRaisesRegex(ValueError,day):
                    faces.verify_prepared_territories('stored',batch,base='base')
            # A matching final boundary cannot excuse a different initial approval.
            intermediate=revised
            with self.assertRaisesRegex(ValueError,change):
                faces.verify_prepared_territories('stored',batch,base='base')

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

    def test_publish_accepts_only_identical_carry_during_preparation(self):
        from contextlib import closing
        import world_faces as faces
        proof=dict(reference='fixture',sha256='b'*64)
        def record(key):
            return dict(reason=key,stamp=key,request=dict(id=key),ranges=[],
                        approval=dict(confirmed=True,stamp=key,visual=proof,reference=proof,sources=[proof]))
        with closing(faces.journal()) as db:
            for i,key in enumerate('AB'):
                self.assertTrue(faces.append_record(db,'base',i,record(key)))
            token=faces.publication_list('base')['token']
            rows,_=faces.publication_selection(db,'base',['A','B'])
            def prepare(base,action,edits):
                self.assertEqual((base,action,edits),('base','prepare',[record('A'),record('B')]))
                self.assertTrue(faces.append_record(db,'places',0,record('A'),expected='base'))
                with self.assertRaises(ValueError):faces._publication_queue_revision(db,'base',rows)
                self.assertTrue(faces.append_record(db,'places',1,record('B'),expected='base'))
                with patch.object(faces,'topology_tree',side_effect=lambda rev:rev):
                    with self.assertRaises(ValueError):faces._publication_queue_revision(db,'base',rows)
                with self.assertRaises(ValueError):faces._publication_queue_revision(db,'base',rows[::-1])
                return dict(revision='candidate')
            with patch.object(faces,'call',side_effect=prepare),patch.object(faces,'topology_tree',return_value='same'),patch.object(
                    faces,'publish_candidate',return_value=dict(revision='published')) as publish:
                faces.store('base',True,token)
                publish.assert_called_once_with('base','candidate')
            self.assertFalse(db.execute('SELECT 1 FROM pending_edits').fetchone())

    def test_viewer_pin_failure_keeps_the_published_edit_until_verified_retry(self):
        import world_faces as faces
        from contextlib import closing
        old,head='a'*40,'b'*40
        proof=dict(reference='fixture',sha256='c'*64)
        record=dict(reason='test',request=dict(id='A'),operationId='sample-edit',stamp='one',ranges=[],
                    approval=dict(confirmed=True,stamp='one',visual=proof,reference=proof,sources=[proof]))
        with closing(faces.journal()) as db:
            self.assertTrue(faces.append_record(db,old,0,record))
        with patch.object(faces,'topology_tree',side_effect=lambda rev:rev),patch.object(
                faces,'call',return_value=[['sample-edit','one']]) as service:
            listing=faces.publication_list(head)
            self.assertTrue(listing['resumeViewer'])
            self.assertEqual([e['stamp'] for e in listing['items']],['one'])
            token=listing['token']
            with patch.object(faces,'publish_candidate',side_effect=ValueError('pin failed')):
                with self.assertRaisesRegex(ValueError,'pin failed'):faces.store(head,True,token)
            self.assertEqual(faces.publication_list(head)['token'],token)
            with patch.object(faces,'publish_candidate',return_value=dict(revision=head,viewerRevision='v')) as resume:
                with self.assertRaises(ValueError):faces.store(head,True,token+'x')
                self.assertTrue(faces.store(head,True,token)['resumed'])
                resume.assert_called_once_with(None,head)
                with self.assertRaises(ValueError):faces.store(head,True,token)
            self.assertTrue(all(args[1]=='publishedOperations' for args,kwargs in service.call_args_list))
            self.assertFalse(faces.publication_list(head)['items'])
        with closing(faces.journal()) as db:
            self.assertFalse(db.execute('SELECT 1 FROM pending_edits').fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM pending_viewer').fetchone())
            self.assertEqual(faces.generation(db,old),1)

    def test_publication_requires_selected_dependencies_without_publishing_unrelated_edits(self):
        import review,world_faces as faces
        from contextlib import closing
        rev='a'*40
        proof=dict(reference='fixture',sha256='b'*64)
        def edit(stamp,owner,edge,year):
            return dict(reason=stamp,stamp=stamp,request=dict(id=owner,boundary=dict(edge=edge)),
                        ranges=[dict(start=year+'-01-01',end=year+'-12-31',owners=[owner])],
                        approval=dict(confirmed=True,stamp=stamp,visual=proof,reference=proof,sources=[proof]))
        rows=[edit('old','A',7,'1900'),edit('parent','A',7,'1917'),
              edit('other','C',8,'1917'),edit('child','B',7,'1917'),
              edit('issued','D',9,'1920'),edit('uses-issued','E',100,'1930')]
        rows[4]['allocation']=dict(edge=dict(start=99,count=2))
        with closing(faces.journal()) as db:
            for i,row in enumerate(rows):self.assertTrue(faces.append_record(db,rev,i,row))
        with patch.object(review,'head',return_value=rev),patch.object(faces,'call',return_value=dict(revision='new')) as call, \
             patch.object(faces,'publish_candidate',return_value=dict(revision='new')):
            with self.assertRaisesRegex(ValueError,'parent'):
                faces.store(rev,True,stamps=['child'])
            with self.assertRaisesRegex(ValueError,'issued'):
                faces.store(rev,True,stamps=['uses-issued'])
            with self.assertRaises(ValueError):faces.store(rev,True)
            for bad in ([],['unknown'],['child','child']):
                with self.assertRaises(ValueError):faces.store(rev,True,stamps=bad)
            listed=review.request('/publications',dict(revision=rev,stamps=['child','parent']))
            self.assertEqual([e['stamp'] for e in listed['items']],['parent','child'])
            release=dict(revision=rev,token=listed['token'])
            with self.assertRaises(ValueError):review.request('/release',dict(release,stamps=['parent']))
            call.assert_not_called()
            review.request('/release',release)
            call.assert_called_once_with(rev,'prepare',edits=[rows[1],rows[3]])
            with self.assertRaises(ValueError):review.request('/release',release)
            self.assertEqual([e['stamp'] for e in faces.publication_list(rev)['items']],['old','other','issued','uses-issued'])

    def test_partial_selection_must_preserve_omitted_boundary_and_exact_area_change(self):
        import shapely as sh
        import world_faces as faces
        day='1800-01-01'
        def geometry(a,b):
            return sh.MultiPolygon([sh.box(0,0,a,1),sh.box(6,0,b,1)]).__geo_interface__
        t=dict(id='A',start=day,end=day,geometry=geometry(2,8),
               selection=dict(faces=[1],replacement=sh.box(0,0,2,1).__geo_interface__))
        selected=dict(request=dict(territories=[t],definitions=[]))
        proof=dict(reference='fixture',sha256='a'*64)
        prior=dict(request=dict(boundary=dict(edge='4')),ranges=[dict(face=2)],bounds=[7,0,8,1],
                   reason='fixture',stamp='prior',approval=dict(confirmed=True,stamp='prior',
                   visual=proof,reference=proof,sources=[proof]))
        def read(source,action,*,edits,**kw):
            g=geometry(2 if selected in edits else 1,8 if prior in edits else 7)
            return [('A',g,(day,day))]
        with patch.object(faces,'call',side_effect=read),patch.object(faces,'replay'):
            result=faces.independent_selection('base',[],selected,prior)
            self.assertTrue(result['A',day,day].equals(shape(geometry(2,7))))
            t['geometry']=geometry(2,7)
            self.assertIsNone(faces.independent_selection('base',[],selected,prior))
            t.update(geometry=geometry(2,8))
            t['selection']['faces']=[2]
            self.assertIsNone(faces.independent_selection('base',[],selected,prior))

    def test_retired_aggregate_requires_local_coverage_after_every_handover(self):
        import shapely as sh
        import world_faces as faces
        start,end='1910-01-01','1910-01-02'
        row=dict(id='A',start=start,end=end,retireAggregate=['B','C'])
        def read(source,action,*,date,ids,**kw):
            shapes=dict(A=sh.box(0,0,2,1),B=sh.box(0,0,1,1),C=sh.box(1,0,2 if date==start else 1.5,1))
            return [(k,shapes[k].__geo_interface__,(date,date)) for k in ids]
        with patch.object(faces,'call',side_effect=read):
            with self.assertRaisesRegex(ValueError,end):
                faces.verify_aggregate_coverage('base',[],row)

    def test_publication_rechecks_source_walk_in_same_grid_cell(self):
        import world_faces as faces
        from contextlib import closing
        day='1917-01-01'
        def row(owner,x):
            geometry=dict(type='Polygon',coordinates=[[[x,1],[x+1,1],[x,2],[x,1]]])
            t=dict(id=owner,start=day,end=day,geometry=geometry,retainSourceWalk=True)
            return dict(stamp=owner,request=dict(territories=[t]),
                        ranges=[dict(start=day,end=day,owners=[owner])])
        with closing(faces.journal()) as db:
            a,b=row('a',1),row('b',3)
            for i,r in enumerate((a,b)):self.assertTrue(faces.append_record(db,'base',i,r))
            with patch.object(faces,'preview',return_value=({},'changed')):
                with self.assertRaisesRegex(ValueError,'공유 국경'):
                    faces.publication_selection(db,'base',['b'])
            with patch.object(faces,'preview',return_value=({},'b')) as preview:
                _,selected=faces.publication_selection(db,'base',['b'])
                self.assertEqual(selected,[b])
                preview.assert_called_once_with('base',[],b['request'])

    def test_sparse_carry_reuses_only_identical_dependencies(self):
        import world_faces as faces
        from contextlib import closing
        day='1982-01-01'
        proof=dict(reference='fixture',sha256='c'*64)
        def row(owner,stamp):
            approval=dict(confirmed=True,stamp=stamp,reference=proof,visual=proof,sources=[proof])
            return dict(stamp=stamp,approval=approval,reason='fixture',request=dict(id=owner),
                        ranges=[dict(start=day,end=day,owners=[owner])])
        with closing(faces.journal()) as db,patch.object(faces,'topology_tree',return_value='identical'):
            for i,owner in enumerate(['B','A','C']):
                self.assertTrue(faces.append_record(db,'old',i,row(owner,owner)))
            with patch.object(faces,'call',side_effect=AssertionError('unnecessary replay')):
                carried=faces.current_records(db,'new',target=faces.dependency_scope(dict(id='A')))
                self.assertEqual([item['stamp'] for item in carried],['A'])
                self.assertEqual([k for k,_ in faces.pending_keys(db,'new')],['B','C'])
            self.assertTrue(faces.append_record(db,'new',1,row('C','changed')))
            with patch.object(faces,'call',return_value=[]),patch.object(faces,'replay',return_value=row('C','C')) as replay:
                faces.current_records(db,'new',target=faces.dependency_scope(dict(id='C')))
                replay.assert_called_once()

    def test_save_uses_scoped_dependencies_and_only_reserves_once(self):
        import review, world_faces as faces
        from contextlib import closing
        rev='c'*40
        day='1917-11-24'
        proof=dict(reference='fixture',sha256='c'*64)
        q=dict(rev=f'{rev}:{rev}',faceGeneration=0,faceAction='ownership',
               id='A',date=day,transfer=dict(face=11,start=day,end=day,owner='B',**{'from':'A'}))
        calls=[]
        def service(revision,action,**params):
            calls.append(action)
            if action=='reserve':return dict(face=dict(start=101,count=1),edge=dict(start=201,count=1))
            self.assertEqual(action,'preview')
            return dict(ids=['B'],previous=['A'],boundary='source',counts=dict(face=1,edge=1))
        faces.cached_preview.cache_clear()
        self.addCleanup(faces.cached_preview.cache_clear)
        with patch.object(review,'heads',return_value=(rev,None)),patch.object(faces,'call',side_effect=service), \
             patch.object(faces,'records',side_effect=AssertionError('unrelated body decompression')):
            stamp=review.request('/preview',q)['stamp']
            with closing(faces.journal()) as db:
                other=dict(stamp='other',request=dict(id='C'),ranges=[dict(start=day,end=day,owners=['C'])])
                self.assertTrue(faces.append_record(db,rev,0,other))
            self.assertEqual(review.request('/preview',dict(q,faceGeneration=1))['stamp'],stamp)
            approval=dict(confirmed=True,stamp=stamp,sources=[proof],reference=proof,visual=proof)
            saved=dict(q,reason='fixture',stamp=stamp,approval=approval)
            self.assertEqual(review.request('/save',saved)['generation'],2)
            self.assertTrue(review.request('/save',saved)['duplicate'])
            self.assertEqual(calls,['preview','reserve'])

    def test_unrelated_append_reuses_drafts_with_latest_generation(self):
        import world_faces as faces
        from contextlib import closing
        import review
        day='1982-01-01'
        def row(owner,stamp):
            return dict(stamp=stamp,request=dict(id=owner),ranges=[dict(start=day,end=day,owners=[owner])])
        geometry=dict(type='Polygon',coordinates=[[[1,1],[2,1],[2,2],[1,1]]])
        with closing(faces.journal()) as db,patch.object(faces,'call',return_value=[('A',geometry,[day,day])]) as call:
            for i,owner in enumerate(['A','B','A']):
                self.assertTrue(faces.append_record(db,'draft',i,row(owner,str(i))))
                reply=faces.display(review,'draft',day,['A'])
                self.assertTrue(reply['paths']['A'])
                self.assertEqual(reply['generation'],i+1)
                self.assertEqual(call.call_count,[1,1,2][i])
            # Another connection can restore a valid path after restart.
            with closing(faces.journal()) as reader:
                self.assertEqual(reader.execute('SELECT count(*) FROM draft_paths').fetchone()[0],2)
                self.assertEqual(faces.display(review,'draft',day,['A']),reply)
                self.assertEqual(call.call_count,2)
                with reader:reader.execute("UPDATE draft_paths SET body=x'00'")
                self.assertEqual(faces.display(review,'draft',day,['A']),reply)
                self.assertEqual(call.call_count,3)
                with patch.object(review,'PROJECTION_FORMAT','changed'):
                    self.assertEqual(faces.display(review,'draft',day,['A']),reply)
                    self.assertEqual(call.call_count,4)

    def test_scoped_edits_follow_predecessors_and_keep_global_generation(self):
        import world_faces as faces
        from contextlib import closing
        def item(name,owner,year,edge,**extra):
            return dict(stamp=name,request=dict(id=owner,boundary=dict(edge=edge)),
                        ranges=[dict(start=year+'-01-01',end=year+'-12-31',owners=[owner])],**extra)
        with closing(faces.journal()) as db:
            rows=[item('ancestor','B','1900','1',allocation=dict(edge=dict(start=20,count=2))),
                  item('remote','D','1982','2',bounds=[40,40,41,41]),
                  item('shared','A','1982','21'),
                  item('neighbour','C','1982','9',bounds=[1,1,2,2])]
            for i,row in enumerate(rows):self.assertTrue(faces.append_record(db,'test',i,row))
            day='1982-10-01'
            with patch.object(faces,'records',side_effect=AssertionError('full replay')):
                query=dict(id='A',section=[[0,0],[1,1]])
                result=faces.scoped_records(db,'test',4,[day,day],query)
                self.assertEqual([e['stamp'] for e in result],['ancestor','shared','neighbour'])
                self.assertEqual(faces.scoped_records(db,'test',2,[day,day],query),[])
                with patch.object(faces,'call',return_value=[]) as call:
                    reply=faces.display(SimpleNamespace(PROJECTION_FORMAT='fixture'),'test',day,['A'])
                    self.assertEqual(reply['generation'],4)
                    self.assertEqual([e['stamp'] for e in call.call_args.kwargs['edits']],['ancestor','shared'])

    def test_island_addition_preserves_owner_without_touching_retained_peers(self):
        import world_faces as faces
        def island(x):
            return [[[x,12],[x+1,12],[x,13],[x,12]]]
        def scope(owner,*values,keep=None):
            return faces.dependency_scope(dict(territories=[dict(id=owner,retainComponents=keep,
                geometry=dict(type='MultiPolygon',coordinates=[island(x) for x in values]))]))
        added=scope('A',-70,43,keep=1)
        self.assertFalse(faces.related(scope('B',-70),added))
        self.assertTrue(faces.related(scope('B',43),added))
        self.assertTrue(faces.related(scope('A',-70),added))
        self.assertTrue(faces.related(scope('B',-70),scope('A',-70,43,keep=True)))

    def test_frontier_dependencies_include_both_owners_anchors_and_donor_edges(self):
        import world_faces as faces
        plan=dict(transfer=dict(face=10,anchorFace=21),retire=[dict(face=30)],
                  align=[dict(sources=[70],edges=[dict(edge=71)])],
                  reviews=[dict(id='A'),dict(id='B')])
        scope=faces.dependency_scope(dict(frontier=plan))
        self.assertEqual(scope['names'],['A','B'])
        self.assertEqual(scope['refs'],dict(face=[[10,10],[21,21],[30,30]],edge=[[70,70],[71,71]]))
        peer=faces.dependency_scope(dict(territories=[dict(id='B',peerArcs=[-70,72])]))
        self.assertEqual(peer['refs']['edge'],[[70,70],[72,72]])

    def test_boundary_selection_skips_only_a_disjoint_complete_journal(self):
        import world_faces as faces
        from contextlib import closing
        with closing(faces.journal()) as db:
            item=dict(request={},ranges=[dict(start='1900-01-01',end='1980-12-31',owners=['A'])],stamp='reviewed')
            self.assertTrue(faces.append_record(db,'published',0,item))
            with patch.object(faces,'records',side_effect=AssertionError('unnecessary replay')):
                self.assertEqual(faces.scoped_records(db,'published',1,['1981-01-01','1982-01-01']),[])
            self.assertEqual(faces.scoped_records(db,'published',1,['1980-12-31','1981-01-01']),[item])
            self.assertEqual(faces.scoped_records(db,'published',1,None),[item])

    def test_boundary_preview_and_delta_bind_raw_sections_for_shared_edges(self):
        import boundary_restore,world_faces as faces
        line=[[-1,0],['1/3',0],['2/3',0],[1,0],[2,0]]
        screen=[[1/3,0],[2/3,0],[1,0]]
        q=dict(faceGeneration=0,id='A',date='1917-11-24',boundary=dict(edge='7'),section=screen,
               inside=[dict(sourceCut=dict(segmentIndex=0,parameter='1/3'),preview=[99,99]),1])
        ranges=[dict(start='1917-01-01',end='1918-01-01',owners=['A','B'])]
        calls=[]
        def service(rev,action,**params):
            if action=='boundaryPath':
                self.assertIs(params['exact'],True)
                return line
            if action=='boundaryRanges':return ranges
            self.assertEqual(action,'preview')
            request=params['request']
            self.assertEqual(request['section'],line[1:4])
            calls.append(request['inside'])
            result=dict(source='a',reversedSource='b',ranges=ranges,line=screen)
            if request.get('sourceSubdivision'):
                result['sourceSubdivisionProof']=dict(exactDirectedLineConserved=True)
            else:
                result['line']=result['candidate']=[screen[0],[7/9,0.1],screen[-1]]
                result.update(before=screen,neighbours=[])
            return result
        r=SimpleNamespace(proj=SimpleNamespace(transform=lambda x,y:(x,y)),U=1)
        delta=dict(id='A',date=q['date'],boundary=q['boundary'],start=1,end=3,inside=[['7/9',0.1]])
        faces.cached_preview.cache_clear()
        self.addCleanup(faces.cached_preview.cache_clear)
        with patch.object(faces,'call',side_effect=service),patch.object(boundary_restore,'resolve',return_value=delta):
            faces.handle(r,'/preview',q,'rev','rev')
            faces.handle(r,'/preview',dict(q,faceAction='delta'),'rev','rev')
            self.assertEqual(calls,[[dict(cut=line[1:3],parameter='1/3'),dict(vertex=line[2])],[['7/9',0.1]]])
            line.extend([['1/3',0],['2000000000000000001/3000000000000000000',0],[1,0]])
            with self.assertRaisesRegex(ValueError,'중복'):
                faces.handle(r,'/preview',q,'rev','rev')

    def test_shared_path_replay_tracks_vertices_and_dated_owners(self):
        import world_faces as faces
        before=[[0,0],[1,0],[2,0]]
        request=dict(id='A',date='1910-01-01',boundary=dict(edge='3'),start=0,end=2,inside=[1,[1.5,.1]])
        faces.anchor(request,before)
        self.assertEqual(request['inside'][0],dict(vertex=[1,0]))
        self.assertNotIn('start',request)
        scope=[dict(start='1900',end='1920',owners=[owner]) for owner in ('A','B')]
        result=dict(source='forward',reversedSource='backward',ranges=scope,
                    line=[[0,0],[1,0],[1.5,.1],[2,0]])
        record=dict(request=request,before=before,stamp=faces.approval_key(request,result))
        exact=dict(result,exactLine=[[0,0],[1,0],[1.5,'1/10'],[2,0]])
        self.assertNotEqual(faces.approval_key(request,exact),record['stamp'])
        self.assertEqual(faces.approval_key(request,exact),
                         faces.approval_key(request,dict(exact,exactLine=exact['exactLine'][::-1])))
        current=dict(result,source='backward',reversedSource='forward',line=result['line'][::-1],
                     ranges=scope[::-1],before=before[::-1])
        with patch.object(
                faces,'preview',side_effect=lambda rev,edits,q:(current,faces.approval_key(q,current))):
            moved=faces.replay('latest',[],record)
            self.assertEqual(moved['request'],request)
            current['ranges']=scope[:1]
            with self.assertRaises(ValueError):faces.replay('latest',[],record)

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

    def test_modern_fit_and_recommendation_follow_the_same_working_revision(self):
        import shapely as sh
        raw={'left':sh.box(0,0,1,1),'right':sh.box(1,0,2,1),'far':sh.box(5,5,6,6),
             'nextL':sh.box(0,0,1.05,1),'nextR':sh.box(1.05,0,2,1)}
        rows=[dict(id=h,geo=[['1900','',h]],life=[['1900','']],parents=[]) for h in ('left','right','far')]
        reader=SimpleNamespace(original=raw.__getitem__)
        piece=sh.box(.9,.2,1.1,.8)
        with patch.object(editing,'nearby',return_value=set(raw)):
            for left,right,x in [('left','right',1),('nextL','nextR',1.05)]:
                rows[0]['geo'][-1][2]=left
                rows[1]['geo'][-1][2]=right
                line,refs=editing.modern_shared_reference(reader,rows,piece,{})
                self.assertEqual(refs,[('left',left),('right',right)])
                self.assertTrue(line.equals(sh.LineString([(x,.2),(x,.8)])))
                self.assertEqual(set(editing.modern_references(reader,rows,piece)),{left,right,'far'})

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
                         transitionDate='1939-03-16',issueNumber=compare.issue_number(child))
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


    def test_presence_follows_shared_edge_across_owners(self):
        import publication,tempfile,world_faces
        with tempfile.TemporaryDirectory() as directory, patch.object(world_faces,'JOURNAL',Path(directory)/'review.sqlite'):
            self.assertFalse(publication.touch(None,dict(actor='A',targets=[dict(id='KAZ',edge='9738')]))['shared'])
            self.assertTrue(publication.touch(None,dict(actor='B',targets=[dict(id='TKM',edge='9738')]))['shared'])
            self.assertFalse(publication.touch(None,dict(actor='C',targets=[dict(id='KAZ',edge='9739')]))['shared'])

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
        # Two different exact cuts of one line with identical double XY.
        p=('1/3','1/3')
        q=('1000000000000000001/3000000000000000000',)*2
        paths={'A':[[(0,0),p,q,(1,1),(0,1),(0,0)]],
               'B':[[(0,0),(1,1),(1,0),(0,0)]]}
        self.assertEqual(compare._audit_cells(paths,{'B'}),([],[]))
        # A non-collinear displacement smaller than one double ULP must
        # survive. It cannot safely be used to construct a repair polygon.
        paths['A']=[[(0,0),p,(q[0],p[1]),(1,1),(0,1),(0,0)]]
        overlaps,gaps=compare._audit_cells(paths,{'B'})
        self.assertEqual((len(overlaps),len(gaps)),(1,0))
        result=dict(precision=[])
        self.assertIsNone(compare._audit_geometry(overlaps[0][1],result,0,['A','B']))
        self.assertGreater(compare.Fraction(result['precision'][0]['areaDegrees2']),0)

    def test_narrow_gap_and_overlap_are_not_simplified_or_joined_at_corners(self):
        import compare
        import shapely as sh
        raw=dict(A=sh.box(0,0,1,3),B=sh.box(1,0,2,1),C=sh.box(1+1e-13,1,2,2),
                 D=sh.box(1,2,2,3),E=sh.box(-1,-1,0,0))
        rows=[dict(id=i,life=[['1900','']],geo=[['1900','',i]],parents=[]) for i in raw]
        def inspect():
            return compare.check(rows,dict(id='A',date='1910-01-01',issues=True),
                lambda h:(raw[h],None),[],None,raw.get,comparison_paths=fixture_paths(raw))
        with patch.object(compare,'water',sh.STRtree([])):
            result=inspect()
            self.assertFalse(result['overlaps'])
            gap,=result['gapRepairs']
            self.assertGreater(gap['km2'],0)
            self.assertEqual(set(gap['owners']),set('ABCD'))
            raw['C']=sh.box(1-1e-13,1,2,2)
            result=inspect()
            self.assertFalse(result['gapRepairs'])
            overlap,=result['overlaps']
            self.assertGreater(overlap['km2'],0)
            self.assertEqual(overlap['peer'],'C')

    def test_subdivision_of_an_enclave_is_not_an_unowned_gap(self):
        import compare
        a,b,c=(0,0),(1,1/3),(3,1)
        outer=[(-1,-1),(4,-1),(4,3),(-1,3),(-1,-1)]
        inner=[a,c,(3,0),a]
        shell=Polygon(outer,[inner])
        self.assertEqual(len(shell.union(Polygon([a,b,c,(3,0)])).interiors),1)
        paths={'A':[list(shell.exterior.coords),inner],'B':[[a,(1,'1/3'),c,(3,0),a]]}
        self.assertEqual(compare._audit_cells(paths,{'B'}),([],[]))
        paths['B']=[[a,(1,'999999999999999999/3000000000000000000'),c,(3,0),a]]
        overlaps,gaps=compare._audit_cells(paths,{'B'})
        self.assertEqual((len(overlaps),len(gaps)),(0,1))
        paths['P']=[outer]
        self.assertEqual(compare._audit_cells(paths,{'B'}),([],[]))

    def test_distinct_exact_cuts_never_share_a_repair_number(self):
        import compare
        a,b,c=(0,0),(1,1/3),(3,0)
        triangle=Polygon([a,b,c])
        identities=[]
        for y in ('1/3','1000000000000000001/3000000000000000000'):
            v=(1,compare.Fraction(y))
            self.assertEqual(float(v[1]),b[1])
            identities.append(compare._cell_identity(triangle,[(a,v),(v,c),(c,a)]))
        self.assertEqual(len(set(compare.issue_numbers(identities))),2)

    def test_scoped_review_uses_dated_exact_vertices_for_shared_edges(self):
        import compare, history_review as scoped
        import shapely as sh
        from history_sources import database
        from contextlib import closing
        a,b,c=(0,0),(1,1/3),(3,1)
        raw={'A':sh.Polygon([a,b,c,(0,2)]),'B':sh.Polygon([a,c,(3,0)])}
        rows=[dict(id=i,life=[['1900','']],geo=[['1900','',i]],parents=[],sources=[]) for i in raw]
        def paths(rev,owner,day):
            self.assertEqual((rev,day),('edition','1910-01-01'))
            return {'A':[[a,(1,'1/3'),c,(0,2),a]],'B':[[a,c,(3,0),a]]}[owner]
        reader=SimpleNamespace(__file__=__file__,PROJECTION_FORMAT='fixture',digest='test',U=1,
            proj=Transformer.from_crs(4326,4326,always_xy=True),shape=lambda h:(raw[h],None),
            original=raw.get,assets=raw,payload=[],lakejs='',edition=lambda *args:None,
            comparison_paths=paths)
        with closing(database(':memory:')) as db,patch.object(compare,'water',sh.STRtree([])):
            for owner in raw:
                result=scoped.query(reader,compare,'edition',rows,dict(id=owner,date='1910-01-01'),db)
                self.assertEqual(result['issues'],[])
        self.assertGreater(raw['A'].intersection(raw['B']).area,0)

    def test_early_review_reports_exact_issue_and_never_caches_incomplete_inventory(self):
        from contextlib import closing
        from history_sources import database
        import compare, history_review as scoped
        import shapely as sh
        raw={'A':sh.box(0,0,2,1),'B':sh.box(1,0,3,1),'C':sh.box(-1,0,0,1)}
        rows=[dict(id=i,life=[['1900','']],geo=[['1900','',i]],parents=[],sources=[]) for i in raw]
        reader=SimpleNamespace(__file__=__file__,PROJECTION_FORMAT='fixture',digest='test',U=1,
            proj=Transformer.from_crs(4326,4326,always_xy=True),shape=lambda h:(raw[h],None),
            original=raw.get,assets=raw,payload=[],lakejs='',edition=lambda *args:None,
            comparison_paths=fixture_paths(raw))
        q=dict(id='A',date='1910-01-01')
        with closing(database(':memory:')) as db,patch.object(compare,'water',sh.STRtree([])):
            previews=[]
            def preview(data):
                self.assertTrue(data['partial'])
                self.assertIsNone(db.execute('SELECT 1 FROM audits').fetchone())
                previews.append(data['issues'][0]['issueNumber'])
            result=scoped.query(reader,compare,'edition',rows,q,db,progress=preview)
            self.assertEqual(previews,[result['issues'][0]['issueNumber']])
            cached=scoped.query(reader,compare,'edition',rows,q,db,lookup_only=True)
            self.assertEqual([a['peer'] for a in cached['arcs']],['C'])
            self.assertNotIn('partial',cached)

    def test_overlap_is_measured_per_original_polygon_not_display(self):
        import compare
        import shapely as sh
        rows=[dict(id=k,base=k,life=[['1900','']],geo=[['1900','',k]],parents=[]) for k in ('AAA','BBB')]
        raw={'AAA':sh.box(0,0,1,1),'BBB':sh.box(1,0,2,1)}
        view={'AAA':sh.box(0,0,1,1),'BBB':sh.box(.9999,0,2,1)}
        q=dict(id='AAA',date='1914-07-31',issues=True)
        def inspect():
            return compare.check(rows,q,lambda h:(view[h],None),[],None,raw.get,comparison_paths=fixture_paths(raw))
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
            return compare.check(rows,dict(id='A',date='1914-07-31',issues=True),lambda h:(view[h],None),[],None,raw.get,comparison_paths=fixture_paths(raw))
        with patch.object(compare,'water',sh.STRtree([])):
            self.assertFalse(any(kind==1 for kind,_ in inspect()['areas']))
            rows.pop()
            self.assertTrue(any(kind==1 for kind,_ in inspect()['areas']))
        rows=[dict(id='P',base='P',life=[['1900','']],geo=[['1900','','P']],parents=[]),
              dict(id='K',base='K',life=[['1900','']],geo=[['1900','','K']],parents=[['1900','','P','explicit']])]
        raw=dict(P=sh.box(0,0,3,3),K=sh.box(1,1,2,2))
        view=dict(P=raw['P'],K=sh.box(2,2,4,4))
        def coverage():
            return compare.check(rows,dict(id='P',date='1914-07-31',issues=True,coverageOnly=True),lambda h:(view[h],None),[],None,raw.get,comparison_paths=fixture_paths(raw))
        self.assertEqual(coverage()['coverageBoxes'],[])
        raw['K']=sh.box(2,2,4,4)
        self.assertEqual(len(coverage()['coverageBoxes']),1)

    def test_modern_border_recommendation_requires_exact_improvement(self):
        import compare
        import shapely as sh
        raw=dict(a=sh.box(0,0,1.01,1),b=sh.box(1,0,2,1),ma=sh.box(0,0,1,1),mb=sh.box(1,0,2,1))
        rows=[dict(id='A',base='A',life=[['1900','']],parents=[],geo=[['1900','1999','a'],['2000','','ma']]),
              dict(id='B',base='B',life=[['1900','']],parents=[],geo=[['1900','1999','b'],['2000','','mb']])]
        reader=self.repair_reader(raw)
        piece=raw['a'].intersection(raw['b'])
        q=dict(id='A',peer='B',date='1901-01-01',kind='overlap',issueNumber=compare.issue_number(piece))
        with patch.object(editing,'nearby',return_value={'ma','mb'}),patch.object(editing,'batch_repair_plan'):
            result=editing.recommend_repair(reader,rows,q,'rev')
            self.assertEqual(result['recommended'],'A')
            batch=editing.recommend_batch(reader,rows,dict(id='A',date=q['date'],items=[q,dict(q,issueNumber='stale')]),'rev')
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
        reader=SimpleNamespace(__file__=__file__,PROJECTION_FORMAT='fixture',digest='test',original=raw.get,shape=lambda h:(raw[h],None),payload=[],lakejs='',edition=lambda *args:None,
                               comparison_paths=fixture_paths(raw),
                               git=['git','-C','library'],proj=Transformer.from_crs(4326,4326,always_xy=True),U=1)
        day='1901-01-01';retained=raw['A'].intersection(raw['B']);gap=sh.box(1,1,2,2)
        repairs=[dict(kind='subtract',id='A',hash='A',source='A',peer='B',date=day,issueNumber=compare.issue_number(retained)),
                 dict(kind='fill',id='A',hash='A',source='A',date=day,issueNumber=compare.issue_number(gap))]
        q=dict(repairs=repairs,display=True)
        make_db=editing.sources.database
        self.enterContext(patch.object(editing.sources,'database',side_effect=lambda:make_db(':memory:')))
        with patch.object(compare,'water',sh.STRtree([])),patch.object(editing,'nearby',return_value=set(raw)),patch.object(editing,'physical_coast',return_value=('c'*64,sh.box(-1,-1,4,4))):
            result=compare.check(rows,dict(id='A',date=day,issues=True),reader.shape,[],None,reader.original,comparison_paths=reader.comparison_paths)
            self.assertEqual(len(result['gapRepairs']),1)
            draft=editing.batch_repair_plan(reader,rows,q,'rev')
            self.assertTrue(shape(draft['shapes']['A']).equals(raw['A'].difference(retained).union(gap)))
            request=dict(q,rev='rev:rev',faceGeneration=0,repairs=[{k:v for k,v in op.items() if k!='hash'} for op in repairs])
            with patch('world_faces.handle',side_effect=[dict(stamp='approved'),dict(localSaved=True)]) as save:
                preview=editing.handle(reader,'/preview',request,rows,'rev','rev')
                self.assertEqual(len(preview['targets']),2)
                self.assertEqual(len(preview['repairAreas']),2)
                approved=dict(request,stamp=preview['stamp'],reason='review',approval=dict(confirmed=True,stamp=preview['stamp'],visual=dict(reference='frame',sha256='d'*64)))
                self.assertTrue(editing.handle(reader,'/save',approved,rows,'rev','rev')['localSaved'])
                self.assertEqual(save.call_args.args[2]['faceAction'],'territories')
                self.assertEqual(len(save.call_args.args[2]['territories']),2)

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
        reader=self.repair_reader({'a':g,'b':other})
        rows=[dict(id='A',geo=[['1900','1909','a'],['1910','','a']],life=[['1900','']],parents=[],sources=[]),
              dict(id='B',geo=[['1900','','b']],life=[['1900','']],parents=[],sources=[])]
        q=dict(id='A',date='1901-01-01',hash='a',subtract=dict(peer='B',issueNumber=compare.issue_number(piece)))
        draft,_=editing.subtraction_plan(reader,rows,q,g,'rev')
        self.assertEqual(len(draft['targets']),2)
        self.assertEqual(set(draft['shapes']),{'a'})
        changed=shape(draft['shapes']['a'])
        self.assertTrue(changed.equals(g.difference(piece)))
        self.assertEqual(changed.intersection(other).area,pieces[1].area)
        reverse,_=editing.subtraction_plan(reader,rows,dict(q,id='B',hash='b',subtract=dict(peer='A',issueNumber=q['subtract']['issueNumber'])),other,'rev')
        self.assertTrue(shape(reverse['shapes']['b']).equals(other.difference(piece)))
        with self.assertRaisesRegex(ValueError,'모든 사용 기간'):
            editing.subtraction_plan(reader,rows,dict(q,selected=[draft['targets'][0]['key']]),g,'rev')


if __name__ == '__main__':
    unittest.main()
