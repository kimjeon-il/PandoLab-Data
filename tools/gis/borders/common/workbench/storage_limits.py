"""Disk reservations shared by the editor and the application."""
import json
import ctypes
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
import sys
from contextlib import closing, contextmanager
if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from editing import APP
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from workspace_storage import reserve_space

_limits = json.loads((APP / 'config/local-cache.json').read_text(encoding='utf8'))
if any(type(n) is not int or n <= 0 for n in _limits.values()) or sum(_limits.values()) > 2048:
    raise ValueError('Invalid aggregate local cache budget')
cache_bytes = {key: n * 1024**2 for key, n in _limits.items()}


@contextmanager
def opening_journal(path):
    # Keep the lock through sqlite3.connect, not just the existence check.
    with _switch(Path(str(path) + '.switch'), 10):
        if Path(str(path) + '.rollback').exists():
            raise RuntimeError('Interrupted territory handoff requires verification')
        yield


_drain = threading.local()


@contextmanager
def drain_readers(path):
    """Signal idle workbench handles before taking a final data_version."""
    path = path.absolute()
    if getattr(_drain, 'path', None) == path:
        yield
        return
    _check_path(path)
    marker = Path(str(path) + '.drain')
    # Windows closes and removes this signal on process exit, including a crash.
    fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_TEMPORARY)
    try:
        _drain.path = path
        time.sleep(1)
        yield
    finally:
        _drain.path = None
        os.close(fd)


@contextmanager
def _switch(gate,timeout):
    # A process exit releases SQLite's lock even after interrupted maintenance.
    if gate.is_symlink() or gate.is_junction():
        raise ValueError('Linked switch lock')
    with closing(sqlite3.connect(gate,timeout=timeout)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        yield


def _check_path(path):
    for item in (path, *path.parents):
        if item.is_symlink() or item.is_junction():
            raise ValueError('Linked territory path')
    if path.name != 'world-face-edits.sqlite' or path.parent.name != '.pando-store' or path.stat().st_nlink != 1:
        raise ValueError('Not a standalone territory database')


def _receipt(db):
    # Queue order is part of replay semantics, even if a VACUUM changes rowids.
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'edition', 'active', 'pending_edits', 'edits'} <= tables:
        raise ValueError('Not a workbench journal')
    return [db.execute(sql).fetchall() for sql in (
        'SELECT * FROM active', 'SELECT id,revision FROM edition ORDER BY id',
        'SELECT stamp,rev,body,error FROM pending_edits ORDER BY rowid',
        'SELECT rev,max(generation),count(*) FROM edits GROUP BY rev ORDER BY rev',
        'SELECT * FROM pending_viewer ORDER BY stamp',
        'SELECT * FROM counter ORDER BY 1')]


def _exclusive_replace(path,target,header):
    # Permit the atomic rename only. An existing reader/writer makes this fail.
    kernel = ctypes.WinDLL('kernel32',use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [ctypes.c_wchar_p,ctypes.c_uint32,ctypes.c_uint32,ctypes.c_void_p,
                        ctypes.c_uint32,ctypes.c_uint32,ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    handle = create(str(path),0x80000000,4,None,3,0,None)
    if handle == ctypes.c_void_p(-1).value:
        return 'deferred: database handle in use'
    try:
        data = ctypes.create_string_buffer(100)
        size = ctypes.c_uint32()
        if not kernel.ReadFile(ctypes.c_void_p(handle),data,100,ctypes.byref(size),None):
            raise ctypes.WinError(ctypes.get_last_error())
        if size.value != 100 or header != data.raw or any(Path(str(path)+s).exists() for s in ('-wal','-shm','-journal')):
            return 'deferred: database changed'
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))
    # MoveFileEx requires even our read handle to be closed. Both connection
    # factories still hold off new opens until the rename has finished.
    try:
        os.replace(target,path)
    except PermissionError:
        return 'deferred: database in use'
    return 'compacted'


def finish_retention(path, target, db, version, expected, check):
    """Exchange a verified, closed selective copy. Consumes db at cutover."""
    if os.name != 'nt':
        raise OSError('Requires Windows deny-delete SQLite handles')
    path, target = path.absolute(), target.absolute()
    _check_path(path)
    if target != Path(str(path) + '.retained') or target.is_symlink() or target.is_junction():
        raise ValueError('Unexpected territory retention target')
    if target.stat().st_nlink != 1 or target.stat().st_size < 512:
        raise ValueError('Invalid territory retention candidate')
    old, new = path.stat().st_ino, target.stat().st_ino
    rollback = Path(str(path) + '.rollback')
    if os.path.lexists(rollback):
        return 'deferred: interrupted handoff requires verification'
    if Path(db.execute("PRAGMA database_list").fetchone()[2]).absolute() != path or db.in_transaction:
        raise ValueError('Expected idle connection to original territory journal')

    def verify(file):
        if file.stat().st_ino != new or file.is_symlink() or file.is_junction():
            raise ValueError('Candidate identity changed')
        if any(Path(str(file) + s).exists() for s in ('-wal', '-shm', '-journal')):
            raise ValueError('Candidate has sidecars')
        with closing(sqlite3.connect(file.as_uri()+'?immutable=1',uri=True)) as candidate:
            if candidate.execute('PRAGMA auto_vacuum').fetchone()[0] != 2 or _receipt(candidate) != expected:
                raise ValueError('Territory journal mismatch')
            check(candidate)

    verify(target)
    with drain_readers(path), _switch(Path(str(path) + '.switch'), .25):
        if db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
            return 'deferred: WAL required'
        if db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
            return 'deferred: reader'
        db.execute('BEGIN IMMEDIATE')
        if db.execute('PRAGMA data_version').fetchone()[0] != version or _receipt(db) != expected:
            db.rollback()
            return 'deferred: concurrent save'
        with path.open('rb') as src:
            header = src.read(100)
        db.close()
        _check_path(path)
        if path.stat().st_ino != old or target.stat().st_ino != new:
            raise ValueError('Territory file identity changed')
        # Preserve the original inode without copying its contents or making
        # the canonical pathname disappear between two renames.
        try:
            os.link(path, rollback)
        except PermissionError:
            return 'deferred: database in use'
        try:
            result = _exclusive_replace(path, target, header)
            if result != 'compacted':
                return result
            try:
                verify(path)
            except BaseException:
                if rollback.is_symlink() or rollback.stat().st_ino != old or path.stat().st_ino != new:
                    raise RuntimeError('Interrupted territory rollback requires verification')
                os.replace(rollback, path)
                raise
            if rollback.is_symlink() or rollback.stat().st_ino != old or rollback.stat().st_nlink != 1:
                raise RuntimeError('Unexpected rollback file identity')
            rollback.unlink()
            return result
        finally:
            # On a deferred rename the source is still live. Remove only the
            # extra hard link made by this handoff. Preserve uncertain states.
            if (rollback.exists() and not rollback.is_symlink() and path.stat().st_ino == old
                    and rollback.stat().st_ino == old and rollback.stat().st_nlink == 2):
                rollback.unlink()


def compact_journal(path, *, min_free=64*1024**2):
    """Windows only. Leave the original in service if any writer races or a handle remains."""
    if os.name != 'nt':
        raise OSError('Requires Windows deny-delete SQLite handles')
    path = path.absolute()
    _check_path(path)
    target = Path(str(path) + '.compact')
    gate = Path(str(path) + '.switch')
    original = path.stat()
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=.25)) as db:
        scalar = lambda sql: db.execute(sql).fetchone()[0]
        if scalar('PRAGMA journal_mode') != 'wal':
            return 'deferred: WAL required'
        version = scalar('PRAGMA data_version')
        free = scalar('PRAGMA freelist_count') * scalar('PRAGMA page_size')
        if free < min_free:
            return 'no substantial free pages'
        if scalar('PRAGMA auto_vacuum') == 2:
            db.execute('PRAGMA incremental_vacuum(1024)').fetchall()
            return 'incremental'
        if free < original.st_size//10:
            return 'deferred: reuse free pages in place'
        if shutil.disk_usage(path.parent).free < original.st_size + 5 * 1024**3:
            return 'deferred: insufficient headroom'
        if any(Path(str(target)+s).exists() for s in ('-wal','-shm','-journal')):
            return 'deferred: inspect previous attempt'
        with reserve_space(path.parent, original.st_size, "journal compaction"):
            with target.open('xb'):
                pass
            identity = target.stat().st_ino
            try:
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
                db.execute('VACUUM INTO ?', (str(target),))
                if scalar('PRAGMA data_version') != version:
                    return 'deferred: concurrent save'
                expected = _receipt(db)
                with closing(sqlite3.connect(target.as_uri()+'?immutable=1',uri=True)) as candidate:
                    if candidate.execute('PRAGMA auto_vacuum').fetchone()[0] != 2 or _receipt(candidate) != expected:
                        return 'deferred: journal mismatch'
                with _switch(gate,.25):
                    if db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                        return 'deferred: reader'
                    db.execute('BEGIN IMMEDIATE')
                    if scalar('PRAGMA data_version') != version:
                        return 'deferred: concurrent save'
                    with path.open('rb') as src:
                        header=src.read(100)
                    db.close()
                    # No open SQLite client may survive cutover. Unmodified clients
                    # deny deletion on Windows. A racing commit also changes WAL/header.
                    _check_path(path)
                    if any(Path(str(path)+s).exists() for s in ('-wal','-shm','-journal')):
                        return 'deferred: database in use'
                    if path.stat().st_ino != original.st_ino or target.stat().st_ino != identity:
                        raise ValueError('Territory file identity changed')
                    return _exclusive_replace(path,target,header)
            finally:
                if target.exists() and target.stat().st_ino == identity and not target.is_symlink():
                    target.unlink()


if __name__ == '__main__':
    print(compact_journal(Path(__file__).resolve().parents[5]/'.pando-store'/'world-face-edits.sqlite'))
