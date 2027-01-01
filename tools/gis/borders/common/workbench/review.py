from pathlib import Path
import errno, socket, sys
import os, base64, functools, gzip, hashlib, json, re, subprocess, threading, time, traceback, sqlite3, struct, zlib, tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CODE=Path(__file__).resolve().parent
sys.path.insert(0,str(CODE.parent))
from workbench import endpoint

if __name__=='__main__' and endpoint.running():
    raise SystemExit(0)

import numpy as np
import shapely as sh
from pyproj import Transformer, __version__ as pyproj_version, proj_version_str

HERE=Path.home()/'Downloads/PandoLab-coastlines/history-review'
LIB=str(CODE.parents[4])
def catalog_root(rev):
    from world_faces import catalog_root as locate
    return locate(LIB,rev)

REFERENCE=HERE/'reference-data'
manifest=json.loads((REFERENCE/'manifest.json').read_text(encoding='utf8'))
digest=manifest['sourceHtmlSha256']
payload=[(REFERENCE/f'{i}.bin.gz').read_bytes() for i in range(2)]
if [hashlib.sha256(x).hexdigest() for x in payload]!=manifest['payloadSha256']:
    raise ValueError('Modern reference geometry changed')
reference_script=(REFERENCE/'reference.js').read_bytes()
if hashlib.sha256(reference_script).hexdigest()!=manifest['referenceScriptSha256']:
    raise ValueError('Modern reference script changed')
lakejs=reference_script.decode('utf8')
U=254000/96
proj=Transformer.from_crs(4326,8857,always_xy=True)
catalog_lock=threading.Lock()
_catalog_flights={}
_catalog_versions={}
_head_lock=threading.Lock()
_known_heads=None
decoder_lock=threading.Lock()
# Display requests may overlap a long historical analysis. Their revision
# and Git stream must not replace the analysis or migration reader.
display=threading.local()
if (HERE/'review-objects').is_dir():
    os.environ['GIT_ALTERNATE_OBJECT_DIRECTORIES']=os.pathsep.join(filter(None,[str(HERE/'review-objects'),os.environ.get('GIT_ALTERNATE_OBJECT_DIRECTORIES')]))
git=['git','-C',LIB]
LOCAL=Path(os.environ.get('PANDO_REVIEW_DATA', 'D:/dev/worktrees/PandoLab-review-data'))
SOURCE_CACHE=LOCAL/'sources'
from storage_limits import cache_bytes
CACHE_LIMIT=cache_bytes['review']*3//4

def cache_connection(db):
    # Reserve room for page headers, the WAL and its shared index.
    if not db.execute('PRAGMA page_count').fetchone()[0]:
        db.execute('PRAGMA auto_vacuum=INCREMENTAL')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    db.execute('PRAGMA wal_autocheckpoint=1024')
    db.execute('PRAGMA journal_size_limit=8388608')
    pages=(cache_bytes['review']-64*1024**2)//db.execute('PRAGMA page_size').fetchone()[0]
    db.execute(f'PRAGMA max_page_count={pages}')

# Metadata readers must not queue behind projection I/O or cache maintenance.
class PreparedReader:
    def __init__(self):
        self.lock=threading.Lock()
        self.db=None

    def run(self,operation,fallback=None):
        with self.lock:
            for attempt in range(2):
                try:
                    if self.db is None:
                        LOCAL.mkdir(parents=True,exist_ok=True)
                        self.db=sqlite3.connect(LOCAL/'prepared.sqlite',timeout=1,check_same_thread=False,isolation_level=None)
                        cache_connection(self.db)
                        self.db.execute('CREATE TABLE IF NOT EXISTS prepared (kind TEXT, hash TEXT, body BLOB NOT NULL, used INTEGER NOT NULL, PRIMARY KEY(kind,hash))')
                    return operation(self.db)
                except sqlite3.OperationalError as error:
                    code=getattr(error,'sqlite_errorcode',0)&255
                    if code not in (sqlite3.SQLITE_IOERR,sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_FULL):raise
                    if self.db is not None:
                        try:self.db.close()
                        except sqlite3.Error:pass
                        self.db=None
                    # Only disposable prepared bytes can miss on contention.
                    if attempt or code!=sqlite3.SQLITE_IOERR:return fallback


_metadata=PreparedReader()
_projection=PreparedReader()
_trim_lock=threading.Lock()
_trim_running=False
_trim_added=0
_trim_remaining=0
_recent={}
_foreground=0


def cache_store(kind):
    return _projection if kind in ('world-topology','projected') else _metadata


def cache_get(kind,h):
    key=(PREPARED[kind],h)
    store=cache_store(kind)
    row=store.run(lambda db:db.execute('SELECT body,used FROM prepared WHERE kind=? AND hash=?',key).fetchone())
    if row is None:return None
    try:body=zlib.decompress(row[0])
    except zlib.error:
        store.run(lambda db:db.execute('DELETE FROM prepared WHERE kind=? AND hash=? AND used=?',(*key,row[1])))
        return None
    now=time.time_ns()
    if now-row[1]>3600_000_000_000:
        with _trim_lock:_recent[key]=now
    return body


def cache_keys(kind):
    return _metadata.run(lambda db:{h for h, in db.execute('SELECT hash FROM prepared WHERE kind=?',(PREPARED[kind],))},set())


def cache_put(kind,h,body):
    global _trim_added
    compressed=zlib.compress(body,1)
    if len(compressed)>16*1024**2:return
    wal=LOCAL/'prepared.sqlite-wal'
    try:
        if wal.stat().st_size>32*1024**2:
            with _trim_lock:_trim_added+=1
            trim_cache()
            return
    except FileNotFoundError:pass
    key=PREPARED[kind],h
    cache_store(kind).run(lambda db:db.execute('INSERT OR REPLACE INTO prepared VALUES (?,?,?,?)',(*key,compressed,time.time_ns())))
    with _trim_lock:_trim_added+=len(compressed)


def _trim_prepared():
    global _trim_running,_trim_remaining,_trim_added
    with _trim_lock:
        touched=dict(_recent)
        added=_trim_added
        _trim_added=0
    try:
        with closing(sqlite3.connect(LOCAL/'prepared.sqlite',timeout=.1)) as db:
            cache_connection(db)
            # Updating "used" rewrote the whole geometry BLOB on a cache hit.
            # Keep session recency in memory and never queue behind a foreground request.
            if (LOCAL/'prepared.sqlite-wal').stat().st_size>32*1024**2:
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            if not added:return
            if _trim_remaining>added:
                _trim_remaining-=added
                return
            size=(db.execute('PRAGMA page_count').fetchone()[0]-db.execute('PRAGMA freelist_count').fetchone()[0])*db.execute('PRAGMA page_size').fetchone()[0]
            if size>CACHE_LIMIT:
                victims=[]
                rows=db.execute('SELECT kind,hash,length(body),used FROM prepared').fetchall()
                size=sum(row[2] for row in rows)
                rows.sort(key=lambda row:max(row[3],touched.get(row[:2],0)))
                for kind,h,n,used in rows:
                    if size<=CACHE_LIMIT*.85:break
                    victims.append((kind,h,used))
                    size-=n
                for at in range(0,len(victims),4):
                    with _trim_lock:
                        if _foreground:
                            _trim_added+=added
                            return
                        batch=[v for v in victims[at:at+4] if _recent.get(v[:2])==touched.get(v[:2])]
                        for v in batch:_recent.pop(v[:2],None)
                    with db:
                        db.executemany('DELETE FROM prepared WHERE kind=? AND hash=? AND used=?',batch)
            db.execute('PRAGMA incremental_vacuum(512)').fetchall()
            db.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            # Periodically reconcile growth from other processes too.
            _trim_remaining=min(max(0,CACHE_LIMIT-size),CACHE_LIMIT//32)
    except sqlite3.OperationalError as error:
        if getattr(error,'sqlite_errorcode',0)&255 not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_IOERR):raise
        with _trim_lock:_trim_added+=added
    finally:
        with _trim_lock:_trim_running=False


def trim_cache():
    global _trim_running
    with _trim_lock:
        if _trim_running or _foreground or not _trim_added:return
        _trim_running=True
    threading.Thread(target=_trim_prepared,daemon=True,name='review-cache-trim').start()


def source_path(record):
    name=record['sha256']
    if not re.fullmatch('[a-f0-9]{64}',name):raise ValueError('Invalid source hash')
    # The compressed source is immutable and can be reused across revisions.
    return SOURCE_CACHE/name[:2]/(name+'.gz')

flags=getattr(subprocess,'CREATE_NO_WINDOW',0)
remote_lock=threading.Lock()
last_fetch=0.0
sync_error=None
_remote_revision=None


def heads():
    global _remote_revision,last_fetch,sync_error
    import world_faces
    with remote_lock:
        local = world_faces.remote('local-status')
        if local:
            if local['pending']:
                world_faces.map_sync.resume_world()
            sync_error = world_faces.map_sync.world_error()
            return local['local'], local
        if time.monotonic()-last_fetch>=25 or not _remote_revision:
            try:
                _remote_revision=world_faces.remote('head')
                sync_error=None
            except (ValueError,OSError) as exc:
                if not _remote_revision:raise
                sync_error=str(exc)
            last_fetch=time.monotonic()
        rev=_remote_revision
        return rev,dict(local=rev,remote=rev,state='remote')


def head():return heads()[0]


class Reader:
    def __init__(self,rev):
        self.rev=rev
        self.prefetched={}
    def __enter__(self):return self
    def __exit__(self,*args):self.prefetched.clear()
    def blob(self,path,expected=None):
        import world_faces
        data=self.prefetched.pop(path,None)
        if data is None:data=world_faces.remote('read',revision=self.rev,path=catalog_root(self.rev)+path)
        if expected and hashlib.sha256(data).hexdigest()!=expected:
            raise ValueError('Catalog content identity mismatch')
        return data
    def prefetch(self,records,force=False,paths=()):
        missing={p['file'] for r in records if force or not source_path(r).is_file() for p in r.get('parts') or [r]}
        missing.update(paths)
        missing.difference_update(self.prefetched)
        if len(missing)>=16:
            import world_faces
            prefix=catalog_root(self.rev)
            world_faces.remote('prefetch',revision=self.rev,path=[prefix+p for p in missing])
        return len(missing)

    def read_stored(self,r):
        path=source_path(r)
        if path.is_file():
            data=path.read_bytes()
            if hashlib.sha256(data).hexdigest()==r['sha256']:return data
        data=b''.join(self.blob(p['file']) for p in r.get('parts') or [r])
        if hashlib.sha256(data).hexdigest()!=r['sha256']:raise ValueError(r['file'])
        path.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as tmp:
            tmp.write(data)
        try:os.replace(tmp.name,path)
        finally:
            if os.path.exists(tmp.name):os.unlink(tmp.name)
        return data

    def read(self,r):
        return gzip.decompress(self.read_stored(r))


def span(r):
    return [r.get('validFrom') or '',r.get('validTo') or '']
def key(r):return r['id'],r['version']



descriptors={}

def catalog_row(country):
    obj=country['identity']
    ident=obj['id']
    t=country['timelineRecords']
    return dict(id=ident,base=obj['properties']['name'],
        sources=[span(b)+[b.get('sourceVersionId','')] for b in country['sourceBindings']],
        occupation=obj['properties'].get('metadata',{}).get('occupationHistory',[]),
        origins=[span(b)+[b['id'].removeprefix('historical-world:lifetimes:').rsplit(':',1)[0]] for b in t['lifetimes']],
        life=list(map(span,t['lifetimes'])),
        names=[span(b)+[b['value'].get('name') or b['value'].get('names',{}).get('ko',{}).get('common')] for b in t['propertyBindings'] if b['property']=='name'],
        parents=[span(b)+[b['parentId'],b.get('coverageMode')] for b in t['parentRelations']],
        geo=[(span(b),key(b['geometryRef'])) for b in t['geometryBindings']])

def _single_flight(key,build):
    from concurrent.futures import Future
    with catalog_lock:
        future=_catalog_flights.get(key)
        if future is None:
            owner=True
            _catalog_flights[key]=future=Future()
        else:owner=False
    if not owner:return future.result()
    try:
        value=build()
        future.set_result(value)
        return value
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with catalog_lock:_catalog_flights.pop(key,None)


def _catalog_version(rev,oid,catalog_id):
    with catalog_lock:
        if catalog_id in _catalog_versions:return _catalog_versions[catalog_id]
    cached=cache_get('territory-catalog',oid)
    if cached is not None:
        rows,assets=json.loads(cached)
    else:
        catalog,assets=read_catalog(rev,oid)
        rows=catalog['rows']
        cache_put('territory-catalog',oid,json.dumps([rows,assets],ensure_ascii=False).encode())
    version=(rows,assets)
    with catalog_lock:
        if len(_catalog_versions)>=6:_catalog_versions.pop(next(iter(_catalog_versions)))
        _catalog_versions[catalog_id]=version
    return version


@functools.lru_cache(16)
def base_catalog(rev):
    import world_faces
    def load():
        oid=world_faces.catalog_objects(LIB,rev)[1]
        catalog_id=CATALOG_FORMAT+':'+oid
        rows,assets=_single_flight(('index',catalog_id),lambda:_catalog_version(rev,oid,catalog_id))
        return dict(rev=rev,modern=digest,rows=rows,scopedReview=True,worldFaces=True,catalogId=catalog_id),assets
    return _single_flight(('revision',rev),load)


def catalog_response(catalog,known):
    # Clients can only use a delta against the exact catalog they retained.
    with catalog_lock:previous=_catalog_versions.get(known) if isinstance(known,str) else None
    if not previous:return catalog
    meta={key:value for key,value in catalog.items() if key!='rows'}
    meta['baseCatalogId']=known
    if known==catalog['catalogId']:return meta
    prior={row['id']:row for row in previous[0]}
    meta['order']=[row['id'] for row in catalog['rows']]
    meta['changes']=[row for row in catalog['rows'] if prior.get(row['id'])!=row]
    return meta


def territorial_assets(idx):
    # Different refs can share bytes. Only a bound ref can be resolved by
    # the face service, even when an unused asset has exactly the same hash.
    bound={key(b['geometryRef']) for b in idx['readIndex']['records']['geometryBindings']
           if b['objectRef']['domain']=='territorial'}
    ids={}
    assets={}
    for a in idx['geometryAssets']:
        if not a.get('topology'):raise ValueError('통합 영토 조각 판본이 필요합니다.')
        ref=key(a)
        if ref in bound:
            ids[ref]=h=a['contentSha256']
            assets.setdefault(h,a)
    return ids,assets

def bind_geometry(row,hashes):
    return {**row,'geo':[v+[h] for (v,_),h in zip(row['geo'],hashes)]}


def read_catalog(rev,oid):
    rows=[]
    # Fetch just the catalog blob. Its name is independent of the 7,000+
    # files under the catalog root. Descriptors are fetched only on misses.
    with Reader(rev) as db:
        idx=json.loads(db.blob('index.json',expected=oid))
        ids,assets=territorial_assets(idx)
        # Local writes are already in the object store. Reuse the same Git pipe
        # for small changes, only planning a bulk fetch on a cold installation.
        unseen=[entry for entry in idx['entities'] if entry['sha256'] not in descriptors]
        if len(unseen)>16:
            saved=cache_keys('descriptor')
            missing=[entry for entry in unseen if entry['sha256'] not in saved]
            if len(missing)>16:db.prefetch(missing)
        for entry in idx['entities']:
            content=entry['sha256']
            prepared=descriptors.get(content)
            if prepared is None:
                cached=cache_get('descriptor',content)
                if cached is not None:row=json.loads(cached)
                else:
                    row=catalog_row(json.loads(db.read(entry)))
                    cache_put('descriptor',content,json.dumps(row,ensure_ascii=False).encode())
            else:row=prepared[0]
            hashes=tuple(ids[tuple(ref)] for _,ref in row['geo'])
            if prepared is None or hashes!=prepared[1]:
                bound=bind_geometry(row,hashes)
                descriptors[content]=prepared=(row,hashes,bound)
            rows.append(prepared[2])
        if len(descriptors)>2048:
            used={e['sha256'] for e in idx['entities']}
            for content in set(descriptors)-used:descriptors.pop(content,None)
    return dict(rev=rev,modern=digest,rows=rows,scopedReview=True,worldFaces=True),assets

def display_outline(g):
    # Dissolve touching pieces only in the display derivative.
    if g.geom_type == 'MultiPolygon' and not g.is_valid:
        parts = sh.get_parts(g)
        # Rounded analytic junctions can collapse to zero-width lines.
        # Keep polygonal area only, without repairing the stored source.
        area = sh.make_valid(parts, method='structure', keep_collapsed=False)
        if not sh.is_empty(area).all():
            return sh.union_all(area)
    return g

def encode(g):
    g = display_outline(g)
    blocks=[]
    for poly in sh.get_parts(g):
        blocks.append([1+len(poly.interiors)])
        for ring in sh.get_rings(poly):
            xy=sh.get_coordinates(ring)
            blocks.extend(([len(xy)],xy.ravel()))
    return np.concatenate(blocks).astype('<f4').tobytes()

def project_geometry(g,*,registered):
    def transform(xy):
        screen=np.column_stack(proj.transform(*xy.T))/U
        return screen.astype('f').astype(float) if registered else screen
    return sh.transform(g,transform)


def prepared_formats():
    # Fingerprint only the value producers. I/O, scheduling, diagnostics and
    # display-review receipts do not affect the bytes in these caches.
    import ast, inspect
    def recipe(kind,*inputs):
        values=[ast.dump(ast.parse(inspect.getsource(v))) if callable(v) else v for v in inputs]
        return kind+':'+hashlib.sha256(json.dumps(values).encode()).hexdigest()

    descriptor=recipe('descriptor',span,key,catalog_row)
    catalog=recipe('territory-catalog',descriptor,territorial_assets,bind_geometry)
    # The registered outline itself is signed by contentSha256. It is read
    # from stored presentation pages, independently of the editing topology.
    original=recipe('world-topology','geojson-wkb-1',sh.__version__,sh.geos_version_string)
    projection=recipe('projected',original,proj.definition,U,pyproj_version,proj_version_str,
                      project_geometry,display_outline,encode)
    return {'descriptor':descriptor,'territory-catalog':catalog,
            'world-topology':original,'projected':projection}


PREPARED=prepared_formats()
PROJECTION_FORMAT=PREPARED['projected']
CATALOG_FORMAT=PREPARED['territory-catalog']
DISPLAY_FORMAT=hashlib.sha256((CATALOG_FORMAT+PROJECTION_FORMAT).encode()).hexdigest()


@functools.lru_cache(560)
def original(h):
    reader=display.reader
    a=reader.assets[h]
    import world_faces
    cached=cache_get('world-topology',h)
    if cached is not None:return sh.from_wkb(cached)
    geo=world_faces.original(reader.rev,a)
    cache_put('world-topology',h,sh.to_wkb(geo))
    return geo

@functools.lru_cache(560)
def shape(h):
    cached=cache_get('projected',h)
    if cached is not None:
        n=struct.unpack_from('<I',cached)[0]
        return sh.from_wkb(cached[4:4+n]),cached[4+n:]
    g=project_geometry(original(h),registered=True)
    data=encode(g);wkb=sh.to_wkb(g)
    cache_put('projected',h,struct.pack('<I',len(wkb))+wkb+data)
    return g,data

@functools.lru_cache(4)
def revisions(rev):
    return [dict(rev=rev,title='Current edition')]


def reference_revision(rev,requested):
    if requested and requested!=rev:raise ValueError('Reload the current edition')
    return rev


@functools.lru_cache(64)
def edition(rev,who,date):
    import compare
    rows,assets=base_catalog(rev)
    row=next((f for f in rows['rows'] if f['id']==who),None)
    binding=row and compare.active(row['geo'],date)
    if not binding:return None
    with reading(rev,assets):
        return original(binding[2])

from contextlib import closing, contextmanager
from types import SimpleNamespace
import secrets
TOKEN=secrets.token_hex(32)
import editing
import publication
import history_review as scoped
import history_sources as sources

# Pin the audit inputs when Python loads the engine, before the first request.
scoped.audit_recipe(editing.compare.__file__,__file__)

@contextmanager
def reading(rev,assets):
    # A comparison may briefly open a second edition inside a review.
    previous=getattr(display,'reader',None)
    display.reader=SimpleNamespace(rev=rev,assets=assets)
    try:yield
    finally:
        if previous is None:del display.reader
        else:display.reader=previous


def comparison_paths(rev,owner,day):
    import world_faces
    return world_faces.call(rev,'comparisonPaths',edits=[],id=owner,date=day)


def cached_review(rev,rows,q):
    # This path must never depend on the mutable Git reader, active assets
    # or the writer's lock. Approval registration stays on the full path.
    import compare,world_faces
    module=sys.modules[__name__]
    query=dict(q,topologyTree=world_faces.topology_tree(rev),referenceRevision=reference_revision(rev,q.get('referenceRevision')),
               rules=scoped.read_rules(module))
    try:
        conn=sources.audit_reader()
        if conn is None:return None
        with closing(conn):
            result=scoped.query(module,compare,rev,rows,query,conn,lookup_only=True)
    except sqlite3.OperationalError as error:
        if getattr(error,'sqlite_errorcode',0)&255 not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED,sqlite3.SQLITE_READONLY):raise
        # A read-only connection cannot recover the WAL. Retry via analysis_request.
        return None
    if result is None:return None
    return scoped.short(result) if q.get('compact') else result


def analysis_request(rev,rows,q,progress=None):
    import compare,world_faces
    q=dict(q)
    q['referenceRevision']=reference_revision(rev,q.get('referenceRevision'))
    if q.get('mode') in ('repair-batch','repair-recommendation'):
        recommend=editing.recommend_batch if q['mode']=='repair-batch' else editing.recommend_repair
        return recommend(sys.modules[__name__],rows,q,rev)
    with closing(sources.database()) as conn:
        module=SimpleNamespace(**dict(vars(sys.modules[__name__]),assets=display.reader.assets))
        q['rules']=scoped.load_rules(module,conn)
        if q.get('mode')=='changes':return scoped.edits(module,compare,rev,rows,q,conn)
        if q.get('mode')=='arcs':return scoped.related(conn,q['id'],q['peer'],q['date'])
        q['topologyTree']=world_faces.topology_tree(rev)
        result=scoped.query(module,compare,rev,rows,q,conn,progress=progress)
        return scoped.short(result) if q.get('compact') else result

@functools.lru_cache(2)
def background(index):
    return gzip.decompress(payload[index])

admitted=set()

def request(path,q,progress=None):
    if path=='/health':return 'text/plain',endpoint.SERVICE
    if path=='/':return 'text/html',(CODE/'index.html').read_bytes()
    if path=='/map.js':return 'text/javascript',(CODE/'map.js').read_bytes()
    if path=='/reference.js':return 'text/javascript',reference_script
    if path in ['/0','/1']:return 'application/octet-stream',background(int(path[1]))
    if path=='/edit.js':return 'text/javascript',(CODE/'edit.js').read_bytes()
    if path=='/rooms':
        import rooms
        if q.get('action')=='preview':
            return rooms.preview(q,sys.modules[__name__])
        return rooms.handle(q)
    if path=='/rooms.js':return 'text/javascript',(CODE/'rooms.js').read_bytes()
    if path=='/session':
        import world_faces
        return dict(token=TOKEN,work=world_faces.map_sync.WORK)
    if path=='/presence':return publication.touch(git,q)
    if path in ('/publications','/release'):
        import world_faces
        rev=head()
        if path=='/publications':
            if q.get('action')=='restoreWork':
                if not world_faces.map_sync.WORK or q.get('work')!=world_faces.map_sync.WORK:
                    raise ValueError('다시 열 작업을 확인하세요.')
                return world_faces.restore_work(rev)
            # Refresh the list, never the selection already confirmed by /release.
            if 'stamps' in q:
                approved=world_faces.edit_base(rev,q.get('revision'))
                return world_faces.publication_list(approved,stamps=q['stamps'])
            return world_faces.publication_list(rev)
        if not q.get('token') or not q.get('revision'):raise ValueError('게시 내역 확인이 필요합니다.')
        approved=world_faces.edit_base(rev,q['revision'])
        return world_faces.store(approved,publish=True,token=q['token'],stamps=q.get('stamps'))
    # A shape request is already bound to the authorized catalog that
    # supplied its hashes. No Git subprocess per immutable batch.
    if path=='/shapes':
        rev=q['revision']
        if q.get('rev')!=f'{rev}:{rev}':raise ValueError('review changed')
        if not rev:raise ValueError('Missing shape revision')
        if rev not in admitted:reference_revision(head(),rev)
        records=base_catalog(rev)[1]
        ids=list(dict.fromkeys(q['ids']))
        if any(h not in records for h in ids):raise ValueError('unknown geometry')
        out=bytearray()
        with reading(rev,records):
            for h in ids:
                b=shape(h)[1]
                out.extend(len(b).to_bytes(4,'little'))
                out.extend(b)
        trim_cache()
        return 'application/octet-stream',out
    if path=='/review' and not (q.get('mode') or q.get('draft') or q.get('fresh')):
        # The catalog already authorized this explicit immutable edition.
        # Unpinned requests still need to resolve the live head.
        requested=q.get('revision')
        rev=requested if requested in admitted else reference_revision(head(),requested)
        if q['rev']!=f'{rev}:{rev}':raise ValueError('review changed')
        hit=cached_review(rev,base_catalog(rev)[0]['rows'],q)
        if hit is not None:return hit
    if path=='/difference' and q.get('revision') in admitted:
        # An open review already holds an immutable, authorized catalog.
        rev=q['revision']
    else:
        rev,sync=heads()
    current_rev=rev
    q={k:v for k,v in q.items() if k not in ('previous','authored')}
    # Keep the reviewed generation bound to its original edition. The face
    # journal checks the approval there, then replays against the live head.
    if path in ('/vertices','/preview','/save','/faces','/catalog'):
        import world_faces
        requested=q.get('revision') or (q.get('rev') or '').split(':')[0]
        rev=world_faces.edit_base(current_rev,requested)
        if q.get('rev') and q['rev']!=f'{rev}:{rev}':raise ValueError('review changed')
    elif path!='/head':rev=reference_revision(rev,q.get('revision'))
    wire_revision=f'{rev}:{rev}'
    if path=='/head':
        import world_faces
        # Head polling can run while a review is reading immutable geometry.
        # Keep its SQLite handle separate from the active archive Reader.
        with closing(world_faces.journal()) as journal:
            generation=world_faces.generation(journal,rev)
            pending=world_faces.pending_keys(journal,rev)
        pending_key=world_faces.digest(pending) if pending else None
        result=dict(workbench=27,displayFormat=DISPLAY_FORMAT,
                    rev=wire_revision,generation=generation,carry=bool(pending),
                    pendingKey=pending_key,syncWarning=sync_error,sync=sync)
        if world_faces.map_sync.WORK:result['transfer']=world_faces.map_sync.status()
        if q.get('rev')==wire_revision and (q.get('generation')!=generation or q.get('pendingKey')!=pending_key):
            result['faceState']=world_faces.snapshot(rev,True,q.get('generation') if q.get('incremental') else 0)
            result['generation']=result['faceState']['generation']
            result['pendingKey']=result['faceState'].get('pendingKey')
            result['carry']=bool(result['pendingKey'])
        return result
    if path=='/catalog':
        import world_faces
        started=time.perf_counter()
        catalog,assets=base_catalog(rev)
        indexed=time.perf_counter()
        state=world_faces.snapshot(rev,rev==current_rev)
        projected=time.perf_counter()
        with catalog_lock:
            if len(admitted)>=32:admitted.clear()
            admitted.add(rev)
        result=catalog_response(catalog,q.get('knownCatalogId'))
        projection_changed=q.get('knownProjection')!=PROJECTION_FORMAT
        if 'rows' in result or 'changes' in result or projection_changed:
            needed=assets if 'rows' in result or projection_changed else {binding[2] for row in result['changes'] for binding in row['geo']}
            result={**result,'prepared':list(cache_keys('projected').intersection(needed))}
        display.timing=(f'catalog;dur={(indexed-started)*1000:.1f}, journal;dur={(projected-indexed)*1000:.1f}, '
                        f'change_set;dur={(time.perf_counter()-projected)*1000:.1f}')
        return {**result,'rev':wire_revision,'sync':sync,'faceState':state,'projection':PROJECTION_FORMAT,'displayFormat':DISPLAY_FORMAT}
    if q['rev']!=wire_revision:raise ValueError('review changed')
    if path=='/faces':
        import world_faces
        return world_faces.display(sys.modules[__name__],rev,q['date'],q.get('ids',[]),latest=rev==current_rev)
    if path in ('/vertices','/preview','/save'):
        if 'faceGeneration' not in q:raise ValueError('편집 세대를 확인하세요.')
        if 'repairs' in q:
            rows,assets=base_catalog(rev)
            with reading(rev,assets):
                return editing.handle(sys.modules[__name__],path,q,rows['rows'],rev,current_rev)
        return editing.handle(sys.modules[__name__],path,q,None,rev,current_rev)
    rows,assets=base_catalog(rev)
    if path=='/difference':
        import compare
        old_rev=reference_revision(current_rev,q.get('referenceRevision'))
        old_rows=base_catalog(old_rev)[0]['rows']
        before=compare.geometry_key(old_rows,q['id'],q['before'],old_rev)
        current=compare.geometry_key(rows['rows'],q['id'],q['date'],rev)
        pair=(q['id'],before,current,PROJECTION_FORMAT)
        return _single_flight(('difference',*pair),lambda:compare.difference(*pair,comparison_paths))
    with reading(rev,assets):
        if path=='/review':
            if q.get('mode') or q.get('draft') or q.get('fresh'):
                return analysis_request(rev,rows['rows'],q,progress if q.get('fresh') and not q.get('mode') else None)
            key=('review',rev,json.dumps(q,sort_keys=True),scoped.key(scoped.read_rules(sys.modules[__name__])))
            return _single_flight(key,lambda:analysis_request(rev,rows['rows'],q,progress))
        if path=='/check':
            import compare
            return compare.check(rows['rows'],{**q,'revision':rev},shape,payload,lakejs,original,
                                 comparison_paths=comparison_paths)
    raise ValueError(path)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(False)
    def do_POST(self):
        self.respond(True)
    def respond(self,post):
        global _foreground
        with _trim_lock:_foreground+=1
        try:return self._respond(post)
        finally:
            with _trim_lock:_foreground-=1
            trim_cache()
    def _respond(self,post):
        if self.headers.get('Host')!=f'127.0.0.1:{self.server.server_port}' or self.headers.get('Sec-Fetch-Site')=='cross-site':
            return self.send_error(403)
        if self.path not in ('/','/health','/rooms','/rooms.js','/map.js','/review','/reference.js','/head','/catalog','/0','/1','/shapes','/faces','/check','/difference','/edit.js','/session','/vertices','/preview','/save','/publications','/release','/presence'):
            return self.send_error(404)
        streaming=False
        def send_row(row):
            nonlocal streaming
            data=json.dumps(row,allow_nan=False).encode()+b'\n'
            if not streaming:
                streaming=True
                self.send_response(200)
                self.send_header('Cache-Control','no-store')
                self.send_header('Content-Type','application/x-ndjson')
                self.send_header('Connection','close')
                self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()

        try:
            n=int(self.headers.get('Content-Length',0))
            if self.path in ('/rooms','/save','/publications','/release','/presence'):
                if not post or self.headers.get('Origin')!='http://'+self.headers['Host'] or not secrets.compare_digest(self.headers.get('X-Review',''),TOKEN):
                    return self.send_error(403)
            if not 0<=n<=2000000 or (n and not post):raise ValueError('invalid size')
            body=json.loads(self.rfile.read(n)) if n else {}
            progressive=self.path=='/review' and self.headers.get('Accept')=='application/x-ndjson'
            def progress(row):
                # A closed preview must not cancel a shared audit for another tab.
                try:send_row(row)
                except ConnectionError:pass
            result=self.server.dispatch(self.path,body,progress if progressive else None)
            if streaming:return send_row(result)
            if isinstance(result,tuple):mime,data=result
            else:mime,data='application/json',json.dumps(result,allow_nan=False).encode()
            self.send_response(200)
            if self.path=='/catalog':self.send_header('Server-Timing',display.timing)
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:pass
        except Exception as e:
            if sys.stderr and not isinstance(e,ValueError):traceback.print_exc()
            if streaming:
                try:send_row({'error':str(e)[:500]})
                except ConnectionError:pass
                return
            message=str(e)
            if isinstance(e,sqlite3.Error):
                message=f"로컬 저장소 오류 [{getattr(e,'sqlite_errorname','SQLite')}] {message}"
            data=message[:500].encode()
            self.send_response(409)
            self.send_header('Content-Type','text/plain; charset=utf-8')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def log_message(self,*args):pass

class ReviewServer(ThreadingHTTPServer):
    # Each open workbench requests the page, scripts and map in parallel.
    request_queue_size=64
    allow_reuse_address=os.name!='nt'
    allow_reuse_port=False

    def __init__(self,*args,**kwargs):
        self.anchor=None
        self.anchor_lock=threading.Lock()
        self.maintenance=None
        self.next_maintenance=time.monotonic()+120
        super().__init__(*args,**kwargs)

    def reset_anchor(self,previous):
        import world_faces
        with self.anchor_lock:
            if self.anchor is not previous:return
            if previous is not None:
                self.anchor=None
                previous.close()
            db=world_faces.journal(check_same_thread=False)
            try:db.execute('SELECT 1 FROM edit_ranges LIMIT 1').fetchone()
            except Exception:
                db.close()
                raise
            self.anchor=db

    def service_actions(self):
        super().service_actions()
        if self.anchor is not None:
            import world_faces
            if Path(str(world_faces.JOURNAL)+'.drain').exists():
                self.release_anchor()
                return
            now=time.monotonic()
            if _foreground:
                self.next_maintenance=max(self.next_maintenance,now+30)
            if now>=self.next_maintenance and not os.environ.get('PANDO_REVIEW_TEST_BRANCH'):
                self.next_maintenance=now+600
                if self.maintenance is not None and self.maintenance.poll() is None:return
                from editing import APP
                tool=APP/'tools/data/territory-maintenance.mjs'
                if not tool.is_file() or any(Path(str(world_faces.JOURNAL)+s).exists()
                                            for s in ('.retained','.rollback','.compact')):return
                try:
                    self.maintenance=subprocess.Popen(['node',str(tool),'idle',LIB,str(APP)],cwd=APP,
                        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                except OSError as exc:
                    print('Territory maintenance pending:',exc,file=sys.stderr)

    def release_anchor(self):
        with self.anchor_lock:
            if self.anchor is not None:
                self.anchor.close()
                self.anchor=None

    def server_close(self):
        super().server_close()
        self.release_anchor()

    def dispatch(self,path,body,progress):
        if path not in ('/head','/catalog'):return request(path,body,progress)
        if self.anchor is None:self.reset_anchor(None)
        previous=self.anchor
        try:return request(path,body,progress)
        except sqlite3.OperationalError as error:
            if getattr(error,'sqlite_errorcode',0)&255!=sqlite3.SQLITE_IOERR:raise
        # Drop a stale WAL handle once per failed generation, never replay edits.
        self.reset_anchor(previous)
        return request(path,body,progress)

    def server_bind(self):
        if os.name=='nt':
            self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        super().server_bind()

def serve():
    # Two launchers can both pass the initial probe before either binds.
    try:
        server=ReviewServer(endpoint.ADDRESS,Handler)
    except OSError as error:
        occupied=error.errno in (errno.EADDRINUSE,errno.EACCES) or getattr(error,'winerror',None) in (10048,10013)
        if occupied and endpoint.running():
            return
        raise
    # Keep the WAL open without a transaction. A short-lived catalog reader
    # must not become the last connection and checkpoint other editors' writes.
    with server:
        server.reset_anchor(None)
        server.serve_forever()

if __name__=='__main__':
    serve()
