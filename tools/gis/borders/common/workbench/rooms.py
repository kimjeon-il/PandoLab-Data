"""Shared local workspaces. No access to map edits or publication."""
import base64, gzip, hashlib
from functools import lru_cache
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


WORK = (STORE.parent.parent / 'geography' / '.working').resolve()


# Only local authoring tools register files. HTTP callers can read a
# specific attached revision but cannot supply a pathname or change edits.
def attach_preview(room_id, version, filename, label, revision, stamp):
    path = Path(filename).resolve(strict=True)
    key = path.relative_to(WORK).as_posix()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    packet = _packet(key, digest)
    if packet['stamp'] != stamp or packet['faceAction'] != 'territories':
        raise ValueError('검수 결과 불일치')
    check_regional_occupations(packet)
    with closing(sqlite3.connect(STORE, timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        room = json.loads(db.execute('SELECT data FROM rooms WHERE id=?', (room_id,)).fetchone()[0])
        if room['version'] != version:
            raise ValueError('작업장 변경')
        room['preview'] = dict(label=text(label), digest=digest, file=key, revision=revision)
        room['version'] += 1
        db.execute('UPDATE rooms SET data=? WHERE id=?', (json.dumps(room, ensure_ascii=False), room_id))
        return room['version']


def check_regional_occupations(packet):
    """Only approve a dated overlap where both participants have real area."""
    from datetime import timedelta
    import shapely as sh
    links = []
    for admin in packet.get('definitions', []):
        for period in admin.get('occupation', []):
            if 'regionalOwners' in period and not period['regionalOwners']:
                raise ValueError('지역별 귀속 목록이 비었습니다.')
            for region in period.get('regionalOwners', []):
                start, end = region['validFrom'], region['validTo']
                target = region['territorialOwnerId']
                if (period['phase'] != 'wartime' or not region.get('sourceId') or
                    not region.get('owner', {}).get('name') or
                    target in (admin['id'], period['territorialOwnerId'], period['occupierId']) or
                    not period['validFrom'] <= start <= end <= (period['validTo'] or '9999-12-31')):
                    raise ValueError('지역별 점령 관계 또는 적용일 오류')
                date.fromisoformat(start)
                date.fromisoformat(end)
                links.append((admin['id'], target, start, end))
    if not links:
        return
    ids = {x for a,b,_,_ in links for x in (a,b)}
    rows = [t for t in packet['territories'] if t['id'] in ids]
    geometry = {}
    def polygon(row):
        key = id(row)
        if key not in geometry:
            value = sh.geometry.shape(row['geometry'])
            if value.is_empty or not value.is_valid or value.geom_type not in ('MultiPolygon','Polygon'):
                raise ValueError('Invalid regional territory '+row['id'])
            geometry[key] = value
        return geometry[key]
    # Visit every change in either geometry or permission, including a
    # continuing overlap on the day after a regional permission expires.
    pairs = {(a, b) for a, b, _, _ in links}
    dates = set()
    spans = [(t['start'], t['end']) for t in rows] + [(s,e) for _,_,s,e in links]
    for start, end in spans:
        dates.add(start)
        if end < '9999-12-31':
            dates.add((date.fromisoformat(end) + timedelta(days=1)).isoformat())
    for day in sorted(dates):
        active = {}
        for row in rows:
            if row['start'] <= day <= row['end']:
                active.setdefault(row['id'], []).append(row)
        intersections = {}
        for admin, target in sorted(pairs):
            allowed = sum(a == admin and b == target and s <= day <= e for a,b,s,e in links)
            if not allowed and (admin not in active or target not in active):
                continue
            for owner in (admin, target):
                if len(active.get(owner, [])) != 1:
                    raise ValueError('Missing or duplicate coverage '+owner+' '+day)
            local = polygon(active[admin][0]).intersection(polygon(active[target][0]))
            if not allowed:
                if local.area:
                    raise ValueError('Undeclared occupation intersection '+target+' '+day)
                continue
            if not local.area:
                raise ValueError('Empty occupation intersection '+target+' '+day)
            peers = intersections.setdefault(admin, [])
            if allowed != 1 or any(local.intersection(peer).area for peer in peers):
                raise ValueError('Conflicting regional ownership '+admin+' '+day)
            peers.append(local)


@lru_cache(maxsize=1)
def _packet(key, digest):
    path = (WORK / key).resolve(strict=True)
    if not path.is_relative_to(WORK) or not path.name.endswith('.json.gz'):
        raise ValueError('검수 경로 오류')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('작업장 검수 파일 변경')
    packet = json.loads(gzip.decompress(raw))
    if packet.get('reviewOnly') is not True:
        raise ValueError('검수 전용 파일이 필요합니다.')
    return packet


def preview(q, renderer):
    with closing(sqlite3.connect(STORE, timeout=5)) as db:
        row = db.execute('SELECT data FROM rooms WHERE id=?', (text(q['id']),)).fetchone()
    link = json.loads(row[0]).get('preview') if row else None
    if not link or link['digest'] != q['digest']:
        raise ValueError('작업장 검수안 변경')
    packet = _packet(link['file'], link['digest'])
    items = packet['territories']
    if 'indices' not in q:
        return dict(periods=[[a['id'], a['start'], a['end']] for a in items],
                    definitions=packet['definitions'], exclude=packet.get('excludeAggregate', []),
                    names=packet.get('nameChanges', {}))
    indices = q['indices']
    if not isinstance(indices, list) or len(indices) > len(items):
        raise ValueError('검수 구간 오류')
    import shapely
    result = {}
    for i in set(indices):
        if type(i) is not int or not 0 <= i < len(items):
            raise ValueError('검수 도형 번호 오류')
        geometry = shapely.geometry.shape(items[i]['geometry'])
        body = renderer.encode(renderer.project_geometry(geometry, registered=False))
        result[i] = base64.b64encode(body).decode()
    return result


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
