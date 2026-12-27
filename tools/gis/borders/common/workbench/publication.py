"""Selection, overlap warnings and publish/restore commands for the review journal."""
import hashlib
import json
import subprocess
import threading
import time
from contextlib import closing

import editing

# Only the local publisher status uses this lock. Other servers use Git's fast-forward check.
mutex=threading.Lock()
running=False
last_error=None


def same_area(a,b):
    if isinstance(a,str):a=dict(hash=a)
    if isinstance(b,str):b=dict(hash=b)
    if a.get('run') is not None and b.get('run') is not None:
        if a['run']!=b['run']:return False
    elif a['hash']!=b['hash']:return False
    if a.get('ring') is not None and b.get('ring') is not None:
        if a['ring']!=b['ring']:return False
        if all(isinstance(v,int) for v in (a.get('start'),a.get('end'),b.get('start'),b.get('end'))):
            def includes(row,p):
                x,y=row['start'],row['end']
                return x<=p<=y if x<=y else p>=x or p<=y
            return includes(a,b['start']) or includes(b,a['start'])
    return True


def touch(command,q):
    actor=q['actor']
    if not isinstance(actor,str) or not 1<=len(actor)<=80:
        raise ValueError('작업 식별자 오류')
    targets=[item for item in q.get('targets',[]) if item.get('hash')]
    now=int(time.time())
    with closing(editing.journal(command)) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS editing_presence(actor TEXT PRIMARY KEY,expires INTEGER,targets TEXT)')
        db.execute('DELETE FROM editing_presence WHERE expires<=? OR actor=?',(now,actor))
        shared=any(same_area(a,b) for value, in db.execute('SELECT targets FROM editing_presence') for b in json.loads(value) for a in targets)
        if targets:db.execute('INSERT INTO editing_presence VALUES(?,?,?)',(actor,now+45,json.dumps(targets)))
    return dict(shared=shared)


def open_db(command):
    db=editing.journal(command)
    db.execute("""CREATE TABLE IF NOT EXISTS publications (
        event TEXT PRIMARY KEY, parent TEXT, request TEXT UNIQUE, created INTEGER,
        data TEXT NOT NULL, summary TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS release_requests (
        request TEXT PRIMARY KEY, parent TEXT, action TEXT, body TEXT, error TEXT)""")
    return db


def history(db):
    return [dict(json.loads(d),event=e,created=c,summary=s) for e,c,d,s in db.execute(
        'SELECT event,created,data,summary FROM publications ORDER BY rowid DESC')]


def dependency_keys(payload):
    for row in payload['changes']:
        yield row['id'],row['start'],row['end']


def depends_on(new,old):
    if set(dependency_keys(new)).isdisjoint(dependency_keys(old)):return False
    if not new.get('arc') or not old.get('arc'):return True
    def footprint(change):
        arc=change['arc']
        return editing.sh.MultiLineString([arc['before'],arc['after']]).convex_hull
    return footprint(new).intersects(footprint(old))


def plan(action,selected,events,changes,restore=None):
    active=events[0]['records'] if events else []
    if action=='restore':
        target=next((row for row in events if row['event']==restore),None)
        if not target:raise ValueError('복구할 공개판을 선택하세요.')
        return target['records'],target
    if not selected or len(set(selected))!=len(selected) or any(k not in changes for k in selected):
        raise ValueError('수정 묶음을 다시 선택하세요.')
    selection=set(selected)
    if action=='publish':
        if selection.intersection(active):raise ValueError('이미 게시한 수정입니다.')
        unselected=[]
        for k,change in changes.items():
            if k in active:continue
            if k not in selection:
                unselected.append(change)
                continue
            required=[prior['reason'] for prior in unselected if depends_on(change,prior)
                      and any(a.get('hash')!=b.get('hash') for a in change['changes'] for b in prior['changes']
                              if (a['id'],a['start'],a['end'])==(b['id'],b['start'],b['end']))]
            if required:raise ValueError('먼저 확인할 선행 수정 · '+' / '.join(required))
        return [*active,*(k for k in changes if k in selection)],None
    if action!='undo' or not selection.issubset(active):
        raise ValueError('현재 공개판에 없는 수정입니다.')
    affected=[]
    missing=[]
    for key in active:
        if key in selection or any(depends_on(changes[key],prior) for prior in affected):
            affected.append(changes[key])
            if key not in selection:missing.append(changes[key]['reason'])
    if missing:
        raise ValueError('같은 형상에 후속 수정이 있습니다. 함께 선택하세요 · '+' / '.join(missing))
    return [k for k in active if k not in selection],None


def describe(payload):
    return [dict(id=row['id'],start=row['start'],end=row['end'],hash=row['hash']) for row in payload['changes']]


def list_records(db,*,with_paths=False):
    # Keep coordinate arrays and approval evidence out of the picker.
    paths="'$.reason','$.changes','$.arc'" if with_paths else "'$.reason','$.changes'"
    for key,summary,err,revision,created in db.execute(f"""
            SELECT record,json_extract(review_json(payload),{paths}),error,revision,created
            FROM changesets ORDER BY created,rowid"""):
        reason,targets,*arc=json.loads(summary)
        yield key,dict(reason=reason,changes=targets,arc=arc[0] if arc else None),err,revision,created


def settings():
    return json.loads((editing.APP/'config/map-channel.json').read_text(encoding='utf8'))


def catalog(command):
    with closing(open_db(command)) as db:
        events=history(db)
        items=[dict(record=k,reason=p['reason'],targets=describe(p),error=err,revision=rev,created=t//1000000)
               for k,p,err,rev,t in list_records(db)]
        pending=db.execute('SELECT request,error FROM release_requests WHERE parent IS ? ORDER BY rowid DESC LIMIT 1',
                           (events[0]['event'] if events else None,)).fetchone()
    config=settings()
    return dict(events=events,items=items,running=running,error=last_error or (pending and pending[1]),
                retryRequest=pending and pending[0],
                initial=config['initialRevision'] if not events and config['enabled'] else None)


def prepare(command,q):
    with closing(open_db(command)) as db:
        events=history(db)
        current=events[0] if events else None
        if not current:raise ValueError('첫 공개판 연결 전입니다. 기존 사이트를 유지합니다.')
        if q.get('event')!=current['event']:raise ValueError('공개판이 바뀌었습니다. 새 목록에서 확인하세요.')
        changes={k:p for k,p,err,rev,_ in list_records(db,with_paths=True) if rev and not err}
    records,target=plan(q['action'],q.get('selected',[]),events,changes,q.get('restore'))
    diff=set(records)^set(current['records'])
    if not diff:raise ValueError('현재 공개판과 같습니다.')
    if not diff.issubset(changes):raise ValueError('이 판본의 원본 수정 기록을 찾을 수 없습니다.')
    request=dict(parent=current['event'],records=records,target=target and target['event'])
    token=hashlib.sha256(json.dumps(request).encode()).hexdigest()
    added=[k for k in records if k in diff]
    removed=[k for k in current['records'] if k in diff]
    summary={'publish':'게시','restore':'전체 복구','undo':'개별 복구'}[q['action']]
    replay=[] if target else (added if not removed else records)
    with closing(open_db(command)) as db:
        payloads=[json.loads(db.execute('SELECT review_json(payload) FROM changesets WHERE record=?',(k,)).fetchone()[0]) for k in replay]
    return dict(token=token,summary=summary,added=added,removed=removed),dict(
        request=token,previous=current,restore=target,records=records,action=q['action'],
        changes=payloads)


def execute(command,preview,payload):
    global running,last_error
    try:
        result=subprocess.run(['node','tools/data/map-publication.mjs'],cwd=editing.APP,
            input=json.dumps(payload).encode(),capture_output=True,creationflags=editing.sources.CREATE,
            env=editing.review_env(command))
        if result.returncode:
            raise ValueError(result.stderr.decode('utf8','replace')[-900:])
        data=json.loads(result.stdout)
        with closing(open_db(command)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT event FROM publications ORDER BY rowid DESC LIMIT 1').fetchone()
            if current and current[0]==data['event']:return
            if (current[0] if current else None)!=data['parent']:raise ValueError('공개판이 변경됐습니다.')
            db.execute('INSERT INTO publications VALUES(?,?,?,?,?,?)',(
                data['event'],data['parent'],payload['request'],int(time.time()*1000),json.dumps(data),preview['summary']))
    except (ValueError,OSError,KeyError,editing.sqlite3.Error) as exc:
        last_error=str(exc)
        with closing(open_db(command)) as db,db:
            db.execute('UPDATE release_requests SET error=? WHERE request=?',(last_error,payload['request']))
    finally:
        with mutex:running=False


def handle(command,path,q):
    global running,last_error
    if path=='/presence':return touch(command,q)
    if path=='/publications':return catalog(command)
    if path=='/retry':
        editing.kick(command,retry=q.get('record'))
        return editing.local_status(command)
    if path=='/release' and q.get('retryRequest'):
        with closing(open_db(command)) as db:
            row=db.execute('SELECT action,body FROM release_requests WHERE request=?',(q['retryRequest'],)).fetchone()
        if not row:raise ValueError('다시 확인할 요청이 없습니다.')
        path,q=row[0],json.loads(row[1])
    if path=='/initialize':
        initial=catalog(command)['initial']
        if not initial or q.get('initial')!=initial:raise ValueError('첫 공개판 기준을 다시 확인하세요.')
        preview,payload=dict(summary='최초 공개판'),dict(request='initialize',records=[],action='initialize',changes=[])
    else:
        preview,payload=prepare(command,q)
        if path=='/release-preview':return preview
        if q.get('token')!=preview['token']:raise ValueError('게시 범위를 확인하세요.')
    with mutex:
        if running:raise ValueError('공개판 전환 중입니다. 저장은 계속할 수 있습니다.')
        with closing(open_db(command)) as db,db:
            db.execute('INSERT OR IGNORE INTO release_requests(request,parent,action,body) VALUES(?,?,?,?)',
                       (payload['request'],q.get('event'),path,json.dumps(q)))
        running=True
        last_error=None
    threading.Thread(target=execute,args=(command,preview,payload),daemon=True).start()
    return dict(running=True)
