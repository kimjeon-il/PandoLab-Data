from pathlib import Path
import os, base64, functools, gzip, hashlib, json, re, subprocess, threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import numpy as np
import shapely as sh
from pyproj import Transformer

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
import os
if (HERE/'review-objects').is_dir():
    os.environ['GIT_ALTERNATE_OBJECT_DIRECTORIES']=os.pathsep.join(filter(None,[str(HERE/'review-objects'),os.environ.get('GIT_ALTERNATE_OBJECT_DIRECTORIES')]))
decoder_lock=threading.Lock()
display=threading.local()
git=['git','-C',LIB]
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
        self.p=subprocess.Popen(git+['cat-file','--batch'],stdin=-1,stdout=-1,creationflags=flags)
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
    def prefetch(self,records):
        missing={p['file'] for r in records for p in r.get('parts') or [r]}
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

    def read(self,r):
        data=b''.join(self.blob(p['file']) for p in r.get('parts') or [r])
        if hashlib.sha256(data).hexdigest()!=r['sha256']:raise ValueError(r['file'])
        return gzip.decompress(data)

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
    rows=[]
    assets={}
    with Reader(rev) as db:
        idx=json.loads(db.blob('index.json'))
        ids={}
        for a in idx['geometryAssets']:
            ids[key(a)]=h=a['contentSha256']
            assets[h]=a
        for entry in idx['entities']:
            content=entry['sha256']
            if content not in descriptors:
                descriptors[content]=catalog_row(json.loads(db.read(entry)))
            row=descriptors[content]
            rows.append({**row,'geo':[dates+[ids[ref]] for dates,ref in row['geo']]})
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
    data=(display.reader if hasattr(display,'reader') else db).read(a)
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
    a=assets[h]
    from boundary_migration import active_geometry
    assembled=active_geometry(h)
    if assembled is not None:return assembled
    if isinstance(a,bytes):
        geo=sh.from_geojson(a)
    else:
        packs.update({p['sha256']:p for p in a.get('arcPacks',[])})
        geo=restore(a)
    return geo

@functools.lru_cache(560)
def shape(h):
    g=sh.transform(original(h),lambda xy:(np.column_stack(proj.transform(*xy.T))/U).astype('f').astype(float))
    return g,encode(g)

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
import history_review as scoped
import history_sources as sources

@functools.lru_cache(128)
def water_candidates(h,modern):
    import compare
    from history_quality import lake_holes
    if compare.water is None:
        compare.water=compare.fixed_water(payload[1],lakejs)
    waters=compare.water
    g=original(h)
    view=shape(h)[0]
    module=sys.modules[__name__]
    def issue(label,poly,fraction):
        return dict(label=f'{label} · 수면 {fraction:.0%}',peer='',
                    bounds=list(scoped.projected(module,poly).bounds))
    notes=[issue('호수 공백 후보',hole,f) for hole,f in lake_holes(g,view,waters)]
    # Same local comparison as the batch coastal-lake audit, with no repairs.
    indices=waters.query(view.boundary,predicate='dwithin',distance=.15)
    inverse=Transformer.from_crs(8857,4326,always_xy=True)
    with closing(sources.database()) as db:
        tree,ids=scoped.bounds_index(db,module,{v:v for v in modern})
    seen={tuple(item['bounds']) for item in notes}
    for k in indices:
        w=waters.geometries[k]
        if w.area<.05 or view.intersection(w).area>=.99*w.area:continue
        clip=sh.transform(w,lambda xy:np.column_stack(inverse.transform(*(xy*U).T))).envelope.buffer(.03).envelope
        peers={ids[j] for j in tree.query(w.envelope.buffer(3))}
        land=sh.union_all([part.intersection(clip) for key in peers
                           for part in sh.get_parts(original(key)) if part.intersects(clip)])
        for gap in sh.get_parts(land.difference(g.intersection(clip))):
            if gap.geom_type!='Polygon' or gap.area<1e-9 or gap.intersects(clip.boundary):continue
            screen=scoped.projected(module,gap)
            if not screen.is_valid or not screen.area:continue
            fraction=screen.intersection(w).area/screen.area
            contact=gap.boundary.intersection(g.boundary).length/gap.length
            if fraction>=.85 and contact>=.25 and screen.bounds not in seen:
                notes.append(issue('해안 연결 수면 공백 후보',gap,fraction))
                seen.add(screen.bounds)
    return notes,len(indices)


def analysis_request(rev,rows,q):
    import compare
    q=dict(q)
    q['referenceRevision']=reference_revision(rev,q.get('referenceRevision'))
    with closing(sources.database()) as conn:
        module=sys.modules[__name__]
        q['rules']=scoped.load_rules(module,conn)
        if q.get('mode')=='changes':return scoped.edits(module,compare,rev,rows,q,conn)
        if q.get('mode')=='arcs':return scoped.related(conn,q['id'],q['peer'],q['date'])
        result=scoped.query(module,compare,rev,rows,q,conn)
        if 'arcs' in result:
            from history_quality import read_inventory
            row=next(o for o in rows if o['id']==q['id'])
            h=compare.active(row['geo'],q['date'])[2]
            path=HERE/'quality-audit.json'
            audit=read_inventory(path,path.stat().st_mtime_ns) if path.is_file() else {}
            covered=audit.get('revision')==rev and h in audit.get('results',{})
            if not covered:
                modern=tuple(sorted({binding[2] for o in rows if compare.active(o['life'],'2026-01-01')
                                     and (binding:=compare.active(o['geo'],'2026-01-01'))}))
                extra,count=water_candidates(h,modern)
                result['issues']=[*result['issues'],*extra]
                result['summary']+=f' · 해안·호안 직접 대조 {count}개 수면 · 후보 {len(extra)}'
            result['waterInventory']=covered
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
    rev,sync=heads()
    current_rev=rev
    q={k:v for k,v in q.items() if k!='previous'}
    if path in ('/preview','/save') and q.get('rev') and not q.get('revision'):
        q['revision']=q['rev'].split(':')[0]
    if path=='/save' and q.get('stamp'):
        # Repeat discovery on the current edition. A stale regional edit must
        # match the same original content and complete set of owners.
        requested=reference_revision(rev,q.get('revision') or q['rev'].split(':')[0])
        if requested!=rev:
            if q['rev']!=requested+':'+requested:raise ValueError('판본 불일치')
            q=dict(q,rev=rev+':'+rev,previous=requested)
    elif path!='/head':rev=reference_revision(rev,q.get('revision'))
    wire_revision=f'{rev}:{rev}'
    if path=='/head':
        check_remote()
        editing.kick(git)
        return dict(workbench=12,rev=wire_revision,syncWarning=sync_error,sync=sync,**editing.local_status(git))
    with lock:
        if path=='/catalog':
            check_remote()
            return {**base_catalog(rev)[0],'rev':wire_revision,'sync':sync}
        if q['rev']!=wire_revision:raise ValueError('review changed')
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
            if path in ('/vertices','/preview','/save','/retry'):
                return editing.handle(sys.modules[__name__],path,q,rows['rows'],rev,current_rev)
            if path=='/review':
                return analysis_request(rev,rows['rows'],q)
            if path=='/shapes':
                out=bytearray()
                for h in dict.fromkeys(q['ids']):
                    if h not in assets:raise ValueError('unknown geometry')
                    b=shape(h)[1]
                    out.extend(len(b).to_bytes(4,'little'))
                    out.extend(b)
                return 'application/octet-stream',out
            if path=='/check':
                import compare
                return compare.check(rows['rows'],q,shape,payload,lakejs,original,edition)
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
        if self.path not in ('/','/map.js','/review','/reference.js','/head','/catalog','/0','/1','/shapes','/check','/difference','/edit.js','/session','/vertices','/preview','/save','/retry'):
            return self.send_error(404)
        try:
            n=int(self.headers.get('Content-Length',0))
            if self.path in ('/save','/retry'):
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
