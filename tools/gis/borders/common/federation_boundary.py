"""Immutable edition identities and boundary coverage for face import."""
from contextlib import closing
import sqlite3

USSR = 'state:soviet-union'


def endpoints(recipe):
    # Two identical uses cancel, including reversed and partially shared runs.
    result = set()
    for part in recipe:
        for ring in part:
            for version, i, j in ring:
                for offset in (i, j):
                    key = (version, offset)
                    if key in result:
                        result.remove(key)
                    else:
                        result.add(key)
    return frozenset(result)


def edition_for(revision, parent, db=None):
    if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_alias'").fetchone():
        row=db.execute("SELECT edition FROM face_alias WHERE revision=? AND parent=?",(revision,parent)).fetchone()
        if row:
            return row[0]
    return 'federation:' + parent + ':' + revision



def installed(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='face_scope'").fetchone())


def inspect_period(path, revision, parent, day, point=None):
    from face_ownership import inspect
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        return dict(revision=revision,**inspect(db,edition_for(revision,parent,db),day,point))
