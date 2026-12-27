"""Local advisory presence for shared territorial edits."""
from contextlib import closing
import json
import time

import world_faces


def same_area(a,b):
    for kind in ('edge','face'):
        if a.get(kind) and b.get(kind):
            return a[kind]==b[kind]
    return a.get('id')==b.get('id')


def touch(command,q):
    actor=q['actor']
    if not isinstance(actor,str) or not 1<=len(actor)<=80:
        raise ValueError('작업 식별자 오류')
    targets=[item for item in q.get('targets',[]) if item.get('id')]
    now=int(time.time())
    with closing(world_faces.journal()) as db,db:
        db.execute('CREATE TABLE IF NOT EXISTS editing_presence(actor TEXT PRIMARY KEY,expires INTEGER,targets TEXT)')
        db.execute('DELETE FROM editing_presence WHERE expires<=? OR actor=?',(now,actor))
        shared=any(same_area(a,b) for value, in db.execute('SELECT targets FROM editing_presence') for b in json.loads(value) for a in targets)
        if targets:db.execute('INSERT INTO editing_presence VALUES(?,?,?)',(actor,now+45,json.dumps(targets)))
    return dict(shared=shared)
