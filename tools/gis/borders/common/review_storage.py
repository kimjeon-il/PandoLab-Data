"""Compact workbench relations. SQL views expose the original logical rows."""
from hashlib import sha256
import zlib


def codecs(db):
    db.create_function('pack_boxes', 1, lambda s: zlib.compress(s.encode(), 1), deterministic=True)
    db.create_function('unpack_boxes', 1, lambda b: zlib.decompress(b).decode(), deterministic=True)


def _kind(db, name):
    row = db.execute("SELECT type FROM sqlite_master WHERE name=?", (name,)).fetchone()
    return row and row[0]


def _convert(db, name, order, create):
    # Only fixed schema identifiers from this module are interpolated.
    if _kind(db, name) == 'view':
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        kind = _kind(db, name)
        if kind == 'view':
            return
        if kind:
            db.execute(f'ALTER TABLE {name} RENAME TO old_{name}')
        create()
        if kind:
            db.execute(f'INSERT INTO {name} SELECT * FROM old_{name}')
            def fingerprint(table):
                h = sha256()
                for row in db.execute(f'SELECT * FROM {table} ORDER BY {order}'):
                    h.update(repr(row).encode())
                return h.digest()
            if fingerprint(name) != fingerprint('old_' + name):
                raise ValueError('Conversion changed rows in ' + name)
            db.execute(f'DROP TABLE old_{name}')


def relationships(db, name):
    # Intern immutable hashes once. Keep both traversal directions indexed.
    if name == 'boundary_use':
        columns = 'version content first last'.split()
        hashes = {'version', 'content'}
        key = 'version,content,first,last'
        index = 'content'
    elif name == 'uses_of_arc':
        columns = 'hash owner peer start end geom other direction source'.split()
        hashes = {'hash', 'geom', 'other'}
        key = 'hash,owner,peer,start,end,geom,other'
        index = 'owner,peer,start,end'
    else:
        raise ValueError(name)

    def create():
        db.execute('CREATE TABLE IF NOT EXISTS arc_hashes(id INTEGER PRIMARY KEY, value TEXT UNIQUE NOT NULL)')
        fields, select, joins, inserts, values = [], [], [], [], []
        for col in columns:
            if col in hashes:
                fields.append(f'{col} INTEGER NOT NULL REFERENCES arc_hashes(id)')
                select.append(f'h_{col}.value AS {col}')
                joins.append(f'JOIN arc_hashes h_{col} ON h_{col}.id=r.{col}')
                # The caller may use OR REPLACE. Never replace a referenced ID.
                inserts.append(f'INSERT INTO arc_hashes(value) SELECT NEW.{col} WHERE NOT EXISTS '
                               f'(SELECT 1 FROM arc_hashes WHERE value=NEW.{col});')
                values.append(f'(SELECT id FROM arc_hashes WHERE value=NEW.{col})')
            else:
                fields.append(col + (' INTEGER' if col in ('direction','first','last') else ' TEXT'))
                select.append('r.' + col)
                values.append('NEW.' + col)
        db.execute(f'CREATE TABLE {name}_rows({",".join(fields)},PRIMARY KEY({key})) WITHOUT ROWID')
        db.execute(f'CREATE INDEX {name}_lookup ON {name}_rows({index})')
        db.execute(f'CREATE VIEW {name} AS SELECT {",".join(select)} FROM {name}_rows r {" ".join(joins)}')
        db.execute(f'''CREATE TRIGGER {name}_add INSTEAD OF INSERT ON {name} BEGIN
            {" ".join(inserts)}
            INSERT INTO {name}_rows VALUES ({",".join(values)});
        END''')
    _convert(db, name, key, create)


def payloads(db, name):
    # Match on indexed length and prefix, then compare every byte. This also
    # supports raw SQLite connections used by the face editor.
    fields, key, body = {
        'face_arc': ('edition TEXT,arc INTEGER,lhs INTEGER,rhs INTEGER,path INTEGER,west REAL,south REAL,east REAL,north REAL','edition,arc','path'),
        'footprints': ('hash TEXT,boxes INTEGER','hash','boxes'),
        'audits': ('hash TEXT,result INTEGER','hash','result'),
        'edit_ranges': ('rev TEXT,generation INTEGER,stamp TEXT,ranges INTEGER','rev,generation','ranges'),
    }[name]
    def create():
        pool = name + '_values'
        rows = name + '_rows'
        db.execute(f'CREATE TABLE {pool}(id INTEGER PRIMARY KEY, data NOT NULL)')
        db.execute(f'CREATE INDEX {pool}_match ON {pool}(length(data),substr(data,1,24))')
        db.execute(f'CREATE TABLE {rows}({fields},PRIMARY KEY({key}),FOREIGN KEY({body}) REFERENCES {pool}(id)) WITHOUT ROWID')
        db.execute(f'CREATE INDEX {rows}_refs ON {rows}({body})')
        if name == 'edit_ranges':
            db.execute('CREATE INDEX edit_ranges_stamp ON edit_ranges_rows(rev,stamp)')
        columns = [field.split()[0] for field in fields.split(',')]
        value = 'unpack_boxes(p.data)' if name == 'footprints' else 'p.data'
        raw = 'pack_boxes(NEW.boxes)' if name == 'footprints' else 'NEW.' + body
        select = ','.join(f'{value} AS {c}' if c == body else 'r.' + c for c in columns)
        db.execute(f'CREATE VIEW {name} AS SELECT {select} FROM {rows} r JOIN {pool} p ON p.id=r.{body}')
        match = (f'SELECT id FROM {pool} WHERE length(data)=length({raw}) '
                 f'AND substr(data,1,24)=substr({raw},1,24) AND data={raw}')
        intern = f'INSERT INTO {pool}(data) SELECT {raw} WHERE NOT EXISTS ({match});'
        values = ','.join(f'({match})' if c == body else 'NEW.'+c for c in columns)
        replace = f'ON CONFLICT({key}) DO UPDATE SET {body}=excluded.{body}' if name in ('audits','footprints') else ''
        db.execute(f'''CREATE TRIGGER {name}_add INSTEAD OF INSERT ON {name} BEGIN
            {intern}
            INSERT INTO {rows} VALUES ({values}) {replace};
        END''')
        if name == 'face_arc':
            db.execute(f'''CREATE TRIGGER face_arc_path INSTEAD OF UPDATE OF path ON face_arc BEGIN
                {intern}
                UPDATE face_arc_rows SET path=({match}) WHERE edition=OLD.edition AND arc=OLD.arc;
            END''')
            db.execute('''CREATE TRIGGER face_arc_bounds INSTEAD OF UPDATE OF west,south,east,north ON face_arc BEGIN
                UPDATE face_arc_rows SET west=NEW.west,south=NEW.south,east=NEW.east,north=NEW.north
                WHERE edition=OLD.edition AND arc=OLD.arc;
            END''')
        for event in ('DELETE', 'UPDATE'):
            db.execute(f'''CREATE TRIGGER {rows}_gc_{event} AFTER {event} ON {rows} BEGIN
                DELETE FROM {pool} WHERE id=OLD.{body} AND NOT EXISTS
                    (SELECT 1 FROM {rows} WHERE {body}=OLD.{body});
            END''')
    _convert(db, name, key, create)
