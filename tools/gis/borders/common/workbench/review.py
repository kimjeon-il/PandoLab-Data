from pathlib import Path
import os, base64, functools, gzip, hashlib, json, re, subprocess, threading, time, traceback, sqlite3, struct, zlib, tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import numpy as np
import shapely as sh
from pyproj import Transformer, __version__ as pyproj_version

CODE=Path(__file__).resolve().parent
HERE=Path.home()/'Downloads/PandoLab-coastlines/history-review'
LIB=str(CODE.parents[4])
PREFIX='assets/data/builtin-world/generated/v1/'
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
lock=threading.RLock()
catalog_lock=threading.Lock()
decoder_lock=threading.Lock()
# Display requests may overlap a long historical analysis. Their revision
# and Git stream must not replace the analysis or migration reader.
display=threading.local()
if (HERE/'review-objects').is_dir():
    os.environ['GIT_ALTERNATE_OBJECT_DIRECTORIES']=os.pathsep.join(filter(None,[str(HERE/'review-objects'),os.environ.get('GIT_ALTERNATE_OBJECT_DIRECTORIES')]))
git=['git','-C',LIB]
LOCAL=Path(os.environ.get('PANDO_REVIEW_DATA', 'D:/dev/worktrees/PandoLab-review-data'))
SOURCE_CACHE=LOCAL/'sources'
CACHE_LIMIT=512*1024*1024
CACHE_FORMAT='review-v1:'+sh.__version__+':'+pyproj_version+':'+hashlib.sha256((Path('D:/dev/PandoLab/src/data/builtin-boundary-arcs.js')).read_bytes()).hexdigest()

@functools.lru_cache(1)
def prepared_db():
    LOCAL.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(LOCAL/'prepared.sqlite',check_same_thread=False,isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('CREATE TABLE IF NOT EXISTS prepared (kind TEXT, hash TEXT, body BLOB NOT NULL, used INTEGER NOT NULL, PRIMARY KEY(kind,hash))')
    return conn

def cache_get(kind,h):
    kind=CACHE_FORMAT+':'+kind
    conn=prepared_db()
    row=conn.execute('SELECT body FROM prepared WHERE kind=? AND hash=?',(kind,h)).fetchone()
    if row:
        conn.execute('UPDATE prepared SET used=? WHERE kind=? AND hash=?',(time.time_ns(),kind,h))
        try:return zlib.decompress(row[0])
        except zlib.error:conn.execute('DELETE FROM prepared WHERE kind=? AND hash=?',(kind,h))
    return None

def cache_keys(kind):
    return {h for h, in prepared_db().execute('SELECT hash FROM prepared WHERE kind=?',(CACHE_FORMAT+':'+kind,))}

def cache_put(kind,h,body):
    prepared_db().execute('INSERT OR REPLACE INTO prepared VALUES (?,?,?,?)',(CACHE_FORMAT+':'+kind,h,zlib.compress(body,1),time.time_ns()))

def trim_cache():
    conn=prepared_db()
    size=conn.execute('SELECT coalesce(sum(length(body)),0) FROM prepared').fetchone()[0]
    if size<=CACHE_LIMIT:return
    victims=[]
    for kind,h,n in conn.execute('SELECT kind,hash,length(body) FROM prepared ORDER BY used'):
        victims.append((kind,h));size-=n
        if size<=CACHE_LIMIT*0.85:break
    conn.executemany('DELETE FROM prepared WHERE kind=? AND hash=?',victims)

def source_path(record):
    name=record['sha256']
    if not re.fullmatch('[a-f0-9]{64}',name):raise ValueError('Invalid source hash')
    # The compressed source is immutable and can be reused across revisions.
    return SOURCE_CACHE/name[:2]/(name+'.gz')

@functools.lru_cache(4)
def stored_objects(rev):
    out=subprocess.check_output(git+['ls-tree','-r','-z',rev,'--',PREFIX],creationflags=flags)
    paths={}
    for row in out.split(b'\0'):
        if not row:continue
        stat,path=row.split(b'\t',1)
        mode,kind,oid=stat.split()
        if kind==b'blob':paths[path.decode('utf8')[len(PREFIX):]]=oid.decode()
    return paths

flags=subprocess.CREATE_NO_WINDOW
WORK='refs/remotes/origin/work/active'
remote_lock=threading.Lock()
last_fetch=0.0
fetching=False
sync_error=None

def update_remote():
    global fetching,last_fetch,sync_error
    try:
        proc=subprocess.run(git+['fetch','--no-tags','origin','refs/heads/work/active:'+WORK],
            capture_output=True,creationflags=flags,timeout=20,
            env={**os.environ,'GIT_TERMINAL_PROMPT':'0'})
        sync_error=None if proc.returncode==0 else '원격 갱신 실패 · 마지막으로 받은 작업판 표시 중'
    except (OSError,subprocess.TimeoutExpired):
        sync_error='원격에 연결할 수 없음 · 마지막으로 받은 작업판 표시 중'
    finally:
        with remote_lock:
            last_fetch=time.monotonic()
            fetching=False

def check_remote():
    global fetching
    with remote_lock:
        if fetching or last_fetch and time.monotonic()-last_fetch<25:
            return
        fetching=True
    threading.Thread(target=update_remote,daemon=True).start()

@functools.lru_cache(8)
def resolve(local,remote):
    if local==remote:return local,'동기화됨'
    ancestor=subprocess.check_output(git+['merge-base',local,remote],creationflags=flags).decode().strip()
    if ancestor==local:return remote,'원격 선행'
    if ancestor==remote:return local,'로컬 선행'
    return local,'분기됨 · 로컬 표시, 원격은 비교 판본에서 선택'

def heads():
    local,remote=subprocess.check_output(git+['rev-parse','refs/heads/work/active',WORK],creationflags=flags).decode().splitlines()
    rev,state=resolve(local,remote)
    return rev,dict(local=local,remote=remote,state=state)

def head():return heads()[0]

class Reader:
    def __init__(self,rev):
        self.rev=rev
        self.prefetched=set()
    def __enter__(self):
        self.p=subprocess.Popen(git+['cat-file','--batch'],stdin=-1,stdout=-1,creationflags=flags,env={**os.environ,'GIT_NO_LAZY_FETCH':'1'})
        return self
    def __exit__(self,*args):
        self.p.stdin.close()
        self.p.stdout.close()
        self.p.wait()
    def blob(self,path):
        self.p.stdin.write(f'{self.rev}:{PREFIX}{path}\n'.encode())
        self.p.stdin.flush()
        line=self.p.stdout.readline()
        if b' blob ' not in line:raise ValueError(line[:180])
        data=self.p.stdout.read(int(line.split()[-1]))
        if self.p.stdout.read(1)!=b'\n':raise ValueError(path)
        return data
    def prefetch(self,records,force=False,paths=()):
        missing={p['file'] for r in records if force or not source_path(r).is_file() for p in r.get('parts') or [r]}
        missing.update(paths)
        missing.difference_update(self.prefetched)
        if not missing:return 0
        objects=stored_objects(self.rev)
        oids=list(dict.fromkeys(objects[path] for path in sorted(missing)))
        env={**os.environ,'GIT_NO_LAZY_FETCH':'1','GIT_TERMINAL_PROMPT':'0'}
        check=subprocess.run(git+['cat-file','--batch-check=%(objectname) %(objecttype)'],input=('\n'.join(oids)+'\n').encode(),capture_output=True,check=True,creationflags=flags,env=env)
        absent=[line.split()[0] for line in check.stdout.decode().splitlines() if line.endswith(' missing')]
        for at in range(0,len(absent),128):
            subprocess.run(git+['-c','fetch.negotiationAlgorithm=noop','fetch','--no-tags','--no-write-fetch-head','--recurse-submodules=no','--filter=blob:none','--stdin','origin'],input=('\n'.join(absent[at:at+128])+'\n').encode(),check=True,creationflags=flags,env=env,capture_output=True)
        self.prefetched.update(missing)
        return len(absent)

    def read_stored(self,r):
        path=source_path(r)
        if path.is_file():
            data=path.read_bytes()
            if hashlib.sha256(data).hexdigest()==r['sha256']:return data
        self.prefetch([r],force=True)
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

@functools.lru_cache(8)
def base_catalog(rev):
    with catalog_lock:
        return read_catalog(rev)


def read_catalog(rev):
    rows=[]
    assets={}
    with Reader(rev) as db:
        db.prefetch([],paths=['index.json'])
        idx=json.loads(db.blob('index.json'))
        ids={}
        for a in idx['geometryAssets']:
            ids[key(a)]=h=a['contentSha256']
            assets[h]=a
        saved=cache_keys('descriptor')
        db.prefetch([entry for entry in idx['entities'] if entry['sha256'] not in descriptors and entry['sha256'] not in saved])
        for entry in idx['entities']:
            content=entry['sha256']
            if content not in descriptors:
                cached=cache_get('descriptor',content)
                if cached is not None:descriptors[content]=json.loads(cached)
                else:
                    descriptors[content]=catalog_row(json.loads(db.read(entry)))
                    cache_put('descriptor',content,json.dumps(descriptors[content],ensure_ascii=False).encode())
            row=descriptors[content]
            rows.append({**row,'geo':[dates+[ids[tuple(ref)]] for dates,ref in row['geo']]})
        if len(descriptors)>2048:
            used={e['sha256'] for e in idx['entities']}
            for content in set(descriptors)-used:del descriptors[content]
    return dict(rev=rev,modern=digest,rows=rows,scopedReview=True),assets

decoder=None
@functools.lru_cache(128)
def pack(h):
    reader=display.reader if hasattr(display,'reader') else db
    records=reader.packs if hasattr(display,'reader') else packs
    encoded=base64.b64encode(reader.read(records[h]))
    with decoder_lock:
        return decode_pack(encoded)


def decode_pack(encoded):
    global decoder
    if decoder is None or decoder.poll() is not None:
        decoder=subprocess.Popen(['node','--input-type=module','-e', '''
import {decodeBoundaryArcPack} from 'file:///D:/dev/PandoLab/src/data/builtin-boundary-arcs.js';
import {createInterface} from 'node:readline';
for await(const line of createInterface({input:process.stdin})){
 const arcs=decodeBoundaryArcPack(Buffer.from(line,'base64'));
 const xy=new Float64Array(arcs.flat(2));
 console.log(JSON.stringify(arcs.map(a=>a.length)));
 process.stdout.write(Buffer.from(xy.buffer));
}
'''],stdin=-1,stdout=-1,creationflags=flags)
    decoder.stdin.write(encoded+b'\n')
    decoder.stdin.flush()
    lengths=json.loads(decoder.stdout.readline())
    buf=decoder.stdout.read(sum(lengths)*16)
    return np.split(np.frombuffer(buf,'<f8').reshape(-1,2),np.cumsum(lengths)[:-1])

def restore(a):
    data=(display.reader if hasattr(display,"reader") else db).read(a)
    if not a.get('arcPacks'):
        return sh.from_geojson(data)
    recipe=json.loads(data)
    refs=recipe['packs']
    arcs=[pack(h) for h in refs]
    def ring(spans):
        pieces=[]
        for p,i,start,end in spans:
            line=arcs[p][i][min(start,end):max(start,end)+1]
            if start>end:line=line[::-1]
            if pieces and not np.array_equal(pieces[-1][-1],line[0]):raise ValueError('Arc discontinuity')
            pieces.append(line[1:] if pieces else line)
        return np.concatenate(pieces)
    polygons=[]
    for poly in recipe['polygons']:
        shell,*holes=map(ring,poly)
        polygons.append(sh.Polygon(shell,holes))
    return sh.MultiPolygon(polygons) if a['type']=='MultiPolygon' else polygons[0]

def encode(g):
    blocks=[]
    for poly in sh.get_parts(g):
        blocks.append([1+len(poly.interiors)])
        for ring in sh.get_rings(poly):
            xy=sh.get_coordinates(ring)
            blocks.extend(([len(xy)],xy.ravel()))
    return np.concatenate(blocks).astype('<f4').tobytes()

@functools.lru_cache(560)
def original(h):
    a=(display.reader.assets if hasattr(display,"reader") else assets)[h]
    from boundary_migration import active_geometry
    assembled=active_geometry(h)
    if assembled is not None:return assembled
    cached=cache_get('original',h)
    if cached is not None:return sh.from_wkb(cached)
    if isinstance(a,bytes):
        geo=sh.from_geojson(a)
    else:
        refs=a.get('arcPacks',[])
        reader=display.reader if hasattr(display,'reader') else db
        records=reader.packs if hasattr(display,'reader') else packs
        reader.prefetch([a,*refs])
        records.update({p['sha256']:p for p in refs})
        geo=restore(a)
    cache_put('original',h,sh.to_wkb(geo))
    return geo

@functools.lru_cache(560)
def shape(h):
    cached=cache_get('projected',h)
    if cached is not None:
        n=struct.unpack_from('<I',cached)[0]
        return sh.from_wkb(cached[4:4+n]),cached[4+n:]
    g=sh.transform(original(h),lambda xy:(np.column_stack(proj.transform(*xy.T))/U).astype('f').astype(float))
    data=encode(g);wkb=sh.to_wkb(g)
    cache_put('projected',h,struct.pack('<I',len(wkb))+wkb+data)
    return g,data

@functools.lru_cache(4)
def revisions(rev):
    lines=subprocess.check_output(git+['log','-n','120','--format=%H%x09%s',rev],creationflags=flags).decode('utf8',errors='replace').splitlines()
    return [dict(zip(('rev','title'),line.split('\t',1))) for line in lines if '\t' in line]

@functools.lru_cache(128)
def reference_revision(rev, requested):
    if not requested or requested==rev:return rev
    if not re.fullmatch('[a-f0-9]{40}',requested):raise ValueError('Invalid revision')
    if not any(subprocess.run(git+['merge-base','--is-ancestor',requested,ref],creationflags=flags).returncode==0 for ref in (rev,WORK,'refs/heads/work/active')):
        raise ValueError('이 판본을 읽을 수 없습니다. 최신 작업판으로 열어 주세요.')
    return requested

@functools.lru_cache(64)
def edition(rev,who,date):
    global db,assets,packs
    prev=db,assets,packs
    try:
        with Reader(rev) as db:
            rows,assets=base_catalog(rev)
            packs={}
            import compare
            row=next((f for f in rows['rows'] if f['id']==who),None)
            binding=row and compare.active(row['geo'],date)
            return original(binding[2]) if binding else None
    finally:
        db,assets,packs=prev

import sys
from contextlib import closing
sys.path.insert(0,str(CODE.parent))
import secrets
TOKEN=secrets.token_hex(32)
import editing
import publication
import history_review as scoped
import history_sources as sources

def analysis_request(rev,rows,q):
    import compare
    q=dict(q)
    q['referenceRevision']=reference_revision(rev,q.get('referenceRevision'))
    if q.get('mode')=='repair-batch':return editing.recommend_batch(sys.modules[__name__],rows,q,rev)
    if q.get('mode')=='repair-recommendation':return editing.recommend_repair(sys.modules[__name__],rows,q,rev)
    with closing(sources.database()) as conn:
        module=sys.modules[__name__]
        q['rules']=scoped.load_rules(module,conn)
        if q.get('mode')=='changes':return scoped.edits(module,compare,rev,rows,q,conn)
        if q.get('mode')=='arcs':return scoped.related(conn,q['id'],q['peer'],q['date'])
        result=scoped.query(module,compare,rev,rows,q,conn)
        return scoped.short(result) if q.get('compact') else result

def request(path,q):
    global db,assets,packs
    if path=='/':return 'text/html',(CODE/'index.html').read_bytes()
    if path=='/map.js':return 'text/javascript',(CODE/'map.js').read_bytes()
    if path=='/reference.js':return 'text/javascript',reference_script
    if path in ['/0','/1']:return 'application/octet-stream',gzip.decompress(payload[int(path[1])])
    if path=='/edit.js':return 'text/javascript',(CODE/'edit.js').read_bytes()
    if path=='/session':
        editing.kick(git)
        return dict(token=TOKEN,**editing.local_status(git))
    if path in ('/publications','/release-preview','/release','/initialize','/presence','/retry'):
        return publication.handle(git,path,q)
    if path=='/draft-shape':
        with closing(editing.journal(git)) as conn:
            row=conn.execute('SELECT payload FROM changesets WHERE record=?',(q['record'],)).fetchone()
        if not row:raise ValueError('저장된 수정이 없습니다.')
        item=json.loads(row[0])
        return 'application/octet-stream',encode(scoped.projected(sys.modules[__name__],sh.geometry.shape(item['shapes'][q['hash']])))
    rev,sync=heads()
    current_rev=rev
    q={k:v for k,v in q.items() if k not in ('previous','authored')}
    if path in ('/preview','/save') and q.get('rev') and not q.get('revision'):
        q['revision']=q['rev'].split(':')[0]
    if path=='/save' and q.get('stamp'):
        # Preserve the exact approved input. The writer compares it to the
        # latest working tree immediately before committing the change.
        requested=reference_revision(rev,q.get('revision') or q['rev'].split(':')[0])
        if requested!=rev:
            if q['rev']!=requested+':'+requested:raise ValueError('판본 불일치')
            rev=requested
            q=dict(q,authored=True)
    elif path!='/head':rev=reference_revision(rev,q.get('revision'))
    wire_revision=f'{rev}:{rev}'
    if path=='/head':
        check_remote()
        editing.kick(git)
        return dict(workbench=20,rev=wire_revision,syncWarning=sync_error,sync=sync,**editing.local_status(git))
    if path=='/catalog':
        check_remote()
        return {**base_catalog(rev)[0],'rev':wire_revision,'sync':sync}
    if q['rev']!=wire_revision:raise ValueError('review changed')
    if path=='/shapes':
        records=base_catalog(rev)[1]
        ids=list(dict.fromkeys(q['ids']))
        if any(h not in records for h in ids):raise ValueError('unknown geometry')
        out=bytearray()
        with Reader(rev) as reader:
            reader.assets=records
            reader.packs={}
            prepared=cache_keys('projected')|cache_keys('original')
            reader.prefetch([record for h in ids if h not in prepared for record in [records[h],*records[h].get('arcPacks',[])]])
            display.reader=reader
            try:
                for h in ids:
                    b=shape(h)[1]
                    out.extend(len(b).to_bytes(4,'little'))
                    out.extend(b)
            finally:
                del display.reader
        trim_cache()
        return 'application/octet-stream',out
    with lock:
        rows,assets=base_catalog(rev)
        old_geometry=None
        if path=='/difference' and q.get('referenceRevision'):
            import compare
            old_rev=reference_revision(current_rev,q['referenceRevision'])
            old_rows,assets=base_catalog(old_rev)
            packs={}
            with Reader(old_rev) as db:
                old_geometry=compare.geometry_at(old_rows['rows'],q['id'],q['before'],shape)
            rows,assets=base_catalog(rev)
        packs={}
        with Reader(rev) as db:
            if path in ('/vertices','/preview','/save'):
                return editing.handle(sys.modules[__name__],path,q,rows['rows'],rev,current_rev)
            if path=='/review':
                return analysis_request(rev,rows['rows'],q)
            if path=='/check':
                import compare
                return compare.check(rows['rows'],{**q,'revision':rev},shape,payload,lakejs,original,edition)
            if path=='/difference':
                import compare
                return compare.difference(rows['rows'],q,shape,old_geometry)
    raise ValueError(path)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(False)
    def do_POST(self):
        self.respond(True)
    def respond(self,post):
        if self.headers.get('Host')!=f'127.0.0.1:{self.server.server_port}' or self.headers.get('Sec-Fetch-Site')=='cross-site':
            return self.send_error(403)
        if self.path not in ('/','/map.js','/review','/reference.js','/head','/catalog','/0','/1','/shapes','/check','/difference','/edit.js','/session','/vertices','/preview','/save','/retry','/publications','/release-preview','/release','/initialize','/presence','/draft-shape'):
            return self.send_error(404)
        try:
            n=int(self.headers.get('Content-Length',0))
            if self.path in ('/save','/retry','/publications','/release-preview','/release','/initialize','/presence','/draft-shape'):
                if not post or self.headers.get('Origin')!='http://'+self.headers['Host'] or not secrets.compare_digest(self.headers.get('X-Review',''),TOKEN):
                    return self.send_error(403)
            if not 0<=n<=2000000 or (n and not post):raise ValueError('invalid size')
            result=request(self.path,json.loads(self.rfile.read(n)) if n else {})
            if isinstance(result,tuple):mime,data=result
            else:mime,data='application/json',json.dumps(result,allow_nan=False).encode()
            self.send_response(200)
            self.send_header('Cache-Control','no-store')
            self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:pass
        except Exception as e:
            if sys.stderr and not isinstance(e,ValueError):traceback.print_exc()
            data=str(e)[:500].encode()
            self.send_response(409)
            self.send_header('Content-Type','text/plain; charset=utf-8')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def log_message(self,*args):pass

if __name__=='__main__':
    ThreadingHTTPServer(('127.0.0.1',int(os.environ.get('PANDO_HISTORY_REVIEW_PORT','8779'))),Handler).serve_forever()
