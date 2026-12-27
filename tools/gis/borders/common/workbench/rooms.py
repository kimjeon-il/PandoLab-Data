"""Shared local workspaces. No access to map edits or publication."""
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import date
from pathlib import Path

STORE = Path(__file__).resolve().parents[5] / '.pando-store' / 'workrooms.sqlite'


def text(value, limit=160):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('이름이나 입력 길이를 확인하세요.')
    return value.strip()


def handle(q):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(STORE, timeout=5)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS rooms(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        action = q.get('action', 'list')
        if action == 'list':
            return dict(rooms=[json.loads(row[0]) for row in db.execute('SELECT data FROM rooms ORDER BY rowid')])
        db.execute('BEGIN IMMEDIATE')
        if action == 'create':
            ids = q.get('ids', [])
            if not isinstance(ids, list) or len(ids) > 2000:
                raise ValueError('대상 목록을 확인하세요.')
            room = dict(id=uuid.uuid4().hex, name=text(q['name'], 80), version=1,
                        date=date.fromisoformat(q['date']).isoformat(),
                        ids=list(dict.fromkeys(text(i) for i in ids)), notes={})
        else:
            row = db.execute('SELECT data FROM rooms WHERE id=?', (text(q['id']),)).fetchone()
            if not row:
                raise ValueError('삭제된 작업장입니다.')
            room = json.loads(row[0])
            if action in ('add', 'remove'):
                entity = text(q['entity'])
                ids = room['ids']
                if action == 'add' and entity not in ids:
                    if len(ids) >= 2000:
                        raise ValueError('작업장당 최대 2,000개입니다.')
                    ids.append(entity)
                elif action == 'remove' and entity in ids:
                    ids.remove(entity)
            elif action == 'note':
                key = text(q['key'], 200)
                if room['notes'].get(key, '') != q['previous']:
                    raise ValueError('다른 창에서 메모를 수정했습니다. 내용을 복사한 뒤 다시 여세요.')
                value = q['value']
                if not isinstance(value, str) or len(value) > 4000:
                    raise ValueError('메모는 4,000자까지 저장됩니다.')
                if value:
                    room['notes'][key] = value
                else:
                    room['notes'].pop(key, None)
            elif room['version'] != q.get('version'):
                raise ValueError('작업장이 변경됐습니다. 최신 내용을 확인하세요.')
            elif action == 'delete':
                db.execute('DELETE FROM rooms WHERE id=?', (room['id'],))
                return dict(deleted=room['id'])
            elif action == 'update':
                room.update(name=text(q['name'], 80), date=date.fromisoformat(q['date']).isoformat())
            else:
                raise ValueError('알 수 없는 작업장 명령')
            room['version'] += 1
        db.execute('INSERT OR REPLACE INTO rooms VALUES (?,?)', (room['id'], json.dumps(room, ensure_ascii=False)))
        return room
