"""Incremental, read-only discovery of immutable report and map editions."""
import os
import threading
import gzip
import hashlib
import json
import re
import sqlite3
from geography import region, write_catalog, regional_path, checked
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
CACHE = ROOT / '.pando-cache' / 'history-review'
CREATE = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def git(*args):
    return subprocess.check_output(['git','-C',str(ROOT),*args],creationflags=CREATE)


_remote_lock=threading.Lock()
_remote_reader=None


def remote(op,**fields):
    global _remote_reader
    with _remote_lock:
        if _remote_reader is None or _remote_reader.poll() is not None:
            _remote_reader=subprocess.Popen(['node','tools/data/library-reader.mjs'],
                cwd=os.environ.get('PANDO_CONSUMER_ROOT','D:/dev/PandoLab'),
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        p=_remote_reader
        p.stdin.write(json.dumps(dict(op=op,**fields)).encode()+b'\n')
        p.stdin.flush()
        line=p.stdout.readline()
        if not line:raise ValueError('Remote library reader disconnected')
        message=json.loads(line)
        if 'error' in message:raise ValueError(message['error'])
        data=p.stdout.read(message['size'])
        if len(data)!=message['size']:raise ValueError('Incomplete library resource')
        return data if op=='read' else json.loads(data)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def database(path=None):
    if path is None:
        CACHE.mkdir(parents=True,exist_ok=True)
        path=CACHE/'index.sqlite'
    db=sqlite3.connect(path,timeout=60)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS excluded (edition TEXT,path TEXT,expected TEXT,actual TEXT);
    CREATE TABLE IF NOT EXISTS documents (hash TEXT PRIMARY KEY, body TEXT, description TEXT);
    CREATE TABLE IF NOT EXISTS locations (edition TEXT, path TEXT, hash TEXT, rev TEXT, bytes INTEGER,
        PRIMARY KEY(edition,path));
    CREATE INDEX IF NOT EXISTS by_hash ON locations(hash);
    CREATE TABLE IF NOT EXISTS footprints (hash TEXT PRIMARY KEY, boxes TEXT);
    CREATE TABLE IF NOT EXISTS audit_scopes (hash TEXT PRIMARY KEY, membership BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS audits (hash TEXT PRIMARY KEY, result BLOB);
    CREATE TABLE IF NOT EXISTS arcs (hash TEXT PRIMARY KEY, coordinates BLOB);
    CREATE TABLE IF NOT EXISTS uses_of_arc (hash TEXT, owner TEXT, peer TEXT, start TEXT, end TEXT,
        geom TEXT, other TEXT, direction INTEGER, source TEXT, PRIMARY KEY(hash,owner,peer,start,end,geom,other));
    CREATE INDEX IF NOT EXISTS by_party ON uses_of_arc(owner,peer,start,end);
    """)
    # These tables are derived. Source decisions live outside the cache.
    if not db.execute("SELECT 1 FROM state WHERE k='run-layout' AND v='junctions-v1'").fetchone():
        for name in ('audit_scopes','audits','uses_of_arc','arcs'):
            db.execute('DELETE FROM '+name)
        db.execute("INSERT OR REPLACE INTO state VALUES ('run-layout','junctions-v1')")
        db.commit()
    return db


def audit_reader():
    """No schema setup or writer transaction on a review cache hit."""
    path=CACHE/'index.sqlite'
    if not path.is_file():return None
    db=sqlite3.connect(path.as_uri()+'?mode=ro',timeout=.1,uri=True)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_scopes'").fetchone():
            return db
    except Exception:
        db.close()
        raise
    db.close()
    return None


def describe(data):
    fields={}
    strings=[]
    def walk(obj,depth=0):
        if depth>6 or len(strings)>200:return
        if isinstance(obj,dict):
            for name,val in obj.items():
                if name in ('coordinates','pixels','geometry','rings','vertices','paths','features'):continue
                if name in ('title','name','source','sourceId','url','sourceURL','rights','license','crs',
                        'scale','status','year','validFrom','validTo','date','bbox','rmse','accuracy',
                        'entityId','owner','country','countries','scope','description','georeferenced'):
                    if isinstance(val,(str,int,float,bool,list)) and len(str(val))<=500:fields.setdefault(name,val)
                walk(val,depth+1)
        elif isinstance(obj,list):
            for item in obj[:35]:walk(item,depth+1)
        elif isinstance(obj,str) and len(obj)<500:strings.append(obj)
    walk(data)
    if isinstance(data,dict):
        for key in ('sourceType','sourceFamily','depictedYear','publicationYear'):
            value=data.get(key)
            if isinstance(value,(str,int)) and len(str(value))<=300:fields[key]=value
    fields['_sourceSchema']=3
    return ' '.join(strings)[:6500].casefold(),json.dumps(fields,ensure_ascii=False)


def index_sources(db,rev):
    # Different report owners may keep different bytes at the same path.
    owners=json.loads((ROOT/'geography/.owners.json').read_text(encoding='utf8'))['owners']
    editions={'working':rev,'published':remote('reports'),
              **{k:v['revision'] for k,v in owners.items() if v.get('revision')}}
    result={'updated':0,'metadata':0,'unavailable':[]}
    for edition,r in editions.items():
        key='archive-v3:'+edition
        overrides=owners.get(edition,{}).get('overrides',{})
        identity=sha(json.dumps([r,overrides],sort_keys=True).encode())
        indexed=db.execute('SELECT 1 FROM state WHERE k=? AND v=?',(key,identity)).fetchone()
        if indexed:continue
        entries=remote('index',revision=r)
        for variant in set(overrides.values()):
            table=remote('index',revision=variant)
            for name,source in overrides.items():
                if source!=variant:continue
                if name in table:entries[name]=table[name]
                else:entries.pop(name,None)
        entries={k:v for k,v in entries.items() if k.startswith(('reports/','tools/historical-library/','assets/data/territorial-entities/source/'))}
        if edition=='published':
            write_catalog(ROOT,r,entries)
        db.execute('DELETE FROM locations WHERE edition=?',(edition,))
        db.executemany('INSERT INTO locations VALUES (?,?,?,?,?)',
            ((edition,k,v['sha256'],overrides.get(k,r),v.get('bytes',0)) for k,v in entries.items()))
        db.execute('DELETE FROM excluded WHERE edition=?',(edition,))
        known={row[0] for row in db.execute('SELECT hash FROM documents WHERE description LIKE \'%"_sourceSchema": 3%\' OR description=\'{}\'')}
        for name,m in entries.items():
            h=m['sha256']
            if h in known or not name.endswith('.json') or not 0<m.get('bytes',0)<=98304:continue
            if m.get('encoding') not in ('identity','gzip') or not m.get('stored'):continue
            data=remote('read',revision=overrides.get(name,r),path=name)
            if sha(data)!=h:
                db.execute('INSERT INTO excluded VALUES (?,?,?,?)',(edition,name,h,sha(data)))
                db.execute('DELETE FROM locations WHERE edition=? AND path=?',(edition,name))
                continue
            try:body,desc=describe(json.loads(data))
            except (UnicodeError,json.JSONDecodeError):body,desc='','{}'
            db.execute('INSERT OR REPLACE INTO documents VALUES (?,?,?)',(h,body,desc))
            known.add(h)
            result['metadata']+=1
        db.execute('INSERT OR REPLACE INTO state VALUES (?,?)',(key,identity))
        result['updated']+=1
    for (edition,) in db.execute('SELECT DISTINCT edition FROM locations').fetchall():
        if edition not in editions:
            db.execute('DELETE FROM locations WHERE edition=?',(edition,))
            db.execute('DELETE FROM state WHERE k=?',('archive-v3:'+edition,))
    result['excluded']=db.execute('SELECT count(distinct path) FROM excluded').fetchone()[0]
    result['unique']=db.execute('SELECT count(DISTINCT hash) FROM locations').fetchone()[0]
    db.commit()
    return result


def search(db,words,day='',bbox=None,kind='',limit=6,filters=None):
    terms=[w.casefold() for w in words if w]
    if not terms:return []
    where=' OR '.join(['instr(lower(l.path)||" "||coalesce(d.body,\'\'),?)']*len(terms))
    rows=db.execute('SELECT l.path,l.hash,l.edition,l.rev,d.description,d.body FROM locations l LEFT JOIN documents d ON d.hash=l.hash WHERE '+where+
        " ORDER BY CASE l.edition WHEN 'working' THEN 0 WHEN 'published' THEN 1 ELSE 2 END,l.path",terms)
    seen=set()
    results=[]
    for path,h,edition,revision,fields,body in rows:
        if h in seen:continue
        text=path.casefold()+' '+(body or '')
        if any(str(v).casefold() not in text for v in (filters or []) if v):continue
        ext=Path(path.removesuffix('.gz')).suffix.lstrip('.').lower()
        if kind and kind!=ext:continue
        data=json.loads(fields or '{}')
        box=data.get('bbox')
        known_box=isinstance(box,list) and len(box)==4 and all(isinstance(v,(int,float)) for v in box)
        if bbox and known_box and any(box[i]>bbox[i+2] or bbox[i]>box[i+2] for i in (0,1)):continue
        risk=bool(re.search(r'\bosm\b|openstreetmap|odbl',text))
        year=day[:4]
        category=str(data.get('sourceType','')).casefold()
        reconstruction=category in ('reconstruction','historical-gis','historical-atlas')
        if not category:
            reconstruction=bool(re.search(r'복원도|역사지도집|historical[-_ ](?:atlas|gis)|reconstructed[-_ ]map',text))
        depicted=str(data.get('depictedYear',''))
        dated=bool(year and (depicted==year if depicted else year in text and str(data.get('publicationYear'))!=year))
        vector=ext in ('shp','gpkg','geojson','zip')
        in_period=bool(day and (data.get('validFrom') or data.get('validTo')) and
            str(data.get('validFrom',''))<=day<=str(data.get('validTo') or '9999-12-31'))
        score=10*sum(t in path.casefold() for t in terms)+6*bool(dated)+5*vector+4*bool(data.get('georeferenced'))+3*('/borders/' in path)-50*risk
        score+=8*in_period+4*bool(data.get('status')=='approved')+8*bool(bbox and known_box)
        if year.isdigit():
            y=int(year)
            if reconstruction and not risk and data.get('status')!='rejected':
                score+=14 if y<1850 else 6 if y<1900 else 0
            elif category=='contemporary' and y>=1850:score+=6 if y<1900 else 14
            if (depicted.isdigit() and int(depicted)!=y and not in_period) or (
                (data.get('validFrom') or data.get('validTo')) and not in_period):score-=24
        if data.get('status') in ('provisional','rejected'):score-=3
        seen.add(h)
        results.append((score,dict(path=path,region=region(path),sha256=h,edition=edition,revision=revision,format=ext,
            restricted=risk,reconstruction=reconstruction,metadata=data,extentVerified=bool(known_box))))
    ranked=[v for _,v in sorted(results,key=lambda r:-r[0])]
    families=set()
    first,related=[],[]
    for item in ranked:
        family=str(item['metadata'].get('sourceFamily','')).strip().casefold()
        (related if family and family in families or item['restricted'] or item['metadata'].get('status')=='rejected' else first).append(item)
        if family:families.add(family)
    return (first+related)[:min(limit,40)]

def refresh_geography():
    revision=remote('reports')
    files=remote('index',revision=revision)
    if revision!=remote('reports'):
        raise ValueError('Source channel advanced during regional indexing')
    return write_catalog(ROOT,revision,files)


def source_file(key):
    """Resolve one published source, never an owner's unpublished edits."""
    area=region(key)
    folder=checked(ROOT,area)
    index=folder/'index.json'
    if index.is_symlink():
        raise ValueError('Linked regional index')
    catalog=json.loads(index.read_bytes())
    record=catalog['files'][key]
    location=regional_path(key)
    if location!=record['location']:
        raise ValueError('Regional catalog is stale')
    revision=catalog['revision']
    entry=remote('index',revision=revision)[key]
    if entry['sha256']!=record['sha256'] or entry['bytes']!=record['bytes']:
        raise ValueError('Source identity changed')
    if entry['bytes']>=1024**3:
        raise ValueError('Use the scoped large-source reader for this file')
    root=ROOT/'geography'
    target=root/location
    for part in (target,*target.parents):
        if part==root:break
        if part.is_symlink() or part.is_junction():
            raise ValueError('Linked source path')
    if target.exists():
        if sha(target.read_bytes())!=entry['sha256']:
            raise ValueError('Preserve local changes at '+str(target))
        return target
    data=remote('read',revision=revision,path=key)
    if len(data)!=entry['bytes'] or sha(data)!=entry['sha256']:
        raise ValueError('Source readback failed')
    target.parent.mkdir(parents=True,exist_ok=True)
    import tempfile
    with tempfile.NamedTemporaryFile(dir=target.parent,delete=False) as stream:
        tmp=Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.link(tmp,target)
        finally:
            tmp.unlink(missing_ok=True)
    return target


if __name__ == '__main__':
    import argparse
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--refresh-geography',action='store_true')
    mode.add_argument('--open-source')
    mode.add_argument('--find',nargs='+')
    args=parser.parse_args()
    if args.open_source:
        print(source_file(args.open_source))
    elif args.find:
        for index in sorted((ROOT/'geography').glob('*/*/index.json')):
            if index.parent!=checked(ROOT,index.parent.relative_to(ROOT/'geography').as_posix()) or index.is_symlink():
                raise ValueError('Invalid regional index')
            for key,entry in json.loads(index.read_bytes())['files'].items():
                text=(entry['location']+' '+key).casefold()
                if all(term.casefold() in text for term in args.find):
                    print(entry['location'],key,sep='\t')
    else:
        print(json.dumps(refresh_geography(),indent=2))
