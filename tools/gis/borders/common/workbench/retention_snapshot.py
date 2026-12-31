"""Selective, lossless transfer into the maintenance transaction."""
import gzip
import hashlib
import re

from retained_packs import compress_packs


_retired = {'extent', 'extent_node', 'extent_rowid', 'extent_parent',
            'bounds', 'dependency', 'vertex', 'run'}
_pieces = {'retained_pack_piece', 'retained_pack_span'}


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def copy_table(src, out, name, sql, replace=False):
    """Keep implicit rowids, including gaps in journal replay order."""
    table = _quote(name)
    columns = [row[1] for row in src.execute(f'PRAGMA table_info({table})')]
    if not re.search(r'\bWITHOUT\s+ROWID\b', sql, re.I):
        used = {c.lower() for c in columns}
        columns.insert(0, next(alias for alias in ('_rowid_', 'rowid', 'oid') if alias not in used))
    fields = ','.join(map(_quote, columns))
    if replace:
        out.execute(f'DELETE FROM {table}')
    rows = src.execute(f'SELECT {fields} FROM {table}')
    args = ','.join('?' for _ in columns)
    out.executemany(f'INSERT INTO {table}({fields}) VALUES({args})', rows)


def _blocks(src, out, protected):
    # Retry packs need the exact physical stream, not just equivalent raw JSON.
    sliced = {r[0] for r in src.execute('SELECT DISTINCT block FROM prepared_slice')}
    receipts = {(sha, size): (sha if encoding == 'identity' else encoded)
                for sha, size, encoding, encoded in src.execute('''
                    SELECT r.sha,r.size,r.encoding,e.encoded FROM block_restore r
                    LEFT JOIN encoded_restore e USING(sha) WHERE r.verified>0''')}
    cold = set()
    for number, sha, size, packed, body in src.execute('SELECT id,sha,size,packed,body FROM block'):
        if number%10000==0:print('Read blocks',number,'verified cold',len(cold),flush=True)
        key = sha, size
        if packed == 3:
            if number in protected or key not in receipts or body:
                raise ValueError(f'Unavailable protected or unverified block {number}')
            cold.add(number)
        elif (packed in (0, 1) and number not in protected and key in receipts
              and (number not in sliced or hashlib.sha256(body).hexdigest() == receipts[key])):
            raw = gzip.decompress(body) if packed else body
            if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                raise ValueError(f'Local block mismatch {number}')
            packed, body = 3, b''
            cold.add(number)
        out.execute('INSERT INTO block VALUES(?,?,?,?,?)', (number, sha, size, packed, body))
    out.executemany('INSERT INTO archived_block(block) VALUES(?)', ((n,) for n in sorted(cold)))
    return cold


def copy_snapshot(src, out, schema, roots):
    """Keep the source snapshot stable. The caller controls both transactions."""
    tables = {name: sql for kind, name, _, sql in schema
              if kind == 'table' and name not in _retired | _pieces}
    for sql in tables.values():
        out.execute(sql)
    cold = _blocks(src, out, set(roots['blocks']))
    for name, sql in tables.items():
        if name in {'block', 'archived_block', 'prepared_pack'}:
            continue
        if name=='change_bodies':
            for number, sha, value in src.execute('SELECT id,sha,body FROM change_bodies'):
                raw=value.encode() if isinstance(value,str) else gzip.decompress(value)
                if hashlib.sha256(raw).hexdigest()!=sha:raise ValueError('Invalid change body')
                encoded=gzip.compress(raw,compresslevel=3,mtime=0) if len(raw)>256 else value
                out.execute('INSERT INTO change_bodies VALUES(?,?,?)',(number,sha,encoded))
        elif name in {'edge', 'ownership'}:
            rows = src.execute('SELECT * FROM ' + name)
            out.executemany('INSERT INTO ' + name + ' VALUES(?,?,?,?,?)',
                            (row for row in rows if row[0] not in cold))
        else:
            copy_table(src, out, name, sql)
    print('Copying sealed packs',flush=True)
    compress_packs(src, out, set(roots['editions']))
    if src.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        copy_table(src, out, 'sqlite_sequence', '', replace=True)
    print('Creating indexes',flush=True)
    for kind, name, table, sql in schema:
        if kind=='index' and name in {'edge_l','edge_r','ownership_date'}:
            continue
        if kind=='view' and name=='change_log':
            sql='CREATE VIEW change_log AS SELECT edition,ordinal,territory_change_text(body) AS body FROM change_entries JOIN change_bodies ON body_id=id'
        if kind in {'index', 'view', 'trigger'} and table not in _retired | _pieces:
            out.execute(sql)
    return cold
