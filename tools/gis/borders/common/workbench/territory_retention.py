"""Selective rebuild. Original DB serves readers until the guarded handoff."""
import json, shutil, sqlite3, subprocess, sys, time
from contextlib import closing, nullcontext
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from storage_limits import APP, reserve_space, _check_path, _receipt, drain_readers, finish_retention
from retention_snapshot import copy_snapshot, copy_table, _retired
JOURNAL=Path(__file__).resolve().parents[5]/'.pando-store'/'world-face-edits.sqlite'

def emit(**fields):
    print(json.dumps(fields),flush=True)

def selection():
    return json.loads(subprocess.check_output(['node','tools/data/faces.mjs','retention-roots'],cwd=APP,timeout=180))

def catalog(db):
    return list(db.execute("""SELECT type,name,tbl_name,sql FROM sqlite_master
        WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'retention_dirty%'
        ORDER BY rowid"""))

def tracker(db,tables,enable):
    db.execute('BEGIN IMMEDIATE')
    try:
        db.execute('CREATE TABLE IF NOT EXISTS retention_dirty(name TEXT PRIMARY KEY) WITHOUT ROWID')
        for table in tables:
            if not table.isidentifier():raise ValueError('Unexpected table name')
            for event in ('INSERT','DELETE','UPDATE'):
                key='retention_dirty_'+event+'_'+table
                if enable:
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS {key} AFTER {event} ON "{table}"
                      WHEN NOT EXISTS (SELECT 1 FROM retention_dirty WHERE name='{table}')
                      BEGIN INSERT OR IGNORE INTO retention_dirty VALUES('{table}'); END""")
                else:db.execute('DROP TRIGGER IF EXISTS '+key)
        db.execute('DELETE FROM retention_dirty' if enable else 'DROP TABLE retention_dirty')
        db.commit()
    except BaseException:
        db.rollback()
        raise

def validate(out,src,roots,archived):
    out.execute('PRAGMA mmap_size=16106127360')
    if out.execute('PRAGMA foreign_key_check').fetchone():raise ValueError('Dangling references')
    if out.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Invalid selective copy')
    if set(roots['blocks']) & archived:raise ValueError('Active block evicted')
    for ed in roots['editions']:
        sql='SELECT path,block FROM edition_member WHERE edition=? ORDER BY path'
        if list(src.execute(sql,(ed,)))!=list(out.execute(sql,(ed,))):
            raise ValueError('Protected edition changed')
    for name in ('block','object','version','lineage','member','member_origin','prepared_pack','prepared_slice',
                 'change_entries','number_grant','allocation','counter','edit_parts','edit_blocks'):
        if src.execute('SELECT count(*) FROM '+name).fetchone()!=out.execute('SELECT count(*) FROM '+name).fetchone():
            raise ValueError('Lost rows in '+name)

def refresh(db,target,tables,archived):
    # Pin a WAL snapshot before clearing its notifications. A writer arriving
    # after the commit belongs entirely to the next pass, including FK parents.
    path=db.execute('PRAGMA database_list').fetchone()[2]
    with (closing(sqlite3.connect(Path(path).as_uri()+'?mode=ro',uri=True)) if path else nullcontext(db)) as snapshot:
        db.execute('BEGIN IMMEDIATE')
        dirty={name for name, in db.execute('SELECT name FROM retention_dirty')}
        if path and dirty:
            snapshot.execute('BEGIN')
            snapshot.execute('SELECT count(*) FROM retention_dirty').fetchone()
        db.execute('DELETE FROM retention_dirty')
        db.commit()
        if dirty:replay(snapshot,target,tables,dirty)

def replay(db,target,tables,dirty):
    emit(catch_up=sorted(dirty))
    if dirty & {'archived_block','retained_pack_piece','retained_pack_span'}:
        raise RuntimeError('Changed cold storage during handoff')
    changed=set(dirty)
    with closing(sqlite3.connect(target)) as out, out:
        out.execute('PRAGMA foreign_keys=OFF')
        if not db.in_transaction:db.execute('BEGIN')
        try:
            # Existing world members are immutable. Catch up appended editions
            # without copying historical tables or recalculating geometry.
            top=out.execute('SELECT max(id) FROM edition').fetchone()[0]
            high=out.execute('SELECT max(id) FROM block').fetchone()[0]
            if dirty & {'block','edge','ownership'}:
                if db.execute('SELECT count(*) FROM block WHERE id<=?',(high,)).fetchone()!=out.execute('SELECT count(*) FROM block').fetchone():
                    raise ValueError('Concurrent block removal')
                for name,column in [('block','id'),('edge','block'),('ownership','block')]:
                    out.executemany('INSERT INTO '+name+' VALUES(?,?,?,?,?)',db.execute('SELECT * FROM '+name+' WHERE '+column+'>?',(high,)))
            if 'edition' in dirty:
                out.executemany('INSERT INTO edition SELECT ?,?,?',db.execute('SELECT * FROM edition WHERE id>?',(top,)))
            for name in ('member','member_origin','version','change_entries','territory_operation'):
                if name not in dirty:continue
                out.execute('DELETE FROM '+name+' WHERE edition>?',(top,))
                rows=db.execute('SELECT * FROM '+name+' WHERE edition>?',(top,))
                out.executemany('INSERT INTO '+name+' VALUES('+','.join('?' for _ in rows.description)+')',rows)
            if 'change_bodies' in dirty:
                last=out.execute('SELECT coalesce(max(id),0) FROM change_bodies').fetchone()[0]
                out.executemany('INSERT INTO change_bodies VALUES(?,?,?)',db.execute('SELECT * FROM change_bodies WHERE id>?',(last,)))
            if dirty & {'prepared_pack','prepared_edition','prepared_slice'}:
                current={e for e, in db.execute('SELECT edition FROM prepared_edition')}
                previous={e for e, in out.execute('SELECT edition FROM prepared_edition')}
                for e in previous-current:
                    for name in ('retained_pack_span','prepared_slice','prepared_pack','prepared_edition'):
                        out.execute('DELETE FROM '+name+' WHERE edition=?',(e,))
                for e in current-previous:
                    for name in ('prepared_edition','prepared_pack','prepared_slice'):
                        rows=db.execute('SELECT * FROM '+name+' WHERE edition=?',(e,))
                        out.executemany('INSERT INTO '+name+' VALUES('+','.join('?' for _ in rows.description)+')',rows)
            dirty-=set('block edge ownership edition member member_origin version change_entries change_bodies territory_operation prepared_pack prepared_slice prepared_edition'.split())
            if 'edit_ranges_rows' in dirty:dirty.add('edit_ranges_values')
            for name in sorted(dirty,key=lambda key:key=='edit_ranges_values'):
                copy_table(db,out,name,tables[name],True)
            if 'object' in dirty:copy_table(db,out,'sqlite_sequence','',True)
        finally:db.commit()
        # The full snapshot was already checked. Restrict subsequent FK probes
        # to changed relationships, including children of replaced parents.
        for name in tables:
            parents={r[2] for r in out.execute(f'PRAGMA foreign_key_list("{name}")')}
            if parents and (name in changed or changed & parents):
                if out.execute(f'PRAGMA foreign_key_check("{name}")').fetchone():
                    raise ValueError('Concurrent update incomplete: '+name)

def repin(db,target,archived,roots):
    needed=set(roots['blocks']) & archived
    if not needed:return
    with closing(sqlite3.connect(target)) as out, out:
        for block in needed:
            packed,body=db.execute('SELECT packed,body FROM block WHERE id=?',(block,)).fetchone()
            if packed==3:raise ValueError('Newly protected page unavailable')
            out.execute('UPDATE block SET packed=?,body=? WHERE id=?',(packed,body,block))
            out.execute('DELETE FROM archived_block WHERE block=?',(block,))
            for name in ('edge','ownership'):
                out.executemany('INSERT INTO '+name+' VALUES(?,?,?,?,?)',db.execute('SELECT * FROM '+name+' WHERE block=?',(block,)))
    archived.difference_update(needed)

def rebuild(path):
    _check_path(path)
    target=Path(str(path)+'.retained')
    before=path.stat().st_size
    if shutil.disk_usage(path.parent).free < before+5*1024**3:
        raise OSError('Insufficient compaction headroom')
    if any(Path(str(target)+s).exists() for s in ('-wal','-shm','-journal')):
        raise RuntimeError('Unresolved retention sidecar')
    with reserve_space(path.parent, before, "territory retention"):
        return _rebuild(path,target,before)


def _rebuild(path,target,before):
    roots=selection()
    emit(protected=len(roots['blocks']),editions=roots['editions'])
    with target.open('xb'):pass
    inode=target.stat().st_ino
    tracked=False
    db=None
    try:
        db=sqlite3.connect(path,timeout=15)
        if db.execute('pragma journal_mode').fetchone()[0]!='wal':raise ValueError('Expected WAL')
        schema=catalog(db)
        _receipt(db)  # Check the live queue schema before doing the selective copy.
        tables={name:sql for typ,name,_,sql in schema if typ=='table' and name not in _retired}
        tracker(db,tables,True)
        tracked=True
        db.execute('PRAGMA mmap_size=16106127360')
        db.execute('BEGIN')
        with closing(sqlite3.connect(target)) as out:
            out.executescript('PRAGMA auto_vacuum=INCREMENTAL; PRAGMA foreign_keys=OFF; PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-196608; BEGIN')
            archived=copy_snapshot(db,out,schema,roots)
            out.commit()
            out.executescript('PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL;')
            emit(bytes=target.stat().st_size,archived=len(archived))
            validate(out,db,roots,archived)
            emit(checked=True)
        db.commit()
        if target.stat().st_size>=before:return 'deferred: no savings'
        for attempt in range(240):
            refresh(db,target,tables,archived)
            repin(db,target,archived,selection())
            with drain_readers(path):
                refresh(db,target,tables,archived)
                version=db.execute('PRAGMA data_version').fetchone()[0]
                current=selection()
                if set(current['blocks']) & archived:continue
                if catalog(db)!=schema:return 'deferred: schema changed'
                expected=_receipt(db)
                if db.execute('SELECT 1 FROM retention_dirty LIMIT 1').fetchone():continue
                if db.execute('PRAGMA data_version').fetchone()[0]!=version:continue
                def check(c):
                    if c.execute('SELECT count(*) FROM archived_block').fetchone()[0]!=len(archived):
                        raise ValueError('Changed archived block count')
                result=finish_retention(path,target,db,version,expected,check)
                emit(handoff=result)
                if result=='compacted':
                    tracked=False
                    return result
                db.close()
                db=sqlite3.connect(path,timeout=5)
            time.sleep(min(30,4+attempt))
        return 'deferred: busy'
    finally:
        if db is not None:db.close()
        if tracked:
            with closing(sqlite3.connect(path,timeout=15)) as clean:
                tracker(clean,tables,False)
        if target.exists() and not target.is_symlink() and target.stat().st_ino==inode:
            target.unlink()

if __name__=='__main__':
    emit(result=rebuild(JOURNAL))
