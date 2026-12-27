"""Read archived ownership and shared boundaries for dated inspection."""
from datetime import date
from fractions import Fraction
import json
import zlib

from territorial_faces import locate


def tables(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS face_scope(
        edition TEXT PRIMARY KEY, generation INTEGER NOT NULL, fingerprint TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS face_period(
        edition TEXT, day TEXT, until TEXT, parent TEXT, members TEXT,
        PRIMARY KEY(edition,day)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_owner(
        edition TEXT, face INTEGER, day TEXT, until TEXT, owners TEXT,
        PRIMARY KEY(edition,face,day)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_arc(
        edition TEXT, arc INTEGER, lhs INTEGER, rhs INTEGER, path BLOB,
        west REAL,south REAL,east REAL,north REAL,
        PRIMARY KEY(edition,arc)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_change(
        edition TEXT, generation INTEGER, receipt TEXT NOT NULL,
        PRIMARY KEY(edition,generation)) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS face_variant(
        edition TEXT, arc INTEGER, day TEXT, until TEXT, path BLOB,
        PRIMARY KEY(edition,arc,day)) WITHOUT ROWID;
    """)


def decode(blob):
    return [tuple(Fraction(t) if isinstance(t,str) else t for t in p)
            for p in json.loads(zlib.decompress(blob))]


def period(db, edition, day):
    day=date.fromisoformat(day).isoformat()
    row=db.execute("""SELECT day,until,parent,members,generation FROM face_period
                      JOIN face_scope USING(edition) WHERE edition=? AND day<=? AND until>=?""",
                   (edition,day,day)).fetchone()
    if not row:
        raise ValueError('No face edition for this date')
    return dict(start=row[0],end=row[1],parent=row[2],members=json.loads(row[3]),generation=row[4])


def owners_at(db, edition, day):
    return {face:tuple(json.loads(owners)) for face,owners in db.execute(
        'SELECT face,owners FROM face_owner WHERE edition=? AND day<=? AND until>=?',(edition,day,day))}


def variants(db,edition,day=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='face_variant'").fetchone():
        return {}
    return dict(db.execute('SELECT arc,path FROM face_variant WHERE edition=? AND day<=? AND until>=?',
                           (edition,day,day)))


def near(db,edition,box,day=None):
    west,south,east,north=box
    changes=variants(db,edition,day)
    for arc,l,r,data in db.execute("""SELECT arc,lhs,rhs,path FROM face_arc WHERE edition=?
            AND west<=? AND east>=? AND south<=? AND north>=?""",(edition,east,west,north,south)):
        yield arc,l,r,decode(changes.get(arc,data))


def inspect(db,edition,day,point=None):
    result=period(db,edition,day)
    if point is not None:
        x,y=point
        if not (-180<=x<=180 and -90<=y<=90):
            raise ValueError('Expected WGS84 longitude and latitude')
        segments=((a,b,l,r) for _,l,r,path in near(db,edition,(x,y,180,y),day)
                  for a,b in zip(path,path[1:]))
        faces=locate(segments,point)
        states=owners_at(db,edition,day)
        owners={k for f in faces for k in states.get(f,())}
        parent=result['parent']
        inside=parent in owners
        members=sorted(owners-{parent})
        result['point']=dict(faces=sorted(faces),inside=inside,members=members,
            unassigned=inside and not members,multipleMatches=len(members)>1,
            outsideParent=bool(members) and not inside)
    return result
